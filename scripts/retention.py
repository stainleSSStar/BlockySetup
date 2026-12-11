#!/usr/bin/env python3
"""Prune old BlockySetup backups and retired containers, keeping the newest entries.

Backups live on the same disk as the data they protect, so an unbounded history
eventually fills the filesystem — which is exactly the kind of failure that stops
everything after a power cut. Only entries created by BlockySetup are touched:
timestamped backup directories, stopped `NAZWA-before-DATA` containers, and — on request — the
`config.yml.backup-*` copies, the `*.pre-restore-*` and `config.yml.pre-recover-*` password copies
and the `pre-restore-*` safety dumps that never match `STAMP`.
"""
import argparse
import fcntl
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

STAMP = re.compile(r"^\d{8}T\d{6,18}Z$")
# Klucz sortowania przyjmuje znacznik z literą Z i bez niej: nazwy katalogów kopii kończą się
# na Z, a grupa w RETIRED migrate.py jej nie obejmuje.
STAMP_KEY = re.compile(r"^(\d{8})T(\d{6})(\d{0,12})Z?$")
RETIRED = re.compile(r"^(blocky|blocky-db|blocky-prometheus|blocky-grafana)-before-(\d{8}T\d{6,18}Z)$")
# Ta sama blokada, którą trzyma update.py: sprzątanie nie może kasować kopii w trakcie zapisu.
LOCK_PATH = "/run/blockysetup-update.lock"
# Kopie konfiguracji i katalogi bezpieczeństwa nie mają wzorca STAMP, więc `prune_directories`
# ich nie widzi: rosły bez końca. Sortujemy je po znaczniku z nazwy.
CONFIG_BACKUP = re.compile(r"^config\.yml\.backup-(\d{8}T\d{6,18}Z)$")
SAFETY_DIR = re.compile(r"^pre-(?:restore|migrate)-(\d{8}T\d{6,18}Z)$")
# restore.sh zostawia obok konfiguracji jej własną kopię (`config.yml.pre-restore-*`) i obok
# mariadb.env kopię tego pliku (`mariadb.env.pre-restore-*`). Obie zawierają hasło bazy, a
# żaden dotychczasowy wzorzec ich nie obejmował, więc rosły bez limitu.
CONFIG_RESTORE_COPY = re.compile(r"^(?:config\.yml|mariadb\.env)\.pre-restore-(\d{8}T\d{6,18}Z)$")
# `configure.recover_config` zachowuje treść zastępowaną przy odtworzeniu jako
# `config.yml.pre-recover-<znacznik>` (też niesie DSN z hasłem). Leży obok `config.yml`,
# więc obejmuje ją reguła kopii konfiguracji — bez tego znikałaby dopiero ręcznie.
CONFIG_RECOVER_COPY = re.compile(r"^config\.yml\.pre-recover-(\d{8}T\d{6,18}Z)$")
# install.sh odkłada kopię monitoringu jako katalog `monitoring.pre-install-*` w katalogu
# instalacji — obejmuje go reguła kopii konfiguracji (`--config-backups`), bo leży obok
# `config.yml`, a nie w katalogu kopii bezpieczeństwa.
MONITORING_BACKUP = re.compile(r"^monitoring\.pre-install-(\d{8}T\d{6,18}Z)$")


def stamp_key(stamp):
    """Chronological sort key of a UTC stamp.

    The time part is 6-18 digits wide: `20260101T000000Z` and `20260101T000000123456Z` are the
    same second with and without a fraction. Comparing every digit as one number ranks the
    longer stamp higher regardless of the date, so `20260101T000000000000Z` would sort after
    `20260102T000000Z` and the retention would drop the newer entry. Padding the fraction to a
    fixed width keeps the order chronological.
    """
    match = STAMP_KEY.match(stamp or '')
    if not match:
        return (-1, -1, -1)
    date, time, fraction = match.groups()
    return (int(date), int(time), int(fraction.ljust(12, '0')))


def acquire_lock(path=LOCK_PATH):
    """Return an exclusive lock handle, or None when another update holds it."""
    try:
        handle = open(path, "w")
    except OSError:
        return None
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def prune_directories(root, keep, dry_run=False):
    """Remove all but the `keep` newest timestamped directories below `root`."""
    root = Path(root)
    if not root.is_dir():
        return []
    entries = sorted((path for path in root.iterdir()
                      if path.is_dir() and not path.is_symlink() and STAMP.match(path.name)),
                     key=lambda path: stamp_key(path.name), reverse=True)
    removed = []
    for path in entries[keep:]:
        if not dry_run:
            shutil.rmtree(path)
        removed.append(str(path))
    return removed


def list_retired():
    """Return {service: [(stamp, name)]} for stopped retired containers."""
    output = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}"],
                            check=True, capture_output=True, text=True).stdout
    grouped = {}
    for line in output.splitlines():
        name, _, state = line.partition("\t")
        match = RETIRED.match(name)
        if match and state != "running":
            grouped.setdefault(match.group(1), []).append((match.group(2), name))
    return grouped


def prune_named(root, pattern, keep, dry_run=False):
    """Usuń wszystkie poza `keep` najnowszymi wpisami `root`, których nazwa pasuje do wzorca.

    Obejmuje pliki `config.yml.backup-*` (zawierają DSN z hasłem bazy) oraz katalogi
    `pre-restore-*` i `pre-migrate-*` ze zrzutem bezpieczeństwa. Bez tej reguły rosły
    w nieskończoność.

    `pattern` może być jednym wzorcem albo krotką wzorców — wtedy wszystkie pasujące
    wpisy liczą się razem i jeden limit `keep` obowiązuje cały katalog.
    """
    root = Path(root)
    if not root.is_dir():
        return []
    patterns = pattern if isinstance(pattern, (tuple, list)) else (pattern,)
    entries = []
    for path in root.iterdir():
        for single in patterns:
            match = single.match(path.name)
            if match and not path.is_symlink():
                entries.append((stamp_key(match.group(1)), path))
                break
    entries.sort(key=lambda item: item[0], reverse=True)
    removed = []
    for _, path in entries[keep:]:
        if not dry_run:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        removed.append(str(path))
    return removed


def prune_containers(keep, dry_run=False):
    """Remove all but the `keep` newest stopped retired containers of each service.

    Kontener może zostać uruchomiony między listowaniem a usunięciem; `docker rm` bez `-f` słusznie
    wtedy odmawia, ale błąd nie może przerywać całego sprzątania — pomijamy tylko ten wpis.
    """
    removed = []
    for service, entries in sorted(list_retired().items()):
        for _, name in sorted(entries, key=lambda item: stamp_key(item[0]), reverse=True)[keep:]:
            if dry_run:
                removed.append(name)
                continue
            try:
                subprocess.run(["docker", "rm", name], check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError:
                print(f"Nie usunięto kontenera {name} (prawdopodobnie został uruchomiony).",
                      file=sys.stderr)
                continue
            removed.append(name)
    return removed


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--backups", type=Path, action="append", default=[],
                        help="Katalog z kopiami (można podać kilka)")
    parser.add_argument("--keep-backups", type=int, default=5)
    parser.add_argument("--containers", action="store_true",
                        help="Usuń stare zatrzymane kontenery NAZWA-before-DATA")
    parser.add_argument("--keep-containers", type=int, default=3)
    parser.add_argument("--config-backups", type=Path,
                        help="Katalog z kopiami config.yml.backup-* (np. /opt/blocky)")
    parser.add_argument("--keep-config-backups", type=int, default=5)
    parser.add_argument("--safety-dirs", type=Path,
                        help="Katalog z katalogami pre-restore-* i pre-migrate-* (np. /opt/blocky-backups)")
    parser.add_argument("--keep-safety", type=int, default=3)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if min(args.keep_backups, args.keep_containers, args.keep_config_backups, args.keep_safety) < 1:
        raise ValueError("Liczba zachowywanych kopii musi być dodatnia")
    lock = None
    if not args.dry_run:
        # Uchwyt musi zostać w zmiennej: flock jest zwalniany razem z zamknięciem fd, więc obiekt
        # tymczasowy z `acquire_lock() is None` oddawałby blokadę przed rozpoczęciem sprzątania.
        lock = acquire_lock()
        if lock is None:
            print("Inna aktualizacja BlockySetup działa albo brak dostępu do blokady; pomijam sprzątanie.",
                  file=sys.stderr)
            return 1
    try:
        report = {"backups": {}, "containers": []}
        for root in args.backups:
            report["backups"][str(root)] = prune_directories(root, args.keep_backups, args.dry_run)
        if args.containers:
            report["containers"] = prune_containers(args.keep_containers, args.dry_run)
        if args.config_backups is not None:
            # Reguła kopii konfiguracji obejmuje też pliki z hasłem, które zostawia
            # restore.sh (`*.pre-restore-*`), treść zastąpioną przy odtworzeniu
            # (`config.yml.pre-recover-*`) oraz katalog z kopią monitoringu z instalacji.
            report["config_backups"] = prune_named(
                args.config_backups, (CONFIG_BACKUP, CONFIG_RESTORE_COPY, CONFIG_RECOVER_COPY,
                                      MONITORING_BACKUP),
                args.keep_config_backups, args.dry_run)
            # `mariadb.env` leży w podkatalogu `monitoring` obok pliku z hasłem.
            report["config_backups"] += prune_named(Path(args.config_backups) / "monitoring",
                                                    CONFIG_RESTORE_COPY,
                                                    args.keep_config_backups, args.dry_run)
        if args.safety_dirs is not None:
            # Katalog kopii monitoringu (`monitoring.pre-install-*`) leży w katalogu
            # instalacji, a nie w katalogu kopii bezpieczeństwa — sprząta go reguła
            # kopii konfiguracji (`--config-backups`), więc tutaj go nie ruszamy.
            report["safety_dirs"] = prune_named(args.safety_dirs, SAFETY_DIR,
                                                args.keep_safety, args.dry_run)
    finally:
        if lock is not None:
            lock.close()
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Nie udało się posprzątać historii ({type(error).__name__}).", file=sys.stderr)
        sys.exit(1)
