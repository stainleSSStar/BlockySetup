#!/usr/bin/env bash
# Confirm the host clock is synchronised before BlockySetup touches the stack.
# A wrong clock breaks Blocky's DoH upstreams (TLS validation), list downloads and
# Grafana panels: Prometheus stamps samples with the host time, so charts end up empty.
# This script never sets the clock by hand and never restarts a running NTP daemon —
# it only enables systemd-timesyncd when nothing is synchronising time, then waits
# until the kernel reports a synchronised clock.
set -euo pipefail

usage() {
    echo 'Użycie: bash scripts/time-sync.sh [--wait SEKUND]' >&2
}

wait_seconds=60
while [[ $# -gt 0 ]]; do
    case $1 in
        --wait)
            # `shift 2` bez wartości zakończyłoby skrypt kodem 1 zamiast komunikatem użycia.
            [[ $# -ge 2 ]] || { usage; exit 2; }
            wait_seconds=$2
            shift 2
            ;;
        *) usage; exit 2 ;;
    esac
done
[[ $wait_seconds =~ ^[0-9]+$ ]] || { usage; exit 2; }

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

daemon=$(active_daemon || true)
if [[ -z $daemon ]]; then
    # Żadna usługa NTP nie działa: włączamy systemd-timesyncd (domyślna na Raspberry Pi OS
    # i DietPi). Działający chrony/ntpd/ntpsec jest wykrywany wyżej i zostaje bez zmian.
    if ! timedatectl set-ntp true; then
        echo 'timedatectl set-ntp true nie powiodło się — instaluję systemd-timesyncd.' >&2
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
