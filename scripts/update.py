#!/usr/bin/env python3
"""Update the existing Blocky stack without changing its deployment settings."""
import argparse
import copy
import datetime
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SERVICES = {
    'blocky-db': ('mariadb', '/var/lib/mysql', 'blocky_db_data'),
    'blocky': ('ghcr.io/0xerr0r/blocky', '/app/cache', 'blocky_cache'),
    'blocky-prometheus': ('prom/prometheus', '/prometheus', 'blocky_prometheus_data'),
    'blocky-grafana': ('grafana/grafana', '/var/lib/grafana', 'blocky_grafana_data'),
}
RELEASES = {'blocky': '0xERR0R/blocky', 'blocky-prometheus': 'prometheus/prometheus',
            'blocky-grafana': 'grafana/grafana'}
# Starsze instalacje używały mirroru na Docker Hub; nowe wdrożenia korzystają z ghcr.io.
BLOCKY_ALIASES = ('spx01/blocky',)
BACKUP_ROOT = '/opt/blocky-backups'
DEFAULT_MIN_FREE_GB = 2
# Czy zatrzymano już jakąkolwiek usługę: komunikat końcowy nie może wtedy twierdzić, że nic się nie zmieniło.
TOUCHED_SERVICES = False


def check_clock(read_only, ensure_deps=False):
    """Zły zegar hosta psuje DoH, pobieranie list i wykresy Grafany.

    Przed zmianami zegar musi być zsynchronizowany, więc błąd przerywa pracę. Tryby tylko do
    odczytu (`--check`, podgląd planu) nie mogą zmieniać hosta: `time-sync.sh --check` jedynie
    raportuje stan, a brak synchronizacji zostaje ostrzeżeniem. `ensure_deps` (tylko w trybie
    zapisu) prosi o doinstalowanie pakietów zegara: dbus i systemd-timesyncd.
    """
    if read_only and ensure_deps:
        raise ValueError('Tryb tylko do odczytu nie może instalować zależności zegara')
    command = ['bash', str(Path(__file__).resolve().parent / 'time-sync.sh')]
    if not read_only:
        if ensure_deps:
            command.append('--ensure-deps')
        subprocess.run(command, check=True)
        return
    if subprocess.run(command + ['--check']).returncode != 0:
        print('Ostrzeżenie: zegar hosta nie jest zsynchronizowany. Aktualizacja obrazów wymaga '
              'poprawnego zegara (DoH, listy, wykresy Grafany).', file=sys.stderr, flush=True)


def report_failure(error):
    """Komunikat końcowy: treść wyjątku bywa sekretem z demona, więc wypisujemy tylko jej typ."""
    if isinstance(error, (ValueError, RuntimeError)):
        print(str(error), file=sys.stderr)
    elif TOUCHED_SERVICES:
        print(f'Aktualizacja przerwana ({type(error).__name__}); usługi były zatrzymywane — '
              'sprawdź stan: docker ps.', file=sys.stderr)
    else:
        print(f'Aktualizacja przerwana ({type(error).__name__}); usług nie zmieniono.', file=sys.stderr)


def docker(*args, **kwargs):
    return subprocess.run(['docker', *args], check=True, **kwargs)


def inspect(kind, name):
    try:
        return json.loads(docker(kind, 'inspect', name, capture_output=True, text=True).stdout)[0]
    except subprocess.CalledProcessError:
        raise ValueError(f'Nie znaleziono {kind}: {name}') from None


def version(tag):
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', tag)
    if not match:
        raise ValueError(f'Nie jest to stabilna wersja: {tag}')
    return tuple(map(int, match.groups()))


def get_json(url, attempts=3):
    """Fetch JSON metadata, retrying transient failures and using a token when present."""
    headers = {'User-Agent': 'BlockySetup-updater'}
    # The token is read from the environment only; it never reaches logs or argv.
    token = os.environ.get('BLOCKYSETUP_GITHUB_TOKEN') or os.environ.get('GITHUB_TOKEN')
    if token and url.startswith('https://api.github.com/'):
        headers['Authorization'] = f'Bearer {token}'
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
            if attempt == attempts - 1:
                # Never echo the exception: it can contain the request headers.
                raise ValueError(f'Nie udało się pobrać metadanych: {url}')
            time.sleep(2 ** attempt)


def database_tag(series):
    url = f'https://hub.docker.com/v2/repositories/library/mariadb/tags?page_size=100&name={series}.'
    tags = []
    for _ in range(20):
        page = get_json(url)
        tags.extend(item['name'] for item in page['results']
                    if re.fullmatch(re.escape(series) + r'\.\d+', item['name']))
        url = page.get('next')
        if not url:
            break
        if not url.startswith('https://hub.docker.com/'):
            raise ValueError('Nieoczekiwany adres metadanych MariaDB')
    else:
        raise ValueError('Zbyt wiele stron metadanych MariaDB')
    if not tags:
        raise ValueError(f'Nie znaleziono stabilnej wersji MariaDB {series}')
    return max(tags, key=version)


def pull(image, attempts=3):
    for attempt in range(attempts):
        try:
            docker('pull', image)
            return
        except subprocess.CalledProcessError:
            if attempt == attempts - 1:
                raise
            time.sleep(5 * (attempt + 1))


def has_root_password():
    """Legacy installations may run with MARIADB_RANDOM_ROOT_PASSWORD and no known root password."""
    if not inspect('container', 'blocky-db')['State']['Running']:
        raise RuntimeError('blocky-db nie działa; nie wykonuję zrzutu bazy')
    try:
        docker('exec', 'blocky-db', 'sh', '-c', 'test -n "$MARIADB_ROOT_PASSWORD"',
               capture_output=True, text=True)
        return True
    except subprocess.CalledProcessError:
        return False


def dump_database(output):
    """Dump the blocky schema as root, or as its owner when the root password is unknown.

    Only the `blocky` database is dumped: accounts and grants come from mariadb.env, which
    the backup already contains, and restoring them from a dump would roll every password
    back to the state of the backup. Returns the scope recorded next to the dump.
    """
    if has_root_password():
        command = ('MYSQL_PWD="$MARIADB_ROOT_PASSWORD" exec mariadb-dump -u root '
                   '--databases blocky --single-transaction --routines --events --triggers')
    else:
        print('Brak MARIADB_ROOT_PASSWORD w kontenerze bazy: zrzut wykonuje właściciel bazy blocky '
              '(bez procedur i zdarzeń).', file=sys.stderr, flush=True)
        command = ('MYSQL_PWD="$MARIADB_PASSWORD" exec mariadb-dump -u blocky '
                   '--single-transaction blocky')
    docker('exec', 'blocky-db', 'sh', '-c', command, stdout=output)
    return 'blocky-only'


def data_size(name):
    """Size of a service's data directory in KiB, or None when it cannot be measured."""
    try:
        output = docker('exec', name, 'du', '-sk', SERVICES[name][1], capture_output=True, text=True).stdout
        return int(output.split()[0])
    except (subprocess.CalledProcessError, ValueError, IndexError):
        return None


def require_free_bytes(min_bytes, paths):
    """Abort before touching services when the backup or image storage is nearly full."""
    for path in paths:
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        if usage.free < min_bytes:
            raise ValueError(f'Za mało wolnego miejsca w {path}: wymagane co najmniej '
                             f'{min_bytes / 1024 ** 3:.1f} GiB')


def require_free_space(min_gb, paths=('/opt', '/var/lib/docker')):
    require_free_bytes(min_gb * 1024 ** 3, paths)


def prune_history(args):
    """Drop old backups and retired containers; never fatal for a finished update."""
    keep_backups = getattr(args, 'keep_backups', 5)
    keep_containers = getattr(args, 'keep_containers', 3)
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import retention
        removed = retention.prune_directories(BACKUP_ROOT, keep_backups)
        removed_containers = retention.prune_containers(keep_containers)
        if removed or removed_containers:
            print(f'Sprzątanie historii: {len(removed)} kopii, '
                  f'{len(removed_containers)} starych kontenerów.', flush=True)
    except Exception as error:  # noqa: BLE001 - cleanup must not undo a successful update
        print(f'Nie posprzątano historii ({type(error).__name__}); kopie pozostają.', file=sys.stderr)


def known_repositories(name):
    repo = SERVICES[name][0]
    return (repo, *(BLOCKY_ALIASES if name == 'blocky' else ()))


def validate_container(name, container):
    repo, target, volume = SERVICES[name]
    image = container['Config']['Image']
    # Older installers recreated monitoring containers by local image ID.
    managed = (container['Config'].get('Labels') or {}).get('io.blockysetup.managed') == 'true'
    allowed = tuple(f'{item}:' for item in known_repositories(name)) + tuple(
        f'{item}@' for item in known_repositories(name))
    if not (image.startswith(allowed) or managed):
        raise ValueError(f'{name}: nieoczekiwany obraz')
    if not container['State']['Running']:
        raise ValueError(f'{name}: kontener musi działać przed aktualizacją (docker start {name})')
    if not any(m.get('Name') == volume and m['Destination'] == target
               for m in container['Mounts']):
        raise ValueError(f'{name}: nieoczekiwany wolumen danych')
    expected_network = 'bridge' if name == 'blocky-db' else 'host'
    if container['HostConfig']['NetworkMode'] not in (expected_network, 'default' if name == 'blocky-db' else 'host'):
        raise ValueError(f'{name}: nieobsługiwany tryb sieci')
    if name == 'blocky' and not any(m['Source'] == '/opt/blocky/config.yml'
                                   and m['Destination'] == '/app/config.yml' for m in container['Mounts']):
        raise ValueError('Blocky: inny plik konfiguracji')
    if container['HostConfig'].get('AutoRemove'):
        raise ValueError(f'{name}: AutoRemove uniemożliwia zachowanie poprzedniego kontenera')


def create_payload(container, old_image, new_image):
    config = copy.deepcopy(container['Config'])
    old_defaults = old_image.get('Config') or {}
    new_defaults = new_image.get('Config') or {}
    # Adopt new image defaults, retain explicit command/entrypoint overrides.
    for key in ('Cmd', 'Entrypoint', 'WorkingDir', 'User', 'Healthcheck', 'StopSignal'):
        if config.get(key) == old_defaults.get(key):
            if key in new_defaults:
                config[key] = copy.deepcopy(new_defaults[key])
            else:
                config.pop(key, None)
    defaults = dict(value.split('=', 1) for value in new_defaults.get('Env', []) if '=' in value)
    old_env = dict(value.split('=', 1) for value in old_defaults.get('Env', []) if '=' in value)
    # Wartości odziedziczone ze starego obrazu ustępują domyślnym nowego (np. MARIADB_VERSION);
    # jawne ustawienia operatora — inne niż domyślne starego obrazu — zostają.
    explicit = {key: value for key, value in
                (item.split('=', 1) for item in config.get('Env', []) if '=' in item)
                if old_env.get(key) != value}
    defaults.update(explicit)
    config['Env'] = [f'{key}={value}' for key, value in defaults.items()]
    if config.get('Hostname') == container['Id'][:12]:
        config.pop('Hostname')
    config['Image'] = new_image['Id']
    config.setdefault('Labels', {})
    config['Labels'] = config['Labels'] or {}
    config['Labels']['io.blockysetup.managed'] = 'true'
    host = copy.deepcopy(container['HostConfig'])
    # Reuse effective mounts, including local lists and anonymous volumes.
    originals = {m['Target']: m for m in host.get('Mounts', [])}
    mounts = []
    for mount in container['Mounts']:
        if mount['Type'] not in ('bind', 'volume'):
            raise ValueError('Nieobsługiwane montowanie: ' + mount['Type'])
        item = copy.deepcopy(originals.get(mount['Destination'], {}))
        item.update(Type=mount['Type'], Target=mount['Destination'],
                    Source=mount.get('Name') if mount['Type'] == 'volume' else mount['Source'],
                    ReadOnly=not mount['RW'])
        if mount['Type'] == 'bind':
            item.setdefault('BindOptions', {})['Propagation'] = mount.get('Propagation') or 'rprivate'
        mounts.append(item)
    host['Binds'] = None
    host['Mounts'] = mounts
    config['HostConfig'] = host
    return config


class UnixConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect('/var/run/docker.sock')


def create_container(name, payload, api):
    connection = UnixConnection('localhost', timeout=120)
    try:
        connection.request('POST', f'/v{api}/containers/create?name={urllib.parse.quote(name)}',
                           json.dumps(payload), {'Content-Type': 'application/json'})
        response = connection.getresponse()
        body = json.loads(response.read())
        if response.status != 201:
            # Do not echo daemon errors: a failed create can contain secrets.
            raise RuntimeError(f'Docker create: HTTP {response.status}')
        return body['Id']
    finally:
        connection.close()


def ready(name, timeout=600):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = inspect('container', name)['State']
        if not state['Running']:
            raise RuntimeError(f'{name} zatrzymał się; sprawdź docker logs {name}')
        if name == 'blocky-db':
            command = ['docker', 'exec', name, 'healthcheck.sh', '--connect', '--innodb_initialized']
        elif name == 'blocky':
            command = ['docker', 'exec', name, '/app/blocky', 'healthcheck']
        else:
            port, path = (9090, '/-/ready') if name == 'blocky-prometheus' else (3001, '/api/health')
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}{path}', timeout=3) as response:
                    if response.status == 200:
                        return
            except (OSError, urllib.error.URLError):
                pass
            time.sleep(2)
            continue
        if subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20).returncode == 0:
            return
        time.sleep(2)
    raise RuntimeError(f'{name}: przekroczono czas startu; sprawdź docker logs {name}')


def try_remove(name):
    """Remove a container that a failed create may have left behind; absence is fine."""
    try:
        docker('rm', '-f', name)
    except subprocess.CalledProcessError:
        pass


def restart_policy(container):
    """The container's own restart policy, in `docker update --restart=` syntax."""
    policy = (container.get('HostConfig') or {}).get('RestartPolicy') or {}
    name = policy.get('Name') or 'no'
    if name == 'on-failure' and policy.get('MaximumRetryCount'):
        return f"on-failure:{policy['MaximumRetryCount']}"
    return name


def rollback_blocky(previous, created, name, policy='unless-stopped'):
    """Blocky keeps no migrated state, so returning to the previous container is safe."""
    try:
        docker('rm', '-f', created)
    except subprocess.CalledProcessError:
        pass
    docker('rename', previous, name)
    docker('update', f'--restart={policy}', name)
    docker('start', name)
    ready(name)


def restore_previous(name, previous, policy, renamed):
    """Wracamy do poprzedniego kontenera po błędzie przed uruchomieniem nowego.

    Nowy kontener nie powstał albo nie zapisał do wolumenu, więc powrót jest bezpieczny także
    dla bazy i Grafany. `renamed` mówi, czy nazwa `name` została już zwolniona: kontenera,
    który nadal nazywa się `name`, nie wolno usunąć — to on jest poprzednim kontenerem.
    """
    try:
        if renamed:
            # A partially created container can still hold the name; clear it first.
            try_remove(name)
            docker('rename', previous, name)
        docker('update', f'--restart={policy}', name)
        docker('start', name)
    except BaseException as error:
        raise RuntimeError(f'{name}: nie udało się przywrócić poprzedniego kontenera {previous} '
                           f'({type(error).__name__}); usługa może być zatrzymana. '
                           f'Sprawdź docker ps -a.') from error
    try:
        ready(name)
    except BaseException as error:
        raise RuntimeError(f'{name}: poprzedni kontener {previous} działa, ale nie osiągnął '
                           f'gotowości ({type(error).__name__}). Sprawdź docker logs {name}.') from error


def current_versions(name, container, image):
    """Versions from image references, falling back to the image's own version label.

    Older installers recreated monitoring containers by local image ID, so the
    reference alone is not always enough to tell what is running.
    """
    repos = tuple(f'{item}:' for item in known_repositories(name))
    candidates = [container['Config']['Image'], *(image.get('RepoTags') or [])]
    versions = [version(item.rsplit(':', 1)[1]) for item in candidates
                if item.startswith(repos)
                and re.fullmatch(r'v?\d+\.\d+\.\d+', item.rsplit(':', 1)[1])]
    if not versions:
        labels = (image.get('Config') or {}).get('Labels') or {}
        tag = labels.get('org.opencontainers.image.version') or labels.get('version')
        if tag and re.fullmatch(r'v?\d+\.\d+\.\d+', tag):
            versions = [version(tag)]
    return versions


def check_major(name, old_versions, target, allow_major):
    """Refuse an unattended major upgrade; Grafana 13 migrates storage one way."""
    if not old_versions:
        if name == 'blocky-grafana' and not allow_major:
            raise ValueError(f'{name}: nie można ustalić obecnej wersji; użyj --allow-major')
        print(f'{name}: nie można ustalić obecnej wersji — aktualizacja bez kontroli '
              'zmiany wersji głównej', flush=True)
        return
    current = max(old_versions)
    wanted = version(target.rsplit(':', 1)[1])
    if wanted[0] > current[0] and not allow_major:
        raise ValueError(f'{name}: aktualizacja {current[0]}.x -> {wanted[0]}.x wymaga --allow-major')


def main():
    parser = argparse.ArgumentParser(description='Aktualizuj cztery kontenery; nie aktualizuje systemu ani Docker Engine.')
    parser.add_argument('--check', action='store_true', help='Pokaż wybrane wersje, bez pobierania i zmian')
    parser.add_argument('--allow-major', action='store_true',
                        help='Zezwól na aktualizację do nowszej wersji głównej (np. Grafana 12 -> 13)')
    parser.add_argument('--min-free-gb', type=int, default=DEFAULT_MIN_FREE_GB,
                        help='Minimalna ilość wolnego miejsca przed kopią i pobieraniem obrazów')
    parser.add_argument('--keep-backups', type=int, default=5,
                        help='Ile najnowszych kopii zachować w /opt/blocky-backups')
    parser.add_argument('--keep-containers', type=int, default=3,
                        help='Ile najnowszych kontenerów NAZWA-before-DATA zachować dla każdej usługi')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise ValueError('Uruchom jako root')
    # Zły zegar hosta psuje DoH, pobieranie list i wykresy Grafany; kontrola przed pierwszym
    # wywołaniem dockera. Tryb --check niczego nie zmienia, więc zegar tylko raportuje; tryb
    # zapisu doinstalowuje też pakiety zegara (dbus, systemd-timesyncd), których minimalna
    # instalacja Debiana nie ma.
    check_clock(read_only=args.check, ensure_deps=not args.check)
    if os.environ.get('DOCKER_HOST') or os.environ.get('DOCKER_CONTEXT'):
        raise ValueError('Aktualizator obsługuje tylko lokalny Docker')
    context = docker('context', 'show', capture_output=True, text=True).stdout.strip()
    endpoint = docker('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}', context,
                      capture_output=True, text=True).stdout.strip()
    if endpoint != 'unix:///var/run/docker.sock':
        raise ValueError('Aktualizator wymaga lokalnego /var/run/docker.sock')
    os.umask(0o077)
    with open('/run/blockysetup-update.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run_update(args)


def run_update(args):
    global TOUCHED_SERVICES
    TOUCHED_SERVICES = False
    allow_major = getattr(args, 'allow_major', False)
    containers = {}
    for name in SERVICES:
        try:
            containers[name] = inspect('container', name)
        except ValueError as error:
            raise ValueError(f'{error}. Przerwana aktualizacja? Odtwórz kontenery: bash migrate.sh --apply') from None
    for name, container in containers.items():
        validate_container(name, container)
    db_version = docker('exec', 'blocky-db', 'mariadbd', '--version', capture_output=True, text=True).stdout
    match = re.search(r'\b(\d+\.\d+\.\d+)(?:-MariaDB|\b)', db_version)
    if not match:
        raise ValueError('Nie można ustalić wersji MariaDB')
    current_db = match.group(1)
    series = '.'.join(current_db.split('.')[:2])
    targets = {'blocky-db': 'mariadb:' + database_tag(series)}
    for name, repo in RELEASES.items():
        release = get_json(f'https://api.github.com/repos/{repo}/releases/latest')
        tag = release['tag_name']
        version(tag)
        if release.get('prerelease') or release.get('draft'):
            raise ValueError('Wydanie testowe: ' + repo)
        if name == 'blocky-grafana':
            tag = tag.removeprefix('v')
        targets[name] = SERVICES[name][0] + ':' + tag
    old_images = {name: inspect('image', item['Image']) for name, item in containers.items()}
    for name, target in targets.items():
        if name == 'blocky-db':
            old_versions = [version(current_db)]
        else:
            old_versions = current_versions(name, containers[name], old_images[name])
        current_image = containers[name]['Config']['Image']
        if not current_image.startswith(SERVICES[name][0] + ':') and not current_image.startswith('sha256:'):
            print(f'{name}: obraz {current_image} zostanie zastąpiony przez {target}', flush=True)
        check_major(name, old_versions, target, allow_major)
        if old_versions and version(target.rsplit(':', 1)[1]) < max(old_versions):
            raise ValueError(f'{name}: odmowa obniżenia wersji')
        print(f'{name}: {target}', flush=True)
    if args.check:
        return
    require_free_space(getattr(args, 'min_free_gb', DEFAULT_MIN_FREE_GB))
    for target in targets.values():
        pull(target)
    new_images = {name: inspect('image', target) for name, target in targets.items()}
    changed = [name for name in SERVICES if containers[name]['Image'] != new_images[name]['Id']]
    if not changed:
        print('Wszystkie obrazy są aktualne. Nie restartowano usług.')
        return
    payloads = {name: create_payload(containers[name], old_images[name], new_images[name]) for name in changed}
    if 'blocky' in changed:
        # Validate against precisely the current mounts, including /root/blocky.
        docker('run', '--rm', '--network', 'host', '--volumes-from', 'blocky:ro',
               '--entrypoint', '/app/blocky', new_images['blocky']['Id'],
               'validate', '--config', '/app/config.yml')
    # Rozmiar katalogów danych mierzymy, zanim cokolwiek zatrzymamy.
    data_sizes = {name: data_size(name) for name in ('blocky-db', 'blocky-grafana') if name in changed}
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    backup = Path(BACKUP_ROOT) / stamp
    backup.mkdir(parents=True, mode=0o700)
    shutil.copytree('/opt/blocky', backup / 'config')
    for i, mount in enumerate(containers['blocky']['Mounts']):
        if mount['Type'] == 'bind' and mount['Source'] != '/opt/blocky/config.yml':
            source = Path(mount['Source'])
            destination = backup / f'blocky-bind-{i}'
            if source.is_dir():
                shutil.copytree(source, destination)
            else:
                shutil.copy2(source, destination)
    (backup / 'containers.json').write_text(json.dumps(containers, indent=2))
    (backup / 'plan.json').write_text(json.dumps(targets, indent=2))
    print(f'Kopia: {backup}', flush=True)
    # Znacznik zakresu piszemy przed zrzutem: przerwany zrzut zostawia w katalogu kopii plik,
    # który restore.sh rozpozna jako niekompletną kopię i odmówi odtworzenia.
    (backup / 'mariadb.sql.scope').write_text('incomplete\n')
    with (backup / 'mariadb.sql').open('wb') as output:
        scope = dump_database(output)
    if not (backup / 'mariadb.sql').stat().st_size:
        raise ValueError('Pusta kopia bazy; aktualizacja przerwana')
    # Zakres zapisujemy obok zrzutu: restore.sh nie może zgadywać, co zawiera kopia.
    (backup / 'mariadb.sql.scope').write_text(f'{scope}\n')
    api = docker('version', '--format', '{{.Server.APIVersion}}', capture_output=True, text=True).stdout.strip()
    for name in changed:
        previous = f'{name}-before-{stamp}'
        policy = restart_policy(containers[name])
        print(f'Aktualizacja {name}...', flush=True)
        TOUCHED_SERVICES = True
        docker('stop', '--timeout', '60', name)
        # These copies are made while the writers are stopped; safe for migration rollback.
        try:
            if name in ('blocky-db', 'blocky-grafana'):
                size = data_sizes.get(name)
                if size is not None:
                    require_free_bytes(size * 1024 + DEFAULT_MIN_FREE_GB * 1024 ** 3, ('/opt',))
                # -a zachowuje właściciela plików (Grafana 472, MariaDB mysql): bez tego kopia
                # jest własnością roota i odtworzony wolumen nie wstaje pod użytkownikiem obrazu.
                docker('cp', '-a', f'{name}:{SERVICES[name][1]}', str(backup / (name + '-data')))
        except BaseException:
            # Nieudana kopia nie może zostawić pełnego dysku ani półproduktu w katalogu kopii.
            shutil.rmtree(backup / (name + '-data'), ignore_errors=True)
            docker('start', name)
            raise
        # Całe okno od zmiany nazwy do utworzenia kontenera musi mieć powrót: błąd w połowie
        # zostawiłby usługę zatrzymaną pod nazwą archiwalną, bez kontenera o nazwie `name`.
        renamed = False
        try:
            docker('rename', name, previous)
            renamed = True
            # Archiwalny kontener nie może wstać razem z nowym po restarcie hosta.
            docker('update', '--restart=no', previous)
            created = create_container(name, payloads[name], api)
        except BaseException:
            # Nowy kontener nie zapisał do wolumenu: powrót do poprzedniego jest bezpieczny.
            restore_previous(name, previous, policy, renamed)
            raise
        try:
            docker('start', created)
            ready(name)
        except BaseException:
            if name == 'blocky':
                try:
                    rollback_blocky(previous, created, name, policy)
                except BaseException:
                    print(f'Blocky nie przeszedł kontroli gotowości, a powrót do {previous} też się '
                          f'nie powiódł. Kopia: {backup}', file=sys.stderr)
                    raise
                raise RuntimeError('Blocky nie przeszedł kontroli gotowości; przywrócono poprzedni '
                                   f'kontener i DNS działa. Kopia: {backup}')
            # A new DB/Grafana may have migrated its volume: never blindly start an old image.
            print(f'Przerwano. Poprzedni kontener: {previous}. Kopia: {backup}. '
                  f'Nie uruchamiaj starszej wersji na zmigrowanych danych.', file=sys.stderr)
            raise
    prune_history(args)
    print('Gotowe. Sprawdź historię i wykresy w Grafanie. Stare kontenery i kopie zachowano.')


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        report_failure(error)
        sys.exit(1)
