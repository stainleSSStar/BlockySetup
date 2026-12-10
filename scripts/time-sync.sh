#!/usr/bin/env bash
# Confirm the host clock is synchronised before BlockySetup touches the stack.
# A wrong clock breaks Blocky's DoH upstreams (TLS validation), list downloads and
# Grafana panels: Prometheus stamps samples with the host time, so charts end up empty.
# This script never sets the clock by hand and never restarts a running NTP daemon —
# it only enables systemd-timesyncd when nothing is synchronising time, then waits
# until the kernel reports a synchronised clock.
# `--check` is read-only: it reports the state and changes nothing, so preview and
# `--check` modes of the entry points can call it without touching the host.
set -euo pipefail

usage() {
    echo 'Użycie: bash scripts/time-sync.sh [--wait SEKUND] [--check]' >&2
}

wait_seconds=60
wait_given=false
read_only=false
while [[ $# -gt 0 ]]; do
    case $1 in
        --wait)
            # `shift 2` bez wartości zakończyłoby skrypt kodem 1 zamiast komunikatem użycia.
            [[ $# -ge 2 ]] || { usage; exit 2; }
            wait_seconds=$2
            wait_given=true
            shift 2
            ;;
        --check)
            read_only=true
            shift
            ;;
        *) usage; exit 2 ;;
    esac
done
[[ $wait_seconds =~ ^[0-9]+$ ]] || { usage; exit 2; }
if $read_only && $wait_given; then
    echo 'Tryb --check tylko raportuje stan: nie łącz go z --wait.' >&2
    usage
    exit 2
fi

if [[ ${BLOCKYSETUP_SKIP_TIME_CHECK:-} == 1 ]]; then
    echo 'Pominięto kontrolę czasu (BLOCKYSETUP_SKIP_TIME_CHECK=1). Zegar hosta może być błędny.' >&2
    exit 0
fi

if ! command -v timedatectl >/dev/null; then
    echo 'Brak timedatectl: nie można potwierdzić synchronizacji zegara hosta.' >&2
    echo 'Sprawdź zegar (date -u) albo pomiń kontrolę: BLOCKYSETUP_SKIP_TIME_CHECK=1.' >&2
    exit 1
fi

synced() {
    local state
    state=$(timedatectl show -p NTPSynchronized --value 2>/dev/null || true)
    if [[ -z $state ]]; then
        # Starsze systemd nie zna --value: czytamy pełną linię.
        state=$(timedatectl show -p NTPSynchronized 2>/dev/null || true)
        state=${state#NTPSynchronized=}
    fi
    [[ $state == yes ]]
}

active_daemon() {
    local unit
    for unit in chrony chronyd ntp ntpsec systemd-timesyncd; do
        if systemctl is-active --quiet "$unit" 2>/dev/null; then
            printf '%s\n' "$unit"
            return 0
        fi
    done
    return 1
}

report() {
    echo "Zegar hosta zsynchronizowany ($(date -u '+%Y-%m-%d %H:%M:%S UTC'), usługa: $1)."
}

if synced; then
    report "$(active_daemon || echo 'nieznana')"
    exit 0
fi

if $read_only; then
    # Tryb tylko do odczytu: nie włączamy usługi, nie instalujemy pakietu i nie czekamy.
    echo 'Zegar hosta nie jest zsynchronizowany (tryb --check: nic nie zmieniono).' >&2
    timedatectl timesync-status >&2 2>/dev/null || timedatectl status >&2 || true
    exit 1
fi

daemon=$(active_daemon || true)
if [[ -z $daemon ]]; then
    # Żadna usługa NTP nie działa: włączamy systemd-timesyncd (domyślna na Raspberry Pi OS
    # i DietPi). Działający chrony/ntpd/ntpsec jest wykrywany wyżej i zostaje bez zmian.
    if ! timedatectl set-ntp true; then
        echo 'timedatectl set-ntp true nie powiodło się — instaluję systemd-timesyncd.' >&2
        # Bez świeżych list APT świeży system kończy się „Unable to locate package”.
        apt-get update || echo 'apt-get update nie powiodło się (błędny zegar albo brak sieci) — próbuję instalację mimo to.' >&2
        if ! apt-get install -y --no-install-recommends systemd-timesyncd; then
            echo 'Nie udało się zainstalować systemd-timesyncd (brak sieci, przestarzałe listy pakietów albo błędny zegar, przy którym APT odmawia).' >&2
            echo 'Zsynchronizuj zegar ręcznie i uruchom skrypt ponownie.' >&2
            exit 1
        fi
        if ! timedatectl set-ntp true; then
            echo 'systemd-timesyncd zainstalowany, ale timedatectl set-ntp true nadal się nie powiodło.' >&2
            exit 1
        fi
    fi
    daemon=systemd-timesyncd
fi

# Czekamy na synchronizację; zegara nie przestawiamy ręcznie.
if [[ $wait_seconds -gt 0 ]]; then
    attempts=$(( wait_seconds / 2 ))
    (( attempts > 0 )) || attempts=1
    for ((attempt=0; attempt<attempts; attempt++)); do
        if synced; then
            report "$daemon"
            exit 0
        fi
        sleep 2
    done
fi
if synced; then
    report "$daemon"
    exit 0
fi

echo "Zegar hosta nie został zsynchronizowany w ciągu ${wait_seconds}s (usługa: $daemon)." >&2
timedatectl timesync-status >&2 2>/dev/null || timedatectl status >&2 || true
echo "Sprawdź: timedatectl status, systemctl status $daemon oraz łączność z serwerem NTP (UDP 123)." >&2
echo 'Aby pominąć kontrolę: BLOCKYSETUP_SKIP_TIME_CHECK=1.' >&2
exit 1
