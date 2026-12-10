#!/usr/bin/env python3
"""Detect an existing Blocky deployment and bring it to the current BlockySetup standard.

The default mode is read-only: it prints the detected state and the planned steps.
`--apply` performs only safe, idempotent steps (recovering containers left behind by an
interrupted run and hardening the Blocky configuration). Image upgrades stay in
`update.py`, which can be started right afterwards with `--update`.
"""
import argparse
import importlib.util
import json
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
RETIRED = re.compile(r'^(blocky|blocky-db|blocky-prometheus|blocky-grafana)-before-(\d{8}T\d{6,18})Z$')
BLOCKY_IMAGES = ('ghcr.io/0xerr0r/blocky', 'ghcr.io/0xERR0R/blocky', 'spx01/blocky')
PRIVATE_MODES = (0o600, 0o400)


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(*args):
    proc = subprocess.run(['docker', *args], capture_output=True, text=True)
    return proc.returncode, proc.stdout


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
    """Numeric UTC stamp of a NAZWA-before-DATA container; mixed widths still sort chronologically."""
    match = RETIRED.match(name)
    return int(match.group(2).replace('T', '')) if match else -1


def detect():
    state = {'containers': {}, 'volumes': {}, 'files': {}, 'retired': [], 'retired_containers': {},
             'config': None, 'config_error': None}
    for name in SERVICES:
        state['containers'][name] = container_state(name)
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


def known_image(container):
    """Czy kontener powstał z obrazu Blocky.

    `update.py` tworzy kontenery z referencją po identyfikatorze obrazu i oznacza je etykietą
    `io.blockysetup.managed`, więc sama biała lista repozytoriów odrzuciłaby kontener z naszego
    własnego aktualizatora. Obce obrazy bez tej etykiety nadal są odrzucane — tak samo jak
    w `update.py` i `check-containers.py`.
    """
    config = container.get('Config') or {}
    if (config.get('Image') or '').startswith(BLOCKY_IMAGES):
        return True
    return (config.get('Labels') or {}).get('io.blockysetup.managed') == 'true'


def blocking_issues(state):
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
    db = state['containers']['blocky-db']
    if db is not None and not any(m.get('Name') == 'blocky_db_data' for m in db['Mounts']):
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
    if state.get('config_error'):
        issues.append(state['config_error'])
    return issues


def plan(state, bind_api_local=False):
    """Return the ordered steps; each step is (id, description, callable or None)."""
    steps = []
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
        if retired:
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
        # inaczej plan nigdy nie byłby pusty.
        needs_pprof = (parsed is not None and parsed >= configure.PPROF_MIN_VERSION
                       and config['pprof'] is None)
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
    return steps


def _recover(retired, name):
    def action():
        container = container_state(retired)
        if container is None:
            raise ValueError(f'{retired}: kontener zniknął; nic nie zmieniono')
        if not any(mount.get('Name') == DATA_VOLUME[name] for mount in container['Mounts']):
            raise ValueError(f'{retired}: nieoczekiwany wolumen danych; nie odtwarzam')
        if name == 'blocky-db' and not _password_matches(container):
            raise ValueError(f'{retired}: hasło bazy różni się od mariadb.env; nie odtwarzam')
        subprocess.run(['docker', 'rename', retired, name], check=True)
        try:
            # Archiwalne kontenery mają --restart=no; odtworzone musi wstać po zaniku prądu.
            subprocess.run(['docker', 'update', '--restart=unless-stopped', name], check=True)
            subprocess.run(['docker', 'start', name], check=True)
        except subprocess.CalledProcessError:
            # Zostawiamy stan jak zastany, żeby kolejne uruchomienie znów zaplanowało odzysk.
            subprocess.run(['docker', 'rename', name, retired], check=False)
            raise
    return action


def _start(name):
    def action():
        # Zatrzymany kontener z --restart=no (przerwany odzysk) nie wstanie po restarcie hosta.
        subprocess.run(['docker', 'update', '--restart=unless-stopped', name], check=True)
        subprocess.run(['docker', 'start', name], check=True)
        load('update').ready(name)
    return action


def _harden(version, bind_api_local=False):
    def action():
        configure = load('configure')
        password = configure.validated_password(MONITORING / 'mariadb.env')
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
        except Exception:
            if backup is not None:
                # Zapis w miejscu: kontener montuje ten plik po inode.
                (BASE / 'config.yml').write_text(backup.read_text())
                subprocess.run(['docker', 'restart', 'blocky'], check=False)
                # Treść wróciła do config.yml; kopia z hasłem bazy nie jest już potrzebna.
                backup.unlink(missing_ok=True)
                print('  przywrócono poprzednią konfigurację Blocky', file=sys.stderr)
            raise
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
    print(f'  zachowane kontenery: {", ".join(state["retired"]) or "brak"}')
    if state['config']:
        config = state['config']
        print(f'  konfiguracja: strategy={config["loading_strategy"]}, pprof={config["pprof"]}, '
              f'ports={config["ports"]}, queryLog={config["query_log"]}')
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
    parser.add_argument('--update', action='store_true',
                        help='Po migracji uruchom update.sh (aktualizacja obrazów)')
    args = parser.parse_args()
    # Tryb podglądu niczego nie zmienia, więc zegar tylko raportujemy; przed --apply musi być
    # zsynchronizowany, bo błędny czas psuje DoH, pobieranie list i wykresy Grafany.
    # `--apply` doinstalowuje też pakiety zegara (dbus, systemd-timesyncd), których minimalna
    # instalacja Debiana nie ma — bez nich kontrola zegara nie ma jak zadziałać.
    load('update').check_clock(read_only=not args.apply, ensure_deps=args.apply)
    if not (BASE / 'config.yml').exists():
        raise ValueError('Brak /opt/blocky/config.yml — to nie jest instalacja BlockySetup')
    state = detect()
    issues = blocking_issues(state)
    steps = plan(state, args.bind_api_local)
    report(state, steps, issues)
    if not args.apply:
        print('Tryb podglądu. Użyj --apply, aby wykonać plan.')
        return 1 if issues else 0
    if issues:
        raise ValueError('Wykryto nieznany stan; nic nie zmieniono')
    # Wspólna blokada z update.py, retention.py i update-docker-engine.sh: plan nie może
    # trafić w trwającą aktualizację ani w sprzątanie historii.
    lock = load('retention').acquire_lock()
    if lock is None:
        raise ValueError('Inna aktualizacja BlockySetup już działa; nic nie zmieniono')
    try:
        for step_id, description, action in steps:
            print(f'== {step_id}: {description}')
            action()
    finally:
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
