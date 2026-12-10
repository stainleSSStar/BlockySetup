#!/usr/bin/env python3
"""Detect an existing Blocky deployment and bring it to the current BlockySetup standard.

The default mode is read-only: it prints the detected state and the planned steps.
`--apply` performs only safe, idempotent steps (recovering containers left behind by an
interrupted run and hardening the Blocky configuration). Image upgrades stay in
`update.py`, which can be started right afterwards with `--update`.
"""
import argparse
import datetime
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
BASE = Path('/opt/blocky')
MONITORING = BASE / 'monitoring'
TARGET_BLOCKY_VERSION = 'v0.38.0'
SERVICES = ('blocky', 'blocky-db', 'blocky-prometheus', 'blocky-grafana')
VOLUMES = ('blocky_cache', 'blocky_db_data', 'blocky_prometheus_data', 'blocky_grafana_data')
DATA_VOLUME = {'blocky': 'blocky_cache', 'blocky-db': 'blocky_db_data',
               'blocky-prometheus': 'blocky_prometheus_data', 'blocky-grafana': 'blocky_grafana_data'}
# Punkt montowania wolumenu danych każdej usługi: sama nazwa wolumenu nie wystarczy, bo ten sam
# wolumen pod inną ścieżką nie jest katalogiem danych, na którym pracuje obraz.
DATA_TARGET = {'blocky': '/app/cache', 'blocky-db': '/var/lib/mysql',
               'blocky-prometheus': '/prometheus', 'blocky-grafana': '/var/lib/grafana'}
# Zrzut bezpieczeństwa przed ALTER trzymamy obok kopii z update.py, poza wzorcem znacznika
# czasu: retention.py obejmuje go regułą `pre-migrate-*`, a restore.sh przyjmie jako `--backup`.
BACKUP_ROOT = Path('/opt/blocky-backups')
RETIRED = re.compile(r'^(blocky|blocky-db|blocky-prometheus|blocky-grafana)-before-(\d{8}T\d{6,18})Z$')
BLOCKY_IMAGES = ('ghcr.io/0xerr0r/blocky', 'ghcr.io/0xERR0R/blocky', 'spx01/blocky')
PRIVATE_MODES = (0o600, 0o400)
# Odzysk tych dwóch usług wymaga jawnej zgody (`--recover-data`): ich katalogi danych mogły już
# zapisać nowsze obrazy, a start starszego silnika bazy albo Grafany na zmigrowanym wolumenie
# bywa nieodwracalny. Blocky trzyma tylko cache list, a Prometheus nie migruje danych.
DATA_SERVICES = ('blocky-db', 'blocky-grafana')
# Blocky tworzy `log_entries.id` jako INT AUTO_INCREMENT i sam go nigdy nie poszerza, a retencja
# kasuje wiersze bez resetowania licznika: przy rzędu 50-100 zapytań na sekundę licznik 2^31
# wyczerpie się po miesiącach i zapisy zaczną padać. Krok jest idempotentny — wykonuje się tylko
# dla typu `int`. ALTER przebudowuje tabelę i na ten czas blokuje zapisy.
ID_TYPE_SQL = ("SELECT DATA_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
               "AND TABLE_NAME = 'log_entries' AND COLUMN_NAME = 'id'")
WIDEN_ID_SQL = 'ALTER TABLE log_entries MODIFY id BIGINT NOT NULL AUTO_INCREMENT'


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(*args):
    proc = subprocess.run(['docker', *args], capture_output=True, text=True)
    return proc.returncode, proc.stdout


def require_local_docker():
    """Migracja zmienia lokalne /opt/blocky, więc nie może sterować zdalnym demonem.

    Przy zdalnym daemonie `docker inspect` opisuje inny host, a zapis konfiguracji i uprawnień
    dotyczy tej maszyny: plan wyglądałby na sensowny, a zmiany trafiałyby w dwa różne systemy.
    """
    if os.environ.get('DOCKER_HOST') or os.environ.get('DOCKER_CONTEXT'):
        raise ValueError('Migracja obsługuje tylko lokalny Docker '
                         '(ustawione DOCKER_HOST albo DOCKER_CONTEXT)')
    code, output = run('context', 'show')
    if code != 0:
        raise ValueError('Nie udało się ustalić kontekstu Dockera; migracja wymaga lokalnego demona')
    code, output = run('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}', output.strip())
    if code != 0 or output.strip() != 'unix:///var/run/docker.sock':
        raise ValueError('Migracja wymaga lokalnego /var/run/docker.sock')


def container_state(name):
    code, output = run('inspect', name)
    return json.loads(output)[0] if code == 0 else None


def image_version(image):
    """Return the tag of an image reference, or None for digests and IDs."""
    if '@' in image or image.startswith('sha256:'):
        return None
    tag = image.rsplit(':', 1)[-1]
    return tag if re.fullmatch(r'v?\d+\.\d+\.\d+', tag) else None


def running_version(container):
    """Version from the image reference, or from the image label when it is pinned by digest.

    A digest-pinned reference hides the version, and without it `pprof` would be left at
    Blocky's default (enabled) on an image that supports the key.
    """
    version = image_version(container['Config']['Image'])
    if version:
        return version
    code, output = run('inspect', '--format',
                       '{{index .Config.Labels "org.opencontainers.image.version"}}', container['Image'])
    label = output.strip()
    return label if code == 0 and re.fullmatch(r'v?\d+\.\d+\.\d+', label) else None


def retired_stamp(name):
    """Chronological key of a NAZWA-before-DATA container; mixed widths: retention.stamp_key."""
    match = RETIRED.match(name)
    return load('retention').stamp_key(match.group(2)) if match else (-1, -1, -1)


def db_query(sql):
    """Zapytanie w kontenerze bazy na poświadczeniach z mariadb.env; zwraca (kod, wyjście)."""
    script = ('MYSQL_PWD="$MARIADB_PASSWORD" mariadb --user=blocky --database=blocky '
              f'-N -B -e "{sql}"')
    return run('exec', 'blocky-db', 'sh', '-c', script)


def log_entries_id_type():
    """Typ kolumny `log_entries.id` ('int', 'bigint', ...) albo None, gdy nie da się go ustalić.

    Brak tabeli (Blocky tworzy ją w tle po pierwszym starcie) i niedostępna baza dają ten sam
    wynik — krok poszerzenia jest wtedy pomijany, a nie wykonywany na ślepo.
    """
    code, output = db_query(ID_TYPE_SQL)
    if code != 0:
        return None
    return output.strip().lower() or None


def detect():
    state = {'containers': {}, 'volumes': {}, 'files': {}, 'retired': [], 'retired_containers': {},
             'config': None, 'config_error': None, 'base_mode': None, 'log_entries_id_type': None}
    for name in SERVICES:
        state['containers'][name] = container_state(name)
    if state['containers']['blocky-db'] is not None:
        state['log_entries_id_type'] = log_entries_id_type()
    for name in VOLUMES:
        code, _ = run('volume', 'inspect', name)
        state['volumes'][name] = code == 0
    code, output = run('ps', '-a', '--format', '{{.Names}}')
    state['retired'] = sorted((name for name in output.split() if RETIRED.match(name)),
                              key=retired_stamp)
    for name in state['retired']:
        state['retired_containers'][name] = container_state(name)
    for path in (BASE / 'config.yml', MONITORING / 'mariadb.env', MONITORING / 'grafana.env'):
        state['files'][str(path)] = path.stat().st_mode & 0o777 if path.exists() else None
    # config.yml niesie hasło bazy w DSN, więc tryb samego katalogu decyduje, czy inni
    # lokalni użytkownicy je przeczytają.
    state['base_mode'] = BASE.stat().st_mode & 0o777 if BASE.exists() else None
    config_path = BASE / 'config.yml'
    if config_path.exists():
        configure = load('configure')
        try:
            config = configure.yaml.load(config_path.read_text(), Loader=configure.UniqueLoader)
        except Exception:  # noqa: BLE001 - a broken config is reported, never rewritten
            state['config_error'] = 'config.yml: nie udało się odczytać konfiguracji (YAML)'
            config = None
        if isinstance(config, dict):
            ports = config.get('ports')
            blocking = config.get('blocking')
            loading = blocking.get('loading') if isinstance(blocking, dict) else None
            if not isinstance(ports, dict) or not isinstance(loading, dict):
                # A structurally broken file must never be "hardened" silently.
                state['config_error'] = 'config.yml: ports i blocking.loading muszą być mapami YAML'
            else:
                state['config'] = {
                    'ports': ports,
                    'loading_strategy': loading.get('strategy'),
                    'pprof': config.get('pprof'),
                    'query_log': 'queryLog' in config,
                }
        elif config is not None:
            state['config_error'] = 'config.yml: konfiguracja nie jest mapą YAML'
    return state


def _password_matches(container):
    """A recovered database container only works with the password its volume was initialised with."""
    env = (container.get('Config') or {}).get('Env') or []
    actual = dict(value.split('=', 1) for value in env if '=' in value).get('MARIADB_PASSWORD')
    path = MONITORING / 'mariadb.env'
    if not path.exists():
        return False
    try:
        expected = load('configure').validated_password(path)
    except (OSError, ValueError):
        return False
    return actual == expected


def _repository_of(reference):
    """Repozytorium z referencji obrazu: `repo:tag`, `repo@sha256:…` albo `rejestr:port/repo`."""
    reference = reference.split('@', 1)[0]
    head, separator, tail = reference.rpartition(':')
    return head if separator and '/' not in tail else reference


def image_repositories(image_id):
    """Repozytoria, z których naprawdę pochodzi obraz (tagi i digesty z `docker image inspect`)."""
    code, output = run('image', 'inspect', image_id)
    if code != 0:
        return set()
    try:
        image = json.loads(output)[0]
    except (ValueError, IndexError, TypeError):
        return set()
    references = list(image.get('RepoTags') or []) + list(image.get('RepoDigests') or [])
    return {_repository_of(reference) for reference in references if reference}


def known_image(container):
    """Czy kontener powstał z obrazu Blocky.

    `update.py` tworzy kontenery z referencją po identyfikatorze obrazu i oznacza je etykietą
    `io.blockysetup.managed`, więc sama biała lista repozytoriów odrzuciłaby kontener z naszego
    własnego aktualizatora. Etykieta sama w sobie nie wystarcza — obraz z obcego repozytorium
    z tą etykietą też by przeszedł — więc sprawdzamy, skąd obraz naprawdę pochodzi.
    """
    config = container.get('Config') or {}
    reference = config.get('Image') or ''
    # Granica `:` albo `@`: sam wspólny prefiks przepuściłby `ghcr.io/0xerr0r/blocky-malicious`.
    if any(reference.startswith(f'{item}:') or reference.startswith(f'{item}@')
           for item in BLOCKY_IMAGES):
        return True
    if (config.get('Labels') or {}).get('io.blockysetup.managed') != 'true':
        return False
    return bool(image_repositories(container.get('Image')) & set(BLOCKY_IMAGES))


def pprof_disabled(value):
    """True only when pprof is a mapping with an explicit `enable: false`."""
    return isinstance(value, dict) and value.get('enable') is False


def blocking_issues(state, recover_data=False):
    """Return the reasons why the deployment must not be touched automatically."""
    issues = []
    blocky = state['containers']['blocky']
    if blocky is not None:
        image = blocky['Config']['Image']
        if not known_image(blocky):
            issues.append(f'blocky: nieoczekiwany obraz {image}')
        if blocky['HostConfig']['NetworkMode'] != 'host':
            issues.append('blocky: kontener nie używa host network')
        if not any(m.get('Source') == str(BASE / 'config.yml')
                   and m.get('Destination') == '/app/config.yml' for m in blocky['Mounts']):
            issues.append('blocky: konfiguracja nie jest zamontowana z /opt/blocky/config.yml')
        if not any(m.get('Name') == 'blocky_cache' and m.get('Destination') == '/app/cache'
                   for m in blocky['Mounts']):
            # Utwardzenie zapisuje cachePath: /app/cache/lists; bez tego wolumenu cache list
            # byłby nietrwały, a na starszym obrazie wręcz niedostępny.
            issues.append('blocky: brak wolumenu blocky_cache w /app/cache')
    if blocky is not None and not any(
            m.get('Name') == 'blocky_cache' and m.get('Destination') == '/app/cache'
            and m.get('RW', True) for m in blocky['Mounts']):
        # Wolumen tylko do odczytu: Blocky nie zapisze pobranych list blokowania,
        # a cache list jest jedynym miejscem, gdzie trzyma pobrane bloki.
        issues.append('blocky: wolumen blocky_cache w /app/cache jest zamontowany tylko '
                      'do odczytu; Blocky nie zapisze pobranych list blokowania')
    db = state['containers']['blocky-db']
    if db is not None and not any(m.get('Name') == 'blocky_db_data'
                                  and m.get('Destination') == DATA_TARGET['blocky-db']
                                  for m in db['Mounts']):
        issues.append('blocky-db: nieoczekiwany wolumen danych')
    if state['volumes']['blocky_db_data'] and db is None:
        retired = [name for name in state['retired'] if name.startswith('blocky-db-before-')]
        if not retired:
            issues.append('blocky-db: istnieje wolumen bazy bez kontenera i bez zachowanego kontenera')
        else:
            newest = retired[-1]
            container = state['retired_containers'].get(newest)
            if container is None:
                issues.append(f'blocky-db: zachowany kontener {newest} zniknął; odtwórz kontener ręcznie')
            elif not _password_matches(container):
                issues.append(f'blocky-db: {newest} ma inne hasło niż mariadb.env; '
                              'nie odtwarzam bazy automatycznie')
    if state['files'][str(MONITORING / 'mariadb.env')] not in PRIVATE_MODES:
        issues.append('mariadb.env: brak pliku lub zbyt szerokie uprawnienia')
    grafana_env = state['files'][str(MONITORING / 'grafana.env')]
    if grafana_env is not None and grafana_env not in PRIVATE_MODES:
        issues.append('grafana.env: zbyt szerokie uprawnienia')
    elif grafana_env is None and state['containers']['blocky-grafana'] is not None:
        issues.append('grafana.env: brak pliku z hasłem istniejącej Grafany')
    config = state.get('config')
    if config is not None and config['pprof'] is not None and not isinstance(config['pprof'], dict):
        issues.append('config.yml: pprof musi być mapą YAML')
    for name in DATA_SERVICES:
        if state['containers'][name] is None and not recover_data:
            retired = [item for item in state['retired'] if item.startswith(f'{name}-before-')]
            if retired:
                issues.append(f'{name}: brak kontenera; zachowany jest {retired[-1]}, ale automatyczny '
                             'odzysk wymaga --recover-data (starszy obraz na zmigrowanym wolumenie)')
    if state.get('config_error'):
        issues.append(state['config_error'])
    return issues


def plan(state, bind_api_local=False, recover_data=False):
    """Return the ordered steps; each step is (id, description, callable or None)."""
    steps = []
    base_mode = state.get('base_mode')
    if base_mode is not None and base_mode & 0o077:
        steps.append(('harden-permissions',
                      f'ogranicz dostęp do {BASE} do roota (0700; teraz {base_mode:04o})',
                      _harden_permissions()))
    config_mode = state['files'][str(BASE / 'config.yml')]
    config_mode_target = load('configure').CONFIG_MODE
    if config_mode is not None and config_mode != config_mode_target:
        # Blocky w kontenerze działa jako UID 100: config.yml z trybem 0600 jest dla niego
        # nieczytelny i kontener nie wstaje. Katalog nadrzędny zamyka `harden-permissions`,
        # więc 0644 nie wystawia hasła z DSN innym lokalnym użytkownikom.
        steps.append(('normalize-config-mode',
                      f'ustaw tryb {BASE / "config.yml"} na {config_mode_target:04o} '
                      f'(teraz {config_mode:04o}; UID 100 w kontenerze musi go odczytać)',
                      _normalize_config_mode(config_mode_target)))
    live = {name for name in SERVICES if state['containers'][name] is not None}
    for name in SERVICES:
        container = state['containers'][name]
        # Kontener, który istnieje, ale nie działa (np. odzysk przerwany między zmianą nazwy
        # a startem, z --restart=no), bez tego kroku zostałby wyłączony także po restarcie hosta.
        if container is not None and not container.get('State', {}).get('Running', True):
            steps.append((f'start-{name}',
                          f'uruchom zatrzymany kontener {name} i przywróć autostart (unless-stopped)',
                          _start(name)))
    for name in SERVICES:
        if name in live:
            continue
        retired = [item for item in state['retired'] if item.startswith(f'{name}-before-')]
        if retired and (recover_data or name not in DATA_SERVICES):
            # Najnowszy zachowany kontener jest ostatnim, który pracował na wolumenie.
            newest = retired[-1]
            steps.append((f'recover-{name}',
                          f'przywróć najnowszy zachowany kontener {newest} jako {name} i uruchom',
                          _recover(newest, name)))
    config = state['config']
    if config is not None and state['files'][str(MONITORING / 'mariadb.env')] is not None:
        configure = load('configure')
        blocky = state['containers']['blocky']
        version = running_version(blocky) if blocky else None
        parsed = configure.parse_version(version)
        # Starszy obraz odrzuciłby klucz pprof — nie planujemy go dla niego,
        # inaczej plan nigdy nie byłby pusty. Obecne `pprof: {enable: true}` też wymaga
        # utwardzenia: sam brak pola to nie jedyne wejście w domyślnie włączony profiler.
        needs_pprof = (parsed is not None and parsed >= configure.PPROF_MIN_VERSION
                       and not pprof_disabled(config['pprof']))
        needs = (config['loading_strategy'] != 'fast'
                 or needs_pprof
                 or config['ports'] is None
                 or (bind_api_local and config['ports'].get('http') != '127.0.0.1:4000')
                 or not config['query_log'])
        if needs:
            steps.append(('harden-config',
                          'zastosuj utwardzenie konfiguracji (fast, pprof'
                          + (', API na loopbacku' if bind_api_local else '')
                          + ') z kopią w /opt/blocky',
                          _harden(version, bind_api_local)))
    # Po utwardzeniu konfiguracji Blocky jest już uruchomiony i zdrowy, więc przebudowa tabeli
    # nie koliduje z restartem kontenera.
    if state.get('log_entries_id_type') == 'int':
        steps.append(('widen-log-entries-id',
                      'poszerz kolumnę log_entries.id z INT do BIGINT (licznik AUTO_INCREMENT nie '
                      'cofa się przy kasowaniu wierszy przez retencję; ALTER przebudowuje tabelę '
                      'i blokuje zapisy na czas przebudowy)',
                      _widen_log_entries_id()))
    return steps


def recovery_steps(steps):
    """Kroki zmieniające stan kontenerów: odzysk i start zatrzymanych.

    Po nich stan kontenerów jest inny niż w pierwszym planie, a wersja odzyskanego
    Blocky bywa w pierwszym planie nieznana — pozostałe kroki trzeba wtedy zaplanować
    na nowo, po ponownym odczycie stanu.
    """
    return [step for step in steps if step[0].startswith(('recover-', 'start-'))]


def _recover(retired, name):
    def action():
        container = container_state(retired)
        if container is None:
            raise ValueError(f'{retired}: kontener zniknął; nic nie zmieniono')
        if not any(mount.get('Name') == DATA_VOLUME[name]
                   and mount.get('Destination') == DATA_TARGET[name]
                   for mount in container['Mounts']):
            raise ValueError(f'{retired}: nieoczekiwany wolumen danych; nie odtwarzam')
        if name == 'blocky-db' and not _password_matches(container):
            raise ValueError(f'{retired}: hasło bazy różni się od mariadb.env; nie odtwarzam')
        subprocess.run(['docker', 'rename', retired, name], check=True)
        try:
            # Archiwalne kontenery mają --restart=no; odtworzone musi wstać po zaniku prądu.
            subprocess.run(['docker', 'update', '--restart=unless-stopped', name], check=True)
            subprocess.run(['docker', 'start', name], check=True)
            # Start bez błędu nie znaczy zdrowa usługa: ten sam test gotowości co w `_start`.
            # Gotowość sprawdzamy w tej samej osłonie: kontener, który wstał, ale nie działa,
            # wraca do stanu sprzed kroku razem z nazwą, pod którą go odzyskali.
            load('update').ready(name)
        except BaseException:
            # Zostawiamy stan jak zastany, żeby kolejne uruchomienie znów zaplanowało odzysk.
            # Archiwalny kontener musi wrócić z --restart=no: z `unless-stopped` wstałby sam po
            # restarcie hosta, zanim operator rozstrzygnie, co zrobić z odzyskiem.
            subprocess.run(['docker', 'update', '--restart=no', name], check=False)
            # Kontener, który wstał, ale nie osiągnął gotowości, zostaje zatrzymany: inaczej
            # następny odzysk próbowałby go uruchomić ponownie i zakończył się błędem demona.
            subprocess.run(['docker', 'stop', name], check=False)
            subprocess.run(['docker', 'rename', name, retired], check=False)
            raise
    return action


def _start(name):
    def action():
        try:
            # Zatrzymany kontener z --restart=no (przerwany odzysk) nie wstanie po restarcie hosta.
            subprocess.run(['docker', 'update', '--restart=unless-stopped', name], check=True)
            subprocess.run(['docker', 'start', name], check=True)
            load('update').ready(name)
        except BaseException:
            # Kontener, który nie osiągnął gotowości, wraca do stanu sprzed kroku: zatrzymany
            # i bez autostartu, żeby kolejne uruchomienie znów zaplanowało jego start.
            subprocess.run(['docker', 'update', '--restart=no', name], check=False)
            subprocess.run(['docker', 'stop', name], check=False)
            raise
    return action


def _normalize_config_mode(target):
    def action():
        path = BASE / 'config.yml'
        mode = path.stat().st_mode & 0o777
        if mode == target:
            print(f'  {path}: tryb bez zmian ({mode:04o})')
            return
        path.chmod(target)
        print(f'  {path}: {mode:04o} -> {target:04o}')
    return action


def _harden_permissions():
    def action():
        # Kontenery czytają zamontowane pliki po inode, więc zamknięcie katalogu nadrzędnego
        # dla innych użytkowników hosta niczego im nie odbiera.
        mode = BASE.stat().st_mode & 0o777
        if mode & 0o077:
            BASE.chmod(0o700)
            print(f'  {BASE}: {mode:04o} -> 0700')
        else:
            print('  uprawnienia katalogu bez zmian')
    return action


def db_password_works(password):
    """Sprawdź hasło z mariadb.env względem żywej bazy.

    Hasło podajemy przez stdin: w argv procesu `docker` byłoby widoczne dla innych lokalnych
    użytkowników, a w shellu wymagałoby cytowania znaków specjalnych.
    """
    script = ('read -r MYSQL_PWD && export MYSQL_PWD && '
              'exec mariadb --user=blocky --database=blocky -N -B -e "SELECT 1"')
    proc = subprocess.run(['docker', 'exec', '-i', 'blocky-db', 'sh', '-c', script],
                          input=password + '\n', capture_output=True, text=True)
    return proc.returncode == 0


def _harden(version, bind_api_local=False):
    def action():
        configure = load('configure')
        password = configure.validated_password(MONITORING / 'mariadb.env')
        db = container_state('blocky-db')
        if db is not None and db.get('State', {}).get('Running'):
            # DSN w config.yml niesie hasło z mariadb.env: błędne hasło przeszłoby migrację
            # jako „udaną”, a historia DNS po cichu przestałaby działać.
            if not db_password_works(password):
                raise ValueError('Hasło z mariadb.env nie działa w działającej bazie; nie przepisuję '
                                 'DSN w config.yml (historia DNS przestałaby działać po cichu)')
        else:
            print('  ostrzeżenie: brak działającej bazy — hasła z mariadb.env nie da się zweryfikować',
                  file=sys.stderr)
        backup = configure.configure(BASE / 'config.yml', password, version, bind_api_local)
        print(f'  kopia konfiguracji: {backup}' if backup else '  konfiguracja bez zmian')
        blocky = container_state('blocky')
        if blocky is None:
            return
        try:
            image = blocky['Config']['Image']
            subprocess.run(['docker', 'run', '--rm', '--network', 'host',
                            '--mount', f'type=bind,src={BASE / "config.yml"},dst=/app/config.yml,readonly',
                            image, 'validate', '--config', '/app/config.yml'], check=True)
            subprocess.run(['docker', 'restart', 'blocky'], check=True)
            load('update').ready('blocky')
        except BaseException:
            if backup is not None:
                # Zapis w miejscu: kontener montuje ten plik po inode. `write_in_place` dokłada
                # fsync i kontrolę odczytu, więc przerwany powrót nie zostawi uciętej konfiguracji.
                try:
                    configure.write_in_place(BASE / 'config.yml', backup.read_text())
                    subprocess.run(['docker', 'restart', 'blocky'], check=False)
                    # Treść wróciła do config.yml; kopia z hasłem bazy nie jest już potrzebna.
                    backup.unlink(missing_ok=True)
                    print('  przywrócono poprzednią konfigurację Blocky', file=sys.stderr)
                except BaseException as error:  # noqa: BLE001 - kopia musi zostać dla operatora
                    print(f'  nie udało się przywrócić konfiguracji ({type(error).__name__}); '
                          f'kopia: {backup}', file=sys.stderr)
            raise
    return action


def _safety_dump():
    """Zrzut bazy przed ALTER: wzorzec z restore.sh (znacznik zakresu + kontrola końca zrzutu).

    ALTER przebudowuje tabelę i blokuje zapisy; bez kopii nie ma jak wrócić, gdyby zabrakło
    miejsca albo baza padła w połowie. Katalog dostaje nazwę `pre-migrate-…`, żeby retention.py
    traktował go jak zrzut bezpieczeństwa, a restore.sh przyjął jako `--backup`.
    """
    update = load('update')
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(BACKUP_ROOT, 0o700)
    directory = BACKUP_ROOT / f'pre-migrate-{stamp}'
    directory.mkdir(mode=0o700)
    dump = directory / 'mariadb.sql'
    # Znacznik zakresu piszemy przed zrzutem: przerwany zrzut zostawi katalog, który sam
    # restore.sh rozpozna jako niekompletną kopię i odmówi użycia go do odtworzenia.
    (directory / 'mariadb.sql.scope').write_text('incomplete\n')
    with dump.open('wb') as output:
        scope = update.dump_database(output)
    update.verify_dump(dump)
    (directory / 'mariadb.sql.scope').write_text(f'{scope}\n')
    return dump


def _widen_log_entries_id():
    def action():
        current = log_entries_id_type()
        if current is None:
            raise ValueError('nie udało się odczytać typu log_entries.id; nic nie zmieniono')
        if current == 'bigint':
            print('  log_entries.id jest już BIGINT')
            return
        if current != 'int':
            raise ValueError(f'log_entries.id ma nieoczekiwany typ {current}; nie zmieniam')
        dump = _safety_dump()
        print(f'  zrzut bezpieczeństwa przed ALTER: {dump}')
        code, _ = db_query(WIDEN_ID_SQL)
        if code != 0:
            raise ValueError('ALTER TABLE log_entries MODIFY id BIGINT nie powiódł się; '
                             f'sprawdź docker logs blocky-db. Zrzut sprzed zmiany: {dump}')
        if log_entries_id_type() != 'bigint':
            raise ValueError('log_entries.id nadal nie jest BIGINT po ALTER TABLE; sprawdź bazę. '
                             f'Zrzut sprzed zmiany: {dump}')
        print('  log_entries.id: int -> bigint')
    return action


def report(state, steps, issues):
    print('== Wykryty stan ==')
    for name in SERVICES:
        container = state['containers'][name]
        if container is None:
            print(f'  {name}: brak kontenera')
            continue
        image = container['Config']['Image']
        print(f'  {name}: {image} ({"działa" if container["State"]["Running"] else "zatrzymany"})')
    print(f'  wolumeny: {", ".join(name for name, exists in state["volumes"].items() if exists) or "brak"}')
    base_mode = state.get('base_mode')
    print(f'  katalog {BASE}: {base_mode:04o}' if base_mode is not None else f'  katalog {BASE}: brak')
    config_mode = state['files'][str(BASE / 'config.yml')]
    print(f'  config.yml: {config_mode:04o}' if config_mode is not None else '  config.yml: brak')
    print(f'  zachowane kontenery: {", ".join(state["retired"]) or "brak"}')
    if state['config']:
        config = state['config']
        print(f'  konfiguracja: strategy={config["loading_strategy"]}, pprof={config["pprof"]}, '
              f'ports={config["ports"]}, queryLog={config["query_log"]}')
    if state['containers']['blocky-db'] is not None:
        id_type = state.get('log_entries_id_type')
        if id_type:
            print(f'  log_entries.id: {id_type}')
        else:
            print('  log_entries.id: nie udało się odczytać typu (baza zatrzymana albo tabela '
                  'log_entries jeszcze nie istnieje) — krok poszerzenia pominięty')
    blocky = state['containers']['blocky']
    if blocky is not None:
        current = running_version(blocky)
        if current and current != TARGET_BLOCKY_VERSION:
            print(f'  Blocky {current} -> dostępne {TARGET_BLOCKY_VERSION}; '
                  'aktualizację obrazów wykonuje update.sh')
    print('== Plan ==')
    for step_id, description, _ in steps:
        print(f'  [{step_id}] {description}')
    if not steps:
        print('  brak zmian do wykonania')
    if issues:
        print('== Blokady ==')
        for issue in issues:
            print(f'  STOP: {issue}')


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--apply', action='store_true', help='Wykonaj bezpieczne kroki planu')
    parser.add_argument('--bind-api-local', action='store_true',
                        help='Zwiąż API HTTP Blocky z 127.0.0.1 (domyślnie zachowujemy obecne ustawienie)')
    parser.add_argument('--recover-data', action='store_true',
                        help='Zezwól na automatyczne przywrócenie zachowanego kontenera blocky-db '
                             'albo blocky-grafana (ryzyko starszego obrazu na zmigrowanym wolumenie)')
    parser.add_argument('--update', action='store_true',
                        help='Po migracji uruchom update.sh (aktualizacja obrazów)')
    args = parser.parse_args()
    # Blokada przed odczytem stanu: plan zbudowany przed jej przejęciem mógłby dotyczyć
    # kontenerów, które inny proces zdążył wymienić, a kontrola zegara zmieniałaby hosta
    # w trakcie cudzej aktualizacji. Podgląd niczego nie zmienia, więc blokady nie bierze.
    lock = None
    if args.apply:
        # Bez roota nie zapiszemy uprawnień ani nie przejmiemy blokady: komunikat o innej
        # aktualizacji myliłby operatora, który po prostu nie ma uprawnień.
        if os.geteuid() != 0:
            raise ValueError('Uruchom jako root')
        lock = load('retention').acquire_lock()
        if lock is None:
            raise ValueError('Inna aktualizacja BlockySetup już działa; nic nie zmieniono')
    try:
        # Zdalny demon sprawdzamy przed kontrolą zegara: `--ensure-deps` potrafi doinstalować
        # pakiety, a hosta nie wolno zmieniać, jeśli w ogóle nie sterujemy tą maszyną.
        require_local_docker()
        # Tryb podglądu niczego nie zmienia, więc zegar tylko raportujemy; przed --apply musi być
        # zsynchronizowany, bo błędny czas psuje DoH, pobieranie list i wykresy Grafany.
        # `--apply` doinstalowuje też pakiety zegara (dbus, systemd-timesyncd), których minimalna
        # instalacja Debiana nie ma — bez nich kontrola zegara nie ma jak zadziałać.
        load('update').check_clock(read_only=not args.apply, ensure_deps=args.apply)
        if not (BASE / 'config.yml').exists():
            raise ValueError('Brak /opt/blocky/config.yml — to nie jest instalacja BlockySetup')
        state = detect()
        issues = blocking_issues(state, args.recover_data)
        steps = plan(state, args.bind_api_local, args.recover_data)
        report(state, steps, issues)
        if not args.apply:
            print('Tryb podglądu. Użyj --apply, aby wykonać plan.')
            return 1 if issues else 0
        if issues:
            raise ValueError('Wykryto nieznany stan; nic nie zmieniono')
        # Odzysk i start zmieniają stan kontenerów, a wersja odzyskanego Blocky bywa
        # w pierwszym planie nieznana: te kroki idą pierwsze, a potem planujemy resztę
        # na nowo wykrytym stanie (w tej samej blokadzie).
        first = recovery_steps(steps)
        for step_id, description, action in first:
            print(f'== {step_id}: {description}')
            action()
        if first:
            state = detect()
            issues = blocking_issues(state, args.recover_data)
            if issues:
                raise ValueError('Wykryto nieznany stan po odzysku; nic więcej nie zmieniono')
            steps = plan(state, args.bind_api_local, args.recover_data)
            report(state, steps, issues)
        for step_id, description, action in steps:
            print(f'== {step_id}: {description}')
            action()
    finally:
        if lock is not None:
            lock.close()
    if args.update:
        # update.sh bierze tę samą blokadę, więc musi być już zwolniona.
        subprocess.run([str(ROOT / 'update.sh')], check=True)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f'Migracja przerwana ({type(error).__name__}): {error}', file=sys.stderr)
        sys.exit(1)
