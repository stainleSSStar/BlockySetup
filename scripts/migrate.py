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
RETIRED = re.compile(r'^(blocky|blocky-db|blocky-prometheus|blocky-grafana)-before-\d{8}T\d{6,18}Z$')
BLOCKY_IMAGES = ('ghcr.io/0xerr0r/blocky', 'ghcr.io/0xERR0R/blocky', 'spx01/blocky')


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


def detect():
    state = {'containers': {}, 'volumes': {}, 'files': {}, 'retired': [], 'config': None}
    for name in SERVICES:
        state['containers'][name] = container_state(name)
    for name in VOLUMES:
        code, _ = run('volume', 'inspect', name)
        state['volumes'][name] = code == 0
    code, output = run('ps', '-a', '--format', '{{.Names}}')
    state['retired'] = sorted(name for name in output.split() if RETIRED.match(name))
    for path in (BASE / 'config.yml', MONITORING / 'mariadb.env', MONITORING / 'grafana.env'):
        state['files'][str(path)] = path.stat().st_mode & 0o777 if path.exists() else None
    config_path = BASE / 'config.yml'
    if config_path.exists():
        configure = load('configure')
        try:
            config = configure.yaml.load(config_path.read_text(), Loader=configure.UniqueLoader)
        except Exception:  # noqa: BLE001 - a broken config is reported, never rewritten
            config = None
        if isinstance(config, dict):
            state['config'] = {
                'ports': config.get('ports'),
                'loading_strategy': (config.get('blocking') or {}).get('loading', {}).get('strategy'),
                'pprof': config.get('pprof'),
                'query_log': 'queryLog' in config,
            }
    return state


def blocking_issues(state):
    """Return the reasons why the deployment must not be touched automatically."""
    issues = []
    blocky = state['containers']['blocky']
    if blocky is not None:
        image = blocky['Config']['Image']
        if not image.startswith(BLOCKY_IMAGES):
            issues.append(f'blocky: nieoczekiwany obraz {image}')
        if blocky['HostConfig']['NetworkMode'] != 'host':
            issues.append('blocky: kontener nie używa host network')
        if not any(m.get('Source') == str(BASE / 'config.yml')
                   and m.get('Destination') == '/app/config.yml' for m in blocky['Mounts']):
            issues.append('blocky: konfiguracja nie jest zamontowana z /opt/blocky/config.yml')
    db = state['containers']['blocky-db']
    if db is not None and not any(m.get('Name') == 'blocky_db_data' for m in db['Mounts']):
        issues.append('blocky-db: nieoczekiwany wolumen danych')
    if state['volumes']['blocky_db_data'] and db is None and not any(
            name.startswith('blocky-db-before-') for name in state['retired']):
        issues.append('blocky-db: istnieje wolumen bazy bez kontenera i bez zachowanego kontenera')
    if state['files'][str(MONITORING / 'mariadb.env')] not in (0o600, 0o400):
        issues.append('mariadb.env: brak pliku lub zbyt szerokie uprawnienia')
    return issues


def plan(state, bind_api_local=False):
    """Return the ordered steps; each step is (id, description, callable or None)."""
    steps = []
    live = {name for name in SERVICES if state['containers'][name] is not None}
    for name in SERVICES:
        if name in live:
            continue
        retired = [item for item in state['retired'] if item.startswith(f'{name}-before-')]
        if retired:
            steps.append((f'recover-{name}',
                          f'przywróć zachowany kontener {retired[0]} jako {name} i uruchom',
                          _recover(retired[0], name)))
    config = state['config']
    if config is not None and state['files'][str(MONITORING / 'mariadb.env')] is not None:
        configure = load('configure')
        blocky = state['containers']['blocky']
        version = image_version(blocky['Config']['Image']) if blocky else None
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
        subprocess.run(['docker', 'rename', retired, name], check=True)
        subprocess.run(['docker', 'start', name], check=True)
    return action


def _harden(version, bind_api_local=False):
    def action():
        configure = load('configure')
        password = configure.read_env(MONITORING / 'mariadb.env')['MARIADB_PASSWORD']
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
        current = image_version(blocky['Config']['Image'])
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
    for step_id, description, action in steps:
        print(f'== {step_id}: {description}')
        action()
    if args.update:
        subprocess.run([str(ROOT / 'update.sh')], check=True)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f'Migracja przerwana ({type(error).__name__}): {error}', file=sys.stderr)
        sys.exit(1)
