#!/usr/bin/env bash
# Restore a BlockySetup backup created by update.py (or migrate.py).
# Restoring a database or a Grafana volume overwrites current data, so those
# targets require --yes; the configuration restore keeps a copy of what it replaces.
set -euo pipefail

usage() {
    echo 'Użycie: bash restore.sh --backup KATALOG [--config] [--database] [--grafana] [--all] [--yes]' >&2
}

# Każdy argument to osobna linia komunikatu.
die() {
    printf '%s\n' "$@" >&2
    exit 1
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
base=/opt/blocky
# Zrzut bezpieczeństwa bazy trzymamy poza odtwarzaną kopią i poza wzorcem znacznika czasu,
# więc retention.py nie usunie go razem ze starymi kopiami. Sam jest poprawnym katalogiem
# `--backup` dla --database.
safety_root=/opt/blocky-backups

wait_blocky() {
    for ((attempt=0; attempt<60; attempt++)); do
        if docker exec blocky /app/blocky healthcheck >/dev/null 2>&1; then return 0; fi
        sleep 2
    done
    echo 'Blocky nie przeszedł healthcheck po odtworzeniu.' >&2
    return 1
}

wait_grafana() {
    for ((attempt=0; attempt<60; attempt++)); do
        if curl --max-time 3 -fsS http://127.0.0.1:3001/api/health >/dev/null 2>&1; then return 0; fi
        sleep 2
    done
    return 1
}

# $1: nazwa zmiennej z hasłem wewnątrz kontenera, $2: użytkownik, $3: dodatkowe argumenty.
restore_as() {
    docker exec -i blocky-db sh -c "MYSQL_PWD=\"\$$1\" exec mariadb -u $2 $3" < "$dump"
}

# ---------------------------------------------------------------------------
# Kontrola wstępna: każdy cel sprawdzamy, zanim cokolwiek zmienimy. Dzięki temu --all
# nie podmieni konfiguracji, gdy w kopii brakuje zrzutu bazy albo danych Grafany,
# a zły wolumen lub błędne hasło zatrzymają skrypt przed zatrzymaniem usług.
# Kontrola zegara zostaje po niej, bo time-sync.sh --ensure-deps potrafi doinstalować
# pakiety, a od błędnego wywołania nie ma czego naprawiać.
# ---------------------------------------------------------------------------
blocky_image=''
config_source=''
if $do_config; then
    config_source=$backup/config/config.yml
    [[ -f $config_source ]] || die "Brak pliku $config_source w kopii."
    docker inspect blocky >/dev/null 2>&1 || die 'Brak kontenera blocky.'
    blocky_image=$(docker inspect --format '{{.Config.Image}}' blocky)
fi

dump=''
db_scope=''
db_password_var=''
db_user=''
db_extra=''
db_dump_args=''
if $do_database; then
    dump=$backup/mariadb.sql
    [[ -s $dump ]] || die "Brak lub pusty plik $dump w kopii."
    # Sam rozmiar nie wystarczy: zapis na pełnym dysku albo przerwany zrzut zostawia
    # niepusty, ale bezużyteczny plik.
    grep -qE '^(USE |CREATE DATABASE|CREATE TABLE|INSERT INTO|-- MariaDB dump|-- MySQL dump)' "$dump" ||
        die "Plik $dump nie wygląda na zrzut MariaDB; nie odtwarzam."
    if ! grep -q '^-- Dump completed on' "$dump"; then
        echo "Uwaga: $dump nie ma znacznika końca zrzutu; kopia może być ucięta." >&2
    fi
    docker inspect blocky-db >/dev/null 2>&1 || die 'Brak kontenera blocky-db.'
    db_scope=''
    if [[ -f $backup/mariadb.sql.scope ]]; then db_scope=$(<"$backup/mariadb.sql.scope"); fi
    if [[ $db_scope == incomplete ]]; then
        die 'Ta kopia jest niekompletna: zrzut bazy został przerwany w trakcie aktualizacji. Nie odtwarzam.'
    fi
    if [[ -z $db_scope ]]; then
        # Starsze kopie nie mają znacznika. Pełny zrzut (--all-databases) rozpoznajemy po schemacie
        # mysql: samo CREATE DATABASE występuje również w zrzucie --databases blocky.
        # Backtick zapisujemy jako \140, żeby wzorzec pozostał zwykłym tekstem.
        bt=$(printf '\140')
        if grep -qE "^USE ${bt}mysql${bt}|^CREATE DATABASE .*${bt}mysql${bt}" "$dump"; then
            db_scope=all-databases
        else
            db_scope=blocky-only
        fi
    fi
    has_root=true
    if ! docker exec blocky-db sh -c 'test -n "$MARIADB_ROOT_PASSWORD"' >/dev/null 2>&1; then has_root=false; fi
    has_use=false
    if grep -q '^USE ' "$dump"; then has_use=true; fi
    has_create=false
    if grep -q '^CREATE DATABASE' "$dump"; then has_create=true; fi
    if [[ $db_scope == all-databases ]]; then
        $has_root || die 'Ta kopia obejmuje wszystkie bazy i wymaga hasła root, którego kontener nie zna.'
        echo 'Uwaga: kopia obejmuje wszystkie bazy — tabele uprawnień wrócą do stanu z chwili kopii.' >&2
        echo 'Jeśli hasło w mariadb.env zmieniło się po kopii, odtwórz je z katalogu kopii.' >&2
        db_password_var=MARIADB_ROOT_PASSWORD
        db_user=root
        db_extra=''
        db_dump_args='--all-databases --single-transaction --quick --routines --events --triggers'
    elif $has_root; then
        db_password_var=MARIADB_ROOT_PASSWORD
        db_user=root
        if $has_use; then db_extra=''; else db_extra=blocky; fi
        db_dump_args='--databases blocky --single-transaction --quick --routines --events --triggers'
    else
        if $has_create; then
            # Zrzut wykonany przez root (--databases blocky) zawiera CREATE DATABASE, którego
            # właściciel schematu nie wykona — odmawiamy zamiast ryzykować częściowe odtworzenie.
            die 'Ta kopia była wykonana przez root i wymaga hasła root, którego kontener nie zna.' \
                'Ustaw MARIADB_ROOT_PASSWORD w mariadb.env albo użyj kopii wykonanej przez właściciela.'
        fi
        echo 'Brak hasła root — odtwarzam bazę blocky jako jej właściciel.' >&2
        db_password_var=MARIADB_PASSWORD
        db_user=blocky
        db_extra=blocky
        db_dump_args='--single-transaction --quick blocky'
    fi
    # Konto, którym zaimportujemy zrzut, sprawdzamy z góry: błędne hasło w mariadb.env ma
    # wyjść przed zatrzymaniem Blocky, a nie w połowie importu.
    if ! docker exec blocky-db sh -c "MYSQL_PWD=\"\$$db_password_var\" exec mariadb -u $db_user -e 'SELECT 1'" >/dev/null 2>&1; then
        die "Użytkownik $db_user nie loguje się hasłem z mariadb.env; nie odtwarzam."
    fi
fi

grafana_data=''
grafana_image=''
grafana_volume=''
grafana_owner=''
if $do_grafana; then
    grafana_data=$backup/blocky-grafana-data
    [[ -d $grafana_data ]] || die "Brak katalogu $grafana_data w kopii."
    [[ -n $(ls -A "$grafana_data") ]] || die "Katalog $grafana_data w kopii jest pusty; nie kasuję danych Grafany."
    docker inspect blocky-grafana >/dev/null 2>&1 || die 'Brak kontenera blocky-grafana.'
    grafana_image=$(docker inspect --format '{{.Config.Image}}' blocky-grafana)
    # Nazwę wolumenu bierzemy z kontenera: zaszyta na stałe nazwa mogłaby wskazać inny wolumen
    # niż ten, którego naprawdę używa bieżąca Grafana.
    grafana_mount=$(docker inspect --format '{{range .Mounts}}{{if or (eq .Destination "/var/lib/grafana") (eq .Destination "/var/lib/grafana/")}}{{.Type}} {{.Name}}{{end}}{{end}}' blocky-grafana)
    [[ $grafana_mount == volume\ * ]] ||
        die "Kontener blocky-grafana nie montuje wolumenu w /var/lib/grafana (odczyt: ${grafana_mount:-brak}); nie odtwarzam."
    grafana_volume=${grafana_mount#volume }
    [[ -n $grafana_volume ]] || die 'Kontener blocky-grafana montuje wolumen bez nazwy; nie odtwarzam.'
    # Właściciel plików musi zgadzać się z użytkownikiem obrazu: kopie z `docker cp` bez -a są
    # własnością roota, a Grafana (UID 472) nie zapisałaby wtedy swojej bazy i nie wstałaby.
    grafana_owner=$(docker run --rm --entrypoint sh "$grafana_image" -c 'echo "$(id -u):$(id -g)"' 2>/dev/null || true)
    [[ $grafana_owner =~ ^[0-9]+:[0-9]+$ ]] || die "Nie udało się ustalić właściciela plików obrazu $grafana_image."
    # Pozostałości przerwanego odtwarzania: .restore-old może być jedyną ocalałą kopią danych,
    # więc kolejna próba ich nie kasuje — wymaga ręcznego rozstrzygnięcia.
    if ! docker run --rm --user 0 --entrypoint sh \
        --mount "type=volume,src=$grafana_volume,dst=/dst" "$grafana_image" -c '
            # blockysetup:leftovers
            [ ! -e /dst/.restore-old ] && [ ! -e /dst/.restore-tmp ]'; then
        die "Wolumen $grafana_volume zawiera pozostałości przerwanego odtwarzania (.restore-old lub .restore-tmp)." \
            "Sprawdź je przed ponowną próbą: docker run --rm --user 0 --entrypoint sh --mount type=volume,src=$grafana_volume,dst=/dst $grafana_image -c 'ls -la /dst/.restore-old /dst/.restore-tmp'"
    fi
fi

# Zły zegar hosta psuje DoH, pobieranie list i wykresy Grafany. Kontrola przed pierwszą
# zmianą: skrypt przerywa, gdy zegara nie da się zsynchronizować. `--ensure-deps` doinstalowuje
# pakiety, bez których timedatectl w ogóle nie działa (dbus) i nikt nie pilnuje zegara po
# restarcie (systemd-timesyncd). Trybu tylko do odczytu tu nie ma: każde uruchomienie zmienia.
bash "$repo/scripts/time-sync.sh" --ensure-deps
# Znacznik czasu bierzemy po kontroli zegara: nazwy kopii konfiguracji i zrzutu
# bezpieczeństwa dostaną czas z już poprawionego zegara.
stamp=$(date -u +%Y%m%dT%H%M%S%6NZ)

if $do_config; then
    cp -p "$base/config.yml" "$base/config.yml.pre-restore-$stamp"
    # Keep the inode: the running container bind-mounts this single file.
    cat "$config_source" > "$base/config.yml"
    if ! docker run --rm --network host --mount "type=bind,src=$base/config.yml,dst=/app/config.yml,readonly" \
        "$blocky_image" validate --config /app/config.yml; then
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
    echo "Odtworzono konfigurację z $config_source (poprzednia: $base/config.yml.pre-restore-$stamp)."
fi

if $do_database; then
    # Blocky zatrzymujemy na czas zrzutu i importu: nic nie dopisuje się do bazy w połowie.
    docker stop blocky >/dev/null 2>&1 || true
    if [[ ! -d $safety_root ]]; then
        mkdir -p "$safety_root"
        chmod 0700 "$safety_root"
    fi
    safety_dir=$safety_root/pre-restore-$stamp
    mkdir -p "$safety_dir"
    chmod 0700 "$safety_dir"
    safety_dump=$safety_dir/mariadb.sql
    # Znacznik zakresu piszemy przed zrzutem: przerwany zrzut zostawi katalog, który sam
    # restore.sh rozpozna jako niekompletną kopię i odmówi użycia go do odtworzenia.
    printf 'incomplete\n' > "$safety_dir/mariadb.sql.scope"
    if ! docker exec blocky-db sh -c "MYSQL_PWD=\"\$$db_password_var\" exec mariadb-dump -u $db_user $db_dump_args" > "$safety_dump"; then
        docker start blocky >/dev/null 2>&1 || true
        die 'Zrzut bezpieczeństwa bazy nie powiódł się; nic nie zaimportowano. Blocky uruchomiony ponownie.' \
            "Plik: $safety_dump"
    fi
    if ! grep -q '^-- Dump completed on' "$safety_dump"; then
        docker start blocky >/dev/null 2>&1 || true
        die "Zrzut bezpieczeństwa $safety_dump jest niekompletny; nic nie zaimportowano. Blocky uruchomiony ponownie."
    fi
    printf '%s\n' "$db_scope" > "$safety_dir/mariadb.sql.scope"
    restore_ok=true
    restore_as "$db_password_var" "$db_user" "$db_extra" || restore_ok=false
    if ! $restore_ok; then
        # Baza może być częściowo odtworzona, więc Blocky zostaje zatrzymany: start na takiej
        # bazie dopisałby wpisy do niepełnych tabel i utrudnił powrót.
        die 'Odtwarzanie bazy nie powiodło się.' \
            'Blocky pozostaje zatrzymany: baza może być częściowo odtworzona.' \
            "Zrzut bezpieczeństwa stanu sprzed odtwarzania: $safety_dir" \
            "Powrót do poprzedniego stanu: bash restore.sh --backup $safety_dir --database --yes"
    fi
    # Po odtworzeniu sprawdzamy, czy hasło z mariadb.env nadal działa i czy schemat ma tabele.
    if ! tables=$(docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD" mariadb --user=blocky --database=blocky --batch --skip-column-names -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()"'); then
        docker start blocky >/dev/null 2>&1 || true
        die 'Po odtworzeniu użytkownik blocky nie loguje się hasłem z mariadb.env.' \
            'Pełny zrzut przywraca też tabele uprawnień — hasła wróciły do stanu z kopii.'
    fi
    if [[ ! $tables =~ ^[0-9]+$ || $tables == 0 ]]; then
        echo "Uwaga: schemat blocky ma $tables tabel po odtworzeniu." >&2
    fi
    docker start blocky >/dev/null 2>&1 || true
    wait_blocky
    echo "Odtworzono bazę z $dump (zakres: $db_scope)."
    echo "Zrzut bezpieczeństwa stanu sprzed odtwarzania: $safety_dir (usuń, gdy potwierdzisz dane)."
fi

if $do_grafana; then
    # Podmiana w czterech krokach, każdy w osobnym kontenerze:
    #   1. kopia trafia do .restore-tmp i tam dostaje właściciela obrazu — stare dane nietknięte,
    #   2. stare dane jadą do .restore-old, nowe z .restore-tmp na miejsce (same rename'y),
    #   3. Grafana startuje; dopiero zdrowa Grafana pozwala usunąć .restore-old,
    #   4. jeśli nie wstanie albo podmiana się wyłoży, wracamy do .restore-old.
    # Kod wyjścia 11 oznacza porażkę po zakończeniu kroku 2: w /dst jest już tylko to, co
    # przyszło z .restore-tmp, więc powrót może to bezpiecznie odłożyć.
    grafana_swap_script=$(cat <<'SWAP'
        # blockysetup:swap
        set -e
        owner=$1
        [ ! -e /dst/.restore-old ] && [ ! -e /dst/.restore-tmp ] || exit 3
        mkdir /dst/.restore-tmp
        cp -a /src/. /dst/.restore-tmp/
        [ -n "$(ls -A /dst/.restore-tmp)" ] || exit 12
        chown -R "$owner" /dst/.restore-tmp
        mkdir /dst/.restore-old
        for item in /dst/* /dst/.[!.]* /dst/..?*; do
            case $item in /dst/.restore-tmp|/dst/.restore-old) continue ;; esac
            [ -e "$item" ] || [ -L "$item" ] || continue
            mv "$item" /dst/.restore-old/
        done
        for item in /dst/.restore-tmp/* /dst/.restore-tmp/.[!.]* /dst/.restore-tmp/..?*; do
            [ -e "$item" ] || [ -L "$item" ] || continue
            mv "$item" /dst/ || exit 11
        done
        rmdir /dst/.restore-tmp || exit 11
SWAP
    )
    # Po zakończeniu kroku 2 w /dst nie ma nic poza .restore-old, więc wszystko, co leży
    # w /dst, pochodzi z kopii albo dopisała to Grafana: odkładamy to, nic nie kasujemy.
    grafana_rollback_swap_script=$(cat <<'ROLLBACK_SWAP'
        # blockysetup:rollback-swap
        set -e
        [ -d /dst/.restore-old ] || { echo "brak .restore-old" >&2; exit 1; }
        [ -d /dst/.restore-tmp ] || mkdir /dst/.restore-tmp
        for item in /dst/* /dst/.[!.]* /dst/..?*; do
            case $item in /dst/.restore-old|/dst/.restore-tmp) continue ;; esac
            [ -e "$item" ] || [ -L "$item" ] || continue
            mv "$item" /dst/.restore-tmp/
        done
        for item in /dst/.restore-old/* /dst/.restore-old/.[!.]* /dst/.restore-old/..?*; do
            [ -e "$item" ] || [ -L "$item" ] || continue
            mv "$item" /dst/
        done
        rmdir /dst/.restore-old
        rm -rf /dst/.restore-tmp
ROLLBACK_SWAP
    )
    # Porażka przed zakończeniem kroku 2: w /dst mogą zostać nieprzeniesione stare wpisy,
    # więc kasujemy wyłącznie .restore-tmp, a z .restore-old wracamy tym, co się przeniosło.
    grafana_rollback_prepare_script=$(cat <<'ROLLBACK_PREPARE'
        # blockysetup:rollback-prepare
        set -e
        if [ -d /dst/.restore-old ]; then
            for item in /dst/.restore-old/* /dst/.restore-old/.[!.]* /dst/.restore-old/..?*; do
                [ -e "$item" ] || [ -L "$item" ] || continue
                mv "$item" /dst/
            done
            rmdir /dst/.restore-old
        fi
        rm -rf /dst/.restore-tmp
ROLLBACK_PREPARE
    )
    grafana_cleanup_script=$(cat <<'CLEANUP'
        # blockysetup:cleanup
        set -e
        rm -rf /dst/.restore-old /dst/.restore-tmp
CLEANUP
    )
    # $1: skrypt sh, $2: argument skryptu, $3: with-source dokłada kopię jako /src.
    grafana_volume_run() {
        local script=$1 arg=$2
        local mounts=(--mount "type=volume,src=$grafana_volume,dst=/dst")
        if [[ ${3-} == with-source ]]; then
            mounts+=(--mount "type=bind,src=$grafana_data,dst=/src,readonly")
        fi
        docker run --rm --user 0 --entrypoint sh "${mounts[@]}" "$grafana_image" -c "$script" sh "$arg"
    }

    docker stop blocky-grafana >/dev/null
    swap_status=0
    grafana_volume_run "$grafana_swap_script" "$grafana_owner" with-source || swap_status=$?
    case $swap_status in
        0) ;;
        3)
            docker start blocky-grafana >/dev/null 2>&1 || true
            die "Wolumen $grafana_volume zawiera pozostałości przerwanego odtwarzania; nic nie zmieniono."
            ;;
        11)
            if grafana_volume_run "$grafana_rollback_swap_script" ''; then
                docker start blocky-grafana >/dev/null 2>&1 || true
                die 'Podmiana wolumenu Grafany nie powiodła się; przywrócono dane sprzed odtwarzania.'
            fi
            die 'Podmiana wolumenu Grafany nie powiodła się i powrót do poprzednich danych też się nie udał.' \
                "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume. Grafana pozostaje zatrzymana."
            ;;
        125)
            docker start blocky-grafana >/dev/null 2>&1 || true
            die 'Nie udało się uruchomić kontenera podmieniającego wolumen Grafany; wolumen nie był zmieniany.'
            ;;
        *)
            if grafana_volume_run "$grafana_rollback_prepare_script" ''; then
                docker start blocky-grafana >/dev/null 2>&1 || true
                die "Kopiowanie danych Grafany nie powiodło się (kod $swap_status); wolumen nie został zmieniony."
            fi
            die "Kopiowanie danych Grafany nie powiodło się (kod $swap_status) i sprzątanie też się nie udało." \
                "Sprawdź /var/lib/grafana/.restore-tmp w wolumenie $grafana_volume. Grafana pozostaje zatrzymana."
            ;;
    esac
    if ! docker start blocky-grafana >/dev/null; then
        die 'Dane Grafany odtworzono, ale kontener blocky-grafana nie wystartował.' \
            "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume."
    fi
    if wait_grafana; then
        if grafana_volume_run "$grafana_cleanup_script" ''; then
            echo "Odtworzono dane Grafany z $grafana_data (wolumen $grafana_volume)."
        else
            die "Odtworzono dane Grafany z $grafana_data (wolumen $grafana_volume), ale nie udało się usunąć .restore-old." \
                "Usuń je ręcznie przed kolejnym odtwarzaniem: docker run --rm --user 0 --entrypoint sh --mount type=volume,src=$grafana_volume,dst=/dst $grafana_image -c 'rm -rf /dst/.restore-old /dst/.restore-tmp'"
        fi
    else
        # Odtworzone dane nie wstały: poprzednie są nienaruszone w .restore-old, więc wracamy.
        docker stop blocky-grafana >/dev/null 2>&1 || true
        if grafana_volume_run "$grafana_rollback_swap_script" ''; then
            docker start blocky-grafana >/dev/null 2>&1 || true
            if wait_grafana; then
                die 'Grafana nie odpowiada na http://127.0.0.1:3001/api/health po odtworzeniu; przywrócono dane sprzed odtwarzania.' \
                    "Kopia nadal jest w $grafana_data."
            fi
            die 'Grafana nie odpowiada po odtworzeniu i po powrocie do poprzednich danych też nie.' \
                "Kopia: $grafana_data."
        fi
        die 'Grafana nie odpowiada po odtworzeniu, a powrót do poprzednich danych się nie udał.' \
            "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume. Grafana pozostaje zatrzymana."
    fi
fi
