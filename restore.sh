#!/usr/bin/env bash
# Restore a BlockySetup backup created by update.py (or migrate.py).
# Restoring a database or a Grafana volume overwrites current data, so those
# targets require --yes; the configuration restore keeps a copy of what it replaces.
set -euo pipefail

usage() {
    echo 'Użycie: bash restore.sh --backup KATALOG [--config] [--database] [--grafana] [--all] [--yes]' >&2
}

[[ $EUID -eq 0 ]] || { echo 'Uruchom jako root.' >&2; exit 1; }
backup=''
do_config=false
do_database=false
do_grafana=false
confirmed=false
while [[ $# -gt 0 ]]; do
    case $1 in
        --backup) [[ $# -ge 2 ]] || { usage; exit 2; }; backup=$2; shift 2 ;;
        --config) do_config=true; shift ;;
        --database) do_database=true; shift ;;
        --grafana) do_grafana=true; shift ;;
        --all) do_config=true; do_database=true; do_grafana=true; shift ;;
        --yes) confirmed=true; shift ;;
        *) usage; exit 2 ;;
    esac
done
[[ -n $backup && -d $backup ]] || { echo 'Podaj istniejący katalog kopii (--backup).' >&2; exit 1; }
$do_config || $do_database || $do_grafana || { usage; exit 1; }
if ($do_database || $do_grafana) && ! $confirmed; then
    echo 'Odtworzenie bazy lub wolumenu Grafany nadpisuje dane. Potwierdź flagą --yes.' >&2
    exit 1
fi
command -v docker >/dev/null || { echo 'Brak programu: docker' >&2; exit 1; }
command -v curl >/dev/null || { echo 'Brak programu: curl' >&2; exit 1; }
# Wspólna blokada z update.sh, migrate.sh i update-docker-engine.sh: odtwarzanie nie może
# trafić w trwającą aktualizację, która właśnie zmienia nazwy i obrazy tych kontenerów.
exec 9>/run/blockysetup-update.lock
flock -n 9 || { echo 'Inna aktualizacja BlockySetup już działa.' >&2; exit 1; }
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# Zły zegar hosta psuje DoH, pobieranie list i wykresy Grafany. Kontrola przed pierwszą
# zmianą: skrypt przerywa, gdy zegara nie da się zsynchronizować. `--ensure-deps` doinstalowuje
# pakiety, bez których timedatectl w ogóle nie działa (dbus) i nikt nie pilnuje zegara po
# restarcie (systemd-timesyncd). Trybu tylko do odczytu tu nie ma: każde uruchomienie zmienia.
bash "$repo/scripts/time-sync.sh" --ensure-deps
base=/opt/blocky
stamp=$(date -u +%Y%m%dT%H%M%S%6NZ)

wait_blocky() {
    for ((attempt=0; attempt<60; attempt++)); do
        if docker exec blocky /app/blocky healthcheck >/dev/null 2>&1; then return 0; fi
        sleep 2
    done
    echo 'Blocky nie przeszedł healthcheck po odtworzeniu.' >&2
    return 1
}

# $1: nazwa zmiennej z hasłem wewnątrz kontenera, $2: użytkownik, $3: dodatkowe argumenty.
restore_as() {
    docker exec -i blocky-db sh -c "MYSQL_PWD=\"\$$1\" exec mariadb -u $2 $3" < "$dump"
}

if $do_config; then
    source_config=$backup/config/config.yml
    [[ -f $source_config ]] || { echo "Brak pliku $source_config w kopii." >&2; exit 1; }
    docker inspect blocky >/dev/null 2>&1 || { echo 'Brak kontenera blocky.' >&2; exit 1; }
    image=$(docker inspect --format '{{.Config.Image}}' blocky)
    cp -p "$base/config.yml" "$base/config.yml.pre-restore-$stamp"
    # Keep the inode: the running container bind-mounts this single file.
    cat "$source_config" > "$base/config.yml"
    if ! docker run --rm --network host --mount "type=bind,src=$base/config.yml,dst=/app/config.yml,readonly" \
        "$image" validate --config /app/config.yml; then
        cat "$base/config.yml.pre-restore-$stamp" > "$base/config.yml"
        echo 'Kopia nie przeszła walidacji; przywrócono poprzednią konfigurację.' >&2
        exit 1
    fi
    if ! docker restart blocky >/dev/null || ! wait_blocky; then
        # Poprawna składniowo konfiguracja też może nie wstać (porty, listy, cache).
        cat "$base/config.yml.pre-restore-$stamp" > "$base/config.yml"
        docker restart blocky >/dev/null 2>&1 || true
        echo 'Blocky nie wstał na odtworzonej konfiguracji; przywrócono poprzednią.' >&2
        exit 1
    fi
    echo "Odtworzono konfigurację z $source_config (poprzednia: $base/config.yml.pre-restore-$stamp)."
fi

if $do_database; then
    dump=$backup/mariadb.sql
    [[ -s $dump ]] || { echo "Brak lub pusty plik $dump w kopii." >&2; exit 1; }
    docker inspect blocky-db >/dev/null 2>&1 || { echo 'Brak kontenera blocky-db.' >&2; exit 1; }
    scope=''
    if [[ -f $backup/mariadb.sql.scope ]]; then scope=$(<"$backup/mariadb.sql.scope"); fi
    if [[ $scope == incomplete ]]; then
        echo 'Ta kopia jest niekompletna: zrzut bazy został przerwany w trakcie aktualizacji. Nie odtwarzam.' >&2
        exit 1
    fi
    if [[ -z $scope ]]; then
        # Starsze kopie nie mają znacznika. Pełny zrzut (--all-databases) rozpoznajemy po schemacie
        # mysql: samo CREATE DATABASE występuje również w zrzucie --databases blocky.
        # Backtick zapisujemy jako \140, żeby wzorzec pozostał zwykłym tekstem.
        bt=$(printf '\140')
        if grep -qE "^USE ${bt}mysql${bt}|^CREATE DATABASE .*${bt}mysql${bt}" "$dump"; then
            scope=all-databases
        else
            scope=blocky-only
        fi
    fi
    has_root=true
    if ! docker exec blocky-db sh -c 'test -n "$MARIADB_ROOT_PASSWORD"' >/dev/null 2>&1; then has_root=false; fi
    has_use=false
    if grep -q '^USE ' "$dump"; then has_use=true; fi
    has_create=false
    if grep -q '^CREATE DATABASE' "$dump"; then has_create=true; fi
    if [[ $scope == all-databases ]]; then
        if ! $has_root; then
            echo 'Ta kopia obejmuje wszystkie bazy i wymaga hasła root, którego kontener nie zna.' >&2
            exit 1
        fi
        echo 'Uwaga: kopia obejmuje wszystkie bazy — tabele uprawnień wrócą do stanu z chwili kopii.' >&2
        echo 'Jeśli hasło w mariadb.env zmieniło się po kopii, odtwórz je z katalogu kopii.' >&2
        password_var=MARIADB_ROOT_PASSWORD
        db_user=root
        db_extra=''
    elif $has_root; then
        password_var=MARIADB_ROOT_PASSWORD
        db_user=root
        if $has_use; then db_extra=''; else db_extra=blocky; fi
    else
        if $has_create; then
            # Zrzut wykonany przez root (--databases blocky) zawiera CREATE DATABASE, którego
            # właściciel schematu nie wykona — odmawiamy zamiast ryzykować częściowe odtworzenie.
            echo 'Ta kopia była wykonana przez root i wymaga hasła root, którego kontener nie zna.' >&2
            echo 'Ustaw MARIADB_ROOT_PASSWORD w mariadb.env albo użyj kopii wykonanej przez właściciela.' >&2
            exit 1
        fi
        echo 'Brak hasła root — odtwarzam bazę blocky jako jej właściciel.' >&2
        password_var=MARIADB_PASSWORD
        db_user=blocky
        db_extra=blocky
    fi
    docker stop blocky >/dev/null 2>&1 || true
    restore_ok=true
    restore_as "$password_var" "$db_user" "$db_extra" || restore_ok=false
    docker start blocky >/dev/null 2>&1 || true
    $restore_ok || { echo 'Odtwarzanie bazy nie powiodło się.' >&2; exit 1; }
    # Po odtworzeniu sprawdzamy, czy hasło z mariadb.env nadal działa i czy schemat ma tabele.
    if ! tables=$(docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD" mariadb --user=blocky --database=blocky --batch --skip-column-names -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()"'); then
        echo 'Po odtworzeniu użytkownik blocky nie loguje się hasłem z mariadb.env.' >&2
        echo 'Pełny zrzut przywraca też tabele uprawnień — hasła wróciły do stanu z kopii.' >&2
        exit 1
    fi
    if [[ ! $tables =~ ^[0-9]+$ || $tables == 0 ]]; then
        echo "Uwaga: schemat blocky ma $tables tabel po odtworzeniu." >&2
    fi
    wait_blocky
    echo "Odtworzono bazę z $dump (zakres: $scope)."
fi

if $do_grafana; then
    data=$backup/blocky-grafana-data
    [[ -d $data ]] || { echo "Brak katalogu $data w kopii." >&2; exit 1; }
    docker inspect blocky-grafana >/dev/null 2>&1 || { echo 'Brak kontenera blocky-grafana.' >&2; exit 1; }
    image=$(docker inspect --format '{{.Config.Image}}' blocky-grafana)
    # Właściciel plików musi zgadzać się z użytkownikiem obrazu: kopie z `docker cp` bez -a są
    # własnością roota, a Grafana (UID 472) nie zapisałaby wtedy swojej bazy i nie wstałaby.
    owner=$(docker run --rm --entrypoint sh "$image" -c 'echo "$(id -u):$(id -g)"' 2>/dev/null || true)
    [[ $owner =~ ^[0-9]+:[0-9]+$ ]] || { echo "Nie udało się ustalić właściciela plików obrazu $image." >&2; exit 1; }
    docker stop blocky-grafana >/dev/null
    # Najpierw kopiujemy do katalogu tymczasowego w wolumenie i dopiero potem
    # podmieniamy zawartość: nieudana kopia nie może zostawić pustego wolumenu.
    # Kontener Grafany działa jako UID 472, więc kopiujemy jako root.
    if ! docker run --rm --user 0 --entrypoint sh \
        --mount type=volume,src=blocky_grafana_data,dst=/dst \
        --mount "type=bind,src=$data,dst=/src,readonly" \
        "$image" -c "set -e
            rm -rf /dst/.restore-tmp
            mkdir /dst/.restore-tmp
            cp -a /src/. /dst/.restore-tmp/
            find /dst -mindepth 1 -maxdepth 1 ! -name .restore-tmp -exec rm -rf {} +
            find /dst/.restore-tmp -mindepth 1 -maxdepth 1 -exec mv {} /dst/ \;
            rmdir /dst/.restore-tmp
            chown -R $owner /dst"; then
        docker start blocky-grafana >/dev/null
        echo 'Odtwarzanie wolumenu Grafany nie powiodło się; dane pozostały bez zmian.' >&2
        exit 1
    fi
    docker start blocky-grafana >/dev/null
    grafana_ready=false
    for ((attempt=0; attempt<60; attempt++)); do
        if curl --max-time 3 -fsS http://127.0.0.1:3001/api/health >/dev/null 2>&1; then
            grafana_ready=true; break
        fi
        sleep 2
    done
    if ! $grafana_ready; then
        echo 'Wolumen Grafany odtworzono, ale Grafana nie odpowiada na http://127.0.0.1:3001/api/health.' >&2
        exit 1
    fi
    echo "Odtworzono dane Grafany z $data."
fi
