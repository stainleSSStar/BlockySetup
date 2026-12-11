#!/usr/bin/env python3
"""Cel scrapowania Blocky dla Prometheusa: z `ports.http` aktywnej konfiguracji.

`monitoring/prometheus.yml` w repo ma sztywne 127.0.0.1:4000, a `ports.http` może nasłuchiwać
na adresie LAN (configure.py pilnuje tylko numeru portu). Po takiej zmianie Blocky przestaje
być scrapowany, a statystyki znikają bez żadnego błędu. Instalator renderuje więc wdrożony
plik z szablonu repo, a aktualizator ostrzega, gdy wdrożony cel przestał pasować do
konfiguracji.

Zadanie `blocky` ma jeden cel: adres z `ports.http`. Renderer podmienia CAŁĄ listę celów
zadania (nie tylko pierwszy element), a porównanie obejmuje całą listę — inaczej pozostałe
cele zostałyby na starym adresie, a `--check` zgłaszałby rozjazd, którego sam nie umiałby
naprawić. Komentarze i pozostałe zadania pliku zostają bez zmian.

Cel zadania `blocky` czytamy z YAML (`static_configs`), bo poprzednia analiza wiersza nie
widziała listy blokowej (`- targets:` z elementami w kolejnych wierszach) ani drugiego celu na
liście inline. Adres IPv6 trzeba podać w nawiasach — `fd00::5:4000` nie jest poprawnym celem.
"""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dnsprobe import listener_from_config  # noqa: E402

DEFAULT_CONFIG = '/opt/blocky/config.yml'
DEFAULT_TEMPLATE = Path(__file__).resolve().parent.parent / 'monitoring' / 'prometheus.yml'
DEFAULT_OUTPUT = '/opt/blocky/monitoring/prometheus.yml'
# Adres, pod którym host zawsze dosięgnie Blocky nasłuchującego na wszystkich interfejsach.
DEFAULT_ENDPOINT = ('127.0.0.1', 4000)
BLOCKY_JOB = 'blocky'
# Znacznik „nie udało się ustalić wartości klucza". `None` jest poprawną
# wartością (klucz `null:`), więc nie może oznaczać braku wartości.
UNKNOWN = object()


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
    except (yaml.YAMLError, ValueError, TypeError):
        # ValueError łapie plik, którego nie da się zbudować (np. znacznik czasu
        # „2024-13-45"): dla `safe_load` to też plik niepoprawny.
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


def _strip_comment(text):
    """Tekst bez komentarza końcowego — cudzysłowy chronią `#` wewnątrz wartości.

    Cytat zaczyna wartość tylko na początku tokenu: `it's` nie jest cudzysłowem,
    a `#` zaczyna komentarz tylko po odstępie (tak jak w YAML).
    """
    quote = None
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = None
            continue
        if char in '"\'' and (index == 0 or text[index - 1] in ' \t[],{:-'):
            quote = char
            continue
        if char == '#' and (index == 0 or text[index - 1] in ' \t'):
            return text[:index].strip()
    return text.strip()


def _job_name(line):
    """Nazwa zadania z wiersza `- job_name: ...` — bez komentarza i bez cudzysłowów."""
    _, _, value = line.partition(':')
    text = value.strip()
    if text[:1] in ('"', "'"):
        quote = text[0]
        end = text.find(quote, 1)
        return text[1:end] if end > 0 else text[1:]
    return _strip_comment(text)


def _job_bounds(lines):
    """(pierwszy wiersz, wiersz za końcem) zadania `blocky`; None, gdy pliku go nie ma."""
    start = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith('- job_name:'):
            continue
        if _job_name(stripped) == BLOCKY_JOB:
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


def _inline_targets(line):
    """Elementy listy celów zapisanej w jednym wierszu: `['a', 'b']`.

    Lista bywa zakomentowana albo zawiera adres IPv6 w nawiasach (`['[::1]:4000']`),
    dlatego parsujemy ją znak po znaku: nawiasy wewnątrz cudzysłowów nie zamykają listy,
    a komentarz za listą nie jest jej częścią.
    """
    text = _strip_comment(line)
    start = text.find('[')
    if start < 0:
        return []
    items = []
    current = []
    depth = 1
    quote = None
    index = start + 1
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                if quote == "'" and text[index + 1:index + 2] == "'":
                    current.append("''")
                    index += 2
                    continue
                quote = None
            else:
                current.append(char)
            index += 1
            continue
        if char in '"\'':
            quote = char
            index += 1
            continue
        if char == '[':
            depth += 1
            current.append(char)
        elif char == ']':
            depth -= 1
            if depth == 0:
                items.append(''.join(current))
                break
            current.append(char)
        elif char == ',' and depth == 1:
            items.append(''.join(current))
            current = []
        else:
            current.append(char)
        index += 1
    else:
        # Niezamknięta lista — nie mamy pewności, gdzie się kończy.
        return []
    return [item.strip().strip('\'"') for item in items if item.strip()]


def _item_target(line):
    """Cel z wiersza listy blokowej: `- '127.0.0.1:4000'`."""
    text = _strip_comment(line.strip())
    if text.startswith('- '):
        text = text[2:]
    return text.strip().strip('\'"')


def _targets_regions(text):
    """Listy celów zadania `blocky` w tekście pliku.

    Zwraca listę słowników z wierszem `- targets:`, trybem zapisu ('inline' albo 'block'),
    wierszami elementów listy i wcięciem wiersza `- targets:`; pusta lista, gdy zadania nie ma.
    """
    lines = text.splitlines(keepends=True)
    bounds = _job_bounds(lines)
    if bounds is None:
        return []
    start, end = bounds
    regions = []
    for index in range(start, end):
        stripped = lines[index].strip()
        if not stripped.startswith('- targets:'):
            continue
        indent = len(lines[index]) - len(lines[index].lstrip())
        value = _strip_comment(stripped[len('- targets:'):])
        items = []
        if not value:
            # Lista blokowa: elementy leżą w wierszach poniżej, zawsze wciętych głębiej.
            # Komentarz nie kończy listy, więc zbieramy elementy także po nim.
            probe = index + 1
            while probe < end:
                candidate = lines[probe].strip()
                if not candidate or candidate.startswith('#'):
                    probe += 1
                    continue
                if len(lines[probe]) - len(lines[probe].lstrip()) <= indent:
                    break
                if not candidate.startswith('- '):
                    break
                items.append(probe)
                probe += 1
        regions.append({'line': index, 'inline': bool(value), 'items': items, 'indent': indent})
    return regions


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
    targets = []
    for region in _targets_regions(text):
        targets.extend(_region_targets(text, region))
    return targets


def blocky_target(text):
    """Pierwszy cel zadania `blocky` we wdrożonym pliku (None, gdy go nie ma).

    Do porównań używaj `blocky_targets()`: zadanie może mieć kilka celów, a porównanie
    tylko pierwszego pomijałoby rozjazd pozostałych.
    """
    targets = blocky_targets(text)
    return targets[0] if targets else None


def _replace_targets(text, endpoint):
    """Podmienia listy celów zadania `blocky` na adres z `ports.http`.

    Zadanie ma scrapeować Blocky pod jednym adresem, więc podmieniamy CAŁĄ listę, a nie
    tylko jej pierwszy element — inaczej pozostałe cele zostałyby na starym adresie.
    Zwraca None, gdy plik nie ma zadania `blocky` albo listy celów.
    """
    regions = _targets_regions(text)
    if not regions:
        return None
    lines = text.splitlines(keepends=True)
    quoted = f"'{endpoint}'"
    # Idziemy od najdalszej listy: usuwanie wierszy przesuwa indeksy wcześniejszych.
    for region in reversed(regions[1:]):
        index = region['line']
        line = lines[index]
        indent = line[:len(line) - len(line.lstrip())]
        newline = '\n' if line.endswith('\n') else ''
        for item in reversed(region['items']):
            del lines[item]
        lines[index] = f'{indent}- targets: []{newline}'
    region = regions[0]
    index = region['line']
    line = lines[index]
    indent = line[:len(line) - len(line.lstrip())]
    newline = '\n' if line.endswith('\n') else ''
    if region['inline']:
        lines[index] = f'{indent}- targets: [{quoted}]{newline}'
        return ''.join(lines)
    # Lista blokowa: zostaje jeden element z adresem z `ports.http`.
    item_indent = ' ' * (region['indent'] + 2)
    if region['items']:
        first = lines[region['items'][0]]
        item_indent = first[:len(first) - len(first.lstrip())]
    for item in reversed(region['items']):
        del lines[item]
    lines[index] = f'{indent}- targets:{newline}'
    lines.insert(index + 1, f'{item_indent}- {quoted}{newline}')
    return ''.join(lines)


def render(text, endpoint):
    """Podmienia cel zadania `blocky`; komentarze i pozostałe zadania bez zmian."""
    rendered = _replace_targets(text, endpoint)
    if rendered is None:
        raise ValueError('Szablon prometheus.yml nie ma celu dla zadania blocky')
    return rendered


def _mask_valid(text):
    """Czy zmaskowany plik jest poprawnym YAML-em bez celów zadania `blocky`.

    Bez PyYAML nie da się tego sprawdzić — wtedy uznajemy maskę za poprawną
    i zachowujemy dotychczasowe zachowanie.
    """
    try:
        import yaml
    except ImportError:
        return True
    try:
        document = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, TypeError):
        return False
    if not isinstance(document, dict):
        return False
    jobs = document.get('scrape_configs')
    if jobs is not None and not isinstance(jobs, list):
        # Skalarny `scrape_configs` to nie lista zadań: iterowanie po nim wywracałoby się
        # wyjątkiem TypeError i przerywało aktualizację. Zgłaszamy to czytelnym błędem.
        raise ValueError('scrape_configs musi być listą zadań scrape, a jest skalarem')
    for job in jobs or []:
        if not isinstance(job, dict) or job.get('job_name') != BLOCKY_JOB:
            continue
        for entry in job.get('static_configs') or []:
            if isinstance(entry, dict) and entry.get('targets'):
                return False
    return True


def _yaml_mask(text):
    """Maska przez YAML: puste listy celów zadania `blocky` w zserializowanym dokumencie.

    None, gdy brak PyYAML, pliku nie da się sparsować albo zadania `blocky` nie ma w pliku.
    """
    try:
        import yaml
    except ImportError:
        return None
    try:
        document = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, TypeError):
        return None
    if not isinstance(document, dict):
        return None
    jobs = document.get('scrape_configs')
    if jobs is None:
        return None
    if not isinstance(jobs, list):
        # Skalarny `scrape_configs` to nie lista zadań: iterowanie po nim wywracałoby się
        # wyjątkiem TypeError i przerywało aktualizację. Zgłaszamy to czytelnym błędem.
        raise ValueError('scrape_configs musi być listą zadań scrape, a jest skalarem')
    found = False
    for job in jobs:
        if not isinstance(job, dict) or job.get('job_name') != BLOCKY_JOB:
            continue
        found = True
        static = job.get('static_configs')
        for entry in static if isinstance(static, list) else []:
            if isinstance(entry, dict) and entry.get('targets') is not None:
                entry['targets'] = []
    if not found:
        return None
    try:
        return yaml.safe_dump(document, default_flow_style=False, sort_keys=True)
    except (yaml.YAMLError, TypeError, ValueError):
        return None


def _text_mask(text):
    """Maska tekstowa: zamienia listy celów zadania `blocky` na puste.

    Bez PyYAML (albo przy pliku, którego nie da się sparsować) zostaje operacja na tekście
    — dlatego sprawdzamy potem, czy wynik nadal jest poprawnym YAML-em.
    """
    regions = _targets_regions(text)
    if not regions:
        return None
    lines = text.splitlines(keepends=True)
    for region in reversed(regions):
        index = region['line']
        line = lines[index]
        indent = line[:len(line) - len(line.lstrip())]
        newline = '\n' if line.endswith('\n') else ''
        for item in reversed(region['items']):
            del lines[item]
        lines[index] = f'{indent}- targets: []{newline}'
    return ''.join(lines)


def _has_duplicate_keys(text):
    """Czy plik ma powtórzony klucz w mapowaniu.

    `yaml.safe_load` nadpisuje powtórzony klucz bez ostrzeżenia, więc maska
    zatarłaby ślad po nim, a porównanie plików z repozytorium nie zgłosiłoby
    dryfu. Klucze porównujemy po wartości po resolverze, a nie po surowym
    tekście: `true:` i `yes:` to dla `safe_load` jeden klucz, więc maska zatarła
    by ślad po takiej parze. Bez PyYAML nie umiemy tego sprawdzić — wtedy
    zachowujemy dotychczasowe zachowanie.
    """
    try:
        import yaml
    except ImportError:
        return False
    try:
        node = yaml.compose(text)
    except yaml.YAMLError:
        return False
    if node is None:
        return False
    # Konstruktor bezpiecznego loadera: sam `compose` niczego nie buduje, ale
    # wartość klucza musimy odtworzyć tak, jak zrobiłby to `safe_load`.
    loader = yaml.SafeLoader('')

    def resolved_key(key_node):
        """Wartość klucza po resolverze YAML albo UNKNOWN, gdy nie da się jej ustalić."""
        if not isinstance(key_node, yaml.ScalarNode):
            return UNKNOWN
        try:
            return loader.construct_object(key_node, deep=True)
        except (yaml.YAMLError, ValueError, TypeError):
            # Nie umiemy odtworzyć wartości (dziwny znacznik czasu, tag, którego
            # bezpieczny loader nie zna) — wracamy do surowego tekstu.
            return UNKNOWN

    def duplicates(current, visited):
        # Alias do już odwiedzonego węzła (`x: &x [*x]`) to cykl, a nie duplikat:
        # bez zbioru odwiedzonych węzłów parser zapętlałby się w nieskończoność
        # i kończył RecursionError zamiast odpowiedzi.
        if id(current) in visited:
            return False
        visited.add(id(current))
        if isinstance(current, yaml.MappingNode):
            seen = set()
            for key_node, value_node in current.value:
                if isinstance(key_node, yaml.ScalarNode):
                    value = resolved_key(key_node)
                    if value is UNKNOWN:
                        # Nie umiemy odtworzyć wartości — porównujemy surowy tekst.
                        key = (key_node.tag, key_node.value)
                    else:
                        # Wartość po resolverze: tak samo liczy ją `safe_load`,
                        # więc `true:`/`yes:` i `1:`/`01:` to duplikaty.
                        key = value
                else:
                    # Złożony klucz nie może się powtórzyć — porównujemy go po tożsamości.
                    key = (key_node.tag, id(key_node))
                if key in seen:
                    return True
                seen.add(key)
                if duplicates(value_node, visited):
                    return True
        elif isinstance(current, yaml.SequenceNode):
            return any(duplicates(item, visited) for item in current.value)
        return False

    return duplicates(node, set())


def mask_blocky_target(text):
    """Zamienia cel zadania `blocky` na znacznik: adres z `ports.http` nie jest dryfem plików.

    Maskę robimy przez YAML: plik po maskowaniu musi być poprawnym YAML-em, inaczej
    porównanie plików zgłaszałoby fałszywy dryf. Gdy PyYAML nie ma, zostaje maska
    tekstowa — jej wyniku nie walidujemy: bez PyYAML nie da się sprawdzić, czy tekst
    nadal jest poprawnym YAML-em.

    Plik z powtórzonym kluczem zostawiamy nietknięty: `safe_load` nadpisuje taki
    klucz bez ostrzeżenia, więc maska zatarłaby ślad po nim, a porównanie plików
    z repozytorium nie zgłosiłoby dryfu.
    """
    if _has_duplicate_keys(text):
        return text
    masked = _yaml_mask(text)
    if masked is None:
        masked = _text_mask(text)
        if masked is None or not _mask_valid(masked):
            return text
    return masked


def targets_match(deployed_text, endpoint):
    """Czy wdrożony plik zbiera metryki Blocky pod adresem z `ports.http`.

    Porównujemy CAŁĄ listę celów zadania `blocky`: adres z `ports.http` musi się w niej
    znaleźć, a ostrzeżenie wymienia wszystkie wdrożone cele, nie tylko pierwszy.
    """
    return endpoint in blocky_targets(deployed_text)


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
        deployed = blocky_targets(args.output.read_text())
        if endpoint in deployed:
            return 0
        print(f'Prometheus zbiera metryki Blocky z {", ".join(deployed) or "brak"}, a ports.http w '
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
