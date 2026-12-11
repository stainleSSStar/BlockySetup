#!/usr/bin/env python3
"""Prepare credentials and update Blocky's existing configuration without duplicate keys."""
import argparse
import datetime
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile

import yaml

# `pprof` exists in Blocky since v0.36.0; older releases reject the unknown key.
PPROF_MIN_VERSION = (0, 36, 0)
# Loopback-only HTTP listener: the REST API has no authentication and could
# otherwise be used by any LAN host to disable blocking or flush the cache.
API_LOCALHOST = "127.0.0.1:4000"
# `failOnError` aborts startup when a list group ends up with no entries at all — every source
# of that group unreachable, e.g. no connectivity after a power cut. Blocky then exits with an
# error, never opens the DNS port and Docker restarts the container in a loop, so the whole LAN
# loses DNS. A single unreachable source next to a working one is only logged. Measured on v0.38.0.
LOADING_STRATEGY = "fast"
# Ustawienia `queryLog`, których instalator nie narzuca: operator może mieć własną retencję,
# interwał zapisu albo listę `ignore`. `type` i `target` muszą pochodzić od nas — `target`
# niesie aktualne hasło bazy.
QUERY_LOG_DEFAULTS = {
    "logRetentionDays": 7,
    "flushInterval": "10s",
    "creationAttempts": 10,
    "creationCooldown": "3s",
}
# MariaDB na pustym wolumenie wymaga jednej z tych opcji; na zainicjowanym wolumenie są ignorowane.
ROOT_OPTIONS = ("MARIADB_ROOT_PASSWORD", "MARIADB_ROOT_PASSWORD_FILE", "MARIADB_RANDOM_ROOT_PASSWORD",
                "MARIADB_ALLOW_EMPTY_ROOT_PASSWORD")
# Stan katalogu danych bazy MariaDB: "fresh" (katalog pusty — baza inicjalizuje się od zera
# i wymaga opcji hasła root), "initialised" (dane już są, więc opcje root są ignorowane)
# oraz "unknown" (nie da się stwierdzić — wymagamy root, chyba że operator odzyskuje
# gotową bazę i sam to potwierdza stanem "initialised").
DB_STATES = ("fresh", "initialised", "unknown")

# `config.yml` musi być czytelny dla UID 100, którym w kontenerze działa Blocky (0600 wywala start),
# a katalog nadrzędny zamknięty: plik niesie hasło bazy w DSN `queryLog.target`.
CONFIG_MODE = 0o644
DIRECTORY_MODE = 0o700
# `yaml.safe_dump` gubi komentarze z szablonu, więc zostawiamy nagłówek ze schematem i wskazówką,
# gdzie szukać oryginału. Plik zawiera hasło bazy w `queryLog` — nie trafia do publicznego repo.
CONFIG_HEADER = (
    "# yaml-language-server: $schema=https://raw.githubusercontent.com/0xERR0R/blocky/main/docs/config.schema.json\n"
    "# Plik wygenerowany przez scripts/configure.py — komentarze z szablonu repozytorium (config.yml)\n"
    "# nie są zachowywane. Zawiera hasło bazy w queryLog: nie dodawaj go do publicznego repo.\n"
)
# Nazwa kopii konfiguracji: `config.yml.backup-<znacznik czasu>`. Kopia powstaje przed każdą
# zmianą treści, więc najnowsza z nich to ostatnia znana dobra treść pliku — z niej odtwarzamy
# config.yml, gdy zapis przerwał się w połowie.
BACKUP_SUFFIX = ".backup-"
# Nazwa kopii treści zastąpionej przy odtworzeniu: `config.yml.pre-recover-<znacznik czasu>`.
# Bez niej odzysk kasowałby jedyną treść, którą jeszcze miał plik.
PRE_RECOVER_SUFFIX = ".pre-recover-"
# Znacznik czasu kopii: data i czas mają stałą szerokość, a ułamek sekundy bywa różny.
# Klucz sortowania jest taki sam jak w retention.py (ułamek dopełniony do stałej szerokości),
# bo kopie o różnej szerokości znacznika muszą się sortować chronologicznie.
BACKUP_STAMP = re.compile(r"^(\d{8})T(\d{6})(\d{0,12})Z$")
# Klucze haseł w plikach env: powtórzony wpis oznacza dwa różne hasła do tej samej zmiennej,
# a czytnicy env różnią się tym, który wpis biorą (configure.py — ostatni, restore.sh — pierwszy).
# Dla haseł duplikat odrzucamy; pozostałe klucze zostają bez zmian.
PASSWORD_KEYS = ("MARIADB_PASSWORD", "MARIADB_ROOT_PASSWORD", "BLOCKY_DB_PASSWORD")


class UniqueLoader(yaml.SafeLoader):
    pass


def unique_mapping(loader, node):
    # Jawne duplikaty to błąd: poprzedni zapis po cichu by je nadpisał. Klucze z `<<` mogą być
    # nadpisane przez jawne wpisy (to normalna semantyka merge), więc sprawdzamy je zanim
    # `flatten_mapping` wstawi odziedziczone pary na początek listy.
    explicit = [loader.construct_object(key_node) for key_node, _ in node.value
                if key_node.tag != "tag:yaml.org,2002:merge"]
    duplicates = {key for key in explicit if explicit.count(key) > 1}
    if duplicates:
        raise ValueError(f"Powtórzony klucz YAML: {sorted(duplicates, key=str)[0]}")
    loader.flatten_mapping(node)
    result = {}
    for key_node, value_node in node.value:
        result[loader.construct_object(key_node)] = loader.construct_object(value_node)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)


def read_env(path):
    """Plik `ZMIENNA=wartość` jako słownik; śmieciowa linia podaje nazwę pliku i numer.

    Powtórzony klucz hasła odrzucamy: plik z dwoma wpisami `MARIADB_PASSWORD` daje dwa
    różne hasła zależnie od tego, który wpis czytający weźmie (configure.py bierze ostatni,
    restore.sh pierwszy). Duplikaty pozostałych zmiennych zostają bez zmian.
    """
    values = {}
    first_line = {}
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not key or any(char.isspace() for char in key):
            raise ValueError(f"{path.name}: linia {number} nie jest wpisem ZMIENNA=wartość")
        if key in PASSWORD_KEYS:
            if key in values:
                raise ValueError(f"{path.name}: linia {number} powtarza klucz hasła {key} "
                                 f"(pierwszy wpis w linii {first_line[key]}) — plik env nie może "
                                 "mieć dwóch haseł do tej samej zmiennej")
            first_line[key] = number
        values[key] = value
    return values


def validated_password(path):
    """Return the database password, rejecting values that neither Docker nor the DSN can carry."""
    password = read_env(path).get("MARIADB_PASSWORD", "")
    if not password or any(char in password for char in "'\r\n"):
        raise ValueError("Nieprawidłowe hasło w mariadb.env")
    return password


def write_env(path, values):
    """Zapis atomowy: przerwany zapis nie może obciąć sekretów ani usunąć hasła admina.

    Pliki env nie są montowane po inode, więc `os.replace` jest bezpieczny. `mkstemp` tworzy
    plik z trybem 0600, a `fsync` przed podmianą gwarantuje, że nowa nazwa wskazuje kompletną treść.
    """
    # Credentials never go into the git checkout or stdout.
    content = "".join(f"{key}={value}\n" for key, value in values.items())
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def credentials(directory, require_root=False, db_state=None):
    """Przygotuj pliki z hasłami bazy.

    `db_state` opisuje stan katalogu danych MariaDB, a nie obecność kontenera: baza
    inicjalizowana od zera wymaga opcji hasła root, a zainicjalizowana ją ignoruje.
    `require_root` wymusza tę opcję niezależnie od stanu.
    """
    directory.mkdir(parents=True, exist_ok=True)
    db_path = directory / "mariadb.env"
    if db_path.exists():
        db = read_env(db_path)
        if db.get("MARIADB_DATABASE") != "blocky" or db.get("MARIADB_USER") != "blocky":
            raise ValueError("Istniejący mariadb.env musi wskazywać bazę i użytkownika blocky")
        password = validated_password(db_path)
        if (require_root or db_state in ("fresh", "unknown")) \
                and not any(db.get(option) for option in ROOT_OPTIONS):
            raise ValueError("mariadb.env nie ma opcji hasła root (MARIADB_ROOT_PASSWORD, "
                             "MARIADB_RANDOM_ROOT_PASSWORD albo MARIADB_ALLOW_EMPTY_ROOT_PASSWORD); "
                             "nowy kontener na pustym wolumenie zakończy start błędem")
        os.chmod(db_path, 0o600)
    else:
        password = secrets.token_hex(24)
        write_env(db_path, {"MARIADB_DATABASE": "blocky", "MARIADB_USER": "blocky",
                           "MARIADB_PASSWORD": password,
                           "MARIADB_ROOT_PASSWORD": secrets.token_hex(32)})
    grafana_path = directory / "grafana.env"
    grafana = read_env(grafana_path) if grafana_path.exists() else {}
    if "GF_SECURITY_ADMIN_PASSWORD" in grafana and not grafana["GF_SECURITY_ADMIN_PASSWORD"]:
        raise ValueError("grafana.env ma puste GF_SECURITY_ADMIN_PASSWORD — ustaw hasło "
                         "albo usuń wpis, żeby wygenerować nowe")
    grafana.setdefault("GF_SECURITY_ADMIN_PASSWORD", secrets.token_hex(16))
    grafana["BLOCKY_DB_PASSWORD"] = password
    write_env(grafana_path, grafana)
    return password


def parse_version(text):
    """Return (major, minor, patch) for a stable tag, or None when it is not one."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", (text or "").strip())
    return tuple(map(int, match.groups())) if match else None


def port_of(value):
    """Accept both a bare port and an [IP]:Port listener definition."""
    if isinstance(value, int):
        return value
    text = str(value).strip()
    match = re.fullmatch(r"(?:\[[^\]]+\]|[^:]*):(\d+)", text) or re.fullmatch(r"(\d+)", text)
    return int(match.group(1)) if match else None


def ports_of(value):
    """Wszystkie porty wpisu `ports.*`; schemat Blocky dopuszcza też listę adresów."""
    items = value if isinstance(value, list) else [value]
    ports = [port_of(item) for item in items]
    return ports if ports and all(port is not None for port in ports) else None


def _has_cycle(document):
    """Czy w strukturze jest cykl (alias YAML wskazujący samego siebie).

    PyYAML buduje prawdziwie cykliczną strukturę (`x: &x [*x]`), a porównanie dwóch takich
    dokumentów kończy się RecursionError. Cykl oznacza, że treści nie da się poprawnie
    odczytać — odrzucamy ją przy wczytywaniu, zamiast przerywać aktualizację tracebackiem.
    """
    stack = set()

    def walk(node):
        if not isinstance(node, (dict, list)):
            return False
        marker = id(node)
        if marker in stack:
            return True
        stack.add(marker)
        if isinstance(node, dict):
            found = any(walk(key) or walk(value) for key, value in node.items())
        else:
            found = any(walk(item) for item in node)
        stack.discard(marker)
        return found

    return walk(document)


def load_config(text):
    """Parsuje konfigurację Blocky; duplikaty kluczy, cykle i nie-mapę zgłasza jako ValueError."""
    config = yaml.load(text, Loader=UniqueLoader)
    if not isinstance(config, dict):
        raise ValueError("Konfiguracja Blocky musi być mapą YAML")
    if _has_cycle(config):
        raise ValueError("Rekurencyjny alias YAML: konfiguracja odwołuje się do siebie")
    return config


def section(config, name):
    """Sekcja jako mapa YAML. Pusta sekcja (`name:`) to brak mapy, a nie błąd."""
    value = config.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} musi być mapą YAML")
    return value


def dump_config(config):
    return CONFIG_HEADER + yaml.safe_dump(config, sort_keys=False, allow_unicode=True)


def write_in_place(path, content):
    """Zapisz treść w istniejącym pliku, zachowując inode i gwarantując trwałość.

    Kontener montuje `config.yml` po inode, więc atomowy `os.replace` zerwałby montowanie.
    Piszemy więc w miejscu, ale z `fsync` i kontrolą odczytu: przerwany zapis nie może po cichu
    zostawić uciętej konfiguracji, której Blocky już nie wczyta.
    """
    data = content.encode()
    descriptor = os.open(path, os.O_WRONLY)
    try:
        os.ftruncate(descriptor, 0)
        written = 0
        while written < len(data):
            written += os.write(descriptor, data[written:])
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    if path.read_text() != content:
        raise OSError(f"Zapis {path} nie przeszedł kontroli odczytu")


def write_with_backup(path, original, config):
    """Zapisuje konfigurację w miejscu (kontener montuje ten plik po inode) z kopią 0600."""
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = path.with_name(f"{path.name}{BACKUP_SUFFIX}{stamp}")
    # Kopia zawiera DSN z hasłem bazy: tworzymy ją od razu jako 0600, bez okna na 0644.
    descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(original)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(backup, 0o600)
    try:
        write_in_place(path, dump_config(config))
        # Katalog zamykamy pierwszy: dopóki jest przechodni dla innych użytkowników, plik
        # z hasłem bazy w DSN (0644, bo UID 100 musi go czytać) byłby dla nich czytelny.
        # Tryby normalizujemy dopiero po udanym zapisie, ale w tej samej osłonie: błędny
        # tryb musi cofnąć treść do poprzedniej, inaczej zostawiałby nową konfigurację
        # bez możliwości powrotu.
        os.chmod(path.parent, DIRECTORY_MODE)
        os.chmod(path, CONFIG_MODE)
    except BaseException as error:
        # Przerwany zapis zostawia plik w nieznanym stanie: wracamy do treści sprzed zmiany.
        try:
            write_in_place(path, original)
        except BaseException:
            raise OSError(f"Zapis {path} nie powiódł się i nie udało się wrócić do poprzedniej "
                          f"treści; kopia: {backup}") from error
        backup.unlink(missing_ok=True)
        raise
    return backup


def backup_key(path):
    """Klucz chronologiczny kopii `config.yml.backup-*` (jak retention.stamp_key)."""
    match = BACKUP_STAMP.match(path.name.split(BACKUP_SUFFIX, 1)[-1])
    if not match:
        return (-1, -1, -1)
    date, time, fraction = match.groups()
    return (int(date), int(time), int(fraction.ljust(12, "0")))


def backups_in_order(path):
    """Kopie `config.yml.backup-*` obok pliku konfiguracji, od najnowszej do najstarszej."""
    path = Path(path)
    backups = [item for item in path.parent.glob(f"{path.name}{BACKUP_SUFFIX}*") if item.is_file()]
    return sorted(backups, key=backup_key, reverse=True)


def newest_backup(path):
    """Najnowsza kopia `config.yml.backup-*` obok pliku konfiguracji (None, gdy nie ma żadnej)."""
    backups = backups_in_order(path)
    return backups[0] if backups else None


def config_problem(text):
    """Opis problemu z treścią konfiguracji (None, gdy treść jest poprawna).

    Pusta treść, błąd parsera YAML i uszkodzona struktura to trzy różne powody, dla których
    Blocky nie wstaje — rozróżniamy je w komunikacie dla operatora. Braku sekcji `ports`
    albo `blocking.loading` NIE jest problemem: oficjalny schemat Blocky nie wymaga żadnej
    sekcji (`ports.dns` ma wartość domyślną 53), więc taki plik jest poprawny — brak sekcji
    zgłaszamy jako ostrzeżenie (patrz `missing_sections`), a nie odtwarzamy z kopii.
    """
    if not text.strip():
        return "plik jest pusty"
    try:
        document = yaml.load(text, Loader=UniqueLoader)
    except (yaml.YAMLError, ValueError, RecursionError) as error:
        # Rekurencyjny alias YAML (`x: &x [*x]`) wywołuje w parserze nieskończoną rekurencję.
        return f"nie udało się odczytać konfiguracji ({type(error).__name__})"
    if not isinstance(document, dict):
        return "konfiguracja nie jest mapą YAML"
    if _has_cycle(document):
        return "nie udało się odczytać konfiguracji (rekurencyjny alias YAML)"
    ports = document.get("ports")
    if ports is not None and not isinstance(ports, dict):
        return "ports musi być mapą YAML"
    blocking = document.get("blocking")
    if blocking is not None and not isinstance(blocking, dict):
        return "blocking musi być mapą YAML"
    loading = blocking.get("loading") if isinstance(blocking, dict) else None
    if loading is not None and not isinstance(loading, dict):
        return "blocking.loading musi być mapą YAML"
    return None


def missing_sections(text):
    """Sekcje, których brak nie psuje pliku (lista nazw).

    Schemat Blocky nie wymaga żadnej sekcji, więc brak `ports` albo `blocking.loading`
    oznacza wartości domyślne. Nadpisanie pliku treścią kopii skasowałoby ustawienia
    świadomie usunięte przez operatora, więc taki stan to ostrzeżenie, nie powód do odtworzenia.
    """
    try:
        document = yaml.load(text, Loader=UniqueLoader)
    except (yaml.YAMLError, ValueError, RecursionError):
        return []
    if not isinstance(document, dict) or _has_cycle(document):
        return []
    blocking = document.get("blocking")
    if blocking is not None and not isinstance(blocking, dict):
        return []
    missing = []
    if "ports" not in document:
        missing.append("ports")
    if not isinstance(blocking, dict) or "loading" not in blocking:
        missing.append("blocking.loading")
    return missing


def split_dsn(target):
    """(użytkownik, hasło, reszta) z DSN-u `użytkownik:hasło@tcp(host:port)/baza`; None, gdy inny format.

    Ostatnie `@` przed ostatnim `/` rozdziela hasło od reszty DSN-u, więc hasło z własnym `@`
    zostaje w całości, a `@` w nazwie bazy nie jest separatorem. Formę URL
    (`schemat://użytkownik:hasło@host:port/baza`) czytamy tak samo jak `restore.sh`.
    """
    if not isinstance(target, str):
        return None
    slash = target.rfind('/')
    at = target.rfind('@', 0, slash if slash > 0 else len(target))
    # Forma URL ma dwukropek w schemacie: separator hasła szukamy dopiero za `://`,
    # tak jak robi to restore.sh. Bez tego `postgres://u:hasło@h/baza` dawało użytkownika
    # `postgres` i hasło `//u:hasło`, a przepisanie hasła gubiło użytkownika.
    scheme_at = target.find('://')
    colon_at = target.find(':')
    start = scheme_at + 3 if scheme_at >= 0 and scheme_at <= colon_at else 0
    colon = target.find(':', start)
    if at < 0 or colon < 0 or colon > at:
        return None
    return target[:colon], target[colon + 1:at], target[at + 1:]


def dsn_target(content):
    """Target z `queryLog.target` (None, gdy plik nie ma takiej sekcji albo nie da się go sparsować)."""
    try:
        document = yaml.load(content, Loader=UniqueLoader)
    except (yaml.YAMLError, ValueError, RecursionError):
        return None
    if not isinstance(document, dict):
        return None
    query_log = document.get('queryLog')
    if not isinstance(query_log, dict):
        return None
    target = query_log.get('target')
    return target if isinstance(target, str) else None


def restore_dsn_password(content, password):
    """Treść z DSN-em `queryLog.target` przepisanym na hasło z mariadb.env.

    Zwraca (treść, czy_zmieniono). Gdy hasła są już te same, treść wraca bez zmian.
    Hasła nigdzie nie wypisujemy.
    """
    target = dsn_target(content)
    parts = split_dsn(target)
    if parts is None or parts[1] == password:
        return content, False
    user, _, rest = parts
    new_target = f"{user}:{password}@{rest}"
    # Podmiana w tekście zachowuje komentarze operatora; gdy treść nie zawiera DSN-u
    # dosłownie, przepisujemy plik przez YAML.
    if target in content:
        return content.replace(target, new_target), True
    document = yaml.load(content, Loader=UniqueLoader)
    document['queryLog']['target'] = new_target
    return dump_config(document), True


def db_password(config_path):
    """Hasło bazy z mariadb.env obok konfiguracji (None, gdy pliku nie ma albo hasło jest złe)."""
    env_path = Path(config_path).parent / 'monitoring' / 'mariadb.env'
    try:
        return validated_password(env_path)
    except (OSError, ValueError):
        return None


def keep_pre_recover(path, content):
    """Kopia treści zastępowanej przy odtworzeniu: `config.yml.pre-recover-<znacznik>`.

    Kopia niesie DSN z hasłem bazy, więc powstaje od razu jako 0600.
    """
    path = Path(path)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    copy = path.with_name(f"{path.name}{PRE_RECOVER_SUFFIX}{stamp}")
    descriptor = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(copy, 0o600)
    return copy


def recover_config(path, read_only=False):
    """Naprawia config.yml po nieudanym zapisie: pusty albo nie do odczytania plik.

    Zapis idzie w miejscu, bo kontener montuje plik po inode: śmierć procesu (SIGKILL, utrata
    zasilania) w trakcie zapisu zostawia plik pusty albo ucięty, a Blocky wtedy nie wstaje.
    Kopie `config.yml.backup-*` powstają przed każdą zmianą treści, więc najnowsza z nich to
    ostatnia znana dobra treść. Gdy najnowsza kopia jest uszkodzona, szukamy starszej
    poprawnej — inaczej odzysk blokowałby aktualizację mimo działającej kopii.

    Przywracana treść niesie DSN z hasłem sprzed zmiany, więc hasło przepisujemy z mariadb.env.
    Treść, którą zastępujemy, zachowujemy w `config.yml.pre-recover-<znacznik>`.

    W trybie tylko do odczytu niczego nie przywracamy — raportujemy tylko problem. Zwraca
    ścieżkę przywróconej kopii albo None (plik poprawny, brak kopii albo tryb odczytu).
    """
    path = Path(path)
    if not path.exists():
        return None
    text = path.read_text()
    problem = config_problem(text)
    if problem is None:
        # Brak sekcji to nie uszkodzenie: Blocky użyje wartości domyślnych, więc pliku nie
        # nadpisujemy i aktualizacji nie odmawiamy — ostrzegamy tylko operatora.
        for name in missing_sections(text):
            _warn(f"{path}: plik nie ma sekcji {name}; Blocky użyje wartości domyślnych")
        return None
    backups = backups_in_order(path)
    if read_only:
        _warn(f"{path}: {problem}"
              + (f"; kopia {backups[0]} pozwoliłaby go przywrócić" if backups
                 else "; brak kopii do przywrócenia"))
        return None
    if not backups:
        raise ValueError(f"{path}: {problem}; brak kopii {path.name}{BACKUP_SUFFIX}* "
                         "do przywrócenia — przywróć konfigurację ręcznie")
    broken = []
    for backup in backups:
        content = backup.read_text()
        issue = config_problem(content)
        if issue is None:
            break
        broken.append((backup, issue))
    else:
        details = "; ".join(f"{item.name} ({issue})" for item, issue in broken)
        raise ValueError(f"{path}: {problem}; kopia {broken[0][0]} też jest uszkodzona — "
                         f"żadna z {len(broken)} kopii nie nadaje się do przywrócenia "
                         f"({details}); przywróć konfigurację ręcznie")
    password = db_password(path)
    rewritten = False
    if password is None:
        if split_dsn(dsn_target(content)) is not None:
            _warn(f"{path}: nie znalazłem hasła bazy w mariadb.env — hasła w DSN nie przepisuję")
    else:
        content, rewritten = restore_dsn_password(content, password)
    # Zastępowaną treść zachowujemy przed zapisem: bez tej kopii odzysk nie miałby skąd wrócić.
    pre_recover = keep_pre_recover(path, text)
    # Zapis w miejscu: kontener montuje config.yml po inode, podmiana zerwałaby montowanie.
    write_in_place(path, content)
    _warn(f"{path}: {problem} — przywrócono kopię: {backup}"
          + (" (hasło w DSN przepisane z mariadb.env)" if rewritten else "")
          + f"; zastąpiona treść: {pre_recover}")
    return backup


def _warn(message):
    print(f"Ostrzeżenie: {message}", file=sys.stderr, flush=True)


def listener_hosts(value):
    """Adresy nasłuchu wpisu `ports.*`; pusty adres to wszystkie interfejsy."""
    hosts = []
    for item in (value if isinstance(value, list) else [value]):
        text = str(item).strip()
        if not re.fullmatch(r"(?:\[[^\]]+\]|[^:]*):(\d+)", text):
            hosts.append("")
            continue
        hosts.append(text.rsplit(":", 1)[0].strip("[]"))
    return hosts


def loopback_only(hosts):
    return bool(hosts) and all(host in ("127.0.0.1", "::1", "localhost") for host in hosts)


def configure(path, password, blocky_version=None, bind_api_local=False):
    original = path.read_text()
    config = load_config(original)
    ports = section(config, "ports")
    dns_ports = ports_of(ports.get("dns"))
    http_ports = ports_of(ports.get("http"))
    if not dns_ports or set(dns_ports) != {53} or not http_ports or set(http_ports) != {4000}:
        raise ValueError("Instalator wymaga ports.dns: 53 i ports.http: 4000")
    if loopback_only(listener_hosts(ports.get("dns"))):
        _warn("ports.dns nasłuchuje wyłącznie na loopbacku — hosty w LAN nie skorzystają z Blocky")
    if not loopback_only(listener_hosts(ports.get("http"))):
        _warn("ports.http (REST API, metryki i DoH) jest dostępny spoza loopbacku, a API nie ma "
              "uwierzytelniania — rozważ --bind-api-local")
    before = load_config(original)
    config["prometheus"] = section(config, "prometheus")
    config["prometheus"].update(enable=True, path="/metrics")
    blocking = section(config, "blocking")
    loading = section(blocking, "loading")
    downloads = section(loading, "downloads")
    downloads["cachePath"] = "/app/cache/lists"
    loading["downloads"] = downloads
    if loading.get("strategy") not in (None, LOADING_STRATEGY):
        _warn(f"blocking.loading.strategy={loading['strategy']} zostaje zastąpione przez "
              f"{LOADING_STRATEGY}: failOnError zatrzymuje DNS, gdy grupa list jest pusta")
    loading["strategy"] = LOADING_STRATEGY
    blocking["loading"] = loading
    config["blocking"] = blocking
    version = parse_version(blocky_version)
    if version is not None and version >= PPROF_MIN_VERSION:
        config["pprof"] = section(config, "pprof")
        if config["pprof"].get("enable") is True:
            _warn("pprof.enable=true zostaje wyłączone: profiler Go pod /debug byłby widoczny w LAN")
        config["pprof"]["enable"] = False
    # Existing installations keep their current listener unless the operator asks
    # for the change: binding the API to loopback removes LAN access to it.
    if bind_api_local:
        ports["http"] = API_LOCALHOST
    config["ports"] = ports
    query_log = section(config, "queryLog")
    query_log.update(
        type="mysql",
        target=f"blocky:{password}@tcp(127.0.0.1:3307)/blocky?charset=utf8mb4&parseTime=True&loc=UTC&timeout=15s",
    )
    for key, value in QUERY_LOG_DEFAULTS.items():
        query_log.setdefault(key, value)
    config["queryLog"] = query_log
    try:
        unchanged = config == before
    except RecursionError:
        # Porównanie głęboko zagnieżdżonej struktury może wyczerpać stos: wtedy treść
        # uznajemy za zmienioną i zapisujemy ją znowu (zapis jest bezpieczny).
        unchanged = False
    if unchanged:
        return None
    return write_with_backup(path, original, config)


def disable_pprof(path, validate=None):
    """Ustaw `pprof.enable: false` w istniejącej konfiguracji; zwraca kopię albo None.

    Wąska zmiana dla aktualizatora obrazów: nie rusza strategii ładowania list, `queryLog` ani
    powiązania API, więc świadome ustawienia operatora zostają. `validate` dostaje ścieżkę pliku
    i ma rzucić wyjątkiem, gdy nowa treść jest niepoprawna — wtedy poprzednia treść wraca na
    swoje miejsce, a kopia jest usuwana.
    """
    original = path.read_text()
    config = load_config(original)
    pprof = config.get("pprof")
    if isinstance(pprof, dict) and pprof.get("enable") is False:
        return None
    if pprof is not None and not isinstance(pprof, dict):
        raise ValueError("pprof musi być mapą YAML")
    config["pprof"] = {"enable": False}
    backup = write_with_backup(path, original, config)
    if validate is not None:
        try:
            validate(path)
        except BaseException:
            write_in_place(path, original)
            backup.unlink(missing_ok=True)
            raise
    return backup


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["credentials", "config"])
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--require-root", action="store_true",
                        help="Wymagaj opcji hasła root w mariadb.env (niezależnie od stanu bazy)")
    parser.add_argument("--db-state", choices=DB_STATES,
                        help="Stan katalogu danych MariaDB: fresh (pusty — baza inicjalizuje się "
                             "od zera i wymaga opcji hasła root), initialised (dane już są, więc "
                             "opcje root są ignorowane) albo unknown (nie da się stwierdzić)")
    parser.add_argument("--blocky-version",
                        help="Wersja obrazu Blocky, który będzie używał tej konfiguracji")
    parser.add_argument("--bind-api-local", action="store_true",
                        help="Zwiąż API HTTP Blocky z 127.0.0.1 (domyślnie zachowujemy obecne ustawienie)")
    args = parser.parse_args()
    if args.mode == "config" and args.config is None:
        parser.error("tryb config wymaga --config")
    try:
        password = credentials(args.directory, args.require_root, args.db_state)
        if args.mode == "config":
            backup = configure(args.config, password, args.blocky_version, args.bind_api_local)
            print(backup or "")
    except (OSError, ValueError, TypeError, RecursionError, yaml.YAMLError) as error:
        # YAML parser errors may contain a DSN/password; do not print their excerpts.
        print("Błąd przygotowania konfiguracji: " + (str(error) if isinstance(error, ValueError)
              and not isinstance(error, yaml.YAMLError) else type(error).__name__), file=sys.stderr)
        sys.exit(1)
