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

if $units_only; then
    # Tylko jednostki systemd: bez odtwarzania kontenerów, bez zmian w konfiguracji i bez
    # kontroli zegara — włączenie watchdoga na działającym serwerze nie może przerywać DNS.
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
on_abort() {
    local signal=$1 name
    trap - INT TERM
    echo "Przerwano (sygnał $signal). Przywracam to, co nie zdążyło się zastosować." >&2
    for name in ${pending_recovery-}; do
        recover "$name"
    done
    if [[ -n ${backup-} && $config_committed != true ]]; then
        restore_config
        # Celowo zatrzymany blocky nie może zostać uruchomiony przez wycofanie.
        if $blocky_touched; then docker restart blocky >/dev/null 2>&1 || true; fi
    fi
    echo 'Kontenery, które zdążyły się podmienić, zostają w nowej wersji.' >&2
    exit $((128 + signal))
}
trap 'on_abort 2' INT
trap 'on_abort 15' TERM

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

if ! command -v docker >/dev/null; then
    command -v dietpi-software >/dev/null || { echo 'Zainstaluj Docker Engine przed instalacją.'; exit 1; }
    dietpi-software install 162
fi
if ! python3 -c 'import yaml' >/dev/null 2>&1 || ! command -v curl >/dev/null || ! command -v ss >/dev/null; then
    apt-get update
    apt-get install -y python3 python3-yaml curl ca-certificates iproute2
fi
# Bez ss kontrole portów przechodziłyby po cichu, a konflikt na 53 wyszedłby dopiero
# po podmianie kontenera bazy.
command -v ss >/dev/null || { echo 'Brak programu ss (iproute2): kontrole portów nie mogą działać.' >&2; exit 1; }
require_local_docker() {
    local context endpoint
    context=$(docker context show 2>/dev/null) || { echo 'Nie udało się odczytać kontekstu Dockera.' >&2; return 1; }
    endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}' "$context" 2>/dev/null) ||
        { echo "Nie udało się odczytać punktu końcowego kontekstu $context." >&2; return 1; }
    [[ $endpoint == unix:///var/run/docker.sock ]] ||
        { echo "Instalator wymaga lokalnego /var/run/docker.sock (kontekst $context: $endpoint)." >&2; return 1; }
}
require_local_docker || exit 1
systemctl enable --now docker
docker info >/dev/null

free_kb=$(df -Pk /opt | awk 'NR==2 {print $4}')
(( free_kb >= min_free_kb )) || { echo "Za mało wolnego miejsca w /opt (wymagane 2 GiB)."; exit 1; }

mkdir -p "$monitoring"
# Hasło bazy trafia do config.yml (DSN w queryLog), więc katalog musi być zamknięty dla
# innych lokalnych użytkowników. Kontenery czytają zamontowane pliki po inode — tryb
# katalogu nadrzędnego ich nie dotyczy.
chmod 0700 "$base"
if [[ ! -f $base/config.yml ]]; then
    [[ $mode == all ]] || { echo 'Brak /opt/blocky/config.yml'; exit 1; }
    install -m 0644 "$repo/config.yml" "$base/config.yml"
fi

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

python3 "$repo/scripts/configure.py" credentials --directory "$monitoring"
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
if docker volume inspect blocky_db_data >/dev/null 2>&1 && ! docker inspect blocky-db >/dev/null 2>&1; then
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
    _, name = retired[-1]
    raw = subprocess.run(["docker", "inspect", "--format", "{{json .Config.Env}}", name],
                         capture_output=True, text=True, check=True).stdout
    actual = dict(value.split("=", 1) for value in json.loads(raw) if "=" in value)
    if not env.get("MARIADB_PASSWORD") or actual.get("MARIADB_PASSWORD") != env["MARIADB_PASSWORD"]:
        sys.exit(f"Kontener {name} ma inne hasło niż mariadb.env. Nie odtwarzam bazy automatycznie.")
    print(name)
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
for image in "$blocky_image" "$prom_image" "$grafana_image" "$db_image"; do
    [[ $image == sha256:* ]] && continue
    docker pull "$image"
done
install -m 0644 "$repo/monitoring/prometheus.yml" "$monitoring/prometheus.yml"
mkdir -p "$monitoring/grafana"
cp -R "$repo/monitoring/grafana/provisioning" "$repo/monitoring/grafana/dashboards" "$monitoring/grafana/"
# DietPi/root may use umask 077; the Grafana container runs as UID 472.
# These directories contain public dashboard definitions, not the .env secrets.
find "$monitoring/grafana" -type d -exec chmod 755 {} +
find "$monitoring/grafana" -type f -exec chmod 644 {} +
log_opts=(--log-driver json-file --log-opt max-size=10m --log-opt max-file=3)
stamp=$(date -u +%Y%m%dT%H%M%S%6NZ)

# Uszkodzony prometheus.yml albo dashboard w repo dałby crash-loop monitoringu dopiero po
# podmianie kontenerów: sprawdzamy pliki, zanim cokolwiek wycofamy.
if ! docker run --rm --entrypoint promtool \
    --mount "type=bind,src=$monitoring/prometheus.yml,dst=/etc/prometheus/prometheus.yml,readonly" \
    "$prom_image" check config /etc/prometheus/prometheus.yml; then
    echo 'prometheus.yml nie przechodzi walidacji promtool; nie podmieniam kontenerów.' >&2
    exit 1
fi
if ! python3 - "$monitoring/grafana" <<'PY'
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

# Stare kontenery są zachowywane pod nazwą NAZWA-before-DATA zamiast usuwane:
# przerwany przebieg (np. zanik prądu) nie zostawia osieroconego wolumenu.
retire() {
    if docker inspect "$1" >/dev/null 2>&1; then
        # Domyślne 10 s potrafi ubić InnoDB w trakcie zapisu; 60 s daje czas na czyste zamknięcie.
        docker stop --timeout 60 "$1" >/dev/null
        docker rename "$1" "$1-before-$stamp"
        docker update --restart=no "$1-before-$stamp" >/dev/null
        # Dopóki następca nie powstanie, przerwany przebieg ma co przywrócić.
        pending_recovery="${pending_recovery-} $1"
    fi
}

# Gdy tworzenie nowego kontenera zawiedzie, nowy obraz nie zdążył zapisać do
# wolumenu — powrót do zachowanego kontenera jest wtedy bezpieczny.
recover() {
    local name=$1
    docker rm -f "$name" >/dev/null 2>&1 || true
    if docker inspect "$name-before-$stamp" >/dev/null 2>&1; then
        docker rename "$name-before-$stamp" "$name"
        docker update --restart=unless-stopped "$name" >/dev/null
        docker start "$name" >/dev/null
        echo "Przywrócono poprzedni kontener $name." >&2
    fi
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
ready=false
for ((attempt=0; attempt<60; attempt++)); do
    if docker exec blocky-db healthcheck.sh --connect --innodb_initialized >/dev/null 2>&1; then ready=true; break; fi
    sleep 2
done
if ! $ready; then
    # Nowy obraz mógł już zapisać do wolumenu: nie wracamy automatycznie do starego.
    echo "MariaDB nie jest gotowa. Sprawdź docker logs blocky-db. Poprzedni kontener: blocky-db-before-$stamp" >&2
    exit 1
fi
if ! docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD" mariadb --user=blocky --database=blocky -e "SELECT 1"' >/dev/null; then
    echo 'Baza odrzuciła hasło z mariadb.env (użytkownik blocky). Sprawdź docker logs blocky-db.' >&2
    exit 1
fi

configure_args=(config --directory "$monitoring" --config "$base/config.yml" --blocky-version "$running_version")
$bind_api_local && configure_args+=(--bind-api-local)
backup=$(python3 "$repo/scripts/configure.py" "${configure_args[@]}")
restore_config() {
    if [[ -n $backup ]]; then cat "$backup" > "$base/config.yml"; fi
    echo 'Przywrócono wcześniejszą konfigurację Blocky.' >&2
}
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
if docker inspect blocky >/dev/null 2>&1; then
    if $blocky_was_running; then
        if [[ -n $backup ]]; then docker restart blocky >/dev/null; else docker start blocky >/dev/null; fi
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
mark_replaced blocky-prometheus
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
mark_replaced blocky-grafana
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
if ! $prometheus_ready || ! $grafana_ready; then
    # Nowy kontener nie przeszedł gotowości: wracamy do zachowanego, żeby monitoring działał.
    # Nowy obraz mógł zapisać do wolumenu (Grafana migruje schemat bazy), więc po powrocie
    # sprawdzamy gotowość i mówimy wprost, gdy poprzedni kontener nie wstał.
    if ! $prometheus_ready; then
        if docker inspect "blocky-prometheus-before-$stamp" >/dev/null 2>&1; then
            recover blocky-prometheus
            wait_http http://127.0.0.1:9090/-/ready blocky-prometheus ||
                echo 'Poprzedni kontener blocky-prometheus nie wstał po powrocie; sprawdź docker logs blocky-prometheus.' >&2
        else
            echo 'Brak zachowanego kontenera blocky-prometheus; zostawiam nowy (nieprzechodzący gotowości) do wglądu: docker logs blocky-prometheus.' >&2
        fi
    fi
    if ! $grafana_ready; then
        if docker inspect "blocky-grafana-before-$stamp" >/dev/null 2>&1; then
            recover blocky-grafana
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
    --keep-backups 5 --keep-containers 3); then
    echo 'Nie posprzątano historii kopii.' >&2
    retention_report=''
fi
if [[ -n $retention_report ]]; then
    python3 - "$retention_report" <<'PY' || true
import json, sys
report = json.loads(sys.argv[1])
backups = sum(len(items) for items in report["backups"].values())
if backups or report["containers"]:
    print(f"Sprzątanie historii: usunięto {backups} kopii i {len(report['containers'])} starych kontenerów.")
PY
fi

if ! $blocky_was_running; then
    echo 'Blocky pozostał zatrzymany: był zatrzymany przed instalacją (uruchom go ręcznie, jeśli ma działać).'
fi
echo 'Gotowe. Grafana: http://IP_RPI:3001 — login admin.'
echo 'Nowa instalacja: hasło w /opt/blocky/monitoring/grafana.env (GF_SECURITY_ADMIN_PASSWORD).'
echo 'Istniejąca Grafana: zachowano dotychczasowe hasło i dane.'
echo 'Dashboards → Blocky: statystyki oraz historia DNS. Historia zaczyna się od włączenia queryLog.'
echo 'Istniejące kontenery Blocky i monitoringu zachowały swoje obrazy — wersje podnosi update.sh.'
echo 'Strategia ładowania list: fast (DNS odpowiada od razu, listy dociągają się w tle).'
if $bind_api_local; then
    echo 'API i metryki Blocky są teraz tylko na 127.0.0.1:4000.'
else
    echo 'Powiązanie API Blocky bez zmian; pprof wyłączony, jeśli obraz to obsługuje.'
fi
