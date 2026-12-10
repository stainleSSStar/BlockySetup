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
    echo 'Użycie: bash scripts/time-sync.sh [--wait SEKUND] [--check | --ensure-deps]' >&2
}

wait_seconds=60
wait_given=false
read_only=false
ensure_deps=false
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
        --ensure-deps)
            ensure_deps=true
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
if $read_only && $ensure_deps; then
    echo 'Tryb --check tylko raportuje stan: nie łącz go z --ensure-deps (instalacja pakietów).' >&2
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
    # openntpd jest tutaj celowo: jego usługa pilnuje zegara tak samo jak pozostałe,
    # choć systemd nie wie o niej nic (patrz openntpd_active).
    for unit in chrony chronyd ntp ntpsec systemd-timesyncd openntpd; do
        if systemctl is-active --quiet "$unit" 2>/dev/null; then
            printf '%s\n' "$unit"
            return 0
        fi
    done
    return 1
}

# openntpd nie raportuje stanu synchronizacji do systemd-timedated: `NTPSynchronized`
# zostaje `no`, choć demon pilnuje zegara. Nie ma wtedy niczego lepszego niż stan
# jednostki demona — to jedyne potwierdzenie, jakie da się zdobyć bez rozmowy z NTP.
openntpd_active() {
    systemctl is-active --quiet openntpd 2>/dev/null
}

# Zegar jest potwierdzony jako zsynchronizowany, gdy potwierdza go systemd
# (`NTPSynchronized=yes`), a przy openntpd — którego systemd nie zna — sama aktywna
# jednostka demona.
clock_synced() {
    if synced; then
        return 0
    fi
    openntpd_active
}

# Demony czasu w Debianie wykluczają się nawzajem: systemd-timesyncd, chrony, ntpsec i ntp
# dostarczają `time-daemon` i jednocześnie są z nim sprzeczne, więc instalacja jednego usuwa
# drugi. Zatrzymana usługa nie znaczy „nie zainstalowana" — dlatego sprawdzamy pakiety, zanim
# cokolwiek doinstalujemy.
#
# `dpkg -s` zwraca 0 także dla pakietu w stanie „deinstall ok config-files": taki pakiet ma
# już tylko pliki konfiguracyjne, a żadnego demona. Stan paczki czytamy więc z bazy dpkg i
# akceptujemy wyłącznie `installed`.
package_installed() {
    local package=$1 status line=''
    if command -v dpkg-query >/dev/null 2>&1; then
        status=$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null) || return 1
        if [[ $status == installed ]]; then
            return 0
        fi
        return 1
    fi
    # Brak dpkg-query: czytamy pole `Status:` z `dpkg -s` (stan `install ok installed`).
    status=$(dpkg -s "$package" 2>/dev/null) || return 1
    while IFS= read -r row; do
        case $row in
            Status:*) line=$row; break ;;
        esac
    done <<< "$status"
    if [[ $line =~ ^Status:\ .*\ ok\ installed$ ]]; then
        return 0
    fi
    return 1
}

installed_daemon() {
    local package
    for package in chrony ntpsec ntp openntpd; do
        if package_installed "$package"; then
            printf '%s\n' "$package"
            return 0
        fi
    done
    return 1
}

install_timesyncd() {
    local other
    if other=$(installed_daemon); then
        echo "Zainstalowany jest pakiet $other, ale jego usługa nie działa." >&2
        echo 'Nie instaluję systemd-timesyncd: pakiety demonów czasu wykluczają się nawzajem' >&2
        echo "(Provides/Conflicts: time-daemon), więc APT usunąłby $other." >&2
        echo "Uruchom tamtą usługę albo świadomie usuń pakiet $other i uruchom skrypt ponownie." >&2
        return 1
    fi
    if ! package_installed systemd-timesyncd; then
        echo 'Brak pakietu systemd-timesyncd: instaluję.' >&2
        apt_install systemd-timesyncd || {
            echo 'Nie udało się zainstalować pakietu systemd-timesyncd — zegar nie będzie pilnowany po restarcie.' >&2
            return 1
        }
    fi
    return 0
}

report() {
    local daemon=$1
    if [[ $daemon == openntpd ]] && ! synced; then
        # Jedynym potwierdzeniem jest stan jednostki — mówimy o tym wprost, żeby nie
        # obiecywać synchronizacji, której systemd nie potwierdził.
        echo 'Zegar pilnowany przez openntpd, ale systemd nie potwierdza synchronizacji (NTPSynchronized=no).'
        echo "Stan zegara: $(date -u '+%Y-%m-%d %H:%M:%S UTC')."
        # Stan jednostki to jedyne potwierdzenie, jakie mamy — synchronizacja jest
        # niesprawdzona, więc mówimy to wprost i podajemy sposób sprawdzenia.
        echo 'UWAGA: stan synchronizacji jest NIEZWERYFIKOWANY — openntpd nie raportuje go do systemd.' >&2
        echo 'Sprawdź sam: timedatectl timesync-status, ntpq -p (serwery NTP) albo journalctl -u openntpd.' >&2
        return 0
    fi
    echo "Zegar hosta zsynchronizowany ($(date -u '+%Y-%m-%d %H:%M:%S UTC'), usługa: ${daemon:-nieznana})."
}

# Instalacja pakietów zegara: `apt-get update` wykonujemy raz na cały przebieg, bo na świeżym
# systemie puste listy kończą się „Unable to locate package”.
apt_updated=false

apt_refresh() {
    if $apt_updated; then
        return 0
    fi
    # Flaga oznacza naprawdę wykonane `apt-get update`. Nieudana próba nie może zostać
    # zapamiętana jako sukces, bo następna instalacja poszłaby po pustych listach APT.
    if apt-get update; then
        apt_updated=true
        return 0
    fi
    echo 'apt-get update nie powiodło się (błędny zegar albo brak sieci) — próbuję instalację mimo to.' >&2
    return 0
}

apt_install() {
    local package=$1
    apt_refresh
    # --no-remove: instalacja pakietu zegara nie może po cichu usunąć innego demona czasu.
    if ! apt-get install -y --no-install-recommends --no-remove "$package"; then
        echo "Nie udało się zainstalować pakietu $package (brak uprawnień roota, brak sieci, przestarzałe listy pakietów albo błędny zegar, przy którym APT odmawia)." >&2
        return 1
    fi
}

# Zegar hosta zależy od dwóch pakietów, których minimalna instalacja Debiana nie ma: dbus
# (bez szyny systemowej timedatectl nie rozmawia z systemd-timedated) oraz systemd-timesyncd
# (bez niego `timedatectl set-ntp true` się nie powiedzie). `--ensure-deps` doinstalowuje je
# i włącza pilnowanie zegara także wtedy, gdy zegar jest już zsynchronizowany, ale nic go nie
# pilnuje — inaczej po restarcie albo zaniku prądu znów się rozjedzie.
ensured_daemon=''

ensure_dependencies() {
    if ! systemctl is-active --quiet dbus.service 2>/dev/null; then
        if ! systemctl start dbus.service 2>/dev/null; then
            echo 'Szyna D-Bus nie działa: instaluję pakiet dbus.' >&2
            apt_install dbus || {
                echo 'Bez szyny D-Bus timedatectl nie zadziała — zainstaluj pakiet dbus ręcznie i uruchom skrypt ponownie.' >&2
                exit 1
            }
            systemctl start dbus.service || {
                echo 'Pakiet dbus zainstalowany, ale dbus.service nie wstał.' >&2
                exit 1
            }
        fi
    fi
    # Działającego chrony/ntpd/ntpsec nie dotykamy: dwa demony NTP naraz to przepychanka o zegar.
    if [[ -n $(active_daemon || true) ]]; then
        return 0
    fi
    install_timesyncd || exit 1
    # `timedatectl set-ntp true` uruchamia usługę i utrwala ją na kolejne starty systemu.
    if ! timedatectl set-ntp true; then
        echo 'timedatectl set-ntp true nie powiodło się mimo zainstalowanego systemd-timesyncd.' >&2
        exit 1
    fi
    ensured_daemon=systemd-timesyncd
}

if $ensure_deps; then
    ensure_dependencies
fi

# Który demon pilnuje zegara (albo który właśnie włączamy) — potrzebne do komunikatów.
daemon=$(active_daemon || true)
if [[ -z $daemon && -n $ensured_daemon ]]; then
    # `--ensure-deps` już włączył NTP; powtórne `set-ntp` byłoby bezcelowe.
    daemon=$ensured_daemon
fi

if clock_synced; then
    report "$daemon"
    exit 0
fi

if $read_only; then
    # Tryb tylko do odczytu: nie włączamy usługi, nie instalujemy pakietu i nie czekamy.
    if openntpd_active; then
        echo 'Demon openntpd działa, ale systemd nie potwierdza synchronizacji (NTPSynchronized=no; tryb --check: nic nie zmieniono).' >&2
    else
        echo 'Zegar hosta nie jest zsynchronizowany (tryb --check: nic nie zmieniono).' >&2
    fi
    timedatectl timesync-status >&2 2>/dev/null || timedatectl status >&2 || true
    exit 1
fi

if [[ -z $daemon ]]; then
    # Żadna usługa NTP nie działa: włączamy systemd-timesyncd (domyślna na Raspberry Pi OS
    # i DietPi). Działający chrony/ntpd/ntpsec jest wykrywany wyżej i zostaje bez zmian.
    # Zainstalowany, ale zatrzymany pakiet innego demona czasu wyklucza drugi demon.
    if other=$(installed_daemon); then
        echo "Zainstalowany jest pakiet $other, ale jego usługa nie działa (demon czasu nie jest uruchomiony)." >&2
        echo "Nie włączam drugiego demona czasu: uruchom tamtą usługę albo świadomie usuń pakiet $other." >&2
        exit 1
    fi
    if ! timedatectl set-ntp true; then
        echo 'timedatectl set-ntp true nie powiodło się — instaluję systemd-timesyncd.' >&2
        apt_install systemd-timesyncd || {
            echo 'Zsynchronizuj zegar ręcznie i uruchom skrypt ponownie.' >&2
            exit 1
        }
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
        if clock_synced; then
            report "$daemon"
            exit 0
        fi
        sleep 2
    done
fi
if clock_synced; then
    report "$daemon"
    exit 0
fi

echo "Zegar hosta nie został zsynchronizowany w ciągu ${wait_seconds}s (usługa: $daemon)." >&2
if openntpd_active; then
    echo 'Demon openntpd działa, ale systemd nie potwierdza synchronizacji (NTPSynchronized=no).' >&2
else
    echo "Demon czasu ($daemon) działa, ale synchronizacja nie została potwierdzona." >&2
fi
timedatectl timesync-status >&2 2>/dev/null || timedatectl status >&2 || true
echo "Sprawdź: timedatectl status, systemctl status $daemon oraz łączność z serwerem NTP (UDP 123)." >&2
echo 'Aby pominąć kontrolę: BLOCKYSETUP_SKIP_TIME_CHECK=1.' >&2
exit 1
