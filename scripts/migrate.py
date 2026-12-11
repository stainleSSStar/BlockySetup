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
import signal
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
BASE = Path('/opt/blocky')
MONITORING = BASE / 'monitoring'
TARGET_BLOCKY_VERSION = 'v0.38.0'
SERVICES = ('blocky', 'blocky-db', 'blocky-prometheus', 'blocky-grafana')
# Kroki przygotowujace: naprawa uprawnien musi wybiec przed startem kontenerow,
# bo UID 100 w kontenerze nie odczyta config.yml o trybie 0600.
PREPARE_STEPS = ('harden-permissions', 'normalize-config-mode', 'harden-owner')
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
# Port hosta, na którym słucha baza: DSN w config.yml wskazuje tcp(127.0.0.1:3307).
# Kontener bazy publikuje go z portu 3306 (MariaDB w obrazie nasłuchuje właśnie tam).
DB_HOST_PORT = '3307'
DB_CONTAINER_PORT = '3306'
# Klucze haseł w plikach env: powtórzony wpis oznacza dwa różne hasła do tej samej
# zmiennej, a czytnicy env różnią się tym, który wpis biorą (configure.py — ostatni,
# restore.sh — pierwszy). Dla haseł duplikat odrzucamy; pozostałe klucze bez zmian.
PASSWORD_KEYS = ('MARIADB_PASSWORD', 'MARIADB_ROOT_PASSWORD', 'BLOCKY_DB_PASSWORD')
# Blocky tworzy `log_entries.id` jako INT AUTO_INCREMENT i sam go nigdy nie poszerza, a retencja
# kasuje wiersze bez resetowania licznika: przy rzędu 50-100 zapytań na sekundę licznik 2^31
# wyczerpie się po miesiącach i zapisy zaczną padać. Krok jest idempotentny — wykonuje się tylko
# dla typu `int`. ALTER przebudowuje tabelę i na ten czas blokuje zapisy.
ID_TYPE_SQL = ("SELECT DATA_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
               "AND TABLE_NAME = 'log_entries' AND COLUMN_NAME = 'id'")
WIDEN_ID_SQL = 'ALTER TABLE log_entries MODIFY id BIGINT NOT NULL AUTO_INCREMENT'


class MigrationInterrupted(BaseException):
    """Migracja przerwana sygnalem (SIGTERM/SIGHUP/SIGINT).

    Wyjatek dziedziczy po BaseException, a nie po Exception: sciezki wycofania lapia
    `except BaseException`, a zwykly `except Exception` nie moze przeklac przerwania
    w trakcie `docker start`.
    """


class DockerError(RuntimeError):
    """Błąd demona Dockera: stan obiektu jest nieznany.

    Nie wolno traktować go jak „kontenera nie ma”: kontener o nieznanym stanie może
    działać na wolumenie bazy, a podniesienie drugiej MariaDB mogłoby uszkodzić bazę.
    Ten sam podział stosuje `scripts/update.py`.
    """


_INTERRUPTED = False


def _interrupt(number, frame):
    """Podnij przerwanie jako wyjatek; kolejny sygnal nie robi nic, zeby wycofanie szlo raz."""
    global _INTERRUPTED
    if _INTERRUPTED:
        return
    _INTERRUPTED = True
    raise MigrationInterrupted(f'Przerwano sygnalem {signal.Signals(number).name}')


def install_signal_handlers():
    """SIGTERM, SIGHUP i SIGINT przerywaja migracje i uruchamiaja wycofanie.

    Przerwanie w trakcie `docker rename` zostawiloby kontener pod nazwa kanoniczna
    z `--restart=unless-stopped`, bez mozliwosci cofniecia odzysku. SIGINT (Ctrl+C)
    musi wejsc w te sama droge wycofania co pozostale sygnaly.
    """
    global _INTERRUPTED
    _INTERRUPTED = False
    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(number, _interrupt)


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(*args):
    proc = subprocess.run(['docker', *args], capture_output=True, text=True)
    return proc.returncode, proc.stdout


# Demon odpowiada „No such container” tylko dla obiektu, którego nie ma. Każdy inny
# błąd (demon nie działa, brak uprawnień, timeout) oznacza nieznany stan, a nie brak
# obiektu.
NOT_FOUND = re.compile(r'no such (container|image|object|network|volume)', re.IGNORECASE)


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
    """Stan kontenera z demona: obiekt albo None, gdy na pewno go nie ma.

    `docker inspect` kończy się kodem 1 także dla nieistniejącego obiektu, więc sam kod
    wyjścia nie odróżnia „nie ma” od „nie wiem”. Rozróżnia je komunikat demona:
    „No such container” to brak obiektu, a każdy inny błąd oznacza stan nieznany
    (DockerError) — na który migracja odmawia, zamiast zakładać, że kontenera nie ma.
    """
    # Tutaj potrzebny jest stderr (komunikat „No such container”), którego `run` nie zwraca.
    proc = subprocess.run(['docker', 'inspect', name], capture_output=True, text=True)
    if proc.returncode:
        detail = (proc.stderr or proc.stdout or '').strip()
        if NOT_FOUND.search(detail):
            return None
        raise DockerError(f'demon Dockera nie potwierdził stanu kontenera {name} '
                          f'({detail or "brak komunikatu"}); stan jest nieznany')
    try:
        data = json.loads(proc.stdout)
    except ValueError as error:
        raise DockerError(f'odpowiedź `docker inspect {name}` nie jest czytelnym JSON-em; '
                          'stan jest nieznany') from error
    if not isinstance(data, list) or not data:
        raise DockerError(f'odpowiedź `docker inspect {name}` nie opisuje kontenera; '
                          'stan jest nieznany')
    return data[0]


def read_container(name, state):
    """Stan kontenera albo None, gdy na pewno go nie ma; nieznany stan trafia do `unknown`.

    Nieznany stan to nie brak kontenera: kontener o nieznanym stanie może działać na
    wolumenie bazy, więc migracja musi odmówić, zamiast zakładać, że go nie ma.
    """
    try:
        return container_state(name)
    except DockerError as error:
        state['unknown'][name] = str(error)
        return None


def container_name_by_id(container_id):
    """Aktualna nazwa kontenera po ID (bez wiodacego '/'); None, gdy kontenera nie ma.

    `docker rename` zmienia nazwe, ale zostawia identyfikator: po ID widac, czy kontener
    zdazyl sie juz przemianowac, nawet gdy przerwanie wpadlo dokladnie w tym oknie.
    """
    if not container_id:
        return None
    code, output = run('inspect', '--format', '{{.Name}}', container_id)
    if code != 0:
        return None
    name = output.strip().lstrip('/')
    return name or None


def owner_paths():
    """Sciezki, ktorych wlascicielem musi byc root: katalog, config.yml i pliki env.

    Katalog /opt/blocky, config.yml oraz pliki env z haslami bazy i Grafany musza nalezyc
    do roota: inny uzytkownik hosta podmienilby je albo odczytal sekret.
    """
    return [BASE, BASE / 'config.yml', MONITORING / 'mariadb.env', MONITORING / 'grafana.env']


def restart_policy(container):
    """Polityka restartu kontenera w skladni `docker update --restart=`."""
    policy = (container.get('HostConfig') or {}).get('RestartPolicy') or {}
    name = policy.get('Name') or 'no'
    if name == 'on-failure' and policy.get('MaximumRetryCount'):
        return f"on-failure:{policy['MaximumRetryCount']}"
    return name


def owner_of(path):
    """(uid, gid) wlasciciela pliku albo None, gdy pliku nie ma."""
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_uid, info.st_gid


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
             'config': None, 'config_error': None, 'base_mode': None, 'log_entries_id_type': None,
             'owners': {}, 'unknown': {}, 'docker_error': None}
    # Kod wyjścia `docker ps -a` odróżnia „nie ma kontenerów” od „nie wiem, co jest na
    # hoście”: przy awarii demona plan zbudowany z pustej listy byłby kłamstwem.
    code, output = run('ps', '-a', '--format', '{{.Names}}')
    if code != 0:
        state['docker_error'] = 'nie udało się pobrać listy kontenerów od demona Dockera'
        output = ''
    names = output.split()
    for name in SERVICES:
        state['containers'][name] = read_container(name, state)
    if state['containers']['blocky-db'] is not None:
        state['log_entries_id_type'] = log_entries_id_type()
    for name in VOLUMES:
        code, _ = run('volume', 'inspect', name)
        state['volumes'][name] = code == 0
    state['retired'] = sorted((name for name in names if RETIRED.match(name)),
                              key=retired_stamp)
    for name in state['retired']:
        state['retired_containers'][name] = read_container(name, state)
    for path in (BASE / 'config.yml', MONITORING / 'mariadb.env', MONITORING / 'grafana.env'):
        state['files'][str(path)] = path.stat().st_mode & 0o777 if path.exists() else None
    # config.yml niesie hasło bazy w DSN, więc tryb samego katalogu decyduje, czy inni
    # lokalni użytkownicy je przeczytają.
    state['base_mode'] = BASE.stat().st_mode & 0o777 if BASE.exists() else None
    # Wlasciciel plikow z haslem bazy musi byc rootem: inny uzytkownik hosta podmienilby
    # config.yml mimo ciasnego trybu albo odczytal DSN z haslem. Pliki env z haslami bazy
    # i Grafany tez musza nalezyc do roota.
    state['owners'] = {str(path): owner_of(path) for path in owner_paths()}
    config_path = BASE / 'config.yml'
    if config_path.exists():
        configure = load('configure')
        text = config_path.read_text()
        # Kryterium zepsutej konfiguracji jest jedno (configure.config_problem): plik pusty,
        # błąd parsera albo uszkodzona struktura sekcji. Pusty plik to nie jest „brak konfiguracji”,
        # tylko ślad przerwanego zapisu — a Blocky wtedy nie wstaje. Braku sekcji `ports`
        # albo `blocking.loading` schemat Blocky nie wymaga (wartości domyślne), więc to ostrzeżenie,
        # a nie blokada migracji.
        problem = configure.config_problem(text)
        if problem is not None:
            state['config_error'] = f'config.yml: {problem}'
        else:
            state['config_missing_sections'] = configure.missing_sections(text)
            config = configure.load_config(text)
            ports = config.get('ports')
            blocking = config.get('blocking')
            loading = blocking.get('loading') if isinstance(blocking, dict) else None
            state['config'] = {
                'ports': ports,
                # Brak sekcji `blocking.loading` jest legalny (schemat Blocky ma wartości
                # domyślne), więc `loading` bywa None — strategii wtedy nie zgadujemy.
                'loading_strategy': loading.get('strategy') if isinstance(loading, dict) else None,
                'pprof': config.get('pprof'),
                'query_log': 'queryLog' in config,
            }
    return state


def duplicate_password_keys(path):
    """Powtórzone klucze haseł w pliku env: (klucz, linia powtórzenia, linia pierwszego wpisu).

    Pusta lista, gdy pliku nie ma — brak pliku jest osobnym przypadkiem (brak sekretu),
    a nie powtórzeniem klucza.
    """
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return []
    first = {}
    duplicates = []
    for number, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        key = stripped.partition('=')[0]
        if key not in PASSWORD_KEYS:
            continue
        if key in first:
            duplicates.append((key, number, first[key]))
        else:
            first[key] = number
    return duplicates


def check_password_keys():
    """Odmowa przy powtórzonym kluczu hasła w mariadb.env.

    Dwa wpisy tej samej zmiennej dają dwa różne hasła zależnie od czytnika (configure.py
    bierze ostatni, restore.sh pierwszy), więc migracja odmawia, zamiast zgadywać.
    """
    duplicates = duplicate_password_keys(MONITORING / 'mariadb.env')
    if duplicates:
        key, number, first = duplicates[0]
        raise ValueError(f'mariadb.env: linia {number} powtarza klucz hasła {key} '
                         f'(pierwszy wpis w linii {first}) — plik env nie może mieć dwóch haseł '
                         'do tej samej zmiennej')


def mariadb_env_values():
    """Wartości mariadb.env; powtórzony klucz hasła to odmowa, nie „ostatni wygrywa”."""
    check_password_keys()
    path = MONITORING / 'mariadb.env'
    try:
        return load('configure').read_env(path)
    except OSError as error:
        raise ValueError(f'mariadb.env: nie udało się odczytać pliku '
                         f'({type(error).__name__})') from error


def _password_matches(container):
    """A recovered database container only works with the password its volume was initialised with."""
    env = (container.get('Config') or {}).get('Env') or []
    actual = dict(value.split('=', 1) for value in env if '=' in value).get('MARIADB_PASSWORD')
    path = MONITORING / 'mariadb.env'
    if not path.exists():
        return False
    check_password_keys()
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


def running_db_archives(state):
    """Zachowane kontenery `blocky-db-before-*`, które działają na wolumenie bazy.

    Druga MariaDB na tym samym wolumenie uszkadza bazę: oba kontenery zapisują InnoDB do
    jednego katalogu danych. Stan „kanoniczny zatrzymany + archiwum działa” wytwarza sam
    instalator: krok `start-blocky-db` podnosi zatrzymany kontener, także gdy archiwum już
    pracuje na tym wolumenie. Dlatego blokada dotyczy obu ścieżek — odzysku archiwum
    (`recover-blocky-db`) i startu kontenera kanonicznego (`start-blocky-db`).
    """
    names = []
    for name in state['retired']:
        if not name.startswith('blocky-db-before-'):
            continue
        container = state['retired_containers'].get(name)
        if container is None or not container.get('State', {}).get('Running'):
            continue
        if any(mount.get('Name') == 'blocky_db_data'
               for mount in container.get('Mounts') or []):
            names.append(name)
    return names


def publishes_db_port(container):
    """Czy kontener bazy publikuje port 3307 na hoście (mapowanie 3307 -> 3306).

    DSN w config.yml wskazuje `tcp(127.0.0.1:3307)`, więc baza bez opublikowanego portu
    nie odpowiada na zapytania Blocky: historia DNS przestałaby działać po cichu.
    """
    bindings = (container.get('HostConfig') or {}).get('PortBindings') or {}
    for spec, entries in bindings.items():
        if str(spec).split('/')[0] != DB_CONTAINER_PORT:
            continue
        for entry in entries or []:
            if str(entry.get('HostPort')) == DB_HOST_PORT:
                return True
    return False


def blocking_issues(state, recover_data=False):
    """Return the reasons why the deployment must not be touched automatically."""
    issues = []
    if state.get('docker_error'):
        issues.append(f'Docker: {state["docker_error"]}; stan kontenerów jest nieznany, '
                      'więc migracja nie rusza')
    unknown = state.get('unknown') or {}
    for name in sorted(unknown):
        if name.startswith('blocky-db-before-'):
            issues.append(f'blocky-db: nie udało się ustalić stanu zachowanego kontenera {name}; '
                          'dopóki stan jest nieznany, migracja nie podniesie żadnej MariaDB '
                          'na wolumenie blocky_db_data')
        else:
            issues.append(f'{name}: nie udało się ustalić stanu kontenera; dopóki stan jest '
                          'nieznany, migracja nie ruszy')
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
    if db is not None and not publishes_db_port(db):
        issues.append('blocky-db: port 3307 nie jest opublikowany na hoście; DSN w config.yml '
                      'wskazuje tcp(127.0.0.1:3307) i historia DNS przestałaby działać')
    duplicates = duplicate_password_keys(MONITORING / 'mariadb.env')
    if duplicates:
        key, number, first = duplicates[0]
        issues.append(f'mariadb.env: linia {number} powtarza klucz hasła {key} (pierwszy wpis '
                      f'w linii {first}) — plik env nie może mieć dwóch haseł do tej samej zmiennej')
    if state['volumes']['blocky_db_data'] and db is None:
        retired = [name for name in state['retired'] if name.startswith('blocky-db-before-')]
        if not retired:
            issues.append('blocky-db: istnieje wolumen bazy bez kontenera i bez zachowanego kontenera')
        else:
            newest = retired[-1]
            container = state['retired_containers'].get(newest)
            if newest in unknown:
                issues.append(f'blocky-db: nie udało się ustalić stanu zachowanego kontenera {newest}; '
                              'odtwórz kontener ręcznie')
            elif container is None:
                issues.append(f'blocky-db: zachowany kontener {newest} zniknął; odtwórz kontener ręcznie')
            elif not duplicates and not _password_matches(container):
                issues.append(f'blocky-db: {newest} ma inne hasło niż mariadb.env; '
                              'nie odtwarzam bazy automatycznie')
    archives = running_db_archives(state)
    if archives:
        # Druga MariaDB na tym samym wolumenie: oba kontenery zapisują InnoDB do jednego
        # katalogu danych, więc baza się psuje. Dopóki archiwum działa, nie wolno podnosić
        # kontenera kanonicznego ani odtwarzać innego archiwum na tym wolumenie.
        issues.append(f'blocky-db: zachowany kontener {archives[0]} działa na wolumenie '
                      'blocky_db_data; druga MariaDB na tym samym wolumenie uszkodziłaby '
                      'bazę — zatrzymaj go ręcznie, zanim migracja ruszy')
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
    if state.get('docker_error'):
        # Stan Dockera jest nieznany: żadnego kroku nie planujemy, bo każdy z nich
        # opierałby się na stanie, którego nie znamy.
        return steps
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
    owners = state.get('owners') or {}
    if os.geteuid() == 0:
        # Wlasciciel plikow z haslem bazy musi byc rootem: inny uzytkownik hosta podmienilby
        # config.yml mimo ciasnego trybu albo odczytal DSN z haslem. Pliki env z haslami
        # bazy i Grafany niosa sekret takze — ich wlascicielem musi byc root.
        foreign = [path for path in owner_paths()
                   if path.exists() and (owners.get(str(path)) or (0, 0)) != (0, 0)]
        if foreign:
            steps.append(('harden-owner',
                          'przekaz wlasnosc plikow z haslem bazy rootowi: '
                          + ', '.join(str(path) for path in foreign),
                          _handover_to_root(foreign)))
    live = {name for name in SERVICES if state['containers'][name] is not None}
    unknown = set(state.get('unknown') or {})
    # Dopóki archiwum bazy działa na wolumenie blocky_db_data, nie planujemy ani startu
    # kontenera kanonicznego, ani odzysku innego archiwum: to podniosłoby drugą MariaDB
    # na tym samym wolumenie. Archiwum o nieznanym stanie blokuje tak samo jak działające.
    db_locked = (bool(running_db_archives(state))
                 or any(name.startswith('blocky-db-before-') for name in unknown))
    for name in SERVICES:
        container = state['containers'][name]
        # Kontener o nieznanym stanie: nie wiemy, czy działa, więc nie planujemy ani
        # startu, ani odzysku — migracja i tak odmówi przy nieznanym stanie.
        if name in unknown:
            continue
        # Kontener, który istnieje, ale nie działa (np. odzysk przerwany między zmianą nazwy
        # a startem, z --restart=no), bez tego kroku zostałby wyłączony także po restarcie hosta.
        if container is not None and not container.get('State', {}).get('Running', True):
            if name == 'blocky-db' and db_locked:
                continue
            steps.append((f'start-{name}',
                          f'uruchom zatrzymany kontener {name} i przywróć autostart (unless-stopped)',
                          _start(name, restart_policy(container))))
    for name in SERVICES:
        if name in live or name in unknown:
            continue
        retired = [item for item in state['retired'] if item.startswith(f'{name}-before-')]
        if retired and (recover_data or name not in DATA_SERVICES):
            if name == 'blocky-db' and db_locked:
                continue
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


def prepare_steps(steps):
    """Kroki przygotowujace kontenery: naprawa uprawnien wybiega przed startem.

    Blocky dziala w kontenerze jako UID 100 i nie odczyta config.yml o trybie 0600:
    kontener wstanie, ale nie osiagnie gotowosci, a krok naprawiajacy uprawnienia
    zaplanowany dopiero po odzysku nigdy by nie doszedl do skutku.
    """
    return [step for step in steps if step[0] in PREPARE_STEPS]


def recovery_steps(steps):
    """Kroki zmieniające stan kontenerów: odzysk i start zatrzymanych.

    Po nich stan kontenerów jest inny niż w pierwszym planie, a wersja odzyskanego
    Blocky bywa w pierwszym planie nieznana — pozostałe kroki trzeba wtedy zaplanować
    na nowo, po ponownym odczycie stanu.
    """
    return [step for step in steps if step[0].startswith(('recover-', 'start-'))]


def archive_problems(container, name):
    """Niedociągnięcia zachowanego kontenera, które wykluczają jego odzysk.

    Odzysk podnosi kontener pod nazwą kanoniczną, więc archiwum musi spełniać te same
    warunki co kontener kanoniczny: własny obraz, host network i konfiguracja
    zamontowana z /opt/blocky/config.yml. Dla bazy dodatkowo tożsamość z mariadb.env —
    wolumen zainicjalizowany inną tożsamością nie pasuje do hasła z pliku.
    """
    problems = []
    if name == 'blocky':
        if not known_image(container):
            problems.append(f'nieoczekiwany obraz {(container.get("Config") or {}).get("Image")}')
        if (container.get('HostConfig') or {}).get('NetworkMode') != 'host':
            problems.append('kontener nie używa host network')
        if not any(mount.get('Source') == str(BASE / 'config.yml')
                   and mount.get('Destination') == '/app/config.yml'
                   for mount in container.get('Mounts') or []):
            problems.append('konfiguracja nie jest zamontowana z /opt/blocky/config.yml')
        if not any(mount.get('Name') == 'blocky_cache' and mount.get('Destination') == '/app/cache'
                   for mount in container.get('Mounts') or []):
            problems.append('brak wolumenu blocky_cache w /app/cache')
    if name == 'blocky-db':
        expected = mariadb_env_values()
        env = dict(value.split('=', 1)
                   for value in (container.get('Config') or {}).get('Env') or [] if '=' in value)
        for key in ('MARIADB_USER', 'MARIADB_DATABASE'):
            if key not in env:
                problems.append(f'{key} brak w env zachowanej bazy')
            elif env[key] != expected.get(key) or expected.get(key) != 'blocky':
                problems.append(f'{key} zachowanej bazy ({env[key]}) nie zgadza się z mariadb.env')
    return problems


def _recover(retired, name):
    def action():
        container = container_state(retired)
        if container is None:
            raise ValueError(f'{retired}: kontener zniknął; nic nie zmieniono')
        if not any(mount.get('Name') == DATA_VOLUME[name]
                   and mount.get('Destination') == DATA_TARGET[name]
                   for mount in container['Mounts']):
            raise ValueError(f'{retired}: nieoczekiwany wolumen danych; nie odtwarzam')
        # Archiwum odzyskujemy jako usługę, więc musi spełniać warunki kontenera
        # kanonicznego. Bez tego wypromowanie własnego archiwum o niesprawdzonym obrazie
        # albo o nieaktualnej konfiguracji skończyłoby się zepsutą usługą.
        problems = archive_problems(container, name)
        if problems:
            raise ValueError(f'{retired}: ' + '; '.join(problems) + '; nie odtwarzam')
        if name == 'blocky-db' and not _password_matches(container):
            raise ValueError(f'{retired}: hasło bazy różni się od mariadb.env; nie odtwarzam')
        # Archiwalne kontenery maja --restart=no; odtworzone musi wstac po zaniku pradu.
        # Inna polityka nalezy do operatora i musi przetrwac odzysk.
        original = restart_policy(container)
        target = original if original != 'no' else 'unless-stopped'
        renamed = False
        # Identyfikator zapamietujemy przed zmiana nazwy: po nim odnajdemy kontener,
        # gdy przerwanie wpadnie w oknie miedzy `docker rename` a ustawieniem flagi.
        container_id = container.get('Id')
        try:
            # Zmiana nazwy musi byc w tej samej oslonie co start: przerwanie po niej
            # zostawiloby kontener pod nazwa kanoniczna, bez mozliwosci cofniecia odzysku.
            subprocess.run(['docker', 'rename', retired, name], check=True)
            renamed = True
            subprocess.run(['docker', 'update', f'--restart={target}', name], check=True)
            subprocess.run(['docker', 'start', name], check=True)
            # Start bez błędu nie znaczy zdrowa usługa: ten sam test gotowości co w `_start`.
            # Gotowość sprawdzamy w tej samej osłonie: kontener, który wstał, ale nie działa,
            # wraca do stanu sprzed kroku razem z nazwą, pod którą go odzyskali.
            load('update').ready(name)
        except BaseException:
            # Przerwanie wpadlo miedzy `docker rename` a ustawieniem flagi: wtedy flaga
            # klamie, a nazwa kontenera jest nieznana. Ustalmy ja po ID — cudzego
            # kontenera pod nazwa kanoniczna nie cofamy.
            if not renamed:
                renamed = container_name_by_id(container_id) == name
            # Zostawiamy stan jak zastany, żeby kolejne uruchomienie znów zaplanowało odzysk.
            # Polityka restartu wraca do wlasnej: archiwalny kontener z `unless-stopped` wstalby
            # sam po restarcie hosta, zanim operator rozstrzygnie, co zrobić z odzyskiem.
            if renamed:
                subprocess.run(['docker', 'update', f'--restart={original}', name], check=False)
                # Kontener, który wstał, ale nie osiągnął gotowości, zostaje zatrzymany: inaczej
                # następny odzysk próbowałby go uruchomić ponownie i zakończył się błędem demona.
                subprocess.run(['docker', 'stop', name], check=False)
                subprocess.run(['docker', 'rename', name, retired], check=False)
            raise
    return action


def _start(name, policy='no'):
    def action():
        # Polityka operatora (`always`, `on-failure:N`) nie moze zniknac: krok podnosi tylko
        # `no` do `unless-stopped`, bo zatrzymany kontener ma wstac po zaniku pradu.
        target = policy if policy != 'no' else 'unless-stopped'
        try:
            subprocess.run(['docker', 'update', f'--restart={target}', name], check=True)
            subprocess.run(['docker', 'start', name], check=True)
            load('update').ready(name)
        except BaseException:
            # Kontener, ktory nie osiagnal gotowosci, wraca do stanu sprzed kroku: zatrzymany
            # i ze swoja polityka restartu, zeby kolejne uruchomienie znow zaplanowalo jego start.
            subprocess.run(['docker', 'update', f'--restart={policy}', name], check=False)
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


def _handover_to_root(paths):
    """Przekaz wlasnosc plikow z haslem bazy rootowi.

    Katalog /opt/blocky, config.yml oraz pliki env z haslami bazy i Grafany niosa sekret:
    ich wlascicielem musi byc root, inaczej inny uzytkownik hosta podmienilby plik albo
    odczytal sekret.
    """
    def action():
        for path in paths:
            owner = owner_of(path)
            if owner is None or owner == (0, 0):
                continue
            try:
                os.chown(path, 0, 0)
            except PermissionError:
                print(f'  {path}: nie udalo sie przekazac wlasnosci rootowi '
                      f'(wlasciciel uid {owner[0]}); uprawnienia pozostaja bez zmian',
                      file=sys.stderr)
                continue
            print(f'  {path}: wlasciciel uid {owner[0]} -> root')
    return action


def db_password_works(password):
    """Sprawdź hasło z mariadb.env względem żywej bazy.

    Hasło podajemy przez stdin: w argv procesu `docker` byłoby widoczne dla innych lokalnych
    użytkowników, a w shellu wymagałoby cytowania znaków specjalnych. `IFS= read -r` czyta
    hasło dosłownie: z domyślnym IFS skrajne białe znaki zostałyby ucięte.
    """
    script = ('IFS= read -r MYSQL_PWD && export MYSQL_PWD && '
              'exec mariadb --user=blocky --database=blocky -N -B -e "SELECT 1"')
    proc = subprocess.run(['docker', 'exec', '-i', 'blocky-db', 'sh', '-c', script],
                          input=password + '\n', capture_output=True, text=True)
    return proc.returncode == 0


def _harden(version, bind_api_local=False):
    def action():
        configure = load('configure')
        # Powtórzony klucz hasła w mariadb.env to odmowa, nie wybór „ostatni wygrywa”:
        # DSN w config.yml musi dostać dokładnie to hasło, które baza przyjmuje.
        check_password_keys()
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
        backup = None
        try:
            # Zapis nowej tresci musi byc w tej samej oslonie co walidacja: przerwanie
            # miedzy nimi zostawiloby utwardzona konfiguracje bez restartu Blocky.
            backup = configure.configure(BASE / 'config.yml', password, version, bind_api_local)
            print(f'  kopia konfiguracji: {backup}' if backup else '  konfiguracja bez zmian')
            blocky = container_state('blocky')
            if blocky is None:
                return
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
    # `mkdir(mode=...)` dziala tylko przy tworzeniu katalogu i podlega umaskowi procesu:
    # istniejacy katalog 0755 zostalby przechodni dla innych uzytkownikow. Tryb ustawiamy
    # wiec jawnie: katalog ze zrzutem bazy ma byc zamkniety dla wszystkich poza rootem.
    BACKUP_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(BACKUP_ROOT, 0o700)
    directory = BACKUP_ROOT / f'pre-migrate-{stamp}'
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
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
    unknown = state.get('unknown') or {}
    for name in SERVICES:
        container = state['containers'][name]
        if container is None:
            if name in unknown:
                print(f'  {name}: stan nieznany')
            else:
                print(f'  {name}: brak kontenera')
            continue
        image = container['Config']['Image']
        print(f'  {name}: {image} ({"działa" if container["State"]["Running"] else "zatrzymany"})')
    print(f'  wolumeny: {", ".join(name for name, exists in state["volumes"].items() if exists) or "brak"}')
    base_mode = state.get('base_mode')
    print(f'  katalog {BASE}: {base_mode:04o}' if base_mode is not None else f'  katalog {BASE}: brak')
    config_mode = state['files'][str(BASE / 'config.yml')]
    print(f'  config.yml: {config_mode:04o}' if config_mode is not None else '  config.yml: brak')
    owners = state.get('owners') or {}
    for path in owner_paths():
        owner = owners.get(str(path))
        if owner is not None and owner != (0, 0):
            print(f'  uwaga: {path} nalezy do uid {owner[0]} (gid {owner[1]}), a powinno do roota')
    print(f'  zachowane kontenery: {", ".join(state["retired"]) or "brak"}')
    if state['config']:
        config = state['config']
        print(f'  konfiguracja: strategy={config["loading_strategy"]}, pprof={config["pprof"]}, '
              f'ports={config["ports"]}, queryLog={config["query_log"]}')
    missing_sections = state.get('config_missing_sections') or []
    if missing_sections:
        print(f'  uwaga: config.yml nie ma sekcji {", ".join(missing_sections)} — '
              'Blocky użyje wartości domyślnych')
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
        # SIGTERM i SIGHUP musza wejsc w sciezke wycofania: przerwanie po `docker rename`
        # zostawiloby kontener pod nazwa kanoniczna z `--restart=unless-stopped`.
        install_signal_handlers()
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
        # Zapis config.yml idzie w miejscu (kontener montuje plik po inode): śmierć procesu
        # w trakcie zapisu zostawia plik pusty albo ucięty, a Blocky wtedy nie wstaje.
        # Najnowsza kopia `config.yml.backup-*` to ostatnia znana dobra treść: w trybie
        # zapisu przywracamy ją przed odczytem stanu, a w podglądzie tylko zgłaszamy
        # problem (podgląd nie zmienia hosta).
        load('configure').recover_config(BASE / 'config.yml', read_only=not args.apply)
        state = detect()
        issues = blocking_issues(state, args.recover_data)
        steps = plan(state, args.bind_api_local, args.recover_data)
        report(state, steps, issues)
        if not args.apply:
            print('Tryb podglądu. Użyj --apply, aby wykonać plan.')
            return 1 if issues else 0
        if issues:
            raise ValueError('Wykryto nieznany stan; nic nie zmieniono')
        # Uprawnienia naprawiamy przed startem kontenerow: UID 100 w kontenerze nie odczyta
        # config.yml o trybie 0600, wiec kontener nigdy by nie osiagnal gotowosci, a naprawa
        # uprawnien zaplanowana dopiero po odzysku nigdy by nie doszla do skutku.
        prepared = prepare_steps(steps)
        for step_id, description, action in prepared:
            print(f'== {step_id}: {description}')
            action()
        if prepared:
            state = detect()
            issues = blocking_issues(state, args.recover_data)
            if issues:
                raise ValueError('Wykryto nieznany stan po naprawie uprawnien; nic wiecej nie zmieniono')
            steps = plan(state, args.bind_api_local, args.recover_data)
            report(state, steps, issues)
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


def cli():
    """Punkt wejscia skryptu: blad i przerwanie koncza komunikatem, bez tracebacku.

    Ctrl+C (SIGINT) nie moze zostawic migracji w polowce: wycofanie wykonuja sciezki
    krokow (`except BaseException`), a tu zostaje tylko czysty komunikat i kod wyjscia.
    """
    try:
        return main()
    except KeyboardInterrupt:
        print('Migracja przerwana (Ctrl+C); stan wycofany.', file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.CalledProcessError,
            MigrationInterrupted) as error:
        print(f'Migracja przerwana ({type(error).__name__}): {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(cli())
