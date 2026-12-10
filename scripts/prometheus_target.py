#!/usr/bin/env python3
"""Cel scrapowania Blocky dla Prometheusa: z `ports.http` aktywnej konfiguracji.

`monitoring/prometheus.yml` w repo ma sztywne 127.0.0.1:4000, a `ports.http` może nasłuchiwać
na adresie LAN (configure.py pilnuje tylko numeru portu). Po takiej zmianie Blocky przestaje
być scrapowany, a statystyki znikają bez żadnego błędu. Instalator renderuje więc wdrożony
plik z szablonu repo, a aktualizator ostrzega, gdy wdrożony cel przestał pasować do
konfiguracji.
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


def endpoint_from_config(path=DEFAULT_CONFIG):
    """`host:port` z `ports.http`; loopback, gdy nasłuch jest na wszystkich interfejsach."""
    host, port = listener_from_config(path, key='http', default=DEFAULT_ENDPOINT)
    return f'{host}:{port}'


def _blocky_target_line(text):
    """(indeks linii, pierwszy cel) dla zadania `blocky`; None, gdy plik go nie ma."""
    in_blocky = False
    for index, line in enumerate(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith('- job_name:'):
            in_blocky = stripped.split(':', 1)[1].strip().strip('\'"') == 'blocky'
            continue
        if in_blocky and stripped.startswith('- targets:'):
            match = re.search(r'\[(.*)\]', stripped)
            items = [] if match is None else [item.strip().strip('\'"')
                                              for item in match.group(1).split(',') if item.strip()]
            return index, (items[0] if items else None)
    return None


def blocky_target(text):
    """Cel zadania `blocky` we wdrożonym pliku (None, gdy go nie ma)."""
    found = _blocky_target_line(text)
    return None if found is None else found[1]


def _replace_target_line(text, replacement):
    found = _blocky_target_line(text)
    if found is None:
        return None
    index, _ = found
    lines = text.splitlines(keepends=True)
    line = lines[index]
    indent = line[:len(line) - len(line.lstrip())]
    newline = '\n' if line.endswith('\n') else ''
    lines[index] = f'{indent}- targets: {replacement}{newline}'
    return ''.join(lines)


def render(text, endpoint):
    """Podmienia cel zadania `blocky`; komentarze i pozostałe zadania bez zmian."""
    rendered = _replace_target_line(text, f"['{endpoint}']")
    if rendered is None:
        raise ValueError('Szablon prometheus.yml nie ma celu dla zadania blocky')
    return rendered


def mask_blocky_target(text):
    """Zamienia cel zadania `blocky` na znacznik: adres z `ports.http` nie jest dryfem plików."""
    masked = _replace_target_line(text, '[]')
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
