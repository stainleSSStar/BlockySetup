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
import signal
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
# Kopie `config.yml.backup-*` w /opt/blocky i katalogi bezpieczeństwa `pre-restore-*`
# oraz `pre-migrate-*` w /opt/blocky-backups nie mają wzorca znacznika czasu: pilnują ich
# osobne reguły retention.py, a bez ich uruchomienia rosłyby bez końca.
KEEP_CONFIG_BACKUPS = 5
KEEP_SAFETY_DIRS = 3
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


class DockerError(RuntimeError):
    """Błąd demona Dockera: stan obiektu jest nieznany.

    Nie wolno traktować go jak „kontenera nie ma”: `docker start` na kontenerze, którego
    stanu nie znamy, zostawiłby usługę w nieznanej konfiguracji. Dlatego te dwie sytuacje
    mają osobne wyjątki, a bramki na ich podstawie zamykają się zamiast przepuszczać.
    """


# Demon odpowiada „No such container” tylko dla obiektu, którego nie ma. Każdy inny błąd
# (demon nie działa, brak uprawnień, timeout) oznacza nieznany stan, a nie brak obiektu.
NOT_FOUND = re.compile(r'no such (container|image|object|network|volume)', re.IGNORECASE)


class UpdateInterrupted(BaseException):
    """Aktualizacja przerwana sygnałem (SIGTERM/SIGHUP).

    Wyjątek dziedziczy po BaseException, a nie po Exception: ścieżki wycofania łapią
    `except BaseException`, a zwykły `except Exception` nie może przełknąć przerwania
    w trakcie `docker stop`.
    """


_INTERRUPTED = False


def _interrupt(number, frame):
    """Podnieś przerwanie jako wyjątek; kolejny sygnał nie robi nic, żeby wycofanie szło raz."""
    global _INTERRUPTED
    if _INTERRUPTED:
        return
    _INTERRUPTED = True
    raise UpdateInterrupted(f'Przerwano sygnałem {signal.Signals(number).name}')


def install_signal_handlers():
    """SIGTERM i SIGHUP przerywają aktualizację i uruchamiają wycofanie.

    Przerwanie w trakcie `docker stop` zostawiłoby zatrzymany kontener i utwardzoną
    konfigurację na dysku, a stary Blocky (poniżej 0.36) odrzuciłby wtedy klucz `pprof`.
    """
    global _INTERRUPTED
    _INTERRUPTED = False
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, _interrupt)


def container_name(container_id):
    """Aktualna nazwa kontenera po ID (bez wiodącego '/'); None, gdy kontenera nie ma.

    `docker rename` zmienia nazwę, ale zostawia identyfikator: po ID widać, czy kontener
    zdążył się już przemianować, nawet gdy przerwanie wpadło dokładnie w tym oknie.

    None oznacza wyłącznie „kontenera nie ma”. Błąd demona (DockerError) nie jest brakiem
    kontenera i przerywa pracę: nazwy kontenera o nieznanym stanie nie wolno zgadywać.
    """
    try:
        name = inspect('container', container_id).get('Name') or ''
    except ValueError:
        return None
    return name.lstrip('/') or None


def inspect(kind, name):
    """Stan obiektu z demona.

    ValueError oznacza, że obiektu nie ma; DockerError — że demon nie potwierdził jego
    stanu. Te dwie sytuacje wymagają odmiennego postępowania (brak kontenera kończy
    pracę, nieznany stan przerywa ją), więc nie mieszamy ich w jednym wyjątku.
    """
    try:
        result = docker(kind, 'inspect', name, capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or error.stdout or '').strip()
        if NOT_FOUND.search(detail):
            raise ValueError(f'Nie znaleziono {kind}: {name}') from None
        raise DockerError(f'Demon Dockera nie potwierdził stanu {kind} {name} '
                          f'({type(error).__name__}); stan jest nieznany') from None
    try:
        return json.loads(result.stdout)[0]
    except (ValueError, IndexError, TypeError) as error:
        raise DockerError(f'Odpowiedź demona na {kind} {name} nie jest czytelnym JSON-em; '
                          'stan jest nieznany') from error


# Wydania bezpieczeństwa Grafany mają sufiks `+security-NN` w tagu GitHuba i `-security-NN`
# w tagu obrazu (Docker nie dopuszcza `+`). `11.3.0+security-01` jest nowsze od `11.3.0`.
VERSION_TAG = re.compile(r'v?(\d+)\.(\d+)\.(\d+)(?:[+-]security-(\d+))?')


def version(tag):
    match = VERSION_TAG.fullmatch(tag)
    if not match:
        raise ValueError(f'Nie jest to stabilna wersja: {tag}')
    major, minor, patch, security = match.groups()
    numbers = (int(major), int(minor), int(patch))
    # Krotka ma 3 albo 4 elementy: porównania z krotkami 3-elementowymi działają bez zmian.
    return numbers + ((int(security),) if security else ())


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


# Znacznik zakresu zrzutu: restore.sh wie po nim, czym wykonano kopię i czego w niej nie ma.
SCOPE_ROOT = 'blocky-only'
SCOPE_OWNER = 'blocky-only-no-routines'


def _rewind(output):
    """Wyczyść częściowy zrzut po nieudanej próbie, zanim zapiszemy do tego samego pliku drugi raz."""
    try:
        output.seek(0)
        output.truncate()
    except (AttributeError, OSError, ValueError):
        pass


def dump_database(output):
    """Dump the blocky schema as root, or as its owner when root cannot dump it.

    Only the `blocky` database is dumped: accounts and grants come from mariadb.env, which
    the backup already contains, and restoring them from a dump would roll every password
    back to the state of the backup. Returns the scope recorded next to the dump.
    """
    root_command = ('MYSQL_PWD="$MARIADB_ROOT_PASSWORD" exec mariadb-dump -u root '
                    '--databases blocky --single-transaction --routines --events --triggers')
    owner_command = ('MYSQL_PWD="$MARIADB_PASSWORD" exec mariadb-dump -u blocky '
                     '--single-transaction blocky')
    if has_root_password():
        try:
            docker('exec', 'blocky-db', 'sh', '-c', root_command, stdout=output)
            return SCOPE_ROOT
        except subprocess.CalledProcessError:
            # Ustawiona zmienna MARIADB_ROOT_PASSWORD nie znaczy, że hasło zgadza się z wolumenem.
            # Zrzut właściciela obejmuje same tabele, więc zapisujemy to w znaczniku zakresu.
            print('Zrzut przez root nie powiódł się (hasło root niezgodne z wolumenem?); ponawiam '
                  'jako właściciel bazy blocky (bez procedur i zdarzeń; wyzwalacze zostają '
                  'w kopii).',
                  file=sys.stderr, flush=True)
            _rewind(output)
    else:
        print('Brak MARIADB_ROOT_PASSWORD w kontenerze bazy: zrzut wykonuje właściciel bazy blocky '
              '(bez procedur i zdarzeń; wyzwalacze zostają w kopii).', file=sys.stderr, flush=True)
    docker('exec', 'blocky-db', 'sh', '-c', owner_command, stdout=output)
    return SCOPE_OWNER


# Znaczniki zgodne z tym, czego pilnuje restore.sh: nagłówek zrzutu (albo DDL/DML) na początku
# i znacznik końca zrzutu, który mariadb-dump dopisuje dopiero w write_footer().
DUMP_HEADER = re.compile(
    rb'^(?:USE |CREATE DATABASE|CREATE TABLE|INSERT INTO|-- MariaDB dump|-- MySQL dump)', re.MULTILINE)
DUMP_FOOTER = re.compile(rb'^-- Dump completed on', re.MULTILINE)
DUMP_HEAD_BYTES = 1 << 20
DUMP_TAIL_BYTES = 1 << 16


def verify_dump(path):
    """Sprawdź treść zrzutu: sam rozmiar nie odróżnia pełnej kopii od uciętej.

    Zrzut przerwany w połowie (np. przez pełny dysk) jest niepusty, ale nie ma znacznika końca
    zrzutu. Nagłówka szukamy na początku pliku, znacznika końca w ostatnim fragmencie: zrzut
    bywa duży, a host ma mało pamięci.
    """
    with open(path, 'rb') as stream:
        head = stream.read(DUMP_HEAD_BYTES)
        if not head:
            raise ValueError(f'Pusta kopia bazy: {path}; aktualizacja przerwana')
        if not DUMP_HEADER.search(head):
            raise ValueError(f'Plik {path} nie wygląda na zrzut MariaDB; aktualizacja przerwana')
        size = os.fstat(stream.fileno()).st_size
        if size <= len(head):
            tail = head
        else:
            offset = max(1, size - DUMP_TAIL_BYTES)
            # Ostatni fragment może zaczynać się w środku wiersza: kotwica `^` na początku bufora
            # dałaby fałszywe dopasowanie, więc taki początek ucinamy do pierwszej pełnej linii.
            stream.seek(offset - 1)
            tail = stream.read(size - offset + 1)
            if not tail.startswith(b'\n'):
                tail = tail.split(b'\n', 1)[1] if b'\n' in tail else b''
    if not DUMP_FOOTER.search(tail):
        raise ValueError(f'Zrzut bazy {path} jest niekompletny (brak znacznika końca zrzutu); '
                         'aktualizacja przerwana')


def data_size(name):
    """Rozmiar katalogu danych usługi w KiB; wyjątek, gdy nie da się go odczytać.

    `du -sk` kończy się kodem 1, gdy nie przejrzał całego katalogu (np. plik zniknął
    w trakcie skanu): liczba w stdout jest wtedy zaniżona, a zaufanie do niej wyłączyłoby
    ochronę przed pełnym dyskiem. Dlatego przy kodzie wyjścia różnym od zera nie czytamy
    stdout w ogóle — pomiar musi się udać w całości albo aktualizacja nie wchodzi w ogóle.
    """
    try:
        result = docker('exec', name, 'du', '-sk', SERVICES[name][1],
                        capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f'{name}: nie udało się zmierzyć rozmiaru {SERVICES[name][1]} '
                           f'(du zakończył się kodem {error.returncode}); aktualizacja '
                           'przerwana przed zatrzymaniem usług') from None
    try:
        return int(result.stdout.split()[0])
    except (IndexError, ValueError) as error:
        raise RuntimeError(f'{name}: nie udało się odczytać rozmiaru {SERVICES[name][1]} '
                           'z wyniku du; aktualizacja przerwana przed zatrzymaniem usług') from error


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


def validate_retention(args):
    """Wartość < 1 kazałaby retention usunąć wszystkie kopie razem z najnowszą."""
    for flag, value in (('--keep-backups', getattr(args, 'keep_backups', 5)),
                        ('--keep-containers', getattr(args, 'keep_containers', 3))):
        if value < 1:
            raise ValueError(f'{flag} musi wynosić co najmniej 1 (podano {value}); '
                             'mniejsza wartość usunęłaby także najnowszą kopię')


def prune_history(args):
    """Drop old backups and retired containers; never fatal for a finished update."""
    keep_backups = getattr(args, 'keep_backups', 5)
    keep_containers = getattr(args, 'keep_containers', 3)
    try:
        validate_retention(args)
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import retention
        removed = retention.prune_directories(BACKUP_ROOT, keep_backups)
        removed_containers = retention.prune_containers(keep_containers)
        # `prune_directories` widzi tylko katalogi ze znacznikiem czasu: kopie konfiguracji
        # i katalogi bezpieczeństwa trzeba sprzątać osobnymi regułami. Reguła kopii konfiguracji
        # obejmuje też pliki z hasłem, które zostawia restore.sh (`config.yml.pre-restore-*`,
        # `monitoring/mariadb.env.pre-restore-*`), oraz katalog `monitoring.pre-install-*`
        # z instalatora — dokładnie tak, jak robi to retention.py z linii poleceń.
        # Wzorzec `MONITORING_BACKUP` należy do reguły kopii konfiguracji w retention.py;
        # `getattr` jest tylko zabezpieczeniem na wypadek, gdyby stała zniknęła z modułu.
        config_patterns = (retention.CONFIG_BACKUP, retention.CONFIG_RESTORE_COPY)
        monitoring_backup = getattr(retention, 'MONITORING_BACKUP', None)
        if monitoring_backup is not None:
            config_patterns += (monitoring_backup,)
        removed_config = retention.prune_named(CONFIG_PATH.parent, config_patterns, KEEP_CONFIG_BACKUPS)
        # `mariadb.env` leży w podkatalogu `monitoring` obok pliku z hasłem.
        removed_config += retention.prune_named(CONFIG_PATH.parent / 'monitoring',
                                                retention.CONFIG_RESTORE_COPY,
                                                KEEP_CONFIG_BACKUPS)
        # Katalogi bezpieczeństwa w BACKUP_ROOT to tylko `pre-restore-*` i `pre-migrate-*`:
        # `monitoring.pre-install-*` powstaje w /opt/blocky, więc tutaj był martwy.
        removed_safety = retention.prune_named(BACKUP_ROOT, (retention.SAFETY_DIR,), KEEP_SAFETY_DIRS)
        total = len(removed) + len(removed_config) + len(removed_safety)
        if total or removed_containers:
            print(f'Sprzątanie historii: {total} kopii, '
                  f'{len(removed_containers)} starych kontenerów.', flush=True)
    except Exception as error:  # noqa: BLE001 - cleanup must not undo a successful update
        print(f'Nie posprzątano historii ({type(error).__name__}); kopie pozostają.', file=sys.stderr)


def known_repositories(name):
    repo = SERVICES[name][0]
    return (repo, *(BLOCKY_ALIASES if name == 'blocky' else ()))


def repository_of(reference):
    """Repozytorium z referencji obrazu: `repo:tag`, `repo@sha256:…` albo `rejestr:port/repo`."""
    reference = reference.split('@', 1)[0]
    head, separator, tail = reference.rpartition(':')
    return head if separator and '/' not in tail else reference


def image_repositories(image):
    """Repozytoria, z których naprawdę pochodzi obraz (tagi i digesty z `docker image inspect`)."""
    references = list(image.get('RepoTags') or []) + list(image.get('RepoDigests') or [])
    return {repository_of(reference) for reference in references if reference}


def validate_container(name, container):
    repo, target, volume = SERVICES[name]
    image = container['Config']['Image']
    allowed = tuple(f'{item}:' for item in known_repositories(name)) + tuple(
        f'{item}@' for item in known_repositories(name))
    if not image.startswith(allowed):
        # Starsze instalacje i nasz własny aktualizator tworzą kontenery z referencją po
        # identyfikatorze obrazu, więc sama biała lista repozytoriów by je odrzuciła.
        # Etykieta `managed` sama w sobie nie wystarczy — obraz z obcego repozytorium z tą
        # etykietą też by przeszedł. Sprawdzamy więc, skąd obraz naprawdę pochodzi.
        managed = (container['Config'].get('Labels') or {}).get('io.blockysetup.managed') == 'true'
        if not managed:
            raise ValueError(f'{name}: nieoczekiwany obraz')
        if not image_repositories(inspect('image', container['Image'])) & set(known_repositories(name)):
            raise ValueError(f'{name}: obraz spoza znanych repozytoriów (etykieta managed nie wystarczy)')
    if not container['State']['Running']:
        raise ValueError(f'{name}: kontener musi działać przed aktualizacją (docker start {name})')
    if not any(m.get('Name') == volume and m['Destination'] == target
               for m in container['Mounts']):
        raise ValueError(f'{name}: nieoczekiwany wolumen danych')
    if name == 'blocky' and not any(m.get('Name') == volume
                                    and m.get('Destination') == target
                                    and m.get('RW', True) for m in container['Mounts']):
        raise ValueError('Blocky: wolumen blocky_cache w /app/cache jest zamontowany tylko '
                         'do odczytu — Blocky nie zapisze pobranych list blokowania')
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
    # Montowania z `--volumes-from` są już widoczne w `container['Mounts']` jako zwykłe wpisy
    # i trafiają do payloadu jawnie. Sama referencja zostawiłaby zależność od kontenera,
    # którego po sprzątaniu historii może już nie być.
    inherited = host.pop('VolumesFrom', None)
    if inherited:
        print('Pomijam zależność --volumes-from (' + ', '.join(inherited) + '): '
              'montowania zapisano jawnie.', file=sys.stderr, flush=True)
    # Reuse effective mounts, including local lists and anonymous volumes.
    # Demon zwraca `Mounts: null` dla kontenera bez własnych montowań.
    originals = {m['Target']: m for m in (host.get('Mounts') or [])}
    mounts = []
    for mount in container['Mounts']:
        if mount['Type'] not in ('bind', 'volume'):
            raise ValueError('Nieobsługiwane montowanie: ' + mount['Type'])
        item = copy.deepcopy(originals.get(mount['Destination']) or {})
        item.update(Type=mount['Type'], Target=mount['Destination'],
                    Source=mount.get('Name') if mount['Type'] == 'volume' else mount['Source'],
                    ReadOnly=not mount['RW'])
        if mount['Type'] == 'bind':
            # `BindOptions` bywa `null` dla montowań bez opcji.
            options = dict(item.get('BindOptions') or {})
            options['Propagation'] = mount.get('Propagation') or 'rprivate'
            item['BindOptions'] = options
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


SECRET_ENV = re.compile(r'(PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY)', re.IGNORECASE)


def redact(text, payload):
    """Treść błędu demona bez wartości sekretów z env kontenera i bez haseł w adresach."""
    for value in payload.get('Env') or []:
        key, separator, secret = value.partition('=')
        if separator and secret and SECRET_ENV.search(key):
            text = text.replace(secret, '***')
    text = re.sub(r'(://[^:/@\s]+:)[^@\s]+@', r'\1***@', text)
    return re.sub(r'\b([A-Za-z_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY)[A-Za-z_]*)=([^\s,;"]+)',
                  r'\1=***', text)


def create_container(name, payload, api):
    connection = UnixConnection('localhost', timeout=120)
    try:
        connection.request('POST', f'/v{api}/containers/create?name={urllib.parse.quote(name)}',
                           json.dumps(payload), {'Content-Type': 'application/json'})
        response = connection.getresponse()
        raw = response.read()
        if response.status != 201:
            # Treść błędu bez kontekstu jest bezużyteczna na headless Pi, ale może zawierać
            # sekrety z env kontenera — wypisujemy ją dopiero po redakcji.
            detail = raw.decode('utf-8', 'replace').strip()
            try:
                detail = str(json.loads(detail).get('message', detail))
            except ValueError:
                pass
            detail = redact(detail, payload).strip()
            raise RuntimeError(f'Docker create: HTTP {response.status}'
                               + (f': {detail[:300]}' if detail else ''))
        try:
            body = json.loads(raw)
        except ValueError:
            raise RuntimeError('Docker create: odpowiedź demona nie jest JSON-em') from None
        if not isinstance(body, dict) or 'Id' not in body:
            raise RuntimeError('Docker create: odpowiedź demona bez identyfikatora kontenera')
        return body['Id']
    finally:
        connection.close()


def running_from_list(name):
    """Czy kontener działa, według `docker container ls` — niezależnego źródła stanu.

    `docker inspect` i `docker container ls` to osobne zapytania do demona: awaria pierwszego
    nie musi oznaczać awarii drugiego, więc stan kontenera da się potwierdzić także wtedy, gdy
    inspekcja zawiedzie. Filtr `name` jest wyrażeniem regularnym, więc bierzemy wyłącznie
    dokładne dopasowanie nazwy; przy dwóch trafieniach albo przy braku trafienia stanu nie
    potwierdzamy.

    Zwraca True (działa) albo False (stoi). Stan, którego nie da się potwierdzić, to
    DockerError — „nie wiem" nie jest ani „działa", ani „stoi".
    """
    try:
        result = docker('container', 'ls', '-a', '--filter', f'name=^/{name}$',
                        '--format', '{{.Names}} {{.State}}', capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        raise DockerError(f'Demon Dockera nie potwierdził stanu kontenera {name} ani przez '
                          f'inspect, ani przez container ls ({type(error).__name__}); '
                          'stan jest nieznany') from None
    states = [line.split() for line in result.stdout.splitlines() if line.strip()]
    exact = [parts[1] for parts in states if len(parts) == 2 and parts[0] == name]
    if len(exact) != 1:
        raise DockerError(f'Demon Dockera nie potwierdził stanu kontenera {name}: container ls '
                          f'zwrócił {len(exact)} dopasowań nazwy; stan jest nieznany '
                          '(sprawdź docker ps -a)')
    if exact[0] in ('running', 'paused', 'restarting'):
        return True
    if exact[0] in ('exited', 'created', 'dead'):
        return False
    raise DockerError(f'Demon Dockera zwrócił nierozpoznany stan kontenera {name} '
                      f'({exact[0]}); stan jest nieznany')


def container_running(name):
    """Czy kontener działa: `docker inspect`, a gdy ten nie potwierdzi — `container ls`.

    Sonda gotowości nie może zależeć wyłącznie od inspekcji: jej awaria nie mówi nic o
    kontenerze, więc pytamy demona drugą komendą, zamiast przerywać pracę surowym błędem.
    Brak potwierdzenia z obu źródeł to stan nieznany (DockerError) — gotowości nie wolno
    wtedy ogłosić ani uznać kontenera za zatrzymany.
    """
    try:
        running = (inspect('container', name).get('State') or {}).get('Running')
    except DockerError:
        running = None
    if not isinstance(running, bool):
        return running_from_list(name)
    return running


def ready(name, timeout=600):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not container_running(name):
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


def await_stopped(name, timeout=90, interval=1, attempts=5):
    """Czeka, aż demon naprawdę zatrzyma kontener.

    Przerwane `docker stop` zabija klienta, nie demona: kontener może jeszcze się
    zatrzymywać, a `docker start` w trakcie zatrzymywania zostawiłby usługę zatrzymaną.

    Błąd demona to nie „kontener zniknął”: stan jest wtedy nieznany, więc nie wolno
    zakładać, że kontener stoi, i nie wolno go startować. Czekamy na odpowiedź demona
    (budżet ponawiania) i po jego wyczerpaniu przerywamy pracę zamiast podnosić kontener
    o nieznanym stanie.
    """
    deadline = time.monotonic() + timeout
    failures = 0
    while True:
        try:
            state = inspect('container', name).get('State') or {}
        except ValueError:
            # Kontenera nie ma w demonie: nie ma czego czekać, ale i nie ma czego startować.
            return True
        except DockerError:
            failures += 1
            if failures >= attempts:
                raise RuntimeError(f'{name}: demon Dockera nie potwierdził stanu kontenera '
                                   f'po {failures} próbach; nie uruchamiam go ponownie')
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval)
            continue
        failures = 0
        if not state.get('Running'):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def try_remove(name):
    """Remove a container that a failed create may have left behind; absence is fine."""
    try:
        docker('rm', '-f', name)
    except subprocess.CalledProcessError:
        pass


def restart_stopped(name):
    """Podnieś zatrzymany kontener po nieudanym kroku; błąd nie może zamazać przyczyny."""
    try:
        docker('start', name)
    except BaseException as error:
        print(f'{name}: nie udało się uruchomić kontenera po nieudanym kroku '
              f'({type(error).__name__}); usługa może być zatrzymana. Sprawdź docker ps -a.',
              file=sys.stderr, flush=True)


def restart_policy(container):
    """The container's own restart policy, in `docker update --restart=` syntax."""
    policy = (container.get('HostConfig') or {}).get('RestartPolicy') or {}
    name = policy.get('Name') or 'no'
    if name == 'on-failure' and policy.get('MaximumRetryCount'):
        return f"on-failure:{policy['MaximumRetryCount']}"
    return name


def rollback_blocky(previous, created, name, policy='unless-stopped', container_id=None):
    """Blocky keeps no migrated state, so returning to the previous container is safe.

    Nazwa `name` może nadal należeć do nowego kontenera (albo do innego), więc przed
    powrotem zwalniamy ją. Poprzedni kontener przemianowujemy wg jego ID, a nie wg nazwy
    archiwalnej, o której zakładamy, że nikt jej nie zmienił.
    """
    try:
        docker('rm', '-f', created)
    except subprocess.CalledProcessError:
        pass
    current = container_name(container_id) if container_id else None
    source = current or previous
    if source != name:
        try_remove(name)
        docker('rename', source, name)
    docker('update', f'--restart={policy}', name)
    docker('start', name)
    ready(name)


def restore_previous(name, previous, policy, container_id):
    """Wracamy do poprzedniego kontenera po błędzie przed uruchomieniem nowego.

    Nowy kontener nie powstał albo nie zapisał do wolumenu, więc powrót jest bezpieczny także
    dla bazy i Grafany. Nazwę poprzedniego kontenera czytamy z jego ID, a nie z kolejności
    poleceń: przerwanie może wpaść między `docker rename` a następnym krokiem, więc nazwa
    na dysku nie musi zgadzać się z tą, którą zakładaliśmy. Kontenera, który nadal nazywa
    się `name`, nie wolno usunąć — to on jest poprzednim kontenerem.
    """
    try:
        current = container_name(container_id)
        if current is None:
            raise RuntimeError(f'{name}: poprzedni kontener {previous} zniknął z demona')
        if current != name:
            # A partially created container can still hold the name; clear it first.
            try_remove(name)
            docker('rename', current, name)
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
                and VERSION_TAG.fullmatch(item.rsplit(':', 1)[1])]
    if not versions:
        labels = (image.get('Config') or {}).get('Labels') or {}
        tag = labels.get('org.opencontainers.image.version') or labels.get('version')
        if tag and VERSION_TAG.fullmatch(tag):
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


CONFIG_PATH = Path('/opt/blocky/config.yml')
MONITORING_PATH = Path('/opt/blocky/monitoring')
# Pliki monitoringu, którymi instalator zarządza w /opt/blocky/monitoring. `mariadb.env`
# i `grafana.env` powstają na hoście (hasła), więc ich z repo nie porównujemy.
MONITORING_MANAGED = ('prometheus.yml', 'grafana/provisioning', 'grafana/dashboards')

# Właściciel katalogu konfiguracji i pliku: w instalacji BlockySetup jest nim root.
EXPECTED_OWNER_UID = 0
# Katalog z hasłem z DSN zamykamy dla innych użytkowników hosta, a sam plik musi być
# czytelny dla UID 100, pod którym działa Blocky w kontenerze.
BASE_MODE = 0o700
CONFIG_FILE_MODE = 0o644
# Pliki env z hasłami bazy i Grafany: hasło bazy i hasło administratora Grafany żyją
# właśnie w nich. Instalator (install.sh) i migracja (migrate.py) pilnują ich właściciela,
# bo inny użytkownik hosta podmieniłby plik albo odczytał sekret — aktualizator nie może
# być mniej restrykcyjny. Tryb zostawiamy prywatny: hasła nie muszą być czytelne dla
# innych użytkowników hosta.
SECRET_ENV_FILES = ('mariadb.env', 'grafana.env')
SECRET_FILE_MODE = 0o600


def secret_env_paths(base=None):
    """Pliki env z hasłami bazy i Grafany obok katalogu konfiguracji."""
    base = Path(base) if base is not None else CONFIG_PATH.parent
    return tuple(base / 'monitoring' / name for name in SECRET_ENV_FILES)


def normalize_config_modes(config_path=CONFIG_PATH, directory=None):
    """Ujednolicie tryby pliku konfiguracji, plików env i ich katalogu.

    Normalizacja jest niezależna od tego, czy treść konfiguracji się zmieniła: UID 100
    w kontenerze musi odczytać config.yml, a katalog nadrzędny ma nie wystawiać hasła z DSN.
    Katalog zamykamy w pierwszej kolejności — dopiero potem plik dostaje 0644. Pliki env
    z hasłami bazy i Grafany zostawiamy prywatne dla roota: nikt poza rootem nie musi
    ich czytać, a katalog 0700 chroni je tylko dopóki sam katalog ma właściwy tryb.
    """
    path = Path(config_path)
    directory = path.parent if directory is None else Path(directory)
    try:
        directory.chmod(BASE_MODE)
        if path.exists():
            path.chmod(CONFIG_FILE_MODE)
        for env_path in secret_env_paths(directory):
            if env_path.exists():
                env_path.chmod(SECRET_FILE_MODE)
    except OSError as error:
        raise ValueError(f'Nie ustawiono trybów {path} ({type(error).__name__}): plik musi '
                         'być czytelny dla UID 100 w kontenerze, a katalog zamknięty dla '
                         'innych użytkowników hosta.') from error


def base_permission_problems(base=None, config_path=None, expected_uid=None):
    """Problemy z właścicielem katalogu konfiguracji, pliku i plików env (pusta lista = ok)."""
    base = Path(base) if base is not None else CONFIG_PATH.parent
    config_path = Path(config_path) if config_path is not None else CONFIG_PATH
    expected_uid = EXPECTED_OWNER_UID if expected_uid is None else expected_uid
    if not base.exists():
        return []
    problems = []
    if base.stat().st_uid != expected_uid:
        problems.append(f'{base} musi należeć do roota')
    if config_path.exists() and config_path.stat().st_uid != expected_uid:
        problems.append(f'{config_path} musi należeć do roota')
    # Pliki env z hasłami bazy i Grafany: inny użytkownik hosta podmieniłby je albo
    # odczytał sekret. Instalator i migracja pilnują tego samego — aktualizacja nie może
    # być mniej restrykcyjna.
    for env_path in secret_env_paths(base):
        if env_path.exists() and env_path.stat().st_uid != expected_uid:
            problems.append(f'{env_path} musi należeć do roota')
    return problems


def check_base_ownership(base=None, config_path=None, expected_uid=None):
    """Odmawia aktualizacji, gdy katalog konfiguracji nie należy do roota.

    Sprawdzamy to przed `--ensure-deps`: instalacja pakietów zegara zmienia hosta, a przy
    obcym właścicielu aktualizacji i tak nie będzie.
    """
    problems = base_permission_problems(base, config_path, expected_uid)
    if problems:
        raise ValueError('; '.join(problems) + ' — aktualizacja wstrzymana')
    return problems


def report_base_ownership(base=None, config_path=None, expected_uid=None):
    """W trybie `--check` zgłasza właściciela katalogu: aktualizacja byłaby odmówiona."""
    problems = base_permission_problems(base, config_path, expected_uid)
    for problem in problems:
        print(f'Ostrzeżenie: {problem} — aktualizacja zostanie odmówiona.',
              file=sys.stderr, flush=True)
    return problems


def enforce_base_permissions(base=None, config_path=None, expected_uid=None):
    """Katalog konfiguracji ma należeć do roota i mieć tryb 0700, a config.yml 0644.

    config.yml niesie hasło bazy w DSN, więc katalog czytelny dla innych użytkowników
    hosta wystarczy, żeby je przeczytali. Kontrola jest niezależna od tego, czy zmienia
    się obraz: stara instalacja z katalogiem 0755 wystawia hasło każdemu użytkownikowi.
    """
    base = Path(base) if base is not None else CONFIG_PATH.parent
    config_path = Path(config_path) if config_path is not None else CONFIG_PATH
    if not base.exists():
        return
    check_base_ownership(base, config_path, expected_uid)
    normalize_config_modes(config_path, base)

# Cel zadania `blocky` w prometheus.yml pochodzi z `ports.http`, a nie z repo: instalator
# renderuje go przy wdrożeniu, więc porównanie plików musi ten cel zamaskować.
try:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import prometheus_target
except ImportError:  # pragma: no cover - moduł leży w tym samym katalogu
    prometheus_target = None


def dns_status():
    """(działa, opis) — czy Blocky naprawdę rozwiązuje nazwę zewnętrzną, a nie tylko odpowiada."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import dnsprobe
    return dnsprobe.resolve()


def verify_dns(baseline):
    """Po wymianie Blocky rozwiązywanie nazw musi działać tak samo jak przed nią.

    `blocky healthcheck` sprawdza tylko, że lokalne zapytanie dostało odpowiedź. Gdy DNS nie
    działał już przed aktualizacją (awaria upstreamu, brak łączności), nie jest to regresja
    obrazu i nie wolno z tego powodu wycofywać kontenera.
    """
    ok, detail = dns_status()
    if ok:
        return
    if baseline and baseline[0]:
        raise RuntimeError(f'nowy Blocky nie rozwiązuje nazw ({detail}), choć przed aktualizacją działało')
    print(f'Ostrzeżenie: Blocky nie rozwiązuje nazw ({detail}), ale nie działało to także przed '
          'aktualizacją — nie wycofuję kontenera. Sprawdź upstreamy i łączność.',
          file=sys.stderr, flush=True)


def recover_broken_config(read_only=False, config_path=CONFIG_PATH):
    """Przywrócenie config.yml po nieudanym zapisie; w trybie odczytu tylko raport.

    Zapis config.yml idzie w miejscu (kontener montuje plik po inode), więc śmierć
    procesu w trakcie zapisu zostawia plik pusty albo ucięty, a Blocky wtedy nie wstaje.
    Najnowsza kopia `config.yml.backup-*` to ostatnia znana dobra treść — przywracamy ją,
    zanim aktualizacja dotknie czegokolwiek. Tryb tylko do odczytu niczego nie zmienia:
    raportuje problem i wskazuje kopię.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import configure
    except ImportError:
        # Bez PyYAML nie umiemy odczytać konfiguracji, więc nie odtworzymy jej po
        # przerwanym zapisie. Aktualizacja samych obrazów (np. bazy) nie potrzebuje
        # PyYAML, więc ostrzegamy i idziemy dalej — utwardzenie konfiguracji i tak
        # zgłosi brak modułu, jeśli będzie potrzebne.
        print('Ostrzeżenie: brak modułu PyYAML — nie mogę sprawdzić, czy config.yml '
              'nie został ucięty przerwanym zapisem.', file=sys.stderr, flush=True)
        return None
    return configure.recover_config(config_path, read_only=read_only)


def restore_config(backup, config_path=CONFIG_PATH):
    """Wróć do treści sprzed utwardzenia; zapis w miejscu, bo kontener montuje plik po inode."""
    content = backup.read_text()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import configure
        write_in_place = configure.write_in_place
    except (ImportError, AttributeError):
        write_in_place = None
    if write_in_place is None:
        config_path.write_text(content)
    else:
        # `write_in_place` dokłada fsync i kontrolę odczytu: przerwany zapis nie zostawi
        # uciętej konfiguracji, której Blocky już nie wczyta.
        write_in_place(config_path, content)
    print(f'Przywrócono konfigurację sprzed utwardzenia (kopia: {backup}).', file=sys.stderr, flush=True)


def harden_pprof(target, image_id, config_path=CONFIG_PATH):
    """Wyłącz profiler Go w żywym config.yml, zanim nowy obraz Blocky go wystawi.

    Blocky ≥ v0.36 ma `pprof` domyślnie włączony i serwuje go pod /debug na porcie HTTP.
    Migracja wyłącza go przy zmianie konfiguracji, ale sama aktualizacja obrazu konfiguracji
    nie rusza — bez tego kroku podniesienie wersji mogłoby wystawić profiler w LAN.
    Zwraca ścieżkę kopii albo None, gdy nic nie trzeba zmieniać.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import configure
    except ImportError:
        raise ValueError('Brak modułu PyYAML (python3-yaml): nie mogę utwardzić konfiguracji Blocky') from None
    if not config_path.exists():
        return None
    # Tryby normalizujemy niezależnie od tego, czy treść konfiguracji się zmieni: UID 100
    # w kontenerze musi odczytać config.yml, a katalog nadrzędny ma nie wystawiać hasła z DSN.
    normalize_config_modes(config_path)
    if version(target.rsplit(':', 1)[1]) < configure.PPROF_MIN_VERSION:
        return None

    def validate(path):
        docker('run', '--rm', '--network', 'host',
               '--mount', f'type=bind,src={path},dst=/app/config.yml,readonly',
               '--entrypoint', '/app/blocky', image_id, 'validate', '--config', '/app/config.yml')

    backup = configure.disable_pprof(config_path, validate)
    if backup is not None:
        print(f'Utwardzono konfigurację: pprof wyłączony (kopia: {backup}).', flush=True)
    return backup


def blocky_supports_pprof(container, image):
    """Czy obraz Blocky, który działa teraz, zna klucz `pprof` (Blocky ≥ v0.36).

    Starszy obraz odrzuca nieznany klucz przy starcie, więc dopisanie `pprof.enable: false`
    do jego konfiguracji zatrzymałoby kontener po restarcie.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import configure
    except ImportError:
        return False
    versions = current_versions('blocky', container, image)
    return bool(versions) and max(versions) >= configure.PPROF_MIN_VERSION


def harden_pprof_after_recovery(recovered, containers, old_images, targets, config_path=CONFIG_PATH):
    """Utwardzenie profilera po odtworzeniu konfiguracji, gdy Blocky zostaje na obecnym obrazie.

    Odwrócona kopia może mieć włączony profiler Go (`pprof.enable: true`): bez utwardzenia
    profiler wystawiłby się w LAN przy najbliższym restarcie Blocky — niezależnie od tego,
    czy obrazy się zmieniły. Obraz, na którym działamy, musi znać klucz `pprof`; starszy
    odrzuciłby go przy starcie i kontener by nie wstał. Zwraca ścieżkę kopii albo None.
    """
    if recovered is None:
        return None
    if not blocky_supports_pprof(containers['blocky'], old_images['blocky']):
        print('Ostrzeżenie: odtworzona konfiguracja może mieć włączony profiler Go, a działający '
              'obraz Blocky nie zna klucza `pprof`; nie wyłączam go, bo kontener by nie wstał.',
              file=sys.stderr, flush=True)
        return None
    try:
        return harden_pprof(targets['blocky'], containers['blocky']['Image'], config_path=config_path)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise RuntimeError('Nie udało się wyłączyć profilera Go w odtworzonej konfiguracji '
                           f'({type(error).__name__}); kontener Blocky może nie wstać — sprawdź '
                           'config.yml i docker logs blocky') from error


def _read_bytes(path):
    try:
        return path.read_bytes()
    except OSError:
        return None


def _monitoring_bytes(name, path):
    """Treść pliku monitoringu do porównania z repo.

    Cel zadania `blocky` w prometheus.yml jest renderowany z `ports.http` aktywnej
    konfiguracji: bez maskowania adres LAN byłby zgłaszany jako dryf plików monitoringu.
    """
    data = _read_bytes(path)
    if data is None or name != 'prometheus.yml' or prometheus_target is None:
        return data
    try:
        return prometheus_target.mask_blocky_target(data.decode('utf-8')).encode('utf-8')
    except UnicodeDecodeError:
        return data
    except ValueError as error:
        # Plik o uszkodzonej strukturze (np. `scrape_configs` jako skalar) nie da się zamaskować:
        # porównujemy go bez maski, ale mówimy operatorowi, dlaczego.
        print(f'Ostrzeżenie: nie zmaskowano celu zadania blocky w {path} ({error}); '
              'plik porównujemy bez maskowania.', file=sys.stderr, flush=True)
        return data
    except RecursionError:
        # Rekurencyjny alias YAML (`x: &x [*x]`) wywołuje w parserze nieskończoną
        # rekurencję. Maskowanie jest ozdobą, więc plik porównujemy wtedy bez niego —
        # ale z komunikatem, bo plik z takim aliasem i tak nie jest poprawnym YAML-em
        # dla Prometheusa. Bez tego wyjątek przerywałby aktualizację (i `--check`).
        print(f'Ostrzeżenie: nie zmaskowano celu zadania blocky w {path} '
              '(rekurencyjny alias YAML); plik porównujemy bez maskowania.',
              file=sys.stderr, flush=True)
        return data


def monitoring_drift(repo_root=None, target=MONITORING_PATH):
    """Nazwy plików monitoringu, którymi /opt/blocky/monitoring różni się od repo.

    Porównujemy obie strony: brakujące i zmienione pliki z repo oraz wpisy, których w repo już
    nie ma (stare dashboardy i źródła danych po `cp -R`). Treści plików nie wypisujemy.
    """
    repo_root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parent.parent
    source = repo_root / 'monitoring'
    if not source.is_dir() or not target.is_dir():
        return []
    drift = []
    for name in MONITORING_MANAGED:
        repo_item = source / name
        live_item = target / name
        if repo_item.is_file():
            if (not live_item.is_file()
                    or _monitoring_bytes(name, live_item) != _monitoring_bytes(name, repo_item)):
                drift.append(name)
            continue
        repo_files = {item.relative_to(repo_item) for item in repo_item.rglob('*') if item.is_file()}
        live_files = ({item.relative_to(live_item) for item in live_item.rglob('*') if item.is_file()}
                      if live_item.is_dir() else set())
        for relative in sorted(repo_files | live_files):
            if relative not in live_files:
                drift.append(f'{name}/{relative} (brak w /opt/blocky/monitoring)')
            elif relative not in repo_files:
                drift.append(f'{name}/{relative} (nie ma już w repo)')
            elif _read_bytes(repo_item / relative) != _read_bytes(live_item / relative):
                drift.append(f'{name}/{relative} (treść się różni)')
    return drift


def blocky_targets(text):
    """Wszystkie cele zadania `blocky` z pliku Prometheusa (lista, także gdy API zwraca jeden cel)."""
    getter = getattr(prometheus_target, 'blocky_targets', None)
    value = getter(text) if getter is not None else prometheus_target.blocky_target(text)
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def warn_prometheus_target(target=MONITORING_PATH, config_path=CONFIG_PATH):
    """Ostrzeżenie: wdrożony cel Prometheusa nie pasuje do ports.http aktywnej konfiguracji."""
    deployed_path = Path(target) / 'prometheus.yml'
    if prometheus_target is None or not deployed_path.is_file() or not Path(config_path).is_file():
        return
    try:
        deployed = blocky_targets(deployed_path.read_text())
        endpoint = prometheus_target.endpoint_from_config(config_path)
    except (OSError, ValueError, RecursionError) as error:
        print(f'Nie porównano celu Prometheusa z ports.http ({type(error).__name__}).',
              file=sys.stderr, flush=True)
        return
    # Porównujemy całą listę celów: `ports.http` musi być wśród wdrożonych adresów,
    # a ostrzeżenie wymienia wszystkie z nich, nie tylko pierwszy.
    if endpoint in deployed:
        return
    listed = ', '.join(deployed) if deployed else 'brak'
    print(f'Ostrzeżenie: Prometheus zbiera metryki Blocky z {listed}, a ports.http w '
          f'{config_path} to {endpoint}. Metryki i statystyki znikną, dopóki nie uruchomisz: '
          'bash install.sh --monitoring-only', file=sys.stderr, flush=True)


def warn_monitoring_drift():
    """Ostrzeżenie dla operatora: aktualizator obrazów nie wdraża plików monitoringu."""
    try:
        drift = monitoring_drift()
    except (OSError, RecursionError) as error:
        # Rekurencyjny alias YAML w pliku monitoringu wywołuje w parserze nieskończoną
        # rekurencję. To problem pliku, nie aktualizacji: zgłaszamy go i idziemy dalej.
        print(f'Nie porównano plików monitoringu z repo ({type(error).__name__}).',
              file=sys.stderr, flush=True)
        return
    if not drift:
        return
    listed = ', '.join(drift[:8]) + (f' (i {len(drift) - 8} więcej)' if len(drift) > 8 else '')
    print('Ostrzeżenie: /opt/blocky/monitoring różni się od plików monitoringu w repo: ' + listed
          + '. Aktualizator obrazów ich nie wdraża — uruchom: bash install.sh --monitoring-only',
          file=sys.stderr, flush=True)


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
    # Zła wartość retencji ma wyjść, zanim cokolwiek zmienimy na hoście.
    validate_retention(args)
    if os.geteuid() != 0:
        raise ValueError('Uruchom jako root')
    os.umask(0o077)
    with open('/run/blockysetup-update.lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Inna operacja BlockySetup już działa '
                             '(blokada /run/blockysetup-update.lock). Poczekaj na jej koniec '
                             'albo sprawdź: ps -ef | grep -E "update.py|migrate.py|restore.sh"') from None
        # Kontekst Dockera sprawdzamy przed `--ensure-deps`: instalacja pakietów zegara
        # zmienia hosta, a zdalnym Dockerem i tak nie zaktualizujemy.
        if os.environ.get('DOCKER_HOST') or os.environ.get('DOCKER_CONTEXT'):
            raise ValueError('Aktualizator obsługuje tylko lokalny Docker')
        context = docker('context', 'show', capture_output=True, text=True).stdout.strip()
        endpoint = docker('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}', context,
                          capture_output=True, text=True).stdout.strip()
        if endpoint != 'unix:///var/run/docker.sock':
            raise ValueError('Aktualizator wymaga lokalnego /var/run/docker.sock')
        # Właściciel katalogu konfiguracji pilnujemy przed `--ensure-deps` i przed zmianą
        # zegara: przy obcym właścicielu aktualizacji nie będzie, więc hosta nie ruszamy.
        if not args.check:
            check_base_ownership()
        # Zły zegar hosta psuje DoH, pobieranie list i wykresy Grafany; kontrola przed pierwszą
        # operacją na kontenerach. Tryb --check niczego nie zmienia, więc zegar tylko raportuje; tryb
        # zapisu doinstalowuje też pakiety zegara (dbus, systemd-timesyncd), których minimalna
        # instalacja Debiana nie ma. Blokadę bierzemy wcześniej: `--ensure-deps` potrafi
        # zainstalować pakiety, a hosta nie wolno zmieniać, gdy inna operacja już działa.
        check_clock(read_only=args.check, ensure_deps=not args.check)
        if not args.check:
            # SIGTERM i SIGHUP muszą wejść w ścieżkę wycofania: przerwanie w trakcie
            # `docker stop` zostawiłoby zatrzymany kontener i utwardzoną konfigurację,
            # której stary Blocky (poniżej 0.36) jeszcze nie zna.
            install_signal_handlers()
        run_update(args)


def run_update(args):
    global TOUCHED_SERVICES
    TOUCHED_SERVICES = False
    # Retencja poniżej 1 usunęłaby najnowszą kopię: odmawiamy, zanim cokolwiek zmienimy.
    validate_retention(args)
    # Zapis config.yml idzie w miejscu (kontener montuje plik po inode): śmierć procesu
    # w trakcie zapisu zostawia plik pusty albo ucięty, a Blocky wtedy nie wstaje.
    # Najnowsza kopia `config.yml.backup-*` to ostatnia znana dobra treść — przywracamy
    # ją, zanim dowiemy się czegokolwiek o kontenerach. W trybie tylko do odczytu
    # niczego nie przywracamy, tylko zgłaszamy problem. Odwrócona kopia może mieć
    # włączony profiler Go, więc utwardzimy go niezależnie od tego, czy obrazy się zmienią.
    recovered = recover_broken_config(read_only=bool(getattr(args, 'check', False)))
    warn_monitoring_drift()
    warn_prometheus_target()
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
        # Docker nie dopuszcza `+` w tagu: wydanie bezpieczeństwa ma w obrazie `-security-NN`.
        targets[name] = SERVICES[name][0] + ':' + tag.replace('+', '-')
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
        # Tryb tylko do odczytu: zgłaszamy właściciela katalogu, bo aktualizacja byłaby odmówiona.
        report_base_ownership()
        return
    # Uprawnienia katalogu konfiguracji pilnujemy niezależnie od tego, czy obraz się zmienia:
    # stara instalacja z katalogiem 0755 wystawia hasło z DSN każdemu lokalnemu użytkownikowi.
    enforce_base_permissions()
    # Próg wolnego miejsca jest jeden dla całej aktualizacji: operator podaje go flagą
    # `--min-free-gb`, więc obie kontrole miejsca muszą używać tej samej wartości.
    min_free_gb = getattr(args, 'min_free_gb', DEFAULT_MIN_FREE_GB)
    require_free_space(min_free_gb)
    for target in targets.values():
        pull(target)
    new_images = {name: inspect('image', target) for name, target in targets.items()}
    changed = [name for name in SERVICES if containers[name]['Image'] != new_images[name]['Id']]
    if not changed:
        # Obrazy są aktualne, ale odtworzona konfiguracja mogła przywrócić włączony
        # profiler Go: utwardzamy go, bo i tak niczego nie zatrzymujemy.
        harden_pprof_after_recovery(recovered, containers, old_images, targets)
        print('Wszystkie obrazy są aktualne. Nie restartowano usług.')
        return
    payloads = {name: create_payload(containers[name], old_images[name], new_images[name]) for name in changed}
    pprof_backup = None
    blocky_replaced = False
    baseline = None

    def revert_hardening():
        """Wróć do konfiguracji sprzed utwardzenia, dopóki nowy Blocky jej nie używa.

        Błąd samego zapisu nie może zatrzymać odzyskiwania kontenerów: konfiguracja zostaje
        wtedy taka, jaką zostawił `harden_pprof`, a my wypisujemy, gdzie jest jej kopia.
        """
        if pprof_backup is None or blocky_replaced:
            return
        try:
            restore_config(pprof_backup)
        except BaseException as error:  # noqa: BLE001 - odzyskanie kontenera jest ważniejsze
            print(f'Nie udało się przywrócić konfiguracji sprzed utwardzenia '
                  f'({type(error).__name__}); kopia: {pprof_backup}.', file=sys.stderr, flush=True)

    # Rozmiar katalogów danych mierzymy, zanim cokolwiek zatrzymamy.
    data_sizes = {name: data_size(name) for name in ('blocky-db', 'blocky-grafana') if name in changed}
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    backup = Path(BACKUP_ROOT) / stamp
    backup.mkdir(parents=True, mode=0o700)
    # `mkdir(mode=...)` działa tylko dla świeżo utworzonych katalogów: istniejący
    # /opt/blocky-backups mógł mieć 0755, a trzyma kopie config.yml z hasłem.
    os.chmod(Path(BACKUP_ROOT), 0o700)
    os.chmod(backup, 0o700)
    # Kopia powstaje przed utwardzeniem pprof: ma zawierać konfigurację operatora, nie naszą zmianę.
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
    try:
        if 'blocky' in changed:
            # Nowy obraz może mieć profiler Go domyślnie włączony: wyłączamy go w konfiguracji
            # i walidujemy ją nowym obrazem, zanim cokolwiek zatrzymamy.
            pprof_backup = harden_pprof(targets['blocky'], new_images['blocky']['Id'])
            # Validate against precisely the current mounts, including /root/blocky.
            docker('run', '--rm', '--network', 'host', '--volumes-from', 'blocky:ro',
                   '--entrypoint', '/app/blocky', new_images['blocky']['Id'],
                   'validate', '--config', '/app/config.yml')
            # Stan DNS przed wymianą: bez niego nie odróżnimy regresji obrazu od awarii upstreamu.
            baseline = dns_status()
        else:
            # Blocky zostaje na obecnym obrazie, a odtworzona konfiguracja mogła przywrócić
            # włączony profiler Go: utwardzamy go, zanim zatrzymamy pozostałe usługi.
            pprof_backup = harden_pprof_after_recovery(recovered, containers, old_images, targets)
        # Znacznik zakresu piszemy przed zrzutem: przerwany zrzut zostawia w katalogu kopii plik,
        # który restore.sh rozpozna jako niekompletną kopię i odmówi odtworzenia.
        (backup / 'mariadb.sql.scope').write_text('incomplete\n')
        with (backup / 'mariadb.sql').open('wb') as output:
            scope = dump_database(output)
        verify_dump(backup / 'mariadb.sql')
        # Zakres zapisujemy obok zrzutu: restore.sh nie może zgadywać, co zawiera kopia.
        (backup / 'mariadb.sql.scope').write_text(f'{scope}\n')
        api = docker('version', '--format', '{{.Server.APIVersion}}', capture_output=True, text=True).stdout.strip()
    except BaseException:
        # Nic jeszcze nie zatrzymano: utwardzona konfiguracja nie może zostać z działającym
        # starym obrazem Blocky, który klucza `pprof` może nie znać.
        revert_hardening()
        raise
    for name in changed:
        previous = f'{name}-before-{stamp}'
        policy = restart_policy(containers[name])
        print(f'Aktualizacja {name}...', flush=True)
        TOUCHED_SERVICES = True
        stop_requested = False
        try:
            # Zatrzymanie należy do tej samej osłony co kopiowanie danych: przerwanie w
            # trakcie `docker stop` (albo błąd demona) zostawiłoby zatrzymany kontener i
            # utwardzoną konfigurację, której stary Blocky jeszcze nie zna.
            stop_requested = True
            docker('stop', '--timeout', '60', name)
            stop_requested = False
            # These copies are made while the writers are stopped; safe for migration rollback.
            if name in ('blocky-db', 'blocky-grafana'):
                # Rozmiar zmierzyliśmy przed zatrzymaniem kontenera, więc jest znany:
                # rezerwujemy miejsce na kopię danych obok progu statycznego.
                size = data_sizes[name]
                require_free_bytes(size * 1024 + min_free_gb * 1024 ** 3, ('/opt',))
                # Znacznik kompletności: przerwane `docker cp` zostawia niepusty, ale niepełny
                # katalog, który restore.sh musi odrzucić, zamiast uznać go za kopię.
                marker = backup / (name + '-data.scope')
                marker.write_text('incomplete\n')
                # -a zachowuje właściciela plików (Grafana 472, MariaDB mysql): bez tego kopia
                # jest własnością roota i odtworzony wolumen nie wstaje pod użytkownikiem obrazu.
                docker('cp', '-a', f'{name}:{SERVICES[name][1]}', str(backup / (name + '-data')))
                marker.write_text('complete\n')
        except BaseException as error:
            # Nieudana kopia nie może zostawić pełnego dysku ani półproduktu w katalogu kopii.
            shutil.rmtree(backup / (name + '-data'), ignore_errors=True)
            revert_hardening()
            # Przerwane `docker stop` zabija klienta, nie demona: kontener może jeszcze się
            # zatrzymywać, a `docker start` w trakcie zatrzymywania zostawiłby go zatrzymanym.
            # Tak samo jest przy błędzie demona przy zatrzymywaniu i przy Ctrl+C.
            if stop_requested and isinstance(error, (UpdateInterrupted, KeyboardInterrupt,
                                                     subprocess.CalledProcessError)):
                if not await_stopped(name):
                    # Kontener nie zatrzymał się: start w tym momencie niczego nie naprawi,
                    # a stan usługi musi dojrzec albo zostać rozstrzygnięte przez operatora.
                    print(f'{name}: kontener nie zatrzymał się w wyznaczonym czasie; '
                          'nie uruchamiam go ponownie. Sprawdź docker ps -a.',
                          file=sys.stderr, flush=True)
                    raise
            # Zatrzymany kontener wraca do pracy: inaczej usługa leży do ręcznego startu.
            restart_stopped(name)
            raise
        # Całe okno od zmiany nazwy do utworzenia kontenera musi mieć powrót: błąd w połowie
        # zostawiłby usługę zatrzymaną pod nazwą archiwalną, bez kontenera o nazwie `name`.
        container_id = containers[name]['Id']
        try:
            docker('rename', name, previous)
            # Archiwalny kontener nie może wstać razem z nowym po restarcie hosta.
            docker('update', '--restart=no', previous)
            created = create_container(name, payloads[name], api)
        except BaseException:
            # Nowy kontener nie zapisał do wolumenu: powrót do poprzedniego jest bezpieczny.
            revert_hardening()
            restore_previous(name, previous, policy, container_id)
            raise
        stage = 'kontroli gotowości'
        try:
            docker('start', created)
            ready(name)
            if name == 'blocky':
                stage = 'rozwiązywania nazw'
                verify_dns(baseline)
                blocky_replaced = True
        except BaseException:
            revert_hardening()
            if name == 'blocky':
                try:
                    rollback_blocky(previous, created, name, policy, container_id)
                except BaseException:
                    print(f'Blocky nie przeszedł {stage}, a powrót do {previous} też się '
                          f'nie powiódł. Kopia: {backup}', file=sys.stderr)
                    raise
                message = f'Blocky nie przeszedł {stage}; przywrócono poprzedni kontener'
                if baseline is not None:
                    ok, detail = dns_status()
                    message += ' i DNS ' + ('znów działa' if ok else f'nadal nie działa ({detail})')
                raise RuntimeError(message + f'. Kopia: {backup}')
            # A new DB/Grafana may have migrated its volume: never blindly start an old image.
            print(f'Przerwano. Poprzedni kontener: {previous}. Kopia: {backup}. '
                  f'Nie uruchamiaj starszej wersji na zmigrowanych danych.', file=sys.stderr)
            raise
    prune_history(args)
    print('Gotowe. Sprawdź historię i wykresy w Grafanie. Stare kontenery i kopie zachowano.')


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt, UpdateInterrupted) as error:
        report_failure(error)
        sys.exit(1)
