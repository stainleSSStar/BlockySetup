#!/usr/bin/env python3
"""Do not replace unrelated containers or attach an unknown database volume."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import update  # noqa: E402  — wspólne reguły pochodzenia obrazów, bez duplikowania logiki

SPECS = {
    'blocky-db': ('blocky_db_data', '/var/lib/mysql'),
    'blocky-prometheus': ('blocky_prometheus_data', '/prometheus'),
    'blocky-grafana': ('blocky_grafana_data', '/var/lib/grafana'),
}
BLOCKY_CONFIG = '/opt/blocky/config.yml'
# Demon odpowiada „No such container” tylko dla obiektu, którego nie ma. Każdy inny
# błąd (demon nie działa, brak uprawnień, timeout) oznacza nieznany stan, a nie brak
# obiektu — ten sam podział stosuje scripts/update.py.
NOT_FOUND = re.compile(r'no such (container|image|object|network|volume)', re.IGNORECASE)


def stop(message):
    sys.exit(f'STOP: {message}')


def load_json(proc):
    """Pierwszy obiekt z odpowiedzi `docker inspect`; kształt inny niż lista albo obiekt
    (pusty wynik, śmieci zamiast JSON) kończy się odmową, a nie tracebackiem."""
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    if isinstance(data, list):
        return data[0] if data else None
    return data if isinstance(data, dict) else None


def container_state(name):
    """Kontener albo None, gdy na pewno go nie ma; stan nieznany kończy się odmową.

    `docker inspect` kończy się kodem 1 także dla nieistniejącego obiektu, więc sam kod
    wyjścia nie odróżnia „nie ma” od „nie wiem”. Rozróżnia je komunikat demona:
    „No such container” to brak obiektu, a każdy inny błąd oznacza stan nieznany —
    takiego kontenera nie wolno pominąć, bo może działać na wolumenie bazy.
    """
    proc = subprocess.run(['docker', 'inspect', name], capture_output=True, text=True)
    if proc.returncode:
        detail = (proc.stderr or proc.stdout or '').strip()
        if NOT_FOUND.search(detail):
            return None
        stop(f'demon Dockera nie potwierdził stanu kontenera {name} '
             f'({detail or "brak komunikatu"}); stan jest nieznany')
    container = load_json(proc)
    if container is None:
        stop(f'nie udało się odczytać kontenera {name}.')
    return container


def image_state(image_id):
    if not image_id:
        return None
    proc = subprocess.run(['docker', 'image', 'inspect', image_id], capture_output=True, text=True)
    if proc.returncode:
        return None
    return load_json(proc)


def mounts_of(container):
    """Docker zwraca `Mounts: null` dla kontenera bez montowań — wtedy to pusta lista."""
    return container.get('Mounts') or []


def labels_of(container):
    return (container.get('Config') or {}).get('Labels') or {}


def env_of(container):
    return (container.get('Config') or {}).get('Env') or []


def image_origin_ok(name, container):
    """Znane repozytorium w referencji albo prawdziwe pochodzenie obrazu.

    Nasz aktualizator tworzy kontenery z referencją po identyfikatorze obrazu (`sha256:…`),
    więc sama biała lista prefiksów by je odrzuciła. Etykieta `managed` też nie wystarczy:
    obraz z obcego repozytorium z tą etykietą przeszedłby kontrolę.
    """
    reference = (container.get('Config') or {}).get('Image') or ''
    known = update.known_repositories(name)
    if reference.startswith(tuple(f'{item}:' for item in known) + tuple(f'{item}@' for item in known)):
        return True
    if labels_of(container).get('io.blockysetup.managed') != 'true':
        return False
    image = image_state(container.get('Image'))
    if image is None:
        return False
    return bool(update.image_repositories(image) & set(known))


def has_volume(container, volume, target):
    return any(mount.get('Type') == 'volume' and mount.get('Name') == volume
               and mount.get('Destination') == target for mount in mounts_of(container))


def has_writable_volume(container, volume, target):
    """Wolumen zamontowany do zapisu: Blocky musi zapisywać pobrane listy w /app/cache."""
    return any(mount.get('Type') == 'volume' and mount.get('Name') == volume
               and mount.get('Destination') == target and mount.get('RW', True)
               for mount in mounts_of(container))


def check_blocky():
    """Istniejący kontener blocky: obraz, sieć hosta, plik konfiguracji i wolumen cache."""
    container = container_state('blocky')
    if container is None:
        return
    if not image_origin_ok('blocky', container):
        stop('istniejący kontener blocky musi używać obrazu ghcr.io/0xerr0r/blocky lub spx01/blocky')
    host_config = container.get('HostConfig') or {}
    if host_config.get('NetworkMode') != 'host' or not any(
            mount.get('Source') == BLOCKY_CONFIG and mount.get('Destination') == '/app/config.yml'
            for mount in mounts_of(container)):
        stop('istniejący blocky musi używać host network i /opt/blocky/config.yml')
    if not has_volume(container, 'blocky_cache', '/app/cache'):
        stop('istniejący blocky musi używać wolumenu blocky_cache w /app/cache')
    if not has_writable_volume(container, 'blocky_cache', '/app/cache'):
        stop('wolumen blocky_cache w /app/cache jest zamontowany tylko do odczytu: '
             'Blocky nie zapisze pobranych list blokowania')


def check_monitoring(directory):
    for name, (volume, target) in SPECS.items():
        container = container_state(name)
        if container is None:
            continue
        if not image_origin_ok(name, container) or not has_volume(container, volume, target):
            stop(f'kontener {name} ma inną konfigurację; nie będzie usuwany.')
        if name != 'blocky-db':
            continue
        env = env_of(container)
        if not any(value.startswith('MARIADB_PASSWORD=') for value in env):
            stop('nie można potwierdzić hasła istniejącej bazy.')
        from configure import read_env
        try:
            expected = read_env(Path(directory) / 'mariadb.env')
        except (OSError, ValueError, KeyError) as error:
            stop(f'nie można odczytać hasła z mariadb.env ({type(error).__name__}).')
        actual = dict(value.split('=', 1) for value in env if '=' in value)
        if actual.get('MARIADB_PASSWORD') != expected.get('MARIADB_PASSWORD'):
            stop('hasło istniejącej bazy nie zgadza się z mariadb.env.')
        # Nazwa użytkownika i bazy z kontenera opisują, na czym zainicjalizowano wolumen. Na
        # zainicjalizowanym katalogu danych nowy kontener ignoruje te zmienne, więc rozjazd z
        # mariadb.env wyszedłby dopiero po wymianie kontenera — czyli za późno.
        for key in ('MARIADB_USER', 'MARIADB_DATABASE'):
            if key not in actual:
                stop(f'{key} brak w env istniejącej bazy — wolumen mógł zostać '
                     'zainicjalizowany inną tożsamością niż blocky.')
            if actual[key] != expected.get(key) or expected.get(key) != 'blocky':
                stop(f'{key} istniejącej bazy ({actual[key]}) nie zgadza się z mariadb.env '
                     f'({expected.get(key, "brak")}).')


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--blocky', action='store_true',
                        help='sprawdź tylko istniejący kontener blocky (bez katalogu monitoringu)')
    parser.add_argument('directory', nargs='?', type=Path,
                        help='katalog monitoringu z mariadb.env')
    args = parser.parse_args()
    if args.blocky:
        check_blocky()
        return 0
    if args.directory is None:
        parser.error('podaj katalog monitoringu albo --blocky')
    check_monitoring(args.directory)
    return 0


if __name__ == '__main__':
    sys.exit(main())
