#!/usr/bin/env bash
# Upgrade the installed official Docker packages; never run a system-wide upgrade.
set -euo pipefail
export LC_ALL=C
umask 077

case "${1:-}" in
    '') check=false ;;
    --check) check=true ;;
    *) echo 'Użycie: bash update-docker-engine.sh [--check]' >&2; exit 2 ;;
esac
[[ $# -le 1 ]] || { echo 'Użycie: bash update-docker-engine.sh [--check]' >&2; exit 2; }
[[ $EUID -eq 0 ]] || { echo 'Uruchom jako root.' >&2; exit 1; }
for command in apt-get apt-cache dpkg-query dpkg apt-mark docker systemctl flock python3 timeout; do
    command -v "$command" >/dev/null || { echo "Brak programu: $command" >&2; exit 1; }
done
[[ -z ${DOCKER_HOST:-} && -z ${DOCKER_CONTEXT:-} ]] || { echo 'Wymagany lokalny Docker.' >&2; exit 1; }
# Bez nazwy kontekstu `docker context inspect` wypisuje wszystkie konteksty.
endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}' "$(docker context show)")
[[ $endpoint == unix:///var/run/docker.sock ]] || { echo 'Wymagany lokalny /var/run/docker.sock.' >&2; exit 1; }
# Shared with update.sh: do not upgrade the daemon during a stack update.
exec 9>/run/blockysetup-update.lock
flock -n 9 || { echo 'Inna aktualizacja BlockySetup już działa.' >&2; exit 1; }

installed_version() {
    local status
    status=$(dpkg-query -W -f='${db:Status-Status}\t${Version}' "$1" 2>/dev/null) || return 1
    [[ $status == installed$'\t'* ]] || return 1
    printf '%s\n' "${status#*$'\t'}"
}
backup_root=/opt/docker-engine-backups
# Ile najnowszych kopii konfiguracji Engine zostawiamy po udanej aktualizacji.
keep_engine_backups=${BLOCKYSETUP_KEEP_ENGINE_BACKUPS:-5}
[[ $keep_engine_backups =~ ^[1-9][0-9]*$ ]] || { echo "Nieprawidłowa liczba kopii: $keep_engine_backups" >&2; exit 1; }

# Każda udana aktualizacja tworzy nowy katalog kopii, a katalogów przybywało bez limitu.
# Zostawiamy najnowsze N katalogów, których nazwa pasuje do wzorca skryptu (znacznik czasu
# plus PID). Katalogi o innej nazwie — np. ręczne kopie — zostają nietknięte.
prune_engine_backups() {
    local root=$1 keep=$2 entry name line
    local -a dirs=() sorted=()
    shopt -s nullglob
    for entry in "$root"/*; do
        [[ -d $entry ]] || continue
        name=${entry##*/}
        [[ $name =~ ^[0-9]{8}T[0-9]{6}-[0-9]+$ ]] || continue
        dirs+=("$entry")
    done
    shopt -u nullglob
    ((${#dirs[@]} > keep)) || return 0
    # Nazwa zaczyna się od znacznika czasu, więc sortowanie odwrotne daje porządek
    # od nowszych do starszych: zostają pierwsze `keep` katalogi.
    while IFS= read -r line; do
        sorted+=("$line")
    done < <(printf '%s\n' "${dirs[@]}" | sort -r)
    for entry in "${sorted[@]:keep}"; do
        if rm -rf -- "$entry"; then
            echo "Usunięto starą kopię Dockera: $entry"
        else
            echo "Nie udało się usunąć starej kopii Dockera: $entry" >&2
        fi
    done
}
installed_version docker-ce >/dev/null || {
    echo 'Skrypt wymaga Docker CE z oficjalnego repozytorium APT; nie migruje docker.io.' >&2
    exit 1
}
systemctl is-active --quiet docker || { echo 'Docker musi działać przed aktualizacją.' >&2; exit 1; }
docker info >/dev/null

# Kandydata wybieramy wyłącznie z gałęzi i architektury tego systemu: przy mieszanych źródłach
# (np. bookworm i trixie) samo „stable” wskazałoby pakiet z innej gałęzi.
arch=$(dpkg --print-architecture)
[[ $arch =~ ^[a-z0-9]+$ ]] || { echo "Nieoczekiwana architektura z dpkg: $arch" >&2; exit 1; }
codename=''
if [[ -r /etc/os-release ]]; then
    while IFS= read -r line || [[ -n $line ]]; do
        if [[ $line == VERSION_CODENAME=* ]]; then
            codename=${line#VERSION_CODENAME=}
            codename=${codename//\"/}
            codename=${codename//\'/}
        fi
    done < /etc/os-release
fi
[[ $codename =~ ^[a-z0-9]+$ ]] || {
    echo 'Nie udało się ustalić codename systemu z /etc/os-release (VERSION_CODENAME).' >&2
    exit 1
}

# Zegar hosta musi być poprawny, zanim pójdziemy po HTTPS: po zaniku prądu zegar potrafi
# wskazywać czas sprzed resetu, a wtedy walidacja certyfikatów wywraca całą aktualizację.
# Kontrolę robi ten sam skrypt, którego używają install.sh, restore.sh i update.sh.
repo=$(dirname "$(readlink -f "$0")")
clock_helper="$repo/scripts/time-sync.sh"
[[ -f $clock_helper ]] || { echo "Brak skryptu kontroli zegara: $clock_helper" >&2; exit 1; }
if $check; then
    # Podgląd nie zmienia hosta: raportujemy tylko stan zegara.
    if ! bash "$clock_helper" --check; then
        echo 'Zegar hosta nie jest zsynchronizowany — odświeżenie list APT po HTTPS może się nie powieść.' >&2
        exit 1
    fi
else
    # Tryb zapisu: tak jak install.sh i update.sh doinstalowują zależności zegara.
    if ! bash "$clock_helper" --ensure-deps; then
        echo 'Zegar hosta nie jest zsynchronizowany — aktualizacja APT po HTTPS nie powinna ruszać.' >&2
        exit 1
    fi
fi

apt-get -o APT::Update::Error-Mode=any update
packages=()
targets=()
versions=()
held=$(apt-mark showhold)
for package in docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin docker-ce-rootless-extras; do
    current=$(installed_version "$package") || continue
    # Select only versions published in Docker's official stable Debian channel.
    # Pole repozytorium ma postać: <adres> <codename>/stable [komponenty] <arch> Packages.
    candidate=$(apt-cache madison "$package" | awk -F '|' -v codename="$codename" -v arch="$arch" '
        !found {
            repo = $3
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", repo)
            fields = split(repo, f, "[[:space:]]+")
            if (fields >= 4 && f[1] == "https://download.docker.com/linux/debian" &&
                f[2] == codename "/stable" && f[fields - 1] == arch && f[fields] == "Packages") {
                gsub(/^[[:space:]]+|[[:space:]]+$/, "", $2); print $2; found=1
            }
        }')
    [[ -n $candidate ]] ||
        { echo "Brak $package w oficjalnym kanale stable dla $codename/$arch. Przerwano." >&2; exit 1; }
    packages+=("$package")
    versions+=("$package=$current")
    echo "$package: $current -> $candidate"
    if dpkg --compare-versions "$candidate" gt "$current"; then
        if printf '%s\n' "$held" | grep -Fxq "$package"; then
            echo "$package ma blokadę APT hold; skrypt jej nie usuwa." >&2
            exit 1
        fi
        targets+=("$package=$candidate")
    fi
done
if [[ ${#targets[@]} -eq 0 ]]; then
    echo 'Zainstalowane pakiety Dockera są aktualne. Nie restartowano usług.'
    exit 0
fi
apt-get --simulate --no-remove --no-install-recommends install --only-upgrade "${targets[@]}"
$check && exit 0

backup="$backup_root/$(date -u +%Y%m%dT%H%M%S)-$$"
mkdir -p "$backup"
chmod 700 "$backup"
printf '%s\n' "${versions[@]}" > "$backup/packages-before.txt"
docker version > "$backup/docker-version-before.txt"
docker ps -a --format '{{.Names}}\t{{.Status}}' > "$backup/containers-before.txt"
docker ps --format '{{.Names}}' > "$backup/running-before.txt"
for source in /etc/docker /etc/default/docker /etc/systemd/system/docker.service.d /etc/systemd/system/containerd.service.d; do
    [[ -e $source ]] || continue
    cp -a --parents "$source" "$backup/"
done
systemctl cat docker > "$backup/docker-service-before.txt"
echo "Kopia konfiguracji i wersji pakietów: $backup"
echo 'APT może zrestartować Docker i na krótko przerwać DNS oraz monitoring.'

# Tylko te cztery usługi BlockySetup: skrypt ich nie rusza, a cudze kontenery
# (np. uruchomione ręcznie z --restart=no) mogą zniknąć z `docker ps`
# z przyczyn niezależnych od tej aktualizacji.
blocky_services=(blocky-db blocky blocky-prometheus blocky-grafana)

# Sonda gotowości usługi: `update.ready` sprawdza, czy kontener naprawdę działa.
# Osobna funkcja, bo potrzebujemy jej także dla usługi, której stanu nie udało się
# potwierdzić przez `docker inspect`.
probe_service_ready() {
    local name=$1 output
    # Wyjście sondy łapiemy razem z jej komunikatem: gotowości nie dało się
    # potwierdzić, a operator musi wiedzieć której usługi to dotyczy.
    if ! output=$(python3 - "$name" "$repo/scripts" 2>&1 <<'PY'
import sys
sys.path.insert(0, sys.argv[2])
from update import ready
ready(sys.argv[1])
PY
    ); then
        echo "Usługa $name nie przeszła kontroli gotowości." >&2
        if [[ -n $output ]]; then printf '%s\n' "$output" >&2; fi
        return 1
    fi
    return 0
}

# Stan usługi bez `docker inspect`: `docker container ls` pyta demona inną drogą,
# więc daje odpowiedź wtedy, gdy `inspect` zawodzi. Kod wyjścia 0 — stan odczytany,
# 1 — stanu nie dało się ustalić (kontenera nie ma, demo nie odpowiada albo
# wynik jest niejednoznaczny).
service_state_by_name() {
    local name=$1 rows candidate state found=''
    rows=$(docker container ls -a --filter "name=^/$name$" --format '{{.Names}} {{.State}}' 2>/dev/null) || return 1
    # Filtr `name` jest wyrażeniem regularnym, więc bierzemy tylko dokładne
    # dopasowanie nazwy; przy dwóch trafieniach stanu nie potwierdzamy.
    while read -r candidate state; do
        [[ $candidate == "$name" ]] || continue
        [[ -z $found ]] || return 1
        found=$state
    done <<< "$rows"
    [[ -n $found ]] || return 1
    printf '%s' "$found"
}

# Stan usługi: `running`, `stopped` albo stan nieznany. `docker inspect` jest
# pierwszym źródłem; gdy zawodzi, pytamy demona niezależną komendą, żeby stan
# nie pozostał nieznany bez powodu.
service_state() {
    local name=$1 state
    if state=$(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null); then
        if [[ $state == true ]]; then printf 'running'; else printf 'stopped'; fi
        return 0
    fi
    state=$(service_state_by_name "$name") || return 1
    case $state in
        running|paused|restarting) printf 'running' ;;
        exited|created|dead) printf 'stopped' ;;
        *) return 1 ;;
    esac
}

# Przywraca wcześniej działające usługi BlockySetup. Argument `wait_ready` mówi,
# czy czekamy na gotowość kontenera: w gałęzi błędu APT demon może nie odpowiadać,
# a długie czekanie odraczałoby tylko czytelny komunikat o błędzie.
restore_blocky_services() {
    local wait_ready=${1:-true}
    local name state failed=false
    for name in "${blocky_services[@]}"; do
        grep -Fxq "$name" "$backup/running-before.txt" || continue
        # Stanu, którego nie da się potwierdzić, nie wolno uznać za dobry:
        # bez potwierdzenia skrypt nie zgłosi sukcesu, więc sprawdzamy gotowość
        # usługi i zaznaczamy, że jej stan jest niespotwierdzony.
        state=$(service_state "$name") || state=unknown
        if [[ $state == stopped ]]; then
            if ! docker start "$name" >/dev/null 2>&1; then
                echo "Nie udało się uruchomić usługi: $name" >&2
                failed=true
                continue
            fi
        elif [[ $state == unknown ]]; then
            failed=true
            if $wait_ready; then
                echo "Nie udało się potwierdzić stanu usługi $name — sprawdzam jej gotowość." >&2
                probe_service_ready "$name" || failed=true
            else
                # W tej gałęzi sondy gotowości nie ma: komunikat musi o tym mówić.
                echo "Nie udało się potwierdzić stanu usługi $name — jej stan pozostaje nieznany." >&2
            fi
            continue
        fi
        if $wait_ready; then
            probe_service_ready "$name" || failed=true
        fi
    done
    $failed && return 1
    return 0
}

# Sprawdza, czy wcześniej działające usługi BlockySetup wróciły do działania.
check_blocky_services_returned() {
    local name missing=false
    for name in "${blocky_services[@]}"; do
        grep -Fxq "$name" "$backup/running-before.txt" || continue
        if ! grep -Fxq "$name" "$backup/running-after.txt"; then
            echo "Kontener nie wrócił do działania: $name" >&2
            missing=true
        fi
    done
    $missing && return 1
    return 0
}

if ! apt-get -y --no-remove --no-install-recommends install --only-upgrade "${targets[@]}"; then
    echo "Aktualizacja APT nie powiodła się. Sprawdź stan pakietów. Kopia: $backup" >&2
    # Nieudany postinst mógł zatrzymać demona: DNS i monitoring nie mogą zostać wyłączone.
    systemctl start docker || true
    ready=false
    for ((attempt=0; attempt<60; attempt++)); do
        if timeout 5 docker info >/dev/null 2>&1; then ready=true; break; fi
        sleep 2
    done
    if $ready; then
        # Demon odpowiada: przywracamy wcześniej działające usługi BlockySetup.
        # Nie czekamy na ich gotowość — demon dopiero co wrócił, a czekanie tylko
        # odraczałoby czytelny komunikat o nieudanej aktualizacji.
        restore_blocky_services false || true
        docker ps --format '{{.Names}}' > "$backup/running-after.txt" 2>/dev/null || true
        check_blocky_services_returned || true
    else
        echo 'Docker nadal nie odpowiada. Sprawdź journalctl -u docker.' >&2
    fi
    exit 1
fi
# Nieudany start nie może przerwać skryptu: pętla poniżej oceni demona i wypisze właściwy komunikat.
systemctl start docker || true
ready=false
for ((attempt=0; attempt<60; attempt++)); do
    if timeout 5 docker info >/dev/null 2>&1; then ready=true; break; fi
    sleep 2
done
$ready || { echo "Docker nie odpowiada. Sprawdź journalctl -u docker. Kopia: $backup" >&2; exit 1; }

# Restart only the four known services if they were running before the upgrade.
restore_blocky_services true || {
    echo "Nie wszystkie wcześniej działające usługi BlockySetup wróciły do działania. Kopia: $backup" >&2
    exit 1
}
docker version > "$backup/docker-version-after.txt"
dpkg-query -W -f='${Package}\t${Version}\n' "${packages[@]}" > "$backup/packages-after.txt"
docker ps --format '{{.Names}}' > "$backup/running-after.txt"
check_blocky_services_returned || exit 1
# Aktualizacja się udała: sprzątamy stare kopie, żeby katalog nie rósł bez limitu.
prune_engine_backups "$backup_root" "$keep_engine_backups"
echo 'Docker Engine zaktualizowany. Usługi BlockySetup wcześniej uruchomione działają.'
docker version --format 'Engine: {{.Server.Version}} | CLI: {{.Client.Version}}'
