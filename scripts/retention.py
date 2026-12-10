#!/usr/bin/env python3
"""Prune old BlockySetup backups and retired containers, keeping the newest entries.

Backups live on the same disk as the data they protect, so an unbounded history
eventually fills the filesystem — which is exactly the kind of failure that stops
everything after a power cut. Only entries created by BlockySetup are touched:
timestamped backup directories and stopped `NAZWA-before-DATA` containers.
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

STAMP = re.compile(r"^\d{8}T\d{6,18}Z$")
RETIRED = re.compile(r"^(blocky|blocky-db|blocky-prometheus|blocky-grafana)-before-(\d{8}T\d{6,18}Z)$")


def prune_directories(root, keep, dry_run=False):
    """Remove all but the `keep` newest timestamped directories below `root`."""
    root = Path(root)
    if not root.is_dir():
        return []
    entries = sorted((path for path in root.iterdir()
                      if path.is_dir() and not path.is_symlink() and STAMP.match(path.name)),
                     key=lambda path: path.name, reverse=True)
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


def prune_containers(keep, dry_run=False):
    """Remove all but the `keep` newest stopped retired containers of each service."""
    removed = []
    for service, entries in sorted(list_retired().items()):
        for _, name in sorted(entries, reverse=True)[keep:]:
            if not dry_run:
                subprocess.run(["docker", "rm", name], check=True, capture_output=True, text=True)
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
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.keep_backups < 1 or args.keep_containers < 1:
        raise ValueError("Liczba zachowywanych kopii musi być dodatnia")
    report = {"backups": {}, "containers": []}
    for root in args.backups:
        report["backups"][str(root)] = prune_directories(root, args.keep_backups, args.dry_run)
    if args.containers:
        report["containers"] = prune_containers(args.keep_containers, args.dry_run)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Nie udało się posprzątać historii ({type(error).__name__}).", file=sys.stderr)
        sys.exit(1)
