#!/usr/bin/env python3
"""Cel scrapowania Blocky dla Prometheusa: z `ports.http` aktywnej konfiguracji.

`monitoring/prometheus.yml` w repo ma sztywne 127.0.0.1:4000, a `ports.http` może nasłuchiwać
na adresie LAN (configure.py pilnuje tylko numeru portu). Po takiej zmianie Blocky przestaje
być scrapowany, a statystyki znikają bez żadnego błędu. Instalator renderuje więc wdrożony
plik z szablonu repo, a aktualizator ostrzega, gdy wdrożony cel przestał pasować do
konfiguracji.

Cel zadania `blocky` czytamy z YAML (`static_configs`), bo poprzednia analiza wiersza nie
widziała listy blokowej (`- targets:` z elementami w kolejnych wierszach) ani drugiego celu na
liście inline. Adres IPv6 trzeba podać w nawiasach — `fd00::5:4000` nie jest poprawnym celem.
"""
import argparse
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dnsprobe import listener_from_config  # noqa: E402

DEFAULT_CONFIG = '/opt/blocky/config.yml'
DEFAULT_TEMPLATE = Path(__file__).resolve().parent.parent / 'monitoring' / 'prometheus.yml'
DEFAULT_OUTPUT = '/opt/blocky/monitoring/prometheus.yml'
# Adres, pod którym host zawsze dosięgnie Blocky nasłuchującego na wszystkich interfejsach.
DEFAULT_ENDPOINT = ('127.0.0.1', 4000)
BLOCKY_JOB = 'blocky'


def format_endpoint(host, port):
    """Cel z adresem IPv6 musi być w nawiasach, inaczej Prometheus nie zrozumie portu."""
    if ':' in host and not host.startswith('['):
        return f'[{host}]:{port}'
    return f'{host}:{port}'


def endpoint_from_config(path=DEFAULT_CONFIG):
    """`host:port` z `ports.http`; loopback, gdy nasłuch jest na wszystkich interfejsach."""
    host, port = listener_from_config(path, key='http', default=DEFAULT_ENDPOINT)
    return format_endpoint(host, port)


def _yaml_targets(text):
    """Cele zadania `blocky` z YAML; None, gdy brak PyYAML, pliku nie da się sparsować
    albo zadania `blocky` nie ma w pliku."""
    try:
        import yaml
    except ImportError:
        return None
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(document, dict):
        return None
    jobs = document.get('scrape_configs')
    if not isinstance(jobs, list):
        return None
    for job in jobs:
        if not isinstance(job, dict) or job.get('job_name') != BLOCKY_JOB:
            continue
        targets = []
        static = job.get('static_configs')
        for entry in static if isinstance(static, list) else []:
            if not isinstance(entry, dict):
                continue
            values = entry.get('targets')
            if isinstance(values, list):
                targets.extend(str(value) for value in values)
            elif values is not None:
                targets.append(str(values))
        return targets
    return None


def _job_bounds(lines):
    """(pierwszy wiersz, wiersz za końcem) zadania `blocky`; None, gdy pliku go nie ma."""
    start = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith('- job_name:'):
            continue
        name = stripped.split(':', 1)[1].strip().strip('\'"')
        if name == BLOCKY_JOB:
            start = index
            break
    if start is None:
        return None
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index].strip().startswith('- job_name:'):
            end = index
            break
    return start, end


def _targets_region(text):
    """Pozycja listy celów zadania `blocky` w tekście pliku.

    Zwraca słownik z wierszem `- targets:`, trybem zapisu ('inline' albo 'block'), wierszami
    elementów listy i wcięciem wiersza `- targets:`; None, gdy zadania nie ma.
    """
    lines = text.splitlines(keepends=True)
    bounds = _job_bounds(lines)
    if bounds is None:
        return None
    start, end = bounds
    for index in range(start, end):
        stripped = lines[index].strip()
        if not stripped.startswith('- targets:'):
            continue
        indent = len(lines[index]) - len(lines[index].lstrip())
        inline = stripped[len('- targets:'):].strip()
        items = []
        if not inline:
            # Lista blokowa: elementy leżą w wierszach poniżej, zawsze wciętych głębiej.
            probe = index + 1
            while probe < end:
                candidate = lines[probe]
                stripped = candidate.strip()
                if not stripped.startswith('- '):
                    break
                if len(candidate) - len(candidate.lstrip()) <= indent:
                    break
                items.append(probe)
                probe += 1
        return {'line': index, 'inline': bool(inline), 'items': items, 'indent': indent}
    return None


def _inline_targets(line):
    """Elementy listy celów zapisanej w jednym wierszu: `['a', 'b']`."""
    match = re.search(r'\[(.*)\]', line)
    if match is None:
        return []
    return [item.strip().strip('\'"') for item in match.group(1).split(',') if item.strip()]


def _item_target(line):
    """Cel z wiersza listy blokowej: `- '127.0.0.1:4000'`."""
    text = line.strip()
    if text.startswith('- '):
        text = text[2:]
    return text.strip().strip('\'"')


def _region_targets(text, region):
    """Cele listy wskazanej przez region."""
    lines = text.splitlines(keepends=True)
    if region['inline']:
        return _inline_targets(lines[region['line']])
    return [_item_target(lines[index]) for index in region['items']]


def blocky_targets(text):
    """Wszystkie cele zadania `blocky` (pusta lista, gdy zadanie nie ma celów)."""
    targets = _yaml_targets(text)
    if targets is not None:
        return targets
    region = _targets_region(text)
    if region is None:
        return []
    return _region_targets(text, region)


def blocky_target(text):
    """Cel zadania `blocky` we wdrożonym pliku (None, gdy go nie ma)."""
    targets = blocky_targets(text)
    return targets[0] if targets else None


def _replace_targets(text, endpoint):
    """Podmienia cele zadania `blocky` na `endpoint`, zostawiając pozostałe cele i komentarze.

    Zwraca None, gdy plik nie ma zadania `blocky` albo listy celów.
    """
    region = _targets_region(text)
    if region is None:
        return None
    lines = text.splitlines(keepends=True)
    index = region['line']
    line = lines[index]
    indent = line[:len(line) - len(line.lstrip())]
    newline = '\n' if line.endswith('\n') else ''
    quoted = f"'{endpoint}'"
    if region['inline']:
        existing = _region_targets(text, region)
        # Dodatkowe cele z listy inline zostają — nie zgubimy drugiej instancji Blocky.
        targets = [quoted] + [f"'{item}'" for item in existing[1:]]
        lines[index] = f'{indent}- targets: [{", ".join(targets)}]{newline}'
        return ''.join(lines)
    # Lista blokowa: podmieniamy pierwszy element, kolejne zostają bez zmian.
    lines[index] = f'{indent}- targets:{newline}'
    items = region['items']
    if not items:
        item_indent = ' ' * (region['indent'] + 2)
        lines.insert(index + 1, f'{item_indent}- {quoted}{newline}')
    else:
        first = items[0]
        item_line = lines[first]
        item_indent = item_line[:len(item_line) - len(item_line.lstrip())]
        item_newline = '\n' if item_line.endswith('\n') else ''
        lines[first] = f'{item_indent}- {quoted}{item_newline}'
    return ''.join(lines)


def render(text, endpoint):
    """Podmienia cel zadania `blocky`; komentarze i pozostałe zadania bez zmian."""
    rendered = _replace_targets(text, endpoint)
    if rendered is None:
        raise ValueError('Szablon prometheus.yml nie ma celu dla zadania blocky')
    return rendered


def _mask_targets(text):
    """Zamienia listę celów zadania `blocky` na pustą; None, gdy pliku go nie ma."""
    region = _targets_region(text)
    if region is None:
        return None
    lines = text.splitlines(keepends=True)
    index = region['line']
    line = lines[index]
    indent = line[:len(line) - len(line.lstrip())]
    newline = '\n' if line.endswith('\n') else ''
    lines[index] = f'{indent}- targets: []{newline}'
    for item in reversed(region['items']):
        del lines[item]
    return ''.join(lines)


def mask_blocky_target(text):
    """Zamienia cel zadania `blocky` na znacznik: adres z `ports.http` nie jest dryfem plików."""
    masked = _mask_targets(text)
    return text if masked is None else masked


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--config', default=DEFAULT_CONFIG, help='Aktywny config.yml Blocky')
    parser.add_argument('--template', type=Path, default=DEFAULT_TEMPLATE)
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--check', action='store_true',
                        help='Sprawdź, czy wdrożony cel pasuje do ports.http (nic nie zapisuje)')
    args = parser.parse_args(argv)
    endpoint = endpoint_from_config(args.config)
    if args.check:
        deployed = blocky_target(args.output.read_text())
        if deployed == endpoint:
            return 0
        print(f'Prometheus zbiera metryki Blocky z {deployed or "brak"}, a ports.http w '
              f'{args.config} to {endpoint}.', file=sys.stderr)
        return 1
    rendered = render(args.template.read_text(), endpoint)
    # Zapis w miejscu: kontener Prometheusa montuje plik po inode.
    args.output.write_text(rendered)
    args.output.chmod(0o644)
    print(f'Cel zadania blocky w {args.output}: {endpoint}')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main() or 0)
    except (OSError, ValueError) as error:
        print(f'Nie udało się ustawić celu Prometheusa ({type(error).__name__}).', file=sys.stderr)
        sys.exit(1)
