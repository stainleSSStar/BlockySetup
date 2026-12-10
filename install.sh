#!/usr/bin/env bash
set -euo pipefail

[[ $EUID == 0 ]] || { echo 'Uruchom jako root.' >&2; exit 1; }

mode=all
bind_api_local=false
with_watchdog=false
with_update_timer=false
units_only=false
for argument in "$@"; do
    case $argument in
        --monitoring-only) mode=monitoring ;;
        --bind-api-local) bind_api_local=true ;;
        --with-watchdog) with_watchdog=true ;;
        --with-update-timer) with_update_timer=true ;;
        --units-only) units_only=true ;;
        *) echo 'Użycie: bash install.sh [--monitoring-only] [--bind-api-local] [--with-watchdog] [--with-update-timer] [--units-only]' >&2; exit 1 ;;
    esac
done

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

install_units() {
    install -m 0755 "$repo/scripts/watchdog.sh" /usr/local/sbin/blockysetup-watchdog
    install -d -m 0755 /etc/blockysetup
    printf 'BLOCKYSETUP_REPO=%s\n' "$repo" > /etc/blockysetup/repo.env
    install -m 0644 "$repo/systemd/blockysetup-watchdog.service" /etc/systemd/system/
    install -m 0644 "$repo/systemd/blockysetup-update-check.service" /etc/systemd/system/
    install -m 0644 "$repo/systemd/blockysetup-watchdog.timer" /etc/systemd/system/
    install -m 0644 "$repo/systemd/blockysetup-update-check.timer" /etc/systemd/system/
    systemctl daemon-reload
}

# Katalog repozytorium i pliki wykonywane jako root muszą należeć do roota i nie mogą
# być zapisywalne dla innych użytkowników: timer odpala $repo/update.sh z uprawnieniami
# roota, więc zapis przez innego użytkownika to wykonanie jego kodu jako root.
require_root_owned() {
    local path=$1 owner mode
    [[ -e $path ]] || return 0
    owner=$(stat -c '%U' -- "$path") || return 1
    mode=$(stat -c '%a' -- "$path") || return 1
    if [[ $owner != root ]]; then
        echo "$path należy do $owner, a musi należeć do roota (wykonuje się jako root)." >&2
        return 1
    fi
    # Bit zapisu dla grupy (0020) albo dla innych (0002): każdy z nich pozwala podmienić
    # kod wykonywany z uprawnieniami roota.
    if (( 8#$mode & 0022 )); then
        echo "$path jest zapisywalny dla grupy albo innych użytkowników, a wykonuje się jako root." >&2
        return 1
    fi
    return 0
}

if $units_only; then
    # Tylko jednostki systemd: bez odtwarzania kontenerów, bez zmian w konfiguracji i bez
    # kontroli zegara — włączenie watchdoga na działającym serwerze nie może przerywać DNS.
    for owned_path in "$repo" "$repo/update.sh" "$repo/scripts/update.py" \
        "$repo/scripts/watchdog.sh" "$repo/scripts/time-sync.sh"; do
        require_root_owned "$owned_path" || exit 1
    done
    install_units
    $with_watchdog && systemctl enable --now blockysetup-watchdog.timer
    $with_update_timer && systemctl enable --now blockysetup-update-check.timer
    echo "Zainstalowano jednostki systemd z $repo."
    exit 0
fi

# Wspólna blokada z update.sh, migrate.sh, restore.sh i update-docker-engine.sh: instalator
# nie może zmieniać kontenerów w trakcie aktualizacji ani odtwarzania.
exec 9>/run/blockysetup-update.lock
flock -n 9 || { echo 'Inna aktualizacja BlockySetup już działa.' >&2; exit 1; }

# Zdalny daemon z DOCKER_HOST albo kontekstu dawałby wyniki o innym hoście: lokalne ścieżki
# bind-mountów i porty dotyczyłyby nie tej maszyny. update.py i update-docker-engine.sh
# odrzucają to samo, więc sprawdzamy to przed pierwszą zmianą.
if [[ -n ${DOCKER_HOST-} || -n ${DOCKER_CONTEXT-} ]]; then
    echo 'Instalator obsługuje tylko lokalny Docker (usuń DOCKER_HOST/DOCKER_CONTEXT).' >&2
    exit 1
fi

# Przerwany przebieg (Ctrl-C, SIGTERM) wycofuje tylko to, co nie zdążyło się zastosować:
# kontenery wycofane bez następcy oraz konfigurację, której Blocky jeszcze nie potwierdził.
pending_recovery=''
backup=''
config_committed=false
blocky_touched=false
abort_handled=false
completed=false
# Kontenery, które istniały przed wycofaniem. `recover` rozróżnia po tym stary kontener
# (zatrzymany, wciąż pod swoją nazwą, bo rename się nie udał) od nowego, niedokończonego
# (z tą samą nazwą) — usunięcie starego skasowałoby bazę. Czy rename się udał, ustala
# stan Dockera (`docker inspect NAZWA-before-ZNACZNIK`), a nie zmienna w skrypcie.
retired_present=''
# Polityka restartu każdego kontenera, odczytana przed wycofaniem: `docker update
# --restart=no` kasuje oryginał, a `recover` musi go przywrócić.
retired_policy=''
# Wycofanie zmian, których nie udało się zastosować: kontenery wycofane bez następcy,
# kopie konfiguracji i pliki monitoringu podmienione w trakcie przebiegu. Jeden punkt
# wejścia dla sygnału, błędu i nieoczekiwanego zakończenia — każda z tych dróg musi
# cofnąć te same zmiany.
abort_run() {
    local status=$1 name undone=0 restore_source
    # Po zakończonym przebiegu nie ma czego wycofywać: sygnał w oknie końcowych
    # komunikatów (albo błąd `echo` na zamkniętym potoku) nie może cofnąć instalacji,
    # którą skrypt już zamknął. Wcześniej `completed` pilnował tylko pułapki EXIT.
    if $completed; then exit "$status"; fi
    # Sygnał może dobiec w trakcie wycofania: drugi raz niczego nie cofamy.
    if $abort_handled; then exit "$status"; fi
    abort_handled=true
    trap - INT TERM ERR EXIT
    for name in ${pending_recovery-}; do
        recover "$name" || echo "Nie udało się przywrócić kontenera $name." >&2
        undone=1
    done
    # Ścieżkę kopii znamy z dwóch źródeł: z configure.py (gdy zwrócił ją poprawnie)
    # i z własnej kopii zrobionej przed wywołaniem — ta druga działa także wtedy, gdy
    # configure.py zawiódł w trakcie zapisu.
    restore_source=${backup-}
    [[ -n $restore_source ]] || restore_source=${config_backup_local-}
    if [[ -n $restore_source && $config_committed != true ]]; then
        restore_config "$restore_source"
        # Celowo zatrzymany blocky nie może zostać uruchomiony przez wycofanie.
        if $blocky_touched; then docker restart blocky >/dev/null 2>&1 || true; fi
        undone=1
    fi
    if restore_monitoring; then
        undone=1
        # Kopia monitoringu była tylko buforem wycofania — po jej użyciu ją usuwamy.
        rm -rf "$monitoring_backup"
    fi
    if (( undone )); then
        echo 'Kontenery, które zdążyły się podmienić, zostają w nowej wersji.' >&2
    fi
    exit "$status"
}

on_abort() {
    local signal=$1
    echo "Przerwano (sygnał $signal). Przywracam to, co nie zdążyło się zastosować." >&2
    abort_run $((128 + signal))
}

# `set -e` nie zawsze zdąży zgłosić błąd (np. w `if` albo po `||`), a każdy nieudany
# krok instalacji musi zostawić system w stanie sprzed zmiany.
on_error() {
    local status=$?
    echo "Błąd instalacji (kod $status). Przywracam to, co nie zdążyło się zastosować." >&2
    abort_run "$status"
}

# Wyjście bez błędu (albo `exit` w środku instalacji) też musi cofnąć zmiany: `exit 1`
# to nie to samo co sukces.
on_exit() {
    local status=$?
    if $completed; then return "$status"; fi
    echo "Instalacja zakończyła się kodem $status. Przywracam to, co nie zdążyło się zastosować." >&2
    abort_run "$status"
}

# Przywrócenie poprzedniej konfiguracji: ścieżka kopii bywa znana dopiero po powrocie
# z configure.py, ale plik musi dać się przywrócić także wtedy, gdy samo configure.py
# zawiodło (wtedy wskazuje na nią własna kopia zrobiona przed wywołaniem).
restore_config() {
    local source=${1:-${backup-}}
    [[ -n $source ]] || source=${config_backup_local-}
    if [[ -n $source && -n ${base-} && -f $source ]]; then
        cat "$source" > "$base/config.yml" || {
            echo "Nie udało się przywrócić konfiguracji; kopia: $source" >&2
            return 1
        }
    fi
    echo 'Przywrócono wcześniejszą konfigurację Blocky.' >&2
}

# Przywrócenie plików monitoringu sprzed podmiany: kontenery montują je właśnie
# z /opt/blocky/monitoring, więc uszkodzony plik po podmianie obciąża ich bind-mount.
# Brak kopii oznacza, że nie było czego przywracać.
restore_monitoring() {
    local part
    if [[ -z ${monitoring_backup-} || ! -d ${monitoring_backup-} || -z ${monitoring-} ]]; then
        return 1
    fi
    if [[ -f $monitoring_backup/prometheus.yml ]]; then
        cp -p "$monitoring_backup/prometheus.yml" "$monitoring/prometheus.yml" || return 1
    fi
    for part in provisioning dashboards; do
        if [[ -d $monitoring_backup/$part ]]; then
            rm -rf "$monitoring/grafana/$part"
            cp -a "$monitoring_backup/$part" "$monitoring/grafana/$part" || return 1
        fi
    done
    return 0
}
trap 'on_abort 2' INT
trap 'on_abort 15' TERM
trap 'on_error' ERR
trap 'on_exit' EXIT

# Instalator obsługuje wyłącznie lokalnego Dockera: zdalny daemon dawałby wyniki o innym
# hoście, a lokalne ścieżki bind-mountów i porty dotyczyłyby nie tej maszyny.
require_local_docker() {
    local context endpoint
    context=$(docker context show 2>/dev/null) || { echo 'Nie udało się odczytać kontekstu Dockera.' >&2; return 1; }
    endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}' "$context" 2>/dev/null) ||
        { echo "Nie udało się odczytać punktu końcowego kontekstu $context." >&2; return 1; }
    [[ $endpoint == unix:///var/run/docker.sock ]] ||
        { echo "Instalator wymaga lokalnego /var/run/docker.sock (kontekst $context: $endpoint)." >&2; return 1; }
}
# Kontekst sprawdzamy PRZED `--ensure-deps`: doinstalowanie pakietów zegara zmienia
# hosta, a przy zdalnym demonie i tak nie wolno nam niczego tu robić. Brak Dockera to
# jeszcze nie błąd — kontekst sprawdzimy zaraz po jego instalacji.
docker_present=false
if command -v docker >/dev/null; then
    docker_present=true
    require_local_docker || exit 1
fi

# Zły zegar hosta psuje DoH (walidacja TLS), pobieranie list i wykresy Grafany. Kontrola
# przed pierwszą zmianą: instalator przerywa, gdy zegara nie da się zsynchronizować.
# `--ensure-deps` doinstalowuje pakiety, bez których timedatectl w ogóle nie działa (dbus)
# i nikt nie pilnuje zegara po restarcie (systemd-timesyncd).
bash "$repo/scripts/time-sync.sh" --ensure-deps
base=/opt/blocky
monitoring=$base/monitoring
blocky_version=v0.38.0
blocky_image=ghcr.io/0xerr0r/blocky:$blocky_version
db_image=mariadb:11.4.14
prom_image=prom/prometheus:v3.16.0
grafana_image=grafana/grafana:13.4.0
min_free_kb=$((2 * 1024 * 1024))
# Znacznik czasu bierzymy po kontroli zegara: nazwy kopii konfiguracji, zrzutów
# bezpieczeństwa i zachowanych kontenerów dostaną czas z już poprawionego zegara.
stamp=$(date -u +%Y%m%dT%H%M%S%6NZ)

if ! $docker_present; then
    command -v dietpi-software >/dev/null || { echo 'Zainstaluj Docker Engine przed instalacją.'; exit 1; }
    dietpi-software install 162
    require_local_docker || exit 1
fi
if ! python3 -c 'import yaml' >/dev/null 2>&1 || ! command -v curl >/dev/null || ! command -v ss >/dev/null; then
    apt-get update
    apt-get install -y python3 python3-yaml curl ca-certificates iproute2
fi
# Bez ss kontrole portów przechodziłyby po cichu, a konflikt na 53 wyszedłby dopiero
# po podmianie kontenera bazy.
command -v ss >/dev/null || { echo 'Brak programu ss (iproute2): kontrole portów nie mogą działać.' >&2; exit 1; }
systemctl enable --now docker
docker info >/dev/null

free_kb=$(df -Pk /opt | awk 'NR==2 {print $4}')
(( free_kb >= min_free_kb )) || { echo "Za mało wolnego miejsca w /opt (wymagane 2 GiB)."; exit 1; }
# Obrazy i wolumeny Dockera leżą w /var/lib/docker, a nie w /opt: brak miejsca tam
# blokuje pobranie obrazu i start kontenera, choć /opt ma zapas.
docker_free_kb=$(df -Pk /var/lib/docker 2>/dev/null | awk 'NR==2 {print $4}') || docker_free_kb=''
if [[ -n $docker_free_kb ]]; then
    (( docker_free_kb >= min_free_kb )) ||
        { echo "Za mało wolnego miejsca w /var/lib/docker (wymagane 2 GiB)."; exit 1; }
fi

mkdir -p "$monitoring"
# Hasło bazy trafia do config.yml (DSN w queryLog), więc katalog musi być zamknięty dla
# innych lokalnych użytkowników. Kontenery czytają zamontowane pliki po inode — tryb
# katalogu nadrzędnego ich nie dotyczy.
chmod 0700 "$base"
if [[ ! -f $base/config.yml ]]; then
    [[ $mode == all ]] || { echo 'Brak /opt/blocky/config.yml'; exit 1; }
    install -m 0644 "$repo/config.yml" "$base/config.yml"
fi
# Tryb normalizujemy także dla istniejącego pliku: obraz Blocky działa jako UID 100,
# a config 0600 (naturalne „utwardzenie”) wywala walidację i start.
chmod 0644 "$base/config.yml"

# Wersja obrazu, który faktycznie będzie używał konfiguracji: pprof wymaga Blocky >= v0.36.
running_version=$blocky_version
blocky_was_running=false
if docker container inspect blocky >/dev/null 2>&1; then
    running_image=$(docker inspect --format '{{.Config.Image}}' blocky)
    # Obraz, sieć, plik konfiguracji i wolumen cache sprawdza skrypt: po aktualizacji
    # referencja obrazu jest identyfikatorem sha256, więc sama biała lista prefiksów
    # odrzuciłaby kontener, który sami utworzyliśmy.
    python3 "$repo/scripts/check-containers.py" --blocky
    # Celowo zatrzymany blocky ma zostać zatrzymany: instalator go nie uruchamia.
    [[ $(docker inspect --format '{{.State.Running}}' blocky) == true ]] && blocky_was_running=true
    # Najpierw odcinamy digest, potem bierzemy tag: dla referencji z @sha256 kolejność
    # odwrotna dawałaby fragment hasza zamiast wersji, a to wyłączałoby pprof.
    running_version=${running_image%%@*}
    running_version=${running_version##*:}
    if [[ ! $running_version =~ ^v?[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        # Obraz pinowany digestem nie ma wersji w referencji — czytamy etykietę obrazu.
        image_id=$(docker inspect --format '{{.Image}}' blocky)
        running_version=$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$image_id" 2>/dev/null || true)
        [[ $running_version == '<no value>' ]] && running_version=''
    fi
else
    [[ $mode == all ]] || { echo 'Brak kontenera blocky'; exit 1; }
    # Bez potoku: `ss | grep -q` potrafi zakończyć się kodem 141 (SIGPIPE) przy pipefail.
    if [[ -n $(ss -H -lntup '( sport = :53 or sport = :4000 )') ]]; then
        echo 'Port 53 lub 4000 zajęty. Rozwiąż konflikt przed instalacją.'; exit 1
    fi
fi

# Stan bazy rozpoznajemy PRZED `configure.py credentials`: na pustym wolumenie MariaDB
# wymaga opcji hasła root, inaczej start kończy się błędem dopiero po wymianie kontenera.
db_volume_exists=false
if docker volume inspect blocky_db_data >/dev/null 2>&1; then db_volume_exists=true; fi

# Istniejąca Grafana trzyma hasło administratora w swojej bazie danych: wygenerowane nowe
# hasło nigdy jej nie zastąpi, a instalator twierdziłby, że stare zachowano. Bez pliku
# z hasłem odmawiamy — tak jak migrate.py.
grafana_existed=false
if docker inspect blocky-grafana >/dev/null 2>&1; then
    grafana_existed=true
    if [[ ! -f $monitoring/grafana.env ]] ||
        ! grep -qE '^GF_SECURITY_ADMIN_PASSWORD=.+$' "$monitoring/grafana.env"; then
        echo 'Grafana już istnieje, a /opt/blocky/monitoring/grafana.env nie zawiera hasła '\
             'administratora: hasła w bazie Grafany nie da się odzyskać, a nowe niczego '\
             'w niej nie zmieni.' >&2
        exit 1
    fi
fi

credentials_args=(credentials --directory "$monitoring")
if ! $db_volume_exists; then
    # Nowy wolumen: MariaDB bez opcji hasła root nie zainicjuje się wcale.
    credentials_args+=(--require-root)
fi
python3 "$repo/scripts/configure.py" "${credentials_args[@]}"
python3 "$repo/scripts/check-containers.py" "$monitoring"
for item in blocky-db:3307 blocky-prometheus:9090 blocky-grafana:3001; do
    name=${item%:*}; port=${item#*:}
    if ! docker inspect "$name" >/dev/null 2>&1 && [[ -n $(ss -H -lntup "( sport = :$port )") ]]; then
        echo "Port $port zajęty przez inną usługę. Rozwiąż konflikt przed instalacją."; exit 1
    fi
done

# Przerwany w połowie poprzedni przebieg zostawia wolumen bez kontenera blocky-db.
# Odtwarzamy kontener na tym wolumenie tylko wtedy, gdy najnowszy zachowany kontener
# potwierdza hasło z mariadb.env. Obraz bierzemy z zachowanego kontenera: podniesienie
# wersji silnika bazy na istniejącym katalogu danych jest nieodwracalne.
db_recovery=''
if $db_volume_exists && ! docker inspect blocky-db >/dev/null 2>&1; then
    if ! db_recovery=$(python3 - "$monitoring/mariadb.env" "$repo/scripts/retention.py" <<'PY'
import importlib.util, json, re, subprocess, sys
from pathlib import Path

try:
    # Klucz sortowania bierzemy z retention.py: porównanie wszystkich cyfr znacznika jako
    # jednej liczby uznałoby dłuższy znacznik za nowszy niezależnie od daty.
    spec = importlib.util.spec_from_file_location('retention', sys.argv[2])
    retention = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(retention)
    env = dict(line.split("=", 1) for line in Path(sys.argv[1]).read_text().splitlines()
               if line and not line.startswith("#"))
    names = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"],
                           capture_output=True, text=True, check=True).stdout.split()
    pattern = re.compile(r"^blocky-db-before-(\d{8}T\d{6,18})Z$")
    retired = []
    for name in names:
        match = pattern.match(name)
        if match:
            retired.append((retention.stamp_key(match.group(1)), name))
    retired.sort()
    if not retired:
        sys.exit("Istnieje wolumen bazy bez kontenera blocky-db i bez zachowanego kontenera. "
                 "Najpierw odtwórz kontener z jego oryginalnym hasłem.")
    # Sprawdzamy wszystkich kandydatów, nie tylko najnowszego: kontener na tym samym
    # datadirze to drugi MariaDB, a bazę trzyma ten, który działa.
    matched = []
    for _, name in reversed(retired):
        raw = subprocess.run(["docker", "inspect", name],
                             capture_output=True, text=True, check=True).stdout
        info = json.loads(raw)[0]
        actual = dict(value.split("=", 1)
                      for value in (info.get("Config", {}).get("Env") or []) if "=" in value)
        if not env.get("MARIADB_PASSWORD") or actual.get("MARIADB_PASSWORD") != env["MARIADB_PASSWORD"]:
            continue
        mounts = info.get("Mounts") or []
        if not any(mount.get("Type") == "volume" and mount.get("Name") == "blocky_db_data"
                   and mount.get("Destination") == "/var/lib/mysql" for mount in mounts):
            continue
        matched.append((name, bool((info.get("State") or {}).get("Running"))))
    if not matched:
        sys.exit("Żaden zachowany kontener bazy nie ma hasła z mariadb.env i wolumenu "
                 "blocky_db_data w /var/lib/mysql. Nie odtwarzam bazy automatycznie.")
    # Działający kontener na tym wolumenie trzyma bazę otwartą — zatrzymujemy go, żeby
    # nowy MariaDB nie dostał tego samego datadiru.
    for name, running in matched:
        if running:
            subprocess.run(["docker", "stop", "--timeout", "60", name], check=True)
    print(matched[0][0])
except Exception as error:
    sys.exit(f"Nie udało się sprawdzić zachowanych kontenerów bazy ({type(error).__name__}).")
PY
    ); then
        exit 1
    fi
    echo "Odtwarzam kontener blocky-db na istniejącym wolumenie (hasło potwierdzone w $db_recovery)."
fi

# Retain existing monitoring images; fetch images for new services before replacement.
if docker inspect blocky-db >/dev/null 2>&1; then
    db_image=$(docker inspect --format '{{.Image}}' blocky-db)
elif [[ -n $db_recovery ]]; then
    # Wolumen utworzył ten obraz — nie pozwalamy instalatorowi podnieść wersji silnika bazy.
    db_image=$(docker inspect --format '{{.Image}}' "$db_recovery")
fi
if docker inspect blocky-prometheus >/dev/null 2>&1; then prom_image=$(docker inspect --format '{{.Image}}' blocky-prometheus); fi
if docker inspect blocky-grafana >/dev/null 2>&1; then grafana_image=$(docker inspect --format '{{.Image}}' blocky-grafana); fi
# W trybie --monitoring-only obraz Blocky zostaje ten, który już działa: pobieranie
# domyślnego obrazu tylko po to, by go zaraz nie użyć, blokuje instalację monitoringu,
# gdy GHCR jest niedostępne.
blocky_pull_image=$blocky_image
if [[ $mode == monitoring ]] && docker inspect blocky >/dev/null 2>&1; then
    blocky_pull_image=$(docker inspect --format '{{.Image}}' blocky)
fi
for image in "$blocky_pull_image" "$prom_image" "$grafana_image" "$db_image"; do
    [[ $image == sha256:* ]] && continue
    docker pull "$image"
done
# Konfigurację przygotowujemy i walidujemy PRZED wymianą kontenera bazy: błędny config
# = najpierw wymiana działającej bazy, potem abort.
# Własna kopia konfiguracji: ścieżka kopii z configure.py pojawia się dopiero po jego
# powrocie, a przy przerwanym zapisie właśnie jej brakuje — trap musi mieć skąd wrócić.
# Nazwa pasuje do reguły retention.py (config.yml.backup-*), więc kopia nie rośnie bez końca.
config_backup_local="$base/config.yml.backup-$stamp"
install -m 0600 "$base/config.yml" "$config_backup_local"
# Punkt odniesienia dla sondy DNS: stan sprzed zmiany odróżnia regresję od awarii
# upstreamu (brak łączności). Bez działającego Blocky punktu odniesienia nie ma.
dns_baseline=''
if $blocky_was_running; then
    if python3 "$repo/scripts/dnsprobe.py" >/dev/null 2>&1; then dns_baseline=ok; else dns_baseline=fail; fi
fi
configure_args=(config --directory "$monitoring" --config "$base/config.yml" --blocky-version "$running_version")
$bind_api_local && configure_args+=(--bind-api-local)
backup=$(python3 "$repo/scripts/configure.py" "${configure_args[@]}")
# Konfigurację waliduje obraz, który będzie obsługiwał zapytania: stary kontener
# może nie znać kluczy, które akceptuje najnowszy obraz.
validate_image=$blocky_image
if docker inspect blocky >/dev/null 2>&1; then
    validate_image=$(docker inspect --format '{{.Image}}' blocky)
fi
if ! docker run --rm --network host --mount type=bind,src="$base/config.yml",dst=/app/config.yml,readonly \
    "$validate_image" validate --config /app/config.yml; then
    restore_config; exit 1
fi

# Żywe pliki monitoringu zabezpieczamy kopią przed podmianą: kontenery monitoringu montują
# je właśnie z /opt/blocky/monitoring, więc uszkodzony plik po podmianie obciąża ich
# bind-mount do czasu poprawki. Kopia jest wyłącznie buforem wycofania — po zakończeniu
# przebiegu (albo po wycofaniu) usuwamy ją, żeby nie rosła w nieskończoność.
monitoring_backup="$base/monitoring.pre-install-$stamp"
mkdir -p "$monitoring_backup"
if [[ -f $monitoring/prometheus.yml ]]; then
    cp -p "$monitoring/prometheus.yml" "$monitoring_backup/prometheus.yml"
fi
if [[ -d $monitoring/grafana/provisioning ]]; then
    cp -a "$monitoring/grafana/provisioning" "$monitoring_backup/provisioning"
fi
if [[ -d $monitoring/grafana/dashboards ]]; then
    cp -a "$monitoring/grafana/dashboards" "$monitoring_backup/dashboards"
fi

# Cel scrapowania Blocky pochodzi z `ports.http` aktywnej konfiguracji: sztywne
# 127.0.0.1:4000 w szablonie przestałoby zbierać metryki, gdy operator przenosi nasłuch
# API na adres LAN. Renderujemy do pliku tymczasowego — żywy plik zostaje nietknięty,
# dopóki nowy nie przejdzie walidacją promtool.
prometheus_new="$monitoring/prometheus.yml.new"
if ! python3 "$repo/scripts/prometheus_target.py" --config "$base/config.yml" \
    --template "$repo/monitoring/prometheus.yml" --output "$prometheus_new"; then
    rm -f "$prometheus_new"
    echo 'Nie udało się wyrenderować prometheus.yml; nie podmieniam plików monitoringu.' >&2
    exit 1
fi
# Uszkodzony prometheus.yml albo dashboard w repo dałby crash-loop monitoringu dopiero po
# podmianie kontenerów: sprawdzamy pliki, zanim cokolwiek wycofamy.
if ! docker run --rm --entrypoint promtool \
    --mount "type=bind,src=$prometheus_new,dst=/etc/prometheus/prometheus.yml,readonly" \
    "$prom_image" check config /etc/prometheus/prometheus.yml; then
    rm -f "$prometheus_new"
    echo 'prometheus.yml nie przechodzi walidacji promtool; nie podmieniam kontenerów.' >&2
    exit 1
fi
if ! python3 - "$repo/monitoring/grafana" <<'PY'
import json
from pathlib import Path
import sys

import yaml

problems = []
for path in sorted(Path(sys.argv[1]).rglob('*')):
    if not path.is_file():
        continue
    try:
        if path.suffix == '.json':
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                problems.append(f'{path.name}: dashboard musi być obiektem JSON')
        elif path.suffix in ('.yml', '.yaml'):
            yaml.safe_load(path.read_text())
    except (ValueError, yaml.YAMLError) as error:
        problems.append(f'{path.name}: {type(error).__name__}')
for problem in problems:
    print(problem, file=sys.stderr)
sys.exit(1 if problems else 0)
PY
then
    echo 'Pliki provisioningu albo dashboardy Grafany są uszkodzone; nie podmieniam kontenerów.' >&2
    exit 1
fi

# Wszystko przeszło walidację — teraz podmieniamy pliki monitoringu.
install -m 0644 "$prometheus_new" "$monitoring/prometheus.yml"
rm -f "$prometheus_new"
mkdir -p "$monitoring/grafana"
# Katalog docelowy usuwamy przed kopią: inaczej w monitoringu zostają dashboardy i źródła
# danych, które usunęliśmy w repo, a Prometheus nadal by je serwował.
rm -rf "$monitoring/grafana/provisioning" "$monitoring/grafana/dashboards"
cp -R "$repo/monitoring/grafana/provisioning" "$repo/monitoring/grafana/dashboards" "$monitoring/grafana/"
# DietPi/root may use umask 077; the Grafana container runs as UID 472.
# These directories contain public dashboard definitions, not the .env secrets.
find "$monitoring/grafana" -type d -exec chmod 755 {} +
find "$monitoring/grafana" -type f -exec chmod 644 {} +
log_opts=(--log-driver json-file --log-opt max-size=10m --log-opt max-file=3)

# Polityka restartu kontenera w składni `docker update --restart=`. Odczytujemy ją przed
# wycofaniem, bo `docker update --restart=no` kasuje oryginał, a `recover` ma przywrócić
# dokładnie ten tryb (a nie `unless-stopped` na siłę).
restart_policy_of() {
    local name=$1 policy count
    policy=$(docker inspect --format '{{.HostConfig.RestartPolicy.Name}}' "$name" 2>/dev/null) || policy=''
    count=$(docker inspect --format '{{.HostConfig.RestartPolicy.MaximumRetryCount}}' "$name" 2>/dev/null) || count=''
    if [[ $policy == on-failure && -n $count && $count != 0 ]]; then
        printf 'on-failure:%s' "$count"
    elif [[ -n $policy ]]; then
        # Także `no` jest poprawną polityką: kontener celowo zatrzymany ma tak zostać.
        printf '%s' "$policy"
    else
        # Polityki nie dało się odczytać — kontenery BlockySetup i tak startują zawsze.
        printf 'unless-stopped'
    fi
}

# Polityka zapamiętana przy wycofaniu danego kontenera; bez wpisu bierzemy bezpieczną
# wartość domyślną (kontenery BlockySetup i tak startują z `--restart unless-stopped`).
policy_for() {
    local name=$1 entry
    for entry in ${retired_policy-}; do
        if [[ $entry == "$name="* ]]; then
            printf '%s' "${entry#*=}"
            return 0
        fi
    done
    printf 'unless-stopped'
}

# Stare kontenery są zachowywane pod nazwą NAZWA-before-DATA zamiast usuwane:
# przerwany przebieg (np. zanik prądu) nie zostawia osieroconego wolumenu.
retire() {
    local name=$1 policy
    docker inspect "$name" >/dev/null 2>&1 || return 0
    # Politykę restartu czytamy, zanim kontener zostanie wycofany.
    policy=$(restart_policy_of "$name")
    # Do `pending_recovery` dopisujemy nazwę PRZED pierwszą komendą mutującą: błąd w
    # połowie (przerwane `stop`, odrzucone `rename`) nie może zostawić usługi zatrzymanej
    # bez drogi powrotu — wycofanie musi wtedy wiedzieć o tym kontenerze.
    pending_recovery="${pending_recovery-} $name"
    retired_present="${retired_present-} $name"
    retired_policy="${retired_policy-} $name=$policy"
    # Domyślne 10 s potrafi ubić InnoDB w trakcie zapisu; 60 s daje czas na czyste zamknięcie.
    docker stop --timeout 60 "$name" >/dev/null
    docker rename "$name" "$name-before-$stamp"
    docker update --restart=no "$name-before-$stamp" >/dev/null
}

# Gdy tworzenie nowego kontenera zawiedzie, nowy obraz nie zdążył zapisać do
# wolumenu — powrót do zachowanego kontenera jest wtedy bezpieczny.
recover() {
    local name=$1
    if docker inspect "$name-before-$stamp" >/dev/null 2>&1; then
        # Zachowany kontener istnieje: nazwa należy do nowego (albo niedokończonego)
        # kontenera — usuwamy go i wracamy do zachowanego.
        docker rm -f "$name" >/dev/null 2>&1 || true
        docker rename "$name-before-$stamp" "$name" || return 1
        docker update --restart="$(policy_for "$name")" "$name" >/dev/null || return 1
        docker start "$name" >/dev/null || return 1
        echo "Przywrócono poprzedni kontener $name." >&2
        return 0
    fi
    if [[ " ${retired_present-} " == *" $name "* ]]; then
        # Rename się nie udał: stary kontener wciąż ma swoją nazwę i jest tylko
        # zatrzymany. Nie usuwamy go — to jedyna kopia usługi.
        if docker start "$name" >/dev/null 2>&1; then
            echo "Przywrócono stan kontenera $name (rename do $name-before-$stamp się nie udał)." >&2
        else
            echo "Kontener $name pozostał zatrzymany: nie udało się go uruchomić. Sprawdź docker logs $name." >&2
        fi
        return 0
    fi
    # Starego kontenera nie było: nazwa należy do niedokończonego nowego — usuwamy go.
    docker rm -f "$name" >/dev/null 2>&1 || true
}

# Następca już istnieje, więc przerwany przebieg nie ma czego przywracać dla tej usługi.
mark_replaced() {
    local rest='' name
    for name in ${pending_recovery-}; do
        [[ $name == "$1" ]] || rest="$rest $name"
    done
    pending_recovery=$rest
}

retire blocky-db
if ! docker run -d --name blocky-db --label io.blockysetup.managed=true --restart unless-stopped "${log_opts[@]}" \
    --pids-limit 1024 --security-opt no-new-privileges \
    -p 127.0.0.1:3307:3306 --env-file "$monitoring/mariadb.env" \
    --mount type=volume,src=blocky_db_data,dst=/var/lib/mysql "$db_image"; then
    recover blocky-db; exit 1
fi
mark_replaced blocky-db
db_up=false
for ((attempt=0; attempt<60; attempt++)); do
    if docker exec blocky-db healthcheck.sh --connect --innodb_initialized >/dev/null 2>&1; then db_up=true; break; fi
    sleep 2
done
if ! $db_up; then
    # Nowy obraz mógł już zapisać do wolumenu: nie wracamy automatycznie do starego.
    echo "MariaDB nie jest gotowa. Sprawdź docker logs blocky-db. Poprzedni kontener: blocky-db-before-$stamp" >&2
    exit 1
fi
if ! docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD" mariadb --user=blocky --database=blocky -e "SELECT 1"' >/dev/null; then
    echo 'Baza odrzuciła hasło z mariadb.env (użytkownik blocky). Sprawdź docker logs blocky-db.' >&2
    exit 1
fi

if docker inspect blocky >/dev/null 2>&1; then
    if $blocky_was_running; then
        # Nieudany restart nie może zostawić nowej konfiguracji bez wycofania.
        if [[ -n $backup ]]; then
            docker restart blocky >/dev/null || { restore_config; exit 1; }
        else
            docker start blocky >/dev/null ||
                { echo 'Nie udało się uruchomić kontenera blocky.' >&2; exit 1; }
        fi
        blocky_touched=true
    else
        echo 'Kontener blocky był zatrzymany przed instalacją — zostawiam go zatrzymanym.' >&2
    fi
else
    # Obraz to `scratch` z USER 100, a port 53 wiąże przez file-caps na binarce. Jądro bierze je
    # pod uwagę tylko wtedy, gdy NET_BIND_SERVICE jest w zbiorze ograniczającym, a flaga
    # `no-new-privileges` wyłącza file-caps całkowicie — bind() na 53 kończy się wtedy EPERM
    # i cała sieć traci DNS. Dlatego Blocky dostaje każdą capability poza jedną, ale bez
    # no-new-privileges; pozostałe kontenery mają i jedno, i drugie.
    docker run -d --name blocky --label io.blockysetup.managed=true --restart unless-stopped --network host \
        --cap-drop ALL --cap-add NET_BIND_SERVICE --pids-limit 512 "${log_opts[@]}" -e TZ=Europe/Warsaw \
        --mount type=bind,src="$base/config.yml",dst=/app/config.yml,readonly \
        --mount type=volume,src=blocky_cache,dst=/app/cache "$blocky_image"
    blocky_touched=true
    blocky_was_running=true
fi
if $blocky_was_running; then
    ready=false
    for ((attempt=0; attempt<60; attempt++)); do
        if docker exec blocky /app/blocky healthcheck >/dev/null 2>&1; then ready=true; break; fi
        sleep 2
    done
    if ! $ready; then
        echo 'Blocky nie przeszedł healthcheck. Sprawdź: docker logs --tail 100 blocky' >&2
        restore_config; docker restart blocky >/dev/null; exit 1
    fi
    # Funkcjonalna sonda DNS: `blocky healthcheck` potwierdza tylko, że na lokalne
    # zapytanie przyszła odpowiedź, a nie że Blocky rozwiązuje nazwy i ma upstreamy.
    if ! python3 "$repo/scripts/dnsprobe.py"; then
        if [[ $dns_baseline == ok ]]; then
            echo 'Blocky nie rozwiązuje nazw zewnętrznych, a przed instalacją rozwiązywało — '\
                 'wycofuję zmienioną konfigurację.' >&2
            restore_config
            docker restart blocky >/dev/null 2>&1 || true
            exit 1
        fi
        echo 'Ostrzeżenie: Blocky nie rozwiązuje nazw, ale nie działało to także przed '\
             'instalacją — nie wycofuję konfiguracji. Sprawdź upstreamy i łączność.' >&2
    fi
    # Od tej chwili konfiguracja jest zatwierdzona: przerwanie dalszych kroków jej nie cofa.
    config_committed=true
    # Blocky tworzy tabelę log_entries w tle (creationAttempts/creationCooldown), więc pytamy
    # z tolerancją zamiast kończyć instalację wyścigiem tuż po healthchecku.
    schema_ready=false
    for ((attempt=0; attempt<30; attempt++)); do
        if docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD" mariadb --user=blocky --database=blocky -e "SELECT 1 FROM log_entries LIMIT 0"' >/dev/null 2>&1; then
            schema_ready=true; break
        fi
        sleep 2
    done
    if ! $schema_ready; then
        echo 'Baza nie ma tabeli log_entries albo nie przyjęła hasła z mariadb.env. Sprawdź docker logs blocky.' >&2
        restore_config; docker restart blocky >/dev/null; exit 1
    fi
else
    echo 'Kontrola gotowości Blocky pominięta: kontener był zatrzymany przed instalacją.' >&2
fi

retire blocky-prometheus
docker run -d --name blocky-prometheus --label io.blockysetup.managed=true --restart unless-stopped --network host "${log_opts[@]}" \
    --pids-limit 256 --security-opt no-new-privileges \
    --mount type=bind,src="$monitoring/prometheus.yml",dst=/etc/prometheus/prometheus.yml,readonly \
    --mount type=volume,src=blocky_prometheus_data,dst=/prometheus "$prom_image" \
    --config.file=/etc/prometheus/prometheus.yml --storage.tsdb.path=/prometheus \
    --storage.tsdb.retention.time=15d --storage.tsdb.retention.size=2GB --web.listen-address=127.0.0.1:9090 \
    || { recover blocky-prometheus; exit 1; }
retire blocky-grafana
docker run -d --name blocky-grafana --label io.blockysetup.managed=true --restart unless-stopped --network host "${log_opts[@]}" \
    --pids-limit 512 --security-opt no-new-privileges \
    --env-file "$monitoring/grafana.env" -e GF_SERVER_HTTP_PORT=3001 -e GF_USERS_ALLOW_SIGN_UP=false \
    -e GF_SECURITY_COOKIE_SAMESITE=lax -e GF_AUTH_ANONYMOUS_ENABLED=false \
    -e GF_ANALYTICS_REPORTING_ENABLED=false -e GF_ANALYTICS_CHECK_FOR_UPDATES=false \
    -e GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false -e GF_ANALYTICS_FEEDBACK_LINKS_ENABLED=false \
    --mount type=volume,src=blocky_grafana_data,dst=/var/lib/grafana \
    --mount type=bind,src="$monitoring/grafana/provisioning",dst=/etc/grafana/provisioning,readonly \
    --mount type=bind,src="$monitoring/grafana/dashboards",dst=/var/lib/grafana/dashboards,readonly \
    "$grafana_image" || { recover blocky-grafana; exit 1; }
wait_http() {
    local url=$1 container=$2
    for ((attempt=0; attempt<60; attempt++)); do
        if curl --max-time 3 -fsS "$url" >/dev/null 2>&1; then return 0; fi
        sleep 2
    done
    echo "$container nie odpowiada. Ostatnie logi:" >&2
    docker logs --tail 40 "$container" >&2
    return 1
}
prometheus_ready=true
grafana_ready=true
wait_http http://127.0.0.1:9090/-/ready blocky-prometheus || prometheus_ready=false
wait_http http://127.0.0.1:3001/api/health blocky-grafana || grafana_ready=false
# Następca jest "zastąpiony" dopiero po potwierdzeniu gotowości: przerwanie w oknie
# oczekiwania (do 120 s) wraca do poprzednich kontenerów, a nie zostawia świeży,
# niedziałający monitoring.
if $prometheus_ready; then mark_replaced blocky-prometheus; fi
if $grafana_ready; then mark_replaced blocky-grafana; fi
if ! $prometheus_ready || ! $grafana_ready; then
    # Nowy kontener nie przeszedł gotowości: wracamy do zachowanego, żeby monitoring działał.
    # Nowy obraz mógł zapisać do wolumenu (Grafana migruje schemat bazy), więc po powrocie
    # sprawdzamy gotowość i mówimy wprost, gdy poprzedni kontener nie wstał.
    if ! $prometheus_ready; then
        if docker inspect "blocky-prometheus-before-$stamp" >/dev/null 2>&1; then
            recover blocky-prometheus
            mark_replaced blocky-prometheus
            wait_http http://127.0.0.1:9090/-/ready blocky-prometheus ||
                echo 'Poprzedni kontener blocky-prometheus nie wstał po powrocie; sprawdź docker logs blocky-prometheus.' >&2
        else
            echo 'Brak zachowanego kontenera blocky-prometheus; zostawiam nowy (nieprzechodzący gotowości) do wglądu: docker logs blocky-prometheus.' >&2
        fi
    fi
    if ! $grafana_ready; then
        if docker inspect "blocky-grafana-before-$stamp" >/dev/null 2>&1; then
            recover blocky-grafana
            mark_replaced blocky-grafana
            wait_http http://127.0.0.1:3001/api/health blocky-grafana ||
                echo "Poprzedni kontener blocky-grafana nie wstał po powrocie; nowy obraz mógł zmigrować wolumen blocky_grafana_data. Zachowany kontener: blocky-grafana-before-$stamp." >&2
        else
            echo 'Brak zachowanego kontenera blocky-grafana; zostawiam nowy (nieprzechodzący gotowości) do wglądu: docker logs blocky-grafana.' >&2
        fi
    fi
    exit 1
fi

if $with_watchdog || $with_update_timer; then
    install_units
    $with_watchdog && systemctl enable --now blockysetup-watchdog.timer
    $with_update_timer && systemctl enable --now blockysetup-update-check.timer
fi

# Sprzątanie historii bierze tę samą blokadę, więc zwalniamy ją przed wywołaniem retention.py.
exec 9>&-
retention_report=''
if ! retention_report=$(python3 "$repo/scripts/retention.py" --backups /opt/blocky-backups --containers \
    --keep-backups 5 --keep-containers 3 --config-backups /opt/blocky --keep-config-backups 5 \
    --safety-dirs /opt/blocky-backups --keep-safety 3); then
    echo 'Nie posprzątano historii kopii.' >&2
    retention_report=''
fi
if [[ -n $retention_report ]]; then
    python3 - "$retention_report" <<'PY' || true
import json, sys
report = json.loads(sys.argv[1])
# Raport ma klucze zależne od podanych reguł, więc czytamy je defensywnie.
backups = sum(len(items) for items in report.get("backups", {}).values())
config_backups = len(report.get("config_backups", []))
safety_dirs = len(report.get("safety_dirs", []))
containers = len(report.get("containers", []))
if backups or config_backups or safety_dirs or containers:
    print(f"Sprzątanie historii: usunięto {backups} kopii, {config_backups} kopii configu, "
          f"{safety_dirs} katalogów bezpieczeństwa i {containers} starych kontenerów.")
PY
fi

if ! $blocky_was_running; then
    echo 'Blocky pozostał zatrzymany: był zatrzymany przed instalacją (uruchom go ręcznie, jeśli ma działać).'
fi
# Kopia plików monitoringu była wyłącznie buforem wycofania — po udanym przebiegu
# usuwamy ją, żeby nie rosła w nieskończoność.
if [[ -n ${monitoring_backup-} && -d ${monitoring_backup-} ]]; then
    rm -rf "$monitoring_backup"
fi
completed=true
echo 'Gotowe. Grafana: http://IP_RPI:3001 — login admin.'
if $grafana_existed; then
    echo 'Istniejąca Grafana: zachowano dotychczasowe hasło i dane.'
else
    echo 'Nowa instalacja: hasło w /opt/blocky/monitoring/grafana.env (GF_SECURITY_ADMIN_PASSWORD).'
fi
echo 'Dashboards → Blocky: statystyki oraz historia DNS. Historia zaczyna się od włączenia queryLog.'
echo 'Istniejące kontenery Blocky i monitoringu zachowały swoje obrazy — wersje podnosi update.sh.'
echo 'Strategia ładowania list: fast (DNS odpowiada od razu, listy dociągają się w tle).'
if $bind_api_local; then
    echo 'API i metryki Blocky są teraz tylko na 127.0.0.1:4000.'
else
    echo 'Powiązanie API Blocky bez zmian; pprof wyłączony, jeśli obraz to obsługuje.'
fi
