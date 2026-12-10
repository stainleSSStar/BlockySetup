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
        --backup) backup=${2:-}; shift 2 ;;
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
    docker restart blocky >/dev/null
    wait_blocky
    echo "Odtworzono konfigurację z $source_config (poprzednia: $base/config.yml.pre-restore-$stamp)."
fi

if $do_database; then
    dump=$backup/mariadb.sql
    [[ -s $dump ]] || { echo "Brak lub pusty plik $dump w kopii." >&2; exit 1; }
    docker inspect blocky-db >/dev/null 2>&1 || { echo 'Brak kontenera blocky-db.' >&2; exit 1; }
    docker stop blocky >/dev/null 2>&1 || true
    docker exec -i blocky-db sh -c 'MYSQL_PWD="$MARIADB_ROOT_PASSWORD" exec mariadb -u root' < "$dump"
    docker start blocky >/dev/null
    wait_blocky
    echo "Odtworzono bazę z $dump."
fi

if $do_grafana; then
    data=$backup/blocky-grafana-data
    [[ -d $data ]] || { echo "Brak katalogu $data w kopii." >&2; exit 1; }
    docker inspect blocky-grafana >/dev/null 2>&1 || { echo 'Brak kontenera blocky-grafana.' >&2; exit 1; }
    image=$(docker inspect --format '{{.Config.Image}}' blocky-grafana)
    docker stop blocky-grafana >/dev/null
    docker run --rm --entrypoint sh \
        --mount type=volume,src=blocky_grafana_data,dst=/dst \
        --mount "type=bind,src=$data,dst=/src,readonly" \
        "$image" -c 'find /dst -mindepth 1 -delete; cp -a /src/. /dst/'
    docker start blocky-grafana >/dev/null
    for ((attempt=0; attempt<60; attempt++)); do
        if curl --max-time 3 -fsS http://127.0.0.1:3001/api/health >/dev/null 2>&1; then break; fi
        sleep 2
    done
    echo "Odtworzono dane Grafany z $data."
fi
