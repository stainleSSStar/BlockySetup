#!/usr/bin/env bash
# Restore a BlockySetup backup created by update.py (or migrate.py).
# Restoring a database or a Grafana volume overwrites current data, so those
# targets require --yes; the configuration restore keeps a copy of what it replaces.
set -euo pipefail

usage() {
    echo 'Użycie: bash restore.sh --backup KATALOG [--config] [--database] [--grafana] [--all] [--yes] [--allow-incomplete-dump] [--allow-empty-schema] [--allow-missing-log-entries]' >&2
}

# Każdy argument to osobna linia komunikatu.
die() {
    printf '%s\n' "$@" >&2
    exit 1
}

backup=''
do_config=false
do_database=false
do_grafana=false
confirmed=false
allow_incomplete_dump=false
allow_empty_schema=false
allow_missing_log_entries=false
while [[ $# -gt 0 ]]; do
    case $1 in
        --backup) [[ $# -ge 2 ]] || { usage; exit 2; }; backup=$2; shift 2 ;;
        --config) do_config=true; shift ;;
        --database) do_database=true; shift ;;
        --grafana) do_grafana=true; shift ;;
        --all) do_config=true; do_database=true; do_grafana=true; shift ;;
        --yes) confirmed=true; shift ;;
        --allow-incomplete-dump) allow_incomplete_dump=true; shift ;;
        --allow-empty-schema) allow_empty_schema=true; shift ;;
        --allow-missing-log-entries) allow_missing_log_entries=true; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage; exit 2 ;;
    esac
done
# Kontrola roota po parsowaniu: `--help` i błędne wywołanie działają bez uprawnień.
[[ $EUID -eq 0 ]] || { echo 'Uruchom jako root.' >&2; exit 1; }
[[ -n $backup && -d $backup ]] || { echo 'Podaj istniejący katalog kopii (--backup).' >&2; exit 1; }
$do_config || $do_database || $do_grafana || { usage; exit 1; }
if ($do_database || $do_grafana) && ! $confirmed; then
    echo 'Odtworzenie bazy lub wolumenu Grafany nadpisuje dane. Potwierdź flagą --yes.' >&2
    exit 1
fi
command -v docker >/dev/null || { echo 'Brak programu: docker' >&2; exit 1; }
command -v curl >/dev/null || { echo 'Brak programu: curl' >&2; exit 1; }
# Odtwarzamy lokalne /opt/blocky i lokalne kontenery: przy zdalnym demonie `docker inspect`
# opisywałby inny host niż ten, którego pliki zmieniamy.
if [[ -n ${DOCKER_HOST:-} || -n ${DOCKER_CONTEXT:-} ]]; then
    die 'restore.sh obsługuje tylko lokalny Docker (ustawione DOCKER_HOST albo DOCKER_CONTEXT).'
fi
docker_context=$(docker context show 2>/dev/null) || die 'Nie udało się ustalić kontekstu Dockera.'
docker_endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}' "$docker_context" 2>/dev/null) ||
    die 'Nie udało się odczytać punktu końcowego kontekstu Dockera.'
[[ $docker_endpoint == unix:///var/run/docker.sock ]] ||
    die "restore.sh wymaga lokalnego /var/run/docker.sock (kontekst $docker_context: $docker_endpoint)."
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
# Plik env opisujący żywą bazę: /opt/blocky/monitoring/mariadb.env albo jego kopia sprzed
# odtworzenia (gdy skrypt podmienił hasło na hasło z odtwarzanej kopii). Zrzut bezpieczeństwa
# musi opisywać bazę, którą zapisujemy, a nie bazę z odtwarzanej kopii.
db_live_env_file=$base/monitoring/mariadb.env
db_live_env_known=false
if [[ -f $db_live_env_file ]]; then db_live_env_known=true; fi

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

# MariaDB w kontenerze bazy. Hasło bierzemy z kontenera (z nim baza startowała), a gdy ono
# nie zadziała — z pliku env, który opisuje żywą bazę: po odtworzeniu wszystkich baz tabele
# uprawnień wracają do stanu z kopii i hasło z kontenera przestaje pasować. Hasło z pliku
# podajemy na standardowym wejściu, żeby nie trafiło do listy procesów na hoście.
# $1: program (mariadb / mariadb-dump), $2: argumenty, $3: plik ze standardowym wejściem.
db_mariadb() {
    local program=$1 arguments=$2 input=${3:-}
    if [[ -n $db_connect_password ]]; then
        if [[ -n $input ]]; then
            { printf '%s\n' "$db_connect_password"; cat "$input"; } |
                docker exec -i blocky-db sh -c "read -r MYSQL_PWD && export MYSQL_PWD && exec $program $arguments"
        else
            printf '%s\n' "$db_connect_password" |
                docker exec -i blocky-db sh -c "read -r MYSQL_PWD && export MYSQL_PWD && exec $program $arguments"
        fi
    elif [[ -n $input ]]; then
        docker exec -i blocky-db sh -c "MYSQL_PWD=\"\$$db_password_var\" exec $program $arguments" < "$input"
    else
        docker exec blocky-db sh -c "MYSQL_PWD=\"\$$db_password_var\" exec $program $arguments"
    fi
}

# Hasło z pliku env: $1 - plik, $2 - nazwa zmiennej (MARIADB_PASSWORD / MARIADB_ROOT_PASSWORD).
# Wartość bierzemy dosłownie z pliku, bez rozbierania cudzysłowów.
env_password() {
    [[ -r $1 ]] || return 0
    sed -n "s/^$2=//p" "$1" | head -n 1
}

# Katalog roboczy z kopiami baz Grafany sprzątamy zawsze: trzyma dane, których nie ma
# w kopii zapasowej użytkownika.
cleanup_grafana_workdir() {
    if [[ -n ${grafana_workdir:-} && -d ${grafana_workdir:-} ]]; then
        rm -rf "$grafana_workdir" || true
        grafana_workdir=''
    fi
}

# ---------------------------------------------------------------------------
# Kontrola wstępna: każdy cel sprawdzamy, zanim cokolwiek zmienimy. Dzięki temu --all
# nie podmieni konfiguracji, gdy w kopii brakuje zrzutu bazy albo danych Grafany,
# a zły wolumen lub błędne hasło zatrzymają skrypt przed zatrzymaniem usług.
# Kontrola zegara zostaje po niej, bo time-sync.sh --ensure-deps potrafi doinstalować
# pakiety, a od błędnego wywołania nie ma czego naprawiać.
# ---------------------------------------------------------------------------
blocky_image=''
blocky_was_running=true
config_source=''
env_source=''
config_ports_differ=false
if $do_config; then
    config_source=$backup/config/config.yml
    [[ -f $config_source ]] || die "Brak pliku $config_source w kopii."
    command -v python3 >/dev/null || die 'Brak programu: python3 (kontrola pochodzenia kopii).'
    # Kopia musi pochodzić z tej instalacji: `containers.json` i `plan.json` opisują kontenery,
    # których dotyczyła kopia, a wolumeny danych i tryb sieci muszą zgadzać się z żywymi
    # kontenerami. Katalog z samym zrzutem bazy (np. pre-restore-*) nie jest kopią konfiguracji.
    if ! python3 - "$backup" "$base" <<'PY'
import json
import subprocess
import sys
from pathlib import Path

backup = Path(sys.argv[1])
base = Path(sys.argv[2])
problems = []
try:
    saved = json.loads((backup / 'containers.json').read_text())
    plan = json.loads((backup / 'plan.json').read_text())
except (OSError, ValueError) as error:
    print(f'  {error}', file=sys.stderr)
    raise SystemExit(1)
if not isinstance(saved, dict) or 'blocky' not in saved or not isinstance(plan, dict) or 'blocky' not in plan:
    problems.append('containers.json i plan.json muszą opisywać kontener blocky')
else:
    def inspect(name):
        proc = subprocess.run(['docker', 'inspect', name], capture_output=True, text=True)
        if proc.returncode != 0:
            return None
        try:
            return json.loads(proc.stdout)[0]
        except (ValueError, IndexError):
            return None

    def mount(container, destination):
        for item in (container or {}).get('Mounts') or []:
            if item.get('Destination') == destination:
                return (item.get('Type'), item.get('Name') or item.get('Source'))
        return None

    saved_blocky = saved['blocky'] if isinstance(saved['blocky'], dict) else {}
    live_blocky = inspect('blocky')
    if live_blocky is None:
        problems.append('brak kontenera blocky')
    else:
        config_mounts = [item for item in saved_blocky.get('Mounts') or []
                         if item.get('Destination') == '/app/config.yml']
        if not config_mounts or config_mounts[0].get('Source') != str(base / 'config.yml'):
            problems.append(f'kopia nie montowała {base / "config.yml"} w /app/config.yml')
        live_config_mounts = [item for item in (live_blocky.get('Mounts') or [])
                              if item.get('Destination') == '/app/config.yml']
        if not live_config_mounts or live_config_mounts[0].get('Source') != str(base / 'config.yml'):
            problems.append(f'żywy kontener blocky nie montuje {base / "config.yml"} w /app/config.yml')
        if mount(saved_blocky, '/app/cache') != mount(live_blocky, '/app/cache'):
            problems.append('wolumen cache Blocky w kopii różni się od żywego kontenera')
        saved_network = (saved_blocky.get('HostConfig') or {}).get('NetworkMode')
        live_network = (live_blocky.get('HostConfig') or {}).get('NetworkMode')
        if saved_network != live_network:
            problems.append('tryb sieci kontenera blocky w kopii różni się od żywego kontenera')
    saved_db = saved.get('blocky-db')
    if isinstance(saved_db, dict):
        live_db = inspect('blocky-db')
        if live_db is not None and mount(saved_db, '/var/lib/mysql') != mount(live_db, '/var/lib/mysql'):
            problems.append('wolumen bazy w kopii różni się od żywego kontenera')
for problem in problems:
    print(f'  {problem}', file=sys.stderr)
raise SystemExit(1 if problems else 0)
PY
    then
        die "Katalog $backup nie wygląda na kopię tej instalacji BlockySetup."
    fi
    docker inspect blocky >/dev/null 2>&1 || die 'Brak kontenera blocky.'
    blocky_image=$(docker inspect --format '{{.Config.Image}}' blocky)
    blocky_was_running=$(docker inspect --format '{{.State.Running}}' blocky)
    # DSN w queryLog niesie hasło z mariadb.env: odtwarzamy parę razem, inaczej historia DNS
    # przestałaby działać.
    if [[ -f $backup/config/monitoring/mariadb.env ]]; then
        env_source=$backup/config/monitoring/mariadb.env
    elif grep -q '^queryLog:' "$config_source"; then
        die "Kopia nie zawiera config/monitoring/mariadb.env, a config.yml ma sekcję queryLog z DSN." \
            'Hasło z kopii jest nieznane: odtworzenie samego config.yml złamałoby historię DNS.'
    fi
    # Inne porty nasłuchu zmieniają dostępność DNS dla całej sieci: wymagają jawnej zgody.
    # Bez PyYAML nie umiemy porównać portów, więc zachowujemy się zachowawczo.
    if ! python3 - "$base/config.yml" "$config_source" <<'PY'
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    raise SystemExit(2)
try:
    live = yaml.safe_load(Path(sys.argv[1]).read_text()) or {}
    saved = yaml.safe_load(Path(sys.argv[2]).read_text()) or {}
except (OSError, yaml.YAMLError):
    raise SystemExit(2)
raise SystemExit(0 if live.get('ports') == saved.get('ports') else 1)
PY
    then
        config_ports_differ=true
    fi
    if $config_ports_differ && ! $confirmed; then
        die 'Kopia zmienia porty nasłuchu Blocky (ports w config.yml). Sprawdź różnicę i potwierdź flagą --yes.' \
            "Obecna konfiguracja: $base/config.yml, kopia: $config_source"
    fi
fi

dump=''
# Roboczy katalog na kopie par (grafana.db, grafana.db-wal) liczanych przy odtwarzaniu.
grafana_workdir=''
db_scope=''
db_password_var=''
db_user=''
db_extra=''
db_dump_args=''
if $do_database; then
    dump=$backup/mariadb.sql
    [[ -s $dump ]] || die "Brak lub pusty plik $dump w kopii."
    # Backtick zapisujemy jako \140, żeby wzorzec pozostał zwykłym tekstem.
    bt=$(printf '\140')
    # Sam rozmiar nie wystarczy: zapis na pełnym dysku albo przerwany zrzut zostawia
    # niepusty, ale bezużyteczny plik.
    grep -qE '^(USE |CREATE DATABASE|CREATE TABLE|INSERT INTO|-- MariaDB dump|-- MySQL dump)' "$dump" ||
        die "Plik $dump nie wygląda na zrzut MariaDB; nie odtwarzam."
    # Znacznik zakresu z update.py: `incomplete` oznacza zrzut przerwany w trakcie aktualizacji.
    db_scope=''
    if [[ -f $backup/mariadb.sql.scope ]]; then db_scope=$(<"$backup/mariadb.sql.scope"); fi
    if [[ $db_scope == incomplete ]]; then
        die 'Ta kopia jest niekompletna: zrzut bazy został przerwany w trakcie aktualizacji. Nie odtwarzam.'
    fi
    if ! grep -q '^-- Dump completed on' "$dump"; then
        $allow_incomplete_dump || die "Zrzut $dump nie ma znacznika końca zrzutu; kopia może być ucięta." \
            'Odtworzenie uciętej kopii mogłoby usunąć dane, których nie da się już odtworzyć.' \
            'Jeśli wiesz, że kopia jest pełna, powtórz z --allow-incomplete-dump.'
    fi
    docker inspect blocky-db >/dev/null 2>&1 || die 'Brak kontenera blocky-db.'
    if [[ -z $db_scope ]]; then
        # Starsze kopie nie mają znacznika. Pełny zrzut (--all-databases) rozpoznajemy po schemacie
        # mysql: samo CREATE DATABASE występuje również w zrzucie --databases blocky.
        if grep -qE "^USE ${bt}mysql${bt}|^CREATE DATABASE .*${bt}mysql${bt}" "$dump"; then
            db_scope=all-databases
        else
            db_scope=blocky-only
        fi
    fi
    if [[ $db_scope == blocky-only-no-routines ]]; then
        echo 'Uwaga: kopia pochodzi ze zrzutu właściciela bazy — bez procedur, zdarzeń i wyzwalaczy.' >&2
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
        echo 'Uwaga: zrzut przywraca hasła z mysql.user, ale grafana.env pozostaje bez zmian.' >&2
        echo 'Datasource BlockyLogs w Grafanie (monitoring/grafana/provisioning/datasources/blocky.yml) czyta' >&2
        echo 'hasło z grafana.env i przestanie działać, dopóki hasła nie wrócą do spójności.' >&2
        echo 'Przywracają to dane Grafany (--grafana) albo ponowne uruchomienie install.sh.' >&2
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
    # Plik env towarzyszący zrzutowi, który odtwarzamy: kopia bezpieczeństwa trzyma go obok
    # zrzutu, a zwykła kopia w katalogu config/monitoring. Hasło z tego pliku opisuje bazę
    # zapisaną w zrzucie, więc to ono wraca razem z tabelą uprawnień.
    db_dump_env_file=''
    if [[ -f $backup/mariadb.env ]]; then
        db_dump_env_file=$backup/mariadb.env
    elif [[ -f $backup/config/monitoring/mariadb.env ]]; then
        db_dump_env_file=$backup/config/monitoring/mariadb.env
    fi
    # Tabele uprawnień wracają tylko ze zrzutem wszystkich baz: zrzut jednej bazy ich nie rusza.
    db_grants_restored=false
    if [[ $db_scope == all-databases ]]; then db_grants_restored=true; fi
    # Konto, którym zaimportujemy zrzut, sprawdzamy z góry: błędne hasło w mariadb.env ma
    # wyjść przed zatrzymaniem Blocky, a nie w połowie importu.
    # Najpierw hasło z kontenera (z nim baza startowała), a gdy ono nie pasuje — hasło z pliku
    # env, który opisuje żywą bazę.
    db_connect_password=''
    if ! db_mariadb mariadb "-u $db_user -e 'SELECT 1'" >/dev/null 2>&1; then
        db_connect_password=$(env_password "$db_live_env_file" "$db_password_var")
        if [[ -z $db_connect_password ]] ||
            ! db_mariadb mariadb "-u $db_user -e 'SELECT 1'" >/dev/null 2>&1; then
            db_connect_password=''
            die "Użytkownik $db_user nie loguje się hasłem z mariadb.env; nie odtwarzam."
        fi
    fi
    # Żywa baza ma tabelę log_entries: zrzut musi ją zawierać, inaczej po DROP zniknęłaby
    # cała historia DNS. Sprawdzamy to, zanim cokolwiek zmienimy.
    # Nazwy tabel i schematu podajemy jako literały tekstowe w cudzysłowie pojedynczym:
    # backtick w SQL to cudzysłów identyfikatora, a `blocky` nie jest kolumną
    # information_schema.tables, więc zapytanie z backtickami kończy się błędem.
    live_log_entries=$(db_mariadb mariadb "-u $db_user -N -B -e \"SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'blocky' AND table_name = 'log_entries'\"" 2>&1) ||
        die 'Nie udało się sprawdzić tabeli log_entries w żywej bazie; nie odtwarzam.' \
            "Baza pozostaje nietknięta. Odpowiedź bazy: $live_log_entries"
    [[ $live_log_entries =~ ^[0-9]+$ ]] ||
        die 'Zapytanie o tabelę log_entries zwróciło wynik, którego nie umiem odczytać; nie odtwarzam.' \
            "Baza pozostaje nietknięta. Odpowiedź bazy: $live_log_entries"
    # Wzorzec musi zaczynać się od CREATE TABLE: komentarz (`-- CREATE TABLE log_entries (`)
    # i sama instrukcja INSERT nie definiują tabeli, więc zrzut bez definicji nie wystarczy.
    # Nazwa tabeli musi kończyć się na granicy słowa: `log_entries_archive` to inna tabela.
    # Backtick bierzemy z ${bt}: w wyrażeniu regularnym jest znakiem dosłownym.
    log_entries_pattern="^CREATE TABLE (IF NOT EXISTS )?${bt}?log_entries${bt}?([ (]|$)"
    if [[ $live_log_entries =~ ^[1-9][0-9]*$ ]] &&
        ! grep -qiE "$log_entries_pattern" "$dump"; then
        if $allow_missing_log_entries; then
            echo 'UWAGA: zrzut nie zawiera definicji tabeli log_entries, a żywa baza ją ma.' >&2
            echo 'Odtwarzam mimo to (--allow-missing-log-entries): historia DNS zniknie z bazy.' >&2
        else
            die "Kopia nie zawiera tabeli log_entries, a żywa baza ją ma; nie odtwarzam." \
                "Baza pozostaje nietknięta. Zrzut: $dump" \
                'Jeśli kopia pochodzi sprzed włączenia queryLog, powtórz z --allow-missing-log-entries.'
        fi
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
    # Znacznik kompletności z update.py: przerwane `docker cp` zostawia niepusty, ale niepełny
    # katalog, na którym Grafana wstałaby ze świeżą bazą i przeszła /api/health.
    grafana_scope=''
    if [[ -f $backup/blocky-grafana-data.scope ]]; then grafana_scope=$(<"$backup/blocky-grafana-data.scope"); fi
    if [[ $grafana_scope == incomplete ]]; then
        die 'Ta kopia jest niekompletna: kopiowanie danych Grafany zostało przerwane w trakcie aktualizacji. Nie odtwarzam.'
    fi
    [[ -f $grafana_data/grafana.db ]] || die "Kopia nie zawiera $grafana_data/grafana.db; nie odtwarzam."
    command -v python3 >/dev/null || die 'Brak programu: python3 (kontrola integralności kopii Grafany).'
    # Liczymy wiersze w tabelach dashboard i data_source: świeża baza Grafany nie ma ani
    # jednego, a odtworzona ma. Sam rozmiar bywa mylący — nowa Grafana potrafi skompaktować
    # bazę do rozmiaru mniejszego niż kopia. Grafana 13.x trzyma datasourcy w tabeli
    # `data_source` (nie `datasource`), więc pytanie o `datasource` zwróciłoby zero wierszy
    # i kontrola treści cicho degenerowałaby do porównania rozmiaru.
    # Czytamy zawsze parę (grafana.db, grafana.db-wal): kopia to surowy `docker cp`, w którym
    # dane mogą być tylko w WAL-u. SQLite odtwarza WAL tylko wtedy, gdy może utworzyć plik
    # grafana.db-shm obok bazy, a takiego pliku w katalogu kopii zapasowej zostawiać nie
    # wolno — dlatego para trafia do katalogu roboczego. Bazy nie wczytujemy do pamięci:
    # liczymy wiersze wprost na pliku.
    grafana_count_code=$(cat <<'PY'
import os
import shutil
import sqlite3
import sys
import tempfile

# Grafana 13.x trzyma datasourcy w `data_source`; `datasource` to nazwa z innych wersji.
TABLES = ('dashboard', 'data_source')


def stage(source, directory):
    """Kopiuje parę (grafana.db, grafana.db-wal) do katalogu roboczego.

    Kopiuje strumieniowo, więc baza nie trafia do pamięci.
    """
    shutil.copyfile(os.path.join(source, 'grafana.db'),
                    os.path.join(directory, 'grafana.db'))
    wal = os.path.join(source, 'grafana.db-wal')
    if os.path.exists(wal):
        shutil.copyfile(wal, os.path.join(directory, 'grafana.db-wal'))


def counts(directory):
    """Liczy wiersze w tabelach Grafany, czytając bazę wprost z pliku."""
    connection = sqlite3.connect(os.path.join(directory, 'grafana.db'))
    try:
        names = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not all(table in names for table in TABLES):
            return None
        result = {}
        for table in TABLES:
            result[table] = connection.execute(
                'SELECT COUNT(*) FROM "' + table + '"').fetchone()[0]
        return result
    finally:
        connection.close()


def check(source):
    """Sprawdza integralność kopii bazy i liczy wiersze. Nic nie zostaje na dysku."""
    directory = tempfile.mkdtemp(prefix='blockysetup-grafana-')
    try:
        stage(source, directory)
        connection = sqlite3.connect(os.path.join(directory, 'grafana.db'))
        try:
            result = connection.execute('PRAGMA quick_check').fetchall()
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            connection.close()
        if result != [('ok',)]:
            print(f'  PRAGMA quick_check: {result[:3]}', file=sys.stderr)
            raise SystemExit(1)
        # quick_check przechodzi również pusta baza: wymagamy schematu Grafany, inaczej
        # odtworzenie z kopii kasuje jedyne ocalałe dane, a kontrola rozmiaru niczego
        # nie zauważy.
        if not tables:
            print('  baza nie zawiera żadnej tabeli', file=sys.stderr)
            raise SystemExit(1)
        if 'user' not in tables:
            print('  baza nie zawiera tabeli user', file=sys.stderr)
            raise SystemExit(1)
        return counts(directory)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


mode = sys.argv[1]
source = sys.argv[2]
try:
    if mode == 'check':
        result = check(source)
    elif mode == 'count':
        result = counts(source)
        if result is None:
            raise SystemExit(2)
    else:
        raise SystemExit(2)
except (OSError, sqlite3.Error) as error:
    print(f'  {error}', file=sys.stderr)
    raise SystemExit(1)
if result is not None:
    for table in TABLES:
        print(table, result[table])
PY
    )
    # $1: katalog kopii zapasowej z bazą Grafany (grafana.db wraz z grafana.db-wal).
    grafana_check_backup() {
        python3 -c "$grafana_count_code" check "$1"
    }
    # $1: katalog z parą (grafana.db, grafana.db-wal) do zliczenia wierszy.
    grafana_count_rows() {
        python3 -c "$grafana_count_code" count "$1"
    }
    # Integralność bazy sprawdzamy na kopii pary z WAL-em, a nie na plikach z kopii
    # zapasowej: plik grafana.db-shm musi powstać w katalogu roboczym.
    grafana_backup_counts=$(grafana_check_backup "$grafana_data") ||
        die "Baza $grafana_data/grafana.db w kopii jest uszkodzona albo ucięta; nie odtwarzam." \
            'Kopia bez schematu Grafany (pusta baza albo brak tabeli user) też odpada.'
    grafana_backup_dashboard=''
    grafana_backup_data_source=''
    while read -r table count; do
        case $table in
            dashboard) grafana_backup_dashboard=$count ;;
            data_source) grafana_backup_data_source=$count ;;
        esac
    done <<< "$grafana_backup_counts"
    # `wc -c` na BSD/macOS i w busybox wypisuje wiodace spacje: bez ich usuniecia
    # porownanie rozmiarow uznaloby odtworzona baze za swieza i wycofalo poprawne dane.
    backup_db_size=$(wc -c < "$grafana_data/grafana.db" | tr -d '[:space:]')
    [[ $backup_db_size =~ ^[0-9]+$ ]] ||
        die "Nie udało się odczytać rozmiaru $grafana_data/grafana.db; nie odtwarzam."
    if [[ -z $grafana_scope ]]; then
        echo "Uwaga: $backup nie ma znacznika blocky-grafana-data.scope (starsza kopia);" \
             'integralność sprawdzono tylko po bazie grafana.db.' >&2
    fi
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

# Zapis w miejscu z fsync i kontrolą odczytu: kontener montuje config.yml po inode, więc pliku
# nie wolno podmienić, a przerwany zapis (pełny dysk, sygnał) nie może zostawić uciętej treści.
write_config() {
    local source=$1
    cat "$source" > "$base/config.yml" || return 1
    sync "$base/config.yml" 2>/dev/null || sync
    cmp -s "$source" "$base/config.yml" || return 1
    # Obraz Blocky działa jako UID 100: config 0600 wywala walidację i start. Katalog
    # zamykamy, bo config.yml niesie DSN z hasłem bazy — jak w install.sh i migrate.py.
    chmod 0644 "$base/config.yml" || return 1
    chmod 0700 "$base" || return 1
}

config_restore_pending=''
env_restore_pending=''
env_replaced=false
rollback_done=false
# T8: Blocky zatrzymany przez ten skrypt wraca do życia, gdy nikt nie zaczął niszczyć bazy
# (przerwany skrypt, błąd w katalogu bezpieczeństwa). Od rozpoczęcia importu Blocky zostaje
# zatrzymany, bo baza może być w połowie.
blocky_stopped_by_script=false
db_destruction_started=false

# Wspólny powrót pary config.yml + mariadb.env: DSN w config.yml niesie hasło z env,
# więc oba pliki muszą wrócić razem. Zwraca 1, gdy któraś część nie wróciła.
rollback_config_pair() {
    local failed=false
    if [[ -n $config_restore_pending ]]; then
        write_config "$config_restore_pending" || failed=true
    fi
    if $env_replaced; then
        if [[ -n $env_restore_pending ]]; then
            install -m 0600 "$env_restore_pending" "$base/monitoring/mariadb.env" || failed=true
        else
            rm -f "$base/monitoring/mariadb.env" || failed=true
        fi
    fi
    if $failed; then return 1; fi
    return 0
}

# Powrót tylko raz: kolejne pułapki nie dublują zapisu ani komunikatu.
try_rollback() {
    if $rollback_done; then return 0; fi
    if [[ -z $config_restore_pending ]] && ! $env_replaced; then return 0; fi
    rollback_done=true
    echo 'Przywracam poprzednią konfigurację i hasło bazy.' >&2
    rollback_config_pair
}

# Ścieżka do ręcznego odtworzenia, gdy powrót się nie udał.
rollback_hint() {
    if [[ -n $config_restore_pending ]]; then
        printf 'Kopia poprzedniej konfiguracji: %s\n' "$config_restore_pending"
    fi
    if [[ -n $env_restore_pending ]]; then
        printf 'Kopia poprzedniego mariadb.env: %s\n' "$env_restore_pending"
    fi
    printf 'Odtwórz pliki ręcznie z tych kopii.\n'
}

rollback_if_pending() {
    if ! try_rollback; then
        echo 'Nie udało się przywrócić poprzedniej konfiguracji i hasła bazy.' >&2
        rollback_hint >&2
    fi
    return 0
}

# Blocky zatrzymany przez ten skrypt wraca do życia. Funkcja milczy: komunikat wydaje ten,
# kto o powrocie decyduje.
start_blocky_again() {
    $blocky_stopped_by_script || return 0
    blocky_stopped_by_script=false
    docker start blocky >/dev/null 2>&1 || true
}

# Powrót do DNS po przerwaniu albo błędzie: dopóki nikt nie zaczął niszczyć bazy, Blocky
# wraca. Po rozpoczęciu importu zostaje zatrzymany, a operator dostaje instrukcję, bo baza
# może być w połowie.
recover_blocky() {
    $blocky_stopped_by_script || return 0
    if $db_destruction_started; then
        echo 'Blocky pozostaje zatrzymany: odtwarzanie bazy zaczęło się, więc baza może być w połowie.' >&2
        echo 'Sprawdź stan bazy, a potem uruchom Blocky ręcznie: docker start blocky' >&2
        return 0
    fi
    start_blocky_again
    echo 'Blocky uruchomiony ponownie: DNS znów działa.' >&2
}

on_interrupt() {
    trap - INT TERM EXIT ERR
    echo 'Przerwano.' >&2
    cleanup_grafana_workdir
    rollback_if_pending
    recover_blocky
    exit 130
}

on_error() {
    local status=$1
    trap - ERR
    rollback_if_pending
    recover_blocky
    exit "$status"
}

on_exit() {
    local status=$1
    trap - EXIT ERR
    cleanup_grafana_workdir
    if (( status != 0 )); then
        rollback_if_pending
        recover_blocky
    fi
    exit "$status"
}

trap on_interrupt INT TERM
trap 'on_error $?' ERR
trap 'on_exit $?' EXIT

if $do_config; then
    config_snapshot=$base/config.yml.pre-restore-$stamp
    env_snapshot=''
    if [[ -n $env_source && -f $base/monitoring/mariadb.env ]]; then
        env_snapshot=$base/monitoring/mariadb.env.pre-restore-$stamp
    fi
    # Migawka musi być kompletna, zanim cokolwiek zmienimy: `write_config` porównuje cel
    # ze źródłem, więc ucięta kopia przeszłaby jako źródło powrotu i skasowała działający
    # config. Ścieżki powrotu ustawiamy dopiero po kontroli obu kopii.
    if ! cp -p "$base/config.yml" "$config_snapshot" ||
        ! cmp -s "$base/config.yml" "$config_snapshot"; then
        rm -f "$config_snapshot"
        die 'Nie udało się w całości zapisać kopii poprzedniej konfiguracji; niczego nie zmieniam.'
    fi
    if [[ -n $env_snapshot ]]; then
        if ! cp -p "$base/monitoring/mariadb.env" "$env_snapshot" ||
            ! cmp -s "$base/monitoring/mariadb.env" "$env_snapshot"; then
            rm -f "$env_snapshot" "$config_snapshot"
            die 'Nie udało się w całości zapisać kopii poprzedniego mariadb.env; niczego nie zmieniam.'
        fi
    fi
    config_restore_pending=$config_snapshot
    env_restore_pending=$env_snapshot
    if [[ -n $env_source ]]; then
        # DSN w config.yml niesie hasło z mariadb.env: para musi pochodzić z tej samej kopii.
        # Oznaczamy podmianę przed zapisem: przerwany zapis nie może zostawić pary w połowie.
        env_replaced=true
        install -m 0600 "$env_source" "$base/monitoring/mariadb.env"
        # Po podmianie plikiem opisującym żywą bazę jest kopia sprzed odtworzenia: zrzut
        # bezpieczeństwa ma opisywać bazę, którą właśnie zapisujemy, a nie hasło z kopii.
        if $db_live_env_known; then db_live_env_file=$env_snapshot; fi
    fi
    if ! write_config "$config_source"; then
        if ! try_rollback; then
            die 'Nie udało się zapisać odtwarzanej konfiguracji ani przywrócić poprzedniej.' \
                "$(rollback_hint)"
        fi
        config_restore_pending=''
        env_replaced=false
        die 'Zapis odtwarzanej konfiguracji nie powiódł się; przywrócono poprzednią.' \
            "Kopia: $base/config.yml.pre-restore-$stamp"
    fi
    if ! docker run --rm --network host --mount "type=bind,src=$base/config.yml,dst=/app/config.yml,readonly" \
        "$blocky_image" validate --config /app/config.yml; then
        if ! try_rollback; then
            die 'Kopia nie przeszła walidacji, a przywrócenie poprzedniej konfiguracji i hasła nie udało się.' \
                "$(rollback_hint)"
        fi
        config_restore_pending=''
        env_replaced=false
        echo 'Kopia nie przeszła walidacji; przywrócono poprzednią konfigurację.' >&2
        exit 1
    fi
    if [[ $blocky_was_running == true ]]; then
        if ! docker restart blocky >/dev/null || ! wait_blocky; then
            # Poprawna składniowo konfiguracja też może nie wstać (porty, listy, cache).
            if ! try_rollback; then
                die 'Blocky nie wstał na odtworzonej konfiguracji, a przywrócenie poprzedniej nie udało się.' \
                    "$(rollback_hint)"
            fi
            config_restore_pending=''
            env_replaced=false
            docker restart blocky >/dev/null 2>&1 || true
            echo 'Blocky nie wstał na odtworzonej konfiguracji; przywrócono poprzednią.' >&2
            exit 1
        fi
    else
        # Celowo zatrzymany Blocky ma zostać zatrzymany: odtwarzamy plik, nie stan usługi.
        echo 'Kontener blocky był zatrzymany przed odtwarzaniem — zostawiam go zatrzymanym.' >&2
    fi
    if [[ -n $env_source ]] && docker inspect blocky-db >/dev/null 2>&1; then
        restored_password=$(sed -n 's/^MARIADB_PASSWORD=//p' "$base/monitoring/mariadb.env" | head -n 1)
        if [[ -n $restored_password ]] && ! printf '%s\n' "$restored_password" |
                docker exec -i blocky-db sh -c 'read -r MYSQL_PWD && export MYSQL_PWD && exec mariadb --user=blocky --database=blocky -N -B -e "SELECT 1"' >/dev/null 2>&1; then
            echo 'Ostrzeżenie: hasło z odtworzonego mariadb.env nie działa w działającej bazie.' \
                 'Historia DNS (queryLog) nie zapisze się, dopóki hasła się nie zgodzą.' \
                 "Odtwórz bazę z tej samej kopii albo popraw hasło w $base/monitoring/mariadb.env." >&2
        fi
    fi
    # Para konfiguracja + hasło jest już spójna i sprawdzona: odtwarzanie konfiguracji domknięte.
    # W trybie --all para musi zostać w stanie wycofania do końca odtwarzania bazy: gdy import
    # zawiedzie, /opt/blocky ma trzymać parę opisującą bazę sprzed odtworzenia (zrzut
    # bezpieczeństwa), a nie parę z kopii, która do tej bazy nie pasuje.
    if ! $do_database; then
        config_restore_pending=''
        env_replaced=false
    fi
    echo "Odtworzono konfigurację z $config_source (poprzednia: $base/config.yml.pre-restore-$stamp)."
fi

if $do_database; then
    # Stan Blocky czytamy tuż przed operacją na bazie: kontener, który działał, musi zostać
    # zatrzymany i potwierdzony — inaczej zrzut i import lecą na żywej bazie.
    # `docker inspect` zawodzi także przy istniejącym kontenerze, a taki wynik nie może
    # oznaczać "kontener zatrzymany": wtedy DROP DATABASE poszedłby na żywą bazę. Rozróżniamy
    # cztery stany: działa, zatrzymany, nie ma kontenera i nie wiadomo.
    db_blocky_state=$(docker inspect --format '{{.State.Running}}' blocky 2>/dev/null) || db_blocky_state=''
    db_blocky_status=unknown
    if [[ $db_blocky_state == true ]]; then
        db_blocky_status=running
    elif [[ $db_blocky_state == false ]]; then
        db_blocky_status=stopped
    else
        # Brak kontenera odróżniamy od awarii demona: `docker ps` zawodzi, gdy demona nie ma.
        db_blocky_names=''
        db_blocky_list_ok=true
        db_blocky_names=$(docker container ls -a --filter 'name=^/blocky$' --format '{{.Names}}' 2>/dev/null) ||
            db_blocky_list_ok=false
        if $db_blocky_list_ok && [[ -z $db_blocky_names ]]; then
            db_blocky_status=absent
        fi
    fi
    if [[ $db_blocky_status == unknown ]]; then
        die 'Nie udało się ustalić stanu kontenera blocky; baza pozostaje nietknięta.' \
            'Nieznany stan to nie "kontener zatrzymany": odtwarzanie musi wiedzieć, czy Blocky jeszcze odpowiada.'
    fi
    db_blocky_running=false
    if [[ $db_blocky_status == running ]]; then db_blocky_running=true; fi
    blocky_restart_note='Blocky pozostaje zatrzymany (tak jak przed odtwarzaniem).'
    if $db_blocky_running; then blocky_restart_note='Blocky uruchomiony ponownie.'; fi
    if $db_blocky_running; then
        if ! docker stop blocky >/dev/null 2>&1; then
            die 'Nie udało się zatrzymać kontenera blocky; baza pozostaje nietknięta.'
        fi
        # Zatrzymanie zapamiętujemy: gdy skrypt przerwie się albo zawiedzie, DNS ma wrócić.
        blocky_stopped_by_script=true
        if [[ $(docker inspect --format '{{.State.Running}}' blocky 2>/dev/null || echo '') != false ]]; then
            die 'Kontener blocky wciąż działa po docker stop; baza pozostaje nietknięta.'
        fi
    fi
    if [[ ! -d $safety_root ]]; then
        mkdir -p "$safety_root"
    fi
    # Katalog bezpieczeństwa trzyma kopie haseł: prawa 0700 muszą być też wtedy, gdy katalog
    # już istniał (poprzednie wersje skryptu ustawiały je tylko przy zakładaniu katalogu).
    chmod 0700 "$safety_root"
    safety_dir=$safety_root/pre-restore-$stamp
    mkdir -p "$safety_dir"
    chmod 0700 "$safety_dir"
    safety_dump=$safety_dir/mariadb.sql
    # Do katalogu bezpieczeństwa dołączamy hasło obowiązujące w chwili zrzutu: powrót
    # z tego katalogu musi logować się hasłem pasującym do stanu bazy w zrzucie. W trybie --all
    # plik env był już podmieniony na hasło z odtwarzanej kopii, więc bierzemy kopię sprzed
    # odtworzenia (albo żywy plik, gdy nikt go nie podmieniał).
    safety_env_note=''
    safety_hint="Powrót do poprzedniego stanu: bash restore.sh --backup $safety_dir --database --yes"
    if $db_live_env_known && [[ -f $db_live_env_file ]]; then
        install -m 0600 "$db_live_env_file" "$safety_dir/mariadb.env"
        safety_env_note="Hasło do powrotu (kopia z chwili zrzutu): $safety_dir/mariadb.env"
        safety_hint="$safety_hint
$safety_env_note"
    fi
    # Znacznik zakresu piszemy przed zrzutem: przerwany zrzut zostawi katalog, który sam
    # restore.sh rozpozna jako niekompletną kopię i odmówi użycia go do odtworzenia.
    printf 'incomplete\n' > "$safety_dir/mariadb.sql.scope"
    if ! db_mariadb mariadb-dump "-u $db_user $db_dump_args" > "$safety_dump"; then
        start_blocky_again
        die 'Zrzut bezpieczeństwa bazy nie powiódł się; nic nie zaimportowano.' \
            "$blocky_restart_note" \
            "Plik: $safety_dump"
    fi
    if ! grep -q '^-- Dump completed on' "$safety_dump"; then
        start_blocky_again
        die "Zrzut bezpieczeństwa $safety_dump jest niekompletny; nic nie zaimportowano." \
            "$blocky_restart_note"
    fi
    # Zakres zrzutu bezpieczeństwa bierzemy z argumentów zrzutu, a nie z zakresu odtwarzanej
    # kopii: zrzut opisuje żywą bazę, więc plik .scope musi mówić, co jest w zrzucie. Inaczej
    # powrót ostrzegałby o braku procedur, których w zrzucie pewnie są.
    safety_scope=blocky-only-no-routines
    if [[ $db_dump_args == *'--all-databases'* ]]; then
        safety_scope=all-databases
    elif [[ $db_dump_args == *'--routines'* ]]; then
        safety_scope=blocky-only
    fi
    printf '%s\n' "$safety_scope" > "$safety_dir/mariadb.sql.scope"
    # Prawdziwe odtworzenie: import na istniejący schemat zostawiłby tabele i wiersze, których
    # nie ma w kopii. Schemat zakłada zrzut (CREATE DATABASE), a gdy go nie zawiera — pusty.
    # Bez własnej obsługi błędu `set -e` zakończyłby skrypt bez komunikatu: Blocky zostaje
    # zatrzymany, a operator nie wie, w jakim stanie jest baza.
    # Od tego miejsca baza może być w połowie: Blocky nie wraca automatycznie, bo start na
    # niepełnej bazie dopisałby wpisy do uszkodzonych tabel.
    db_destruction_started=true
    if ! db_mariadb mariadb "-u $db_user -e 'DROP DATABASE IF EXISTS blocky'" >/dev/null; then
        # DROP DATABASE jest atomowy: schemat blocky pozostał taki jak przed odtwarzaniem.
        db_destruction_started=false
        start_blocky_again
        die 'Usunięcie schematu blocky przed importem nie powiodło się; nic nie zaimportowano.' \
            "$blocky_restart_note" \
            "Zrzut bezpieczeństwa stanu sprzed odtwarzania: $safety_dir"
    fi
    if ! $has_create; then
        if ! db_mariadb mariadb "-u $db_user -e 'CREATE DATABASE blocky'" >/dev/null; then
            # Schemat blocky został już usunięty: start Blocky na pustej bazie tylko utrudniłby
            # diagnostykę, więc zostaje zatrzymany razem ze wskazaniem zrzutu bezpieczeństwa.
            die 'Schemat blocky został usunięty, ale nie udało się utworzyć go ponownie; import nie ruszył.' \
                'Blocky pozostaje zatrzymany: baza blocky nie istnieje.' \
                "Zrzut bezpieczeństwa stanu sprzed odtwarzania: $safety_dir" \
                "$safety_hint"
        fi
    fi
    restore_ok=true
    db_mariadb mariadb "-u $db_user $db_extra" "$dump" || restore_ok=false
    if ! $restore_ok; then
        # Baza może być częściowo odtworzona, więc Blocky zostaje zatrzymany: start na takiej
        # bazie dopisałby wpisy do niepełnych tabel i utrudnił powrót.
        die 'Odtwarzanie bazy nie powiodło się.' \
            'Blocky pozostaje zatrzymany: baza może być częściowo odtworzona.' \
            "Zrzut bezpieczeństwa stanu sprzed odtwarzania: $safety_dir" \
            "$safety_hint"
    fi
    # Po odtworzeniu sprawdzamy, czy hasło nadal działa i czy schemat ma tabele. Sprawdzamy
    # hasłem bazy, która jest teraz żywa:
    #   - zrzut wszystkich baz przywraca tabele uprawnień, więc hasło wraca do stanu z kopii
    #     (plik env towarzyszący zrzutowi);
    #   - zrzut jednej bazy nie rusza uprawnień, więc hasło zostało takie jak przed odtworzeniem.
    db_env_file=$db_live_env_file
    if $db_grants_restored && [[ -n $db_dump_env_file ]]; then
        db_env_file=$db_dump_env_file
    fi
    restored_db_password=$(env_password "$db_env_file" MARIADB_PASSWORD)
    password_source='kontenera (zmienna MARIADB_PASSWORD)'
    if [[ -n $restored_db_password ]]; then
        password_source="pliku $db_env_file"
    fi
    if [[ -n $restored_db_password ]]; then
        tables=$(printf '%s\n' "$restored_db_password" |
            docker exec -i blocky-db sh -c 'read -r MYSQL_PWD && export MYSQL_PWD && exec mariadb --user=blocky --database=blocky --batch --skip-column-names -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()"') || tables=''
    else
        tables=$(docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD" mariadb --user=blocky --database=blocky --batch --skip-column-names -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()"') || tables=''
    fi
    if [[ ! $tables =~ ^[0-9]+$ ]]; then
        start_blocky_again
        if $db_grants_restored; then
            die 'Po odtworzeniu użytkownik blocky nie loguje się hasłem z mariadb.env.' \
                "Użyte źródło hasła: hasło z $password_source." \
                'Pełny zrzut przywraca też tabele uprawnień — hasła wróciły do stanu z kopii.'
        else
            die 'Po odtworzeniu użytkownik blocky nie loguje się hasłem z mariadb.env.' \
                "Użyte źródło hasła: hasło z $password_source." \
                'Zrzut obejmuje tylko schemat blocky: tabele uprawnień zostały bez zmian, więc hasło w bazie jest takie jak przed odtworzeniem.'
        fi
    fi
    if [[ $tables == 0 ]]; then
        if $allow_empty_schema; then
            echo "Uwaga: schemat blocky ma $tables tabel po odtworzeniu (dopuszczono flagą --allow-empty-schema)." >&2
        else
            start_blocky_again
            die "Schemat blocky ma $tables tabel po odtworzeniu; odtworzenie uznaję za nieudane." \
                'Jeśli pusty schemat jest oczekiwany, powtórz odtwarzanie z flagą --allow-empty-schema.' \
                "Zrzut bezpieczeństwa stanu sprzed odtwarzania: $safety_dir"
        fi
    fi
    echo "Kontrola hasła po odtworzeniu: hasło z $password_source."
    # DSN w config.yml niesie hasło z mariadb.env: po odtworzeniu para musi wskazywać hasło,
    # które działa na żywej bazie. Inaczej Blocky działałby z DSN-em, który nic nie zapisuje
    # (historia DNS), a operator nie ma żadnego ostrzeżenia. Wolimy zatrzymać Blocky i wskazać
    # naprawę, niż zostawić go z DSN-em, który nie działa.
    db_dsn_password=$(env_password "$base/monitoring/mariadb.env" MARIADB_PASSWORD)
    if [[ -n $restored_db_password && -n $db_dsn_password && $db_dsn_password != "$restored_db_password" ]] &&
        grep -q '^queryLog:' "$base/config.yml"; then
        # Odtworzona konfiguracja zostaje: naprawę DSN robi operator, a wycofanie całej
        # konfiguracji po odtworzeniu baza zrobiłoby więcej szkody.
        config_restore_pending=''
        env_replaced=false
        die 'Hasło w DSN (queryLog) nie pasuje do odtworzonej bazy.' \
            'Zrzut nie przywrócił tabel uprawnień, a hasło zmieniło się od chwili kopii.' \
            "Blocky pozostaje zatrzymany. Ustaw hasło z $db_env_file w $base/monitoring/mariadb.env i popraw DSN w $base/config.yml, potem uruchom: docker start blocky"
    fi
    # Baza odtworzona, a para z kopii opisuje już żywą bazę: wycofywanie konfiguracji nie ma
    # już sensu i psułoby DSN.
    config_restore_pending=''
    env_replaced=false
    start_blocky_again
    if $db_blocky_running; then wait_blocky; fi
    echo "Odtworzono bazę z $dump (zakres: $db_scope)."
    echo "Zrzut bezpieczeństwa stanu sprzed odtwarzania: $safety_dir (usuń, gdy potwierdzisz dane)."
    if [[ -n $safety_env_note ]]; then echo "$safety_env_note"; fi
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
    grafana_size_script=$(cat <<'SIZE'
        # blockysetup:size
        stat -c %s /dst/grafana.db 2>/dev/null || echo 0
SIZE
    )
    grafana_content_script=$(cat <<'CONTENT'
        # blockysetup:content
        # $1: nazwa pliku z /dst (grafana.db albo grafana.db-wal).
        # Kod 3: pliku nie ma. Wolumen bez pliku WAL to baza zcheckpointowana;
        # pusty plik WAL tylko by ją zepsuł.
        if [ -f "/dst/$1" ]; then
            cat "/dst/$1"
        else
            exit 3
        fi
CONTENT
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
    # Kładzie parę (grafana.db, grafana.db-wal) z wolumenu w katalog roboczy.
    # $1: katalog docelowy. Kody: 0 — gotowe, 1 — nie udało się skopiować.
    grafana_stage_volume() {
        local target=$1
        local status=0
        mkdir -p "$target" || return 1
        grafana_volume_run "$grafana_content_script" 'grafana.db' > "$target/grafana.db" 2>/dev/null || return 1
        grafana_volume_run "$grafana_content_script" 'grafana.db-wal' > "$target/grafana.db-wal" 2>/dev/null || status=$?
        if [[ $status == 3 ]]; then
            rm -f "$target/grafana.db-wal"
        elif [[ $status != 0 ]]; then
            return 1
        fi
        return 0
    }
    # Wracamy do .restore-old i kończymy skrypt: używane, gdy odtworzone dane nie nadają się
    # do pracy (Grafana nie wstała albo wstała ze świeżą bazą zamiast odtworzonej).
    grafana_restore_old() {
        docker stop blocky-grafana >/dev/null 2>&1 || true
        grafana_volume_run "$grafana_rollback_swap_script" ''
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
        # Dane z kopii są już na miejscu, ale Grafana nie wstała: poprzednie dane w .restore-old
        # są nienaruszone, więc wracamy do nich zamiast zostawiać niedziałający monitoring.
        if grafana_restore_old; then
            docker start blocky-grafana >/dev/null 2>&1 || true
            die 'Kontener blocky-grafana nie wystartował na odtworzonych danych; przywrócono dane sprzed odtwarzania.' \
                "Kopia nadal jest w $grafana_data."
        fi
        die 'Kontener blocky-grafana nie wystartował na odtworzonych danych i powrót do poprzednich też się nie udał.' \
            "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume. Grafana pozostaje zatrzymana."
    fi
    if wait_grafana; then
        volume_db_size=$(grafana_volume_run "$grafana_size_script" '' 2>/dev/null || echo 0)
        volume_db_size=${volume_db_size//[[:space:]]/}
        [[ $volume_db_size =~ ^[0-9]+$ ]] || volume_db_size=0
        # Zawartość, nie tylko rozmiar: świeża baza Grafany jest mała, a nowa wersja
        # potrafi skompaktować prawdziwą bazę do rozmiaru mniejszego niż kopia.
        # Porównujemy więc wiersze w tabelach dashboard i data_source.
        # Obie strony czytamy tak samo — jako parę (grafana.db, grafana.db-wal). Kopia to
        # surowy `docker cp`, w którym dane mogą być tylko w WAL-u, a po starcie Grafana
        # mogła zcheckpointować swój WAL do bazy. Sama baza z kopii dawałaby zawyżoną
        # różnicę, a sama baza z wolumenu — zaniżoną; para daje ten sam stan po obu
        # stronach. Zastrzeżenie: punkt kontrolny (checkpoint) Grafany może zmienić plik
        # WAL między startem a odczytem, więc liczby mogą różnić się o dane zapisane już
        # po odtworzeniu.
        grafana_workdir=$(python3 -c 'import tempfile; print(tempfile.mkdtemp(prefix="blockysetup-grafana-"))' 2>/dev/null) || grafana_workdir=''
        grafana_volume_counts=''
        if [[ -n $grafana_workdir ]] && grafana_stage_volume "$grafana_workdir/volume"; then
            grafana_volume_counts=$(grafana_count_rows "$grafana_workdir/volume" 2>/dev/null) ||
                grafana_volume_counts=''
        fi
        grafana_volume_dashboard=''
        grafana_volume_data_source=''
        while read -r table count; do
            case $table in
                dashboard) grafana_volume_dashboard=$count ;;
                data_source) grafana_volume_data_source=$count ;;
            esac
        done <<< "$grafana_volume_counts"
        content_state=unknown
        missing_table=''
        missing_backup=''
        missing_volume=''
        if [[ $grafana_backup_dashboard =~ ^[0-9]+$ && $grafana_backup_data_source =~ ^[0-9]+$ &&
              $grafana_volume_dashboard =~ ^[0-9]+$ && $grafana_volume_data_source =~ ^[0-9]+$ ]]; then
            content_state=ok
            # Porównanie per tabela: w kopii są wiersze, a w wolumenie w tej samej tabeli
            # nie ma nic. Reguła „wolumen nie ma w ogóle wierszy” nigdy by nie zadziałała,
            # bo provisioning tworzy dwa datasource.
            if (( grafana_backup_dashboard > 0 && grafana_volume_dashboard == 0 )); then
                content_state=missing
                missing_table=dashboard
                missing_backup=$grafana_backup_dashboard
                missing_volume=$grafana_volume_dashboard
            elif (( grafana_backup_data_source > 0 && grafana_volume_data_source == 0 )); then
                content_state=missing
                missing_table=data_source
                missing_backup=$grafana_backup_data_source
                missing_volume=$grafana_volume_data_source
            fi
        fi
        rollback_needed=false
        if [[ $content_state == missing ]]; then
            rollback_needed=true
            echo "Odtworzona baza Grafany nie zawiera tabeli $missing_table z kopii (w kopii: $missing_backup, w wolumenie: $missing_volume)." >&2
        elif [[ $content_state == unknown ]] && (( volume_db_size * 10 < backup_db_size * 9 )); then
            # Treści nie dało się porównać — zostaje sama kontrola rozmiaru.
            rollback_needed=true
        fi
        if $rollback_needed; then
            # Grafana odpowiada, ale ze świeżą bazą zamiast odtworzonej: .restore-old jest
            # jedyną ocalałą kopią danych, więc nie wolno jej teraz usunąć.
            if grafana_restore_old; then
                docker start blocky-grafana >/dev/null 2>&1 || true
                die 'Grafana wstała ze świeżą bazą zamiast odtworzonej; przywrócono dane sprzed odtwarzania.' \
                    "Kopia nadal jest w $grafana_data."
            fi
            die 'Grafana wstała ze świeżą bazą zamiast odtworzonej, a powrót do poprzednich danych się nie udał.' \
                "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume. Grafana pozostaje zatrzymana."
        fi
        if grafana_volume_run "$grafana_cleanup_script" ''; then
            echo "Odtworzono dane Grafany z $grafana_data (wolumen $grafana_volume)."
        else
            die "Odtworzono dane Grafany z $grafana_data (wolumen $grafana_volume), ale nie udało się usunąć .restore-old." \
                "Usuń je ręcznie przed kolejnym odtwarzaniem: docker run --rm --user 0 --entrypoint sh --mount type=volume,src=$grafana_volume,dst=/dst $grafana_image -c 'rm -rf /dst/.restore-old /dst/.restore-tmp'"
        fi
    else
        # Odtworzone dane nie wstały: poprzednie są nienaruszone w .restore-old, więc wracamy.
        if grafana_restore_old; then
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
