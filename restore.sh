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

# Czekamy, aż kontener naprawdę się zatrzyma. `docker stop` wraca, gdy kontener przeszedł
# już w stan „stopping", a `docker start` w tym oknie jest cichym no-opem: klient zwraca
# kod 0, a kontener zostaje zatrzymany. Bez potwierdzenia zatrzymania powrót usług nic
# nie daje, a import mógłby trafić na żywą bazę.
# $1: nazwa kontenera. Kody wyjścia: 0 — kontener leży, 1 — nie udało się potwierdzić.
wait_container_stopped() {
    local name=$1 attempt state
    for ((attempt=0; attempt<30; attempt++)); do
        state=$(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null) || return 1
        if [[ $state == false ]]; then return 0; fi
        sleep 1
    done
    return 1
}

# Stan kontenera blocky: `running`, `stopped`, `absent` albo `unknown` (stanu nie da się
# ustalić — nie wolno traktować go jako „kontener zatrzymany"). `docker inspect` zawodzi
# także przy istniejącym kontenerze, więc brak kontenera odróżniamy od awarii demona
# drugim, niezależnym pytaniem o listę kontenerów.
blocky_container_status() {
    local state names list_ok
    state=$(docker inspect --format '{{.State.Running}}' blocky 2>/dev/null) || state=''
    if [[ $state == true ]]; then
        printf 'running\n'
        return 0
    fi
    if [[ $state == false ]]; then
        printf 'stopped\n'
        return 0
    fi
    names=''
    list_ok=true
    names=$(docker container ls -a --filter 'name=^/blocky$' --format '{{.Names}}' 2>/dev/null) ||
        list_ok=false
    if $list_ok && [[ -z $names ]]; then
        printf 'absent\n'
        return 0
    fi
    printf 'unknown\n'
}

# MariaDB w kontenerze bazy. Hasło bierzemy z kontenera (z nim baza startowała), a gdy ono
# nie zadziała — z pliku env, który opisuje żywą bazę: po odtworzeniu wszystkich baz tabele
# uprawnień wracają do stanu z kopii i hasło z kontenera przestaje pasować. Hasło z pliku
# podajemy na standardowym wejściu, żeby nie trafiło do listy procesów na hoście.
# Kontener czyta je poleceniem `IFS= read -r MYSQL_PWD`: pusty IFS nie ucina skrajnych
# białych znaków, więc hasło z pliku env trafia do bazy dosłownie.
# $1: program (mariadb / mariadb-dump), $2: argumenty, $3: plik ze standardowym wejściem.
db_mariadb() {
    local program=$1 arguments=$2 input=${3:-}
    if [[ -n $db_connect_password ]]; then
        if [[ -n $input ]]; then
            { printf '%s\n' "$db_connect_password"; cat "$input"; } |
                docker exec -i blocky-db sh -c "IFS= read -r MYSQL_PWD && export MYSQL_PWD && exec $program $arguments"
        else
            printf '%s\n' "$db_connect_password" |
                docker exec -i blocky-db sh -c "IFS= read -r MYSQL_PWD && export MYSQL_PWD && exec $program $arguments"
        fi
    elif [[ -n $input ]]; then
        docker exec -i blocky-db sh -c "MYSQL_PWD=\"\$$db_password_var\" exec $program $arguments" < "$input"
    else
        docker exec blocky-db sh -c "MYSQL_PWD=\"\$$db_password_var\" exec $program $arguments"
    fi
}

# Hasło z pliku env: $1 - plik, $2 - nazwa zmiennej (MARIADB_PASSWORD / MARIADB_ROOT_PASSWORD).
# Wartość bierzemy dosłownie z pliku, bez rozbierania cudzysłowów.
# Duplikat żądanego klucza to odmowa: plik opisuje dwie różne bazy, a cicho wybrana
# wartość mogłaby być nie tą, której oczekuje operator. O innych kluczach (np.
# MARIADB_USER) duplikat nie przeszkadza, więc sprawdzamy tylko żądany.
# Kody wyjścia: 0 — hasło znalezione (albo pliku nie ma), 1 — klucz występuje więcej niż raz.
env_password() {
    [[ -r $1 ]] || return 0
    local count
    count=$(sed -n "/^$2=/p" "$1" | wc -l | tr -d '[:space:]')
    if [[ $count -gt 1 ]]; then
        return 1
    fi
    sed -n "s/^$2=//p" "$1" | head -n 1
}

# Hasło z DSN w `queryLog.target` config.yml (format user:hasło@tcp(host:port)/baza).
# $1: plik config.yml. Na standardowym wyjściu samo hasło — nigdzie go nie wypisujemy,
# więc DSN ani hasło nie trafiają do logu ani na terminal.
# Kody wyjścia: 0 — hasło znalezione, 3 — w pliku nie ma sekcji queryLog,
# 4 — sekcja jest, ale hasła z niej nie da się odczytać, 5 — pliku nie da się odczytać.
config_dsn_password() {
    python3 - "$1" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
try:
    text = path.read_text()
except OSError as error:
    print(f'  {error}', file=sys.stderr)
    raise SystemExit(5)


def from_yaml():
    """Target z queryLog: (target, czy_sekcja_jest). Gdy nie ma PyYAML albo pliku
    nie da się sparsować, zwraca (None, False) i decyduje wersja tekstowa."""
    try:
        import yaml
    except ImportError:
        return None, False
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return None, False
    if not isinstance(document, dict) or 'queryLog' not in document:
        return None, False
    section = document.get('queryLog')
    if not isinstance(section, dict):
        return None, True
    value = section.get('target')
    return (value if isinstance(value, str) else None), True


def from_text():
    """Target z tekstu config.yml, gdy PyYAML nie ma: (target, czy_sekcja_jest).
    Klucze rozpoznajemy tak samo jak w config_has_query_log: `queryLog:` i `"queryLog":` —
    oba zapisy są poprawnym YAML-em; w sekcji rozpoznajemy też `"target":`."""
    section = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if section:
            if raw[:1] in (' ', '\t'):
                match = re.match(r'\s*"?target"?\s*:\s*(.*)$', raw)
                if match:
                    return match.group(1).strip().strip('"\''), True
                continue
            section = False
        key, colon, rest = raw.partition(':')
        if colon and key.strip().strip('"\'') == 'queryLog':
            rest = rest.strip()
            if rest.startswith('{'):
                inner = re.search(r'''target\s*:\s*(?:"([^"]*)"|'([^']*)'|([^,}]+))''', rest)
                if inner:
                    return (inner.group(1) or inner.group(2) or inner.group(3)).strip(), True
                return None, True
            section = True
    return None, False


target, has_section = from_yaml()
if target is None and not has_section:
    target, has_section = from_text()
if not has_section:
    raise SystemExit(3)
if not target:
    raise SystemExit(4)
# DSN bazy: user:hasło@tcp(host:port)/baza. Separatorem hasła jest ostatni `@` przed
# ostatnim `/` — tak robi sterownik bazy (`go-sql-driver/mysql`, `ParseDSN`): nazwa bazy
# stoi za ostatnim `/`, więc `@` w nazwie bazy nie jest separatorem. Hasło z własnym
# `@` (dopuszczalnym w mariadb.env) zostaje w całości, bo separatorem jest ostatni `@`
# przed ukośnikiem, a nie ostatni `@` w całym DSN-ie.
# Adres URL rozpoznajemy po `://`, bo w formie postgres://user:hasło@host/dba dwukropek
# jest także w schemacie.
slash = target.rfind('/')
if slash > 0:
    at = target.rfind('@', 0, slash)
else:
    at = target.rfind('@')
scheme_at = target.find('://')
colon_at = target.find(':')
if scheme_at >= 0 and scheme_at <= colon_at:
    start = scheme_at + 3
else:
    start = 0
colon = target.find(':', start)
if at < 0 or colon < 0 or colon >= at:
    raise SystemExit(4)
print(target[colon + 1:at])
PY
}

# Czy config.yml ma sekcję queryLog. Klucz może być zapisany dowolnie poprawnym YAML —
# `queryLog:` albo `"queryLog":` — więc szukamy go parserem, a nie dopasowaniem tekstowym.
# $1: plik config.yml.
# Kody wyjścia: 0 — sekcja jest, 1 — sekcji nie ma, 2 — nie da się ustalić.
config_has_query_log() {
    python3 - "$1" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
try:
    text = path.read_text()
except OSError:
    raise SystemExit(2)

def from_text():
    """Skan tekstowy: klucz zapisany w cudzysłowie albo bez niego."""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if stripped.split(':', 1)[0].strip().strip('"\'') == 'queryLog':
            return True
    return False


try:
    import yaml
except ImportError:
    # Bez PyYAML zostaje skan tekstowy — tak samo, jak w odczycie hasła DSN.
    raise SystemExit(0 if from_text() else 1)

try:
    document = yaml.safe_load(text)
except yaml.YAMLError:
    # Pliku nie da się sparsować: skan tekstowy wciąż potrafi znaleźć sekcję, a odmowa
    # z powodu obcego parsera YAML-a byłaby bardziej kłopotliwa niż niedokładne sprawdzenie.
    raise SystemExit(0 if from_text() else 1)
if not isinstance(document, dict):
    raise SystemExit(1)
raise SystemExit(0 if 'queryLog' in document else 1)
PY
}

# Schemat, do którego należy definicja tabeli log_entries w zrzucie: $1 - plik zrzutu.
# Wypisuje jeden z wyników:
#   ok               — definicja należy do schematu blocky,
#   missing          — w zrzucie nie ma definicji log_entries,
#   foreign SCHEMAT  — w zrzucie nie ma definicji w schemacie blocky,
#   ambiguous        — schematu definicji nie da się ustalić,
#   duplicate        — schemat blocky ma więcej niż jedną definicję.
# Definicja należy do schematu aktywnego w chwili jej zapisania, czyli do ostatniego
# `USE` przed nią. Zrzut bez żadnego `USE` importujemy do schematu blocky, więc
# definicja z takiego zrzutu też należy do blocky.
# Treść komentarzy SQL (`--` i `/* ... */`) nie definiuje tabeli: komentarz nie jest
# instrukcją, więc definicja wewnątrz niego musi być pominięta. Cudzysłowy chronią
# treść: `/*` wewnątrz wartości tekstowej nie otwiera komentarza.
dump_log_entries_schema() {
    awk '
        BEGIN {
            schema = ""; total_use = 0; hits = 0; in_comment = 0; in_quote = ""
            # Cudzysłowy: `sq` pojedynczy, `dq` podwójny, `bq` backtick (cudzysłów
            # identyfikatora). Program awk jest w nawiasie pojedynczym, więc dosłowego
            # cudzysłowu nie można w nim zapisać — budujemy go z kodu ASCII.
            sq = sprintf("%c", 39); dq = sprintf("%c", 34); bq = sprintf("%c", 96)
        }
        {
            line = $0
            sub(/\r$/, "", line)
            # Usuwamy komentarze SQL: `--` do końca linii oraz `/* ... */`, który może
            # trwać wiele linii. Definicja tabeli w komentarzu niczego nie definiuje.
            # Cudzysłowy chronią treść: `/*` wewnątrz wartości tekstowej nie otwiera
            # komentarza, a `--` wewnątrz wartości tekstowej nie obcina wiersza.
            code = ""
            rest = line
            while (length(rest) > 0) {
                if (in_comment) {
                    end = index(rest, "*/")
                    if (end == 0) { rest = ""; break }
                    rest = substr(rest, end + 2)
                    in_comment = 0
                    continue
                }
                if (in_quote != "") {
                    # Wewnątrz wartości tekstowej wszystko jest treścią: szukamy zamykającego
                    # cudzysłowu. Znak `\` escapuje następny znak, a podwojony cudzysłów
                    # (wewnątrz cudzysłowu pojedynczego) to ten sam znak, a nie koniec wartości.
                    quote = in_quote
                    closed = 0
                    text = ""
                    while (length(rest) > 0) {
                        q = index(rest, quote)
                        b = index(rest, "\\")
                        if (q == 0 && b == 0) {
                            text = text rest
                            rest = ""
                            break
                        }
                        if (b > 0 && (q == 0 || b < q)) {
                            text = text substr(rest, 1, b)
                            rest = substr(rest, b + 1)
                            if (length(rest) > 0) {
                                text = text substr(rest, 1, 1)
                                rest = substr(rest, 2)
                            }
                            continue
                        }
                        text = text substr(rest, 1, q)
                        rest = substr(rest, q + 1)
                        if (substr(rest, 1, 1) == quote) {
                            text = text quote
                            rest = substr(rest, 2)
                            continue
                        }
                        closed = 1
                        break
                    }
                    code = code text
                    if (closed) { in_quote = ""; continue }
                    # Wiersz kończy się w środku wartości tekstowej: dalsze wiersze też.
                    break
                }
                # Poza komentarzem i wartością tekstową szukamy pierwszego znaku, który
                # zmienia sposób czytania wiersza: otwarcia wartości tekstowej, komentarza
                # blokowego albo komentarza liniowego.
                pos = 0
                mark = ""
                p = index(rest, "/*")
                if (p > 0) { pos = p; mark = "block" }
                p = index(rest, "--")
                if (p > 0 && (pos == 0 || p < pos)) { pos = p; mark = "dash" }
                p = index(rest, sq)
                if (p > 0 && (pos == 0 || p < pos)) { pos = p; mark = "quote" }
                p = index(rest, dq)
                if (p > 0 && (pos == 0 || p < pos)) { pos = p; mark = "quote" }
                p = index(rest, bq)
                if (p > 0 && (pos == 0 || p < pos)) { pos = p; mark = "quote" }
                if (mark == "") {
                    code = code rest
                    rest = ""
                    break
                }
                code = code substr(rest, 1, pos - 1)
                if (mark == "quote") {
                    in_quote = substr(rest, pos, 1)
                    rest = substr(rest, pos + 1)
                    continue
                }
                if (mark == "block") {
                    rest = substr(rest, pos + 2)
                    in_comment = 1
                    continue
                }
                # MySQL i MariaDB uznają `--` za komentarz tylko z białym znakiem obok.
                after = substr(rest, pos + 2, 1)
                if (after == "" || after ~ /^[ \t]/) {
                    rest = ""
                    break
                }
                # `--` bez białego znaku obok to zwykły tekst, a nie komentarz.
                code = code substr(rest, pos, 2)
                rest = substr(rest, pos + 2)
            }
            lower = tolower(code)
            if (match(lower, /^[ \t]*use[ \t]+/)) {
                rest = substr(code, RSTART + RLENGTH)
                sub(/;.*$/, "", rest)
                gsub(/`/, "", rest)
                gsub(/[ \t\r]/, "", rest)
                if (rest != "") { schema = rest; total_use = 1 }
            }
            if (match(lower, /^[ \t]*create[ \t]+table[ \t]+/)) {
                rest = substr(code, RSTART + RLENGTH)
                lower_rest = tolower(rest)
                if (match(lower_rest, /^[ \t]*if[ \t]+not[ \t]+exists[ \t]+/)) {
                    rest = substr(rest, RLENGTH + 1)
                }
                sub(/^[ \t]+/, "", rest)
                name = rest
                if (match(name, /[ \t(]/)) name = substr(name, 1, RSTART - 1)
                gsub(/`/, "", name)
                if (name ~ /(^|\.)log_entries$/) {
                    hits++
                    hit_use[hits] = total_use
                    hit_schema[hits] = schema
                    hit_explicit[hits] = ""
                    if (index(name, ".") > 0) {
                        split(name, parts, ".")
                        hit_explicit[hits] = parts[1]
                    }
                }
            }
        }
        END {
            if (hits == 0) { print "missing"; exit 0 }
            blocky_hits = 0
            foreign_schema = ""
            ambiguous_hits = 0
            for (i = 1; i <= hits; i++) {
                owner = hit_explicit[i]
                if (owner == "") {
                    if (hit_use[i] == 0) {
                        # Definicja bez USE przed nią: schematem byłby cel importu (blocky),
                        # ale tylko w zrzucie, który w ogóle nie zmienia schematu.
                        if (total_use == 0) {
                            owner = "blocky"
                        } else {
                            ambiguous_hits++
                            continue
                        }
                    } else {
                        owner = hit_schema[i]
                    }
                }
                if (owner == "blocky") {
                    blocky_hits++
                } else {
                    if (foreign_schema == "") foreign_schema = owner
                }
            }
            # Jednoznaczna definicja w schemacie blocky wystarcza: obca definicja w innym
            # schemacie nie unieważnia odtworzenia blocky.log_entries — po imporcie i tak
            # sprawdzamy, czy tabela naprawdę jest w odtworzonym schemacie.
            if (ambiguous_hits > 0) { print "ambiguous"; exit 0 }
            if (blocky_hits == 0) { print "foreign " foreign_schema; exit 0 }
            if (blocky_hits > 1) { print "duplicate"; exit 0 }
            print "ok"
        }
    ' "$1"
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
    blocky_was_running=$(docker inspect --format '{{.State.Running}}' blocky 2>/dev/null) || blocky_was_running=''
    # DSN w queryLog niesie hasło z mariadb.env: odtwarzamy parę razem, inaczej historia DNS
    # przestałaby działać.
    if [[ -f $backup/config/monitoring/mariadb.env ]]; then
        env_source=$backup/config/monitoring/mariadb.env
    else
        # Sekcję queryLog szukamy parserem YAML: klucz może być zapisany jako
        # `queryLog:` albo `"queryLog":`, a dopasowanie tekstowe pierwszego zapisu nie
        # widziało drugiego.
        query_log_state=0
        config_has_query_log "$config_source" || query_log_state=$?
        case $query_log_state in
            0)
                die "Kopia nie zawiera config/monitoring/mariadb.env, a config.yml ma sekcję queryLog z DSN." \
                    'Hasło z kopii jest nieznane: odtworzenie samego config.yml złamałoby historię DNS.'
                ;;
            2)
                die "Nie udało się ustalić, czy $config_source ma sekcję queryLog; nie odtwarzam." \
                    'Bez odczytanej sekcji nie wiadomo, czy kopia niesie DSN z hasłem do bazy.'
                ;;
        esac
    fi
    # Para z kopii musi być spójna: hasło w DSN (config.yml) i hasło w mariadb.env.
    # Niespójna para w kopii oznacza, że po odtworzeniu Blocky dostałby DSN, który nic
    # nie zapisuje. Odbieramy to zanim cokolwiek zmienimy i zanim ruszy import bazy.
    if [[ -n $env_source ]]; then
        copy_dsn_password=''
        copy_dsn_state=''
        if copy_dsn_password=$(config_dsn_password "$config_source"); then
            copy_dsn_state=found
        else
            copy_dsn_state=$?
        fi
        copy_env_password=$(env_password "$env_source" MARIADB_PASSWORD) || {
            die "Plik $env_source ma więcej niż jedną definicję MARIADB_PASSWORD; nie odtwarzam." \
                'Duplikat klucza hasła oznacza dwie różne wartości — nie wiem, której użyć.'
        }
        # Puste hasło w env nie wyłącza kontroli: para, której nie da się porównać,
        # nie jest parą spójną, a DSN z kopii i tak wskazywałby hasło.
        if [[ $copy_dsn_state == found && $copy_dsn_password != "$copy_env_password" ]]; then
            die "Kopia ma niespójne hasła: DSN w $config_source i $env_source wskazują różne hasła." \
                'Po odtworzeniu historia DNS (queryLog) przestałaby się zapisywać.' \
                'Popraw kopię albo odtwórz konfigurację i bazę z tego samego źródła.'
        fi
        if [[ $copy_dsn_state == 4 ]]; then
            # Sekcja queryLog jest, a hasła DSN nie da się z niej odczytać: nie potrafimy
            # potwierdzić spójności pary, więc nie odtwarzamy (ostrzeżenie wystarczyłoby
            # przy porównaniu, tu zostawiałoby DSN, którego nikt nie sprawdził).
            die "Kopia ma sekcję queryLog w $config_source, ale nie udało się z niej odczytać hasła DSN." \
                'Nie mogę porównać hasła DSN z hasłem z mariadb.env, więc nie odtwarzam.' \
                'Popraw kopię albo odtwórz konfigurację i bazę z tego samego źródła.'
        fi
        if [[ $copy_dsn_state == 5 ]]; then
            die "Nie udało się odczytać $config_source, więc nie mogę porównać hasła DSN z hasłem z mariadb.env." \
                'Nie odtwarzam: bez odczytanej konfiguracji nie potwierdzę spójności pary.'
        fi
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
# Liczba tabel log_entries w żywej bazie (pusta — jeszcze nie sprawdziliśmy).
live_log_entries=''
# Operator zaakceptował brak tabeli log_entries w zrzucie (--allow-missing-log-entries):
# po imporcie nie wolno wtedy żądać jej obecności, bo zniknie z bazy i tak. Flagę ustawiamy
# od razu po sparsowaniu, żeby obie bramki (przed- i poimportowa) miały tę samą semantykę:
# tabela, której operator nie wymaga, nie może zatrzymać odtwarzania po imporcie.
db_log_entries_waived=$allow_missing_log_entries
if $allow_missing_log_entries && $do_database; then
    echo 'UWAGA: --allow-missing-log-entries: nie wymagam tabeli log_entries po odtworzeniu.' >&2
    echo 'Historia DNS (queryLog) zniknie z bazy, bo tabela trafi do zrzutu albo nie.' >&2
fi
if $do_database; then
    # Ścieżka bazy korzysta z parsera YAML (bramka DSN) i z parsera zrzutu: brak Pythona
    # albo PyYAML oznaczałby ciche pominięcie kontroli DSN i przejście do importu.
    command -v python3 >/dev/null || die 'Brak programu: python3 (kontrola DSN i definicji tabeli log_entries).'
    python3 -c 'import yaml' >/dev/null 2>&1 || die 'Brak modułu PyYAML (kontrola DSN w config.yml).'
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
    # Nieznana wartość znacznika oznacza, że nie wiemy, co obejmuje kopia: odmawiamy,
    # zanim cokolwiek się zmieni (także zanim powstanie zrzut bezpieczeństwa). Wartość
    # pusta rozpoznajemy sami (patrz wyżej), więc każda inna niż znane nazwy jest błędem.
    case $db_scope in
        blocky-only|blocky-only-no-routines|all-databases) ;;
        *)
            die "Nieznana wartość znacznika zakresu w $backup/mariadb.sql.scope: $db_scope." \
                'Nie wiem, co obejmuje ta kopia, więc nie odtwarzam.' \
                'Popraw znacznik albo usuń go, jeśli zrzut jest pełny.'
            ;;
    esac
    if [[ $db_scope == blocky-only-no-routines ]]; then
        echo 'Uwaga: kopia pochodzi ze zrzutu właściciela bazy — bez procedur i zdarzeń, ale z wyzwalaczami.' >&2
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
        echo 'hasło z grafana.env (BLOCKY_DB_PASSWORD) i przestanie działać, dopóki hasła nie wrócą do spójności.' >&2
        echo '--grafana odtwarza bazę Grafany wraz z hasłem administratora, ale hasła datasource nie zmienia.' >&2
        echo 'Naprawa: popraw BLOCKY_DB_PASSWORD w monitoring/grafana.env i odtwórz kontener Grafany (install.sh).' >&2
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
    # Pliki env opisujące bazę muszą mieć jedno hasło: duplikat klucza to odmowa, bo plik
    # opisuje dwie różne bazy, a cicho wybrana wartość mogłaby być nie tą. Sprawdzamy to
    # zanim cokolwiek się zmieni, żeby odmowa nie przyszła po imporcie.
    env_password "$db_live_env_file" MARIADB_PASSWORD >/dev/null || {
        die "Plik $db_live_env_file ma więcej niż jedną definicję MARIADB_PASSWORD; nie odtwarzam." \
            'Duplikat klucza hasła oznacza dwie różne wartości — nie wiem, której użyć.'
    }
    env_password "$db_live_env_file" MARIADB_ROOT_PASSWORD >/dev/null || {
        die "Plik $db_live_env_file ma więcej niż jedną definicję MARIADB_ROOT_PASSWORD; nie odtwarzam." \
            'Duplikat klucza hasła oznacza dwie różne wartości — nie wiem, której użyć.'
    }
    if [[ -n $db_dump_env_file ]]; then
        env_password "$db_dump_env_file" MARIADB_PASSWORD >/dev/null || {
            die "Plik $db_dump_env_file ma więcej niż jedną definicję MARIADB_PASSWORD; nie odtwarzam." \
                'Duplikat klucza hasła oznacza dwie różne wartości — nie wiem, której użyć.'
        }
    fi
    # Konto, którym zaimportujemy zrzut, sprawdzamy z góry: błędne hasło w mariadb.env ma
    # wyjść przed zatrzymaniem Blocky, a nie w połowie importu.
    # Najpierw hasło z kontenera (z nim baza startowała), a gdy ono nie pasuje — hasło z pliku
    # env, który opisuje żywą bazę.
    db_connect_password=''
    if ! db_mariadb mariadb "-u $db_user -e 'SELECT 1'" >/dev/null 2>&1; then
        db_connect_password=$(env_password "$db_live_env_file" "$db_password_var") || {
            die "Plik $db_live_env_file ma więcej niż jedną definicję $db_password_var; nie odtwarzam." \
                'Duplikat klucza hasła oznacza dwie różne wartości — nie wiem, której użyć.'
        }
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
    # Definicja musi też należeć do schematu blocky: zrzut z `USE inny_schemat;` przed
    # `CREATE TABLE log_entries` tworzy tabelę w obcym schemacie, a po imporcie
    # blocky.log_entries nie istnieje. Bramka wiąże definicję ze schematem aktywnym
    # w chwili jej zapisania (ostatnie `USE` przed definicją).
    log_entries_schema=$(dump_log_entries_schema "$dump") || log_entries_schema=''
    if [[ $live_log_entries =~ ^[1-9][0-9]*$ ]]; then
        case $log_entries_schema in
            ok) ;;
            missing)
                if $allow_missing_log_entries; then
                    db_log_entries_waived=true
                    echo 'UWAGA: zrzut nie zawiera definicji tabeli log_entries, a żywa baza ją ma.' >&2
                    echo 'Odtwarzam mimo to (--allow-missing-log-entries): historia DNS zniknie z bazy.' >&2
                else
                    die "Kopia nie zawiera tabeli log_entries, a żywa baza ją ma; nie odtwarzam." \
                        "Baza pozostaje nietknięta. Zrzut: $dump" \
                        'Jeśli kopia pochodzi sprzed włączenia queryLog, powtórz z --allow-missing-log-entries.'
                fi
                ;;
            foreign*)
                foreign_schema=${log_entries_schema#foreign }
                if $allow_missing_log_entries; then
                    db_log_entries_waived=true
                    echo "UWAGA: zrzut definiuje tabelę log_entries w schemacie $foreign_schema, a nie w blocky." >&2
                    echo 'Odtwarzam mimo to (--allow-missing-log-entries): historia DNS zniknie z bazy.' >&2
                else
                    die "Kopia definiuje tabelę log_entries w schemacie $foreign_schema, a nie w blocky; nie odtwarzam." \
                        "Baza pozostaje nietknięta. Zrzut: $dump" \
                        'Po odtworzeniu schemat blocky nie miałby tabeli log_entries, a historia DNS zniknęłaby.'
                fi
                ;;
            ambiguous)
                die 'Kopia definiuje tabelę log_entries poza jednoznacznym schematem blocky; nie odtwarzam.' \
                    "Baza pozostaje nietknięta. Zrzut: $dump" \
                    'Definicja tabeli stoi przed pierwszym USE, a zrzut zmienia schemat w trakcie.'
                ;;
            duplicate)
                die 'Kopia definiuje tabelę log_entries w schemacie blocky więcej niż raz; nie odtwarzam.' \
                    "Baza pozostaje nietknięta. Zrzut: $dump" \
                    'Nie da się ustalić, która z definicji trafi do odtworzonego schematu.'
                ;;
            *)
                die "Nie udało się ustalić schematu tabeli log_entries w zrzucie $dump; nie odtwarzam." \
                    'Baza pozostaje nietknięta.'
                ;;
        esac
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
    # i kontrola treści cicho degenerowałaby do porównania rozmiaru. Starsze kopie mają
    # tabelę `datasource`: bierzemy ją pod tę samą kontrolę, inaczej treść zostaje
    # niesprawdzona.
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
# Logiczna nazwa tabeli i nazwy, pod którymi szukamy jej w bazie.
TABLES = ('dashboard', 'data_source')
ALIASES = {'dashboard': ('dashboard',), 'data_source': ('data_source', 'datasource')}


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
        result = {}
        for table in TABLES:
            actual = next((name for name in ALIASES[table] if name in names), None)
            if actual is None:
                return None
            result[table] = connection.execute(
                'SELECT COUNT(*) FROM "' + actual + '"').fetchone()[0]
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
    # więc kolejna próba ich nie kasuje — wymaga ręcznego rozstrzygnięcia. Znaczniki fazy
    # (.restore-phase) i zakończenia (.restore-commit) też zatrzymują próbę: bez nich nie
    # wiadomo, w jakim stanie jest wolumen.
    if ! docker run --rm --user 0 --entrypoint sh \
        --mount "type=volume,src=$grafana_volume,dst=/dst" "$grafana_image" -c '
            # blockysetup:leftovers
            [ ! -e /dst/.restore-old ] && [ ! -e /dst/.restore-tmp ] &&
            [ ! -e /dst/.restore-phase ] && [ ! -e /dst/.restore-commit ]'; then
        die "Wolumen $grafana_volume zawiera pozostałości przerwanego odtwarzania (.restore-old, .restore-tmp, .restore-phase lub .restore-commit)." \
            "Sprawdź je przed ponowną próbą: docker run --rm --user 0 --entrypoint sh --mount type=volume,src=$grafana_volume,dst=/dst $grafana_image -c 'ls -la /dst/.restore-old /dst/.restore-tmp /dst/.restore-phase /dst/.restore-commit'"
    fi
fi

# ---------------------------------------------------------------------------
# Wczesny odczyt stanów kontenerów: zanim cokolwiek zmienimy, sprawdzamy, czy stany
# kontenerów, których dotyczą żądane fazy, da się ustalić. Nieznany stan to nie
# „kontener zatrzymany": podmiana wolumenu przy działającej Grafanie zniszczyłaby jej
# dane, a import przy działającym Blocky poszedłby na żywą bazę. Bez tego w trybie --all
# konfiguracja i baza były już podmienione, zanim bramka stanu Grafany zdążyłaby odmówić.
# Czytamy wyłącznie kontenery istotne dla żądanych faz: --database nie blokuje się o
# awarię odczytu Grafany, a --grafana nie o awarię Blocky. Odczyt stanu przed samą
# podmianą (niżej) zostaje jako ochrona przed zmianą stanu między tym momentem a podmianą.
# ---------------------------------------------------------------------------
if $do_grafana; then
    early_grafana_state=$(docker inspect --format '{{.State.Running}}' blocky-grafana 2>/dev/null) ||
        early_grafana_state=''
    case $early_grafana_state in
        true|false) ;;
        *)
            die 'Nie udało się ustalić stanu kontenera blocky-grafana; nic nie zmieniam.' \
                "Nieznany stan to nie \"kontener zatrzymany\": zapis żywej Grafany trafiłby do usuwanego katalogu."
            ;;
    esac
fi
if $do_config || $do_database; then
    early_blocky_status=$(blocky_container_status)
    if [[ $early_blocky_status == unknown ]]; then
        die 'Nie udało się ustalić stanu kontenera blocky; nic nie zmieniam.' \
            'Nieznany stan to nie "kontener zatrzymany": odtwarzanie musi wiedzieć, czy Blocky jeszcze odpowiada.'
    fi
    # Pierwszy odczyt stanu (przy walidacji kopii) mógł zawieść: `docker inspect` zwraca błąd
    # także przy istniejącym kontenerze, a wtedy `blocky_was_running` zostaje puste. Puste
    # znaczyłoby „był zatrzymany": odtworzona konfiguracja nie trafiłaby do działającego
    # Blocky'ego (brak restartu), a skrypt wypisałby fałszywy komunikat i zakończył się
    # sukcesem. Uzupełniamy zmienną stanem, który właśnie potwierdziliśmy drugim pytaniem.
    if $do_config && [[ $blocky_was_running != true && $blocky_was_running != false ]]; then
        case $early_blocky_status in
            running) blocky_was_running=true ;;
            stopped|absent) blocky_was_running=false ;;
        esac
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

# ---------------------------------------------------------------------------
# Podmiana wolumenu Grafany. Skrypty wykonują się w jednorazowych kontenerach:
# /dst to wolumen Grafany, /src to kopia zapasowa.
# Znaczniki .restore-phase i .restore-commit mówią, w której fazie podmiany skrypt
# przerwał: dzięki temu przerwany proces umie dokończyć albo bezpiecznie wycofać
# podmianę, zamiast zostawić wolumen w połowie i Grafanę zatrzymaną.
# ---------------------------------------------------------------------------
# Czy w tej rundzie w ogóle dotykamy wolumenu Grafany (pułapki uzgadniają tylko wtedy).
grafana_swap_active=false
# Kontenery, które w ostatnim sprawdzeniu trzymały wolumen Grafany — komunikat dla operatora.
grafana_volume_holders=''
# Czy odtworzone dane Grafany przeszły weryfikację (zdrowie i treść bazy). Dopiero
# wtedy .restore-old przestaje być jedyną kopią danych sprzed odtworzenia i wolno ją
# usunąć. Ustawiana wyłącznie w głównym przebiegu, tuż przed sprzątaniem.
grafana_verified=false
# Czy powrót do poprzednich danych się nie udał: wtedy .restore-old to jedyna kopia
# danych sprzed odtworzenia i nikt nie może jej skasować.
grafana_rollback_failed=false
# Czy uzgodnienie wolumenu Grafany już się odbyło: na przebieg wykonuje się raz.
grafana_reconciled=false
# Czy Grafana działała przed odtwarzaniem: kontener celowo zatrzymany ma zostać
# zatrzymany, także po wycofaniu podmiany.
grafana_was_running=false
grafana_swap_script=$(cat <<'SWAP'
    # blockysetup:swap
    set -e
    owner=$1
    [ ! -e /dst/.restore-old ] && [ ! -e /dst/.restore-tmp ] &&
    [ ! -e /dst/.restore-phase ] && [ ! -e /dst/.restore-commit ] || exit 3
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
    # Stare dane leżą teraz w całości w .restore-old. Znacznik fazy pozwala odróżnić
    # ten stan od podmiany przerwanej w połowie: wycofanie może wtedy bezpiecznie
    # odłożyć nowe dane i przywrócić stare.
    printf 'old-moved\n' > /dst/.restore-phase
    for item in /dst/.restore-tmp/* /dst/.restore-tmp/.[!.]* /dst/.restore-tmp/..?*; do
        [ -e "$item" ] || [ -L "$item" ] || continue
        mv "$item" /dst/ || exit 11
    done
    rmdir /dst/.restore-tmp || exit 11
    # Podmiana się skończyła: znacznik pozwala odróżnić ją od przerwania w połowie.
    # Znacznik fazy zdejmujemy dopiero po zapisie .restore-commit. Gdyby zniknął pierwszy,
    # przerwanie między tymi dwiema liniami zostawiłoby stan „old" (jest .restore-old, nie ma
    # znaczników), a powrót „rollback-prepare" włożyłby stare dane między nowe. Dopóki faza
    # leży na wolumenie, każda porażka po kroku 2 to stan „swap" i wraca przez rollback-swap.
    printf 'committed\n' > /dst/.restore-commit || exit 11
    rm -f /dst/.restore-phase || exit 11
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
        # UWAGA: znaczniki .restore-phase i .restore-commit celowo NIE są wyłączone.
        # Przeniesienie ich do .restore-tmp zmienia stan wolumenu z „swap" na „old":
        # uzgodnienie po przerwaniu wypowie wtedy rollback-prepare, a nie drugi
        # rollback-swap. Dopiero przy przerwaniu w kroku 3 (gdy żaden stary plik nie
        # został jeszcze przywrócony) drugi rollback-swap jest bezpieczny.
        # Wyłączenie znaczników w tym miejscu włączyłoby utratę danych: rollback-prepare
        # włożyłby stare dane między nowe.
        case $item in /dst/.restore-old|/dst/.restore-tmp) continue ;; esac
        [ -e "$item" ] || [ -L "$item" ] || continue
        mv "$item" /dst/.restore-tmp/
    done
    for item in /dst/.restore-old/* /dst/.restore-old/.[!.]* /dst/.restore-old/..?*; do
        [ -e "$item" ] || [ -L "$item" ] || continue
        mv "$item" /dst/
    done
    rm -f /dst/.restore-phase /dst/.restore-commit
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
    rm -f /dst/.restore-phase /dst/.restore-commit
    rm -rf /dst/.restore-tmp
ROLLBACK_PREPARE
)
grafana_cleanup_script=$(cat <<'CLEANUP'
    # blockysetup:cleanup
    set -e
    rm -rf /dst/.restore-old /dst/.restore-tmp /dst/.restore-phase /dst/.restore-commit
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
# Faza podmiany na wolumenie. Jedna nazwa, jeden stan: przerwany skrypt wie, co
# zastał i co z tym zrobić.
grafana_state_script=$(cat <<'STATE'
    # blockysetup:state
    # committed — podmiana dokończyła się (jest .restore-commit),
    # swap     — stare dane leżą w całości w .restore-old (jest .restore-phase),
    # old      — stare dane są dzielone między /dst a .restore-old,
    # tmp      — powstała tylko kopia tymczasowa,
    # clean    — na wolumenie nie ma śladów podmiany.
    if [ -e /dst/.restore-commit ]; then echo committed; exit 0; fi
    if [ -e /dst/.restore-phase ]; then echo swap; exit 0; fi
    if [ -d /dst/.restore-old ]; then echo old; exit 0; fi
    if [ -e /dst/.restore-tmp ]; then echo tmp; exit 0; fi
    echo clean
STATE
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
# Powrót przenosi pliki na wolumenie, więc kontener Grafany musi naprawdę leżeć: `docker
# stop` może zawieść albo wrócić, zanim kontener się zatrzyma, a wtedy Grafana pisałaby
# do plików, które właśnie przenosimy, a zapis trafiłby do usuwanego katalogu.
grafana_restore_old() {
    docker stop blocky-grafana >/dev/null 2>&1 || true
    if ! wait_container_stopped blocky-grafana; then
        echo 'Nie udało się potwierdzić zatrzymania kontenera blocky-grafana; nie ruszam plików na wolumenie.' >&2
        echo 'Powrót do poprzednich danych musi zaczekać, aż Grafana przestanie korzystać z wolumenu.' >&2
        return 1
    fi
    if ! grafana_wait_volume_free; then
        echo 'Nie udało się potwierdzić, że wolumen Grafany jest wolny; nie ruszam plików na wolumenie.' >&2
        echo "Wolumen: $grafana_volume." >&2
        return 1
    fi
    grafana_volume_run "$grafana_rollback_swap_script" ''
}
# Grafana startuje tylko wtedy, gdy działała przed odtwarzaniem: kontener celowo
# zatrzymany ma zostać zatrzymany. Funkcja nie przerywa skryptu błędem — o tym, czy
# kontener wstał, mówi komunikat tego, kto ją wywołał.
grafana_start_if_was_running() {
    $grafana_was_running || return 0
    docker start blocky-grafana >/dev/null 2>&1 || true
    return 0
}
# Czekamy, aż wolumen zwolnią inne kontenery: klient `docker run` mógł zginąć, a
# kontener podmieniający dalej pracuje na wolumenie. Ograniczony czas, bo czekanie
# w nieskończoność nie pomaga.
# Błąd Dockera to „nie wiemy”, a nie „wolumen wolny”: brak potwierdzenia blokuje
# przenoszenie danych, bo zapis pod działającym kontenerem trafiłby do usuwanego katalogu.
grafana_wait_volume_free() {
    local attempt users state
    grafana_volume_holders=''
    for ((attempt=0; attempt<15; attempt++)); do
        # Stan Grafana czytamy z rozróżnieniem trzech odpowiedzi: „true" — działa albo się
        # zatrzymuje, „false" — leży, błąd — nie wiemy. Tylko „false" pozwala ruszać dane.
        state=$(docker inspect --format '{{.State.Running}}' blocky-grafana 2>/dev/null) || state=''
        if [[ $state == true ]]; then
            # Grafana wciąż pracuje na wolumenie: czekamy, aż zwolni go.
            sleep 1
            continue
        fi
        if [[ $state != false ]]; then
            # Stan nieznany: wolumenu nie wolno ruszać.
            return 1
        fi
        if ! users=$(docker ps --filter "volume=$grafana_volume" --format '{{.Names}}' 2>/dev/null); then
            # `docker ps` zawiódł: nie wiemy, kto trzyma wolumen, więc go nie ruszamy.
            return 1
        fi
        users=$(printf '%s\n' "$users" | grep -v '^blocky-grafana$' || true)
        if [[ -z $users ]]; then return 0; fi
        grafana_volume_holders=$users
        sleep 1
    done
    return 1
}
# Uzgadnia stan wolumenu Grafany z tym, co faktycznie zostało zrobione. Wywoływana
# z pułapek: przerwany proces podmiany mógł zostawić wolumen w połowie, a Grafanę
# zatrzymaną bez wyjaśnienia.
grafana_reconcile_volume() {
    $grafana_swap_active || return 0
    # Uzgodnienie wykonuje się co najwyżej raz na przebieg: `on_error` kończy się wyjściem,
    # które uruchamia pułapkę EXIT, a ta nie może powtarzać pracy przenoszącej pliki na
    # wolumenie.
    $grafana_reconciled && return 0
    grafana_reconciled=true
    local state=''
    # Stan wolumenu czytamy zawsze, także wtedy, gdy Grafana na nim pracuje: podmiana mogła się
    # dokończyć, a Grafana wstać na nowych danych (sygnał w oknie `wait_grafana`). W stanie
    # „committed" nic w /dst nie przenosimy, więc kontener na wolumenie nam nie przeszkadza.
    # Pozostałe stany wracają przez przenoszenie danych w /dst i wymagają wolnego wolumenu.
    state=$(grafana_volume_run "$grafana_state_script" '' 2>/dev/null) || state=''
    # Stan „clean" oznacza, że podmiana nie ruszyła wolumenu: nic na nim nie leży
    # z naszej winy, więc nie wymagamy potwierdzenia, że wolumen jest wolny. Wymaganie
    # to blokowało restart Grafany w jedynej sytuacji, w której restart jest nieszkodliwy.
    # Pozostałe stany (oprócz „committed", w którym nic nie przenosimy) wracają przez
    # przenoszenie danych w /dst i wymagają wolnego wolumenu.
    if [[ $state != committed && $state != clean ]]; then
        if ! grafana_wait_volume_free; then
            echo 'Nie udało się potwierdzić, że wolumen Grafany jest wolny; podmiana pozostaje nierozstrzygnięta.' >&2
            echo "Wolumen: $grafana_volume. Sprawdź go ręcznie: docker run --rm --user 0 --entrypoint sh --mount type=volume,src=$grafana_volume,dst=/dst $grafana_image -c 'ls -la /dst'" >&2
            return 1
        fi
        # Po odczekaniu czytamy stan jeszcze raz: inny kontener mógł w międzyczasie dokończyć
        # podmianę, a w stanie „committed" odczyt jest tylko powtórzeniem.
        state=$(grafana_volume_run "$grafana_state_script" '' 2>/dev/null) || state=''
    fi
    case $state in
        committed)
            # Podmiana dokończyła się przed przerwaniem: zostaje sprzątanie i start Grafany.
            if $grafana_rollback_failed; then
                # Powrót do poprzednich danych już się nie udał: .restore-old to jedyna
                # kopia danych sprzed odtworzenia, więc zostaje i rozstrzyga operator.
                echo 'Podmiana wolumenu Grafany dokończyła się, ale powrót do poprzednich danych się nie udał.' >&2
                echo "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume. Grafana pozostaje zatrzymana." >&2
                return 1
            fi
            if $grafana_verified; then
                if grafana_volume_run "$grafana_cleanup_script" ''; then
                    echo "Sprzątanie wolumenu Grafany dokończone po przerwaniu (wolumen $grafana_volume)." >&2
                else
                    echo "Nie udało się posprzątać wolumenu Grafany (wolumen $grafana_volume)." >&2
                fi
            else
                # Nowe dane leżą już na wolumenie, ale nikt ich nie sprawdził: Grafana nie
                # wstała jeszcze na tych danych, a treści bazy nie porównaliśmy z kopią.
                # .restore-old to jedyna kopia danych sprzed odtworzenia, więc zostaje razem
                # ze znacznikami — kasowanie jej teraz odbierałoby powrót, gdyby odtworzone
                # dane okazały się bezużyteczne.
                echo 'Podmiana wolumenu Grafany dokończyła się przed przerwaniem, ale odtworzone dane nie zostały zweryfikowane.' >&2
                echo "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume — sprawdź Grafanę, a potem usuń je ręcznie." >&2
                echo "Usuwanie: docker run --rm --user 0 --entrypoint sh --mount type=volume,src=$grafana_volume,dst=/dst $grafana_image -c 'rm -rf /dst/.restore-old /dst/.restore-tmp /dst/.restore-phase /dst/.restore-commit'" >&2
            fi
            ;;
        swap)
            # Stare dane leżą w całości w .restore-old, a nowe wchodzą na miejsce: wracamy.
            if grafana_volume_run "$grafana_rollback_swap_script" ''; then
                echo 'Podmiana wolumenu Grafany została wycofana; dane sprzed odtworzenia są z powrotem na miejscu.' >&2
            else
                # Powrót się nie udał: .restore-old to jedyna kopia danych sprzed odtworzenia.
                # Grafana nie wstaje — na wolumenie leży stan, którego treści nie znamy.
                grafana_rollback_failed=true
                echo 'Nie udało się wycofać podmiany wolumenu Grafany.' >&2
                echo "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume." >&2
                echo 'Grafana pozostaje zatrzymana: na wolumenie leżą dane, których nie da się cofnąć.' >&2
                return 1
            fi
            ;;
        old)
            # Stare dane są dzielone między /dst a .restore-old: składamy je z powrotem.
            if grafana_volume_run "$grafana_rollback_prepare_script" ''; then
                echo 'Podmiana wolumenu Grafany została wycofana; dane sprzed odtworzenia są z powrotem na miejscu.' >&2
            else
                # Jak wyżej: bez powrotu nie ma sensu podnosić Grafany na niepewnych danych.
                grafana_rollback_failed=true
                echo 'Nie udało się wycofać podmiany wolumenu Grafany.' >&2
                echo "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume." >&2
                echo 'Grafana pozostaje zatrzymana: na wolumenie leżą dane, których nie da się cofnąć.' >&2
                return 1
            fi
            ;;
        tmp)
            # Powstała tylko kopia tymczasowa: stare dane są nietknięte, kasujemy kopię.
            if grafana_volume_run "$grafana_cleanup_script" ''; then
                echo 'Kopia tymczasowa Grafany usunięta po przerwaniu; dane sprzed odtworzenia są nietknięte.' >&2
            else
                echo "Nie udało się usunąć kopii tymczasowej w wolumenie $grafana_volume." >&2
            fi
            ;;
        clean)
            ;;
        *)
            echo 'Nie udało się ustalić stanu wolumenu Grafany po przerwaniu.' >&2
            echo "Wolumen: $grafana_volume. Sprawdź go ręcznie: docker run --rm --user 0 --entrypoint sh --mount type=volume,src=$grafana_volume,dst=/dst $grafana_image -c 'ls -la /dst'" >&2
            return 1
            ;;
    esac
    # Grafana wraca do życia tylko wtedy, gdy działała przed odtwarzaniem.
    if ! $grafana_was_running; then
        echo 'Grafana była zatrzymana przed odtwarzaniem — zostawiam ją zatrzymaną.' >&2
        return 0
    fi
    if [[ $(docker inspect --format '{{.State.Running}}' blocky-grafana 2>/dev/null || echo '') == true ]]; then
        return 0
    fi
    if docker start blocky-grafana >/dev/null 2>&1; then
        echo 'Grafana uruchomiona ponownie po przerwaniu.' >&2
    else
        echo 'Nie udało się uruchomić ponownie kontenera blocky-grafana po przerwaniu.' >&2
        echo 'Uruchom go ręcznie: docker start blocky-grafana' >&2
    fi
    return 0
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
# Komunikat o powrocie Blocky: zależy od tego, czy kontener naprawdę wstał.
blocky_restart_note='Blocky pozostaje zatrzymany (tak jak przed odtwarzaniem).'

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

# Wycofanie pary musi poprzedzać start Blocky: proces ma czytać pliki, które wróciły
# na dysku, a nie te z odtwarzanej kopii. Bez tego DNS działałby na DSN-ie z kopii, a na
# dysku leżałaby stara para — Blocky zapisowałby historię do bazy, do której nie ma
# dostępu. Kolejność jest też w kolejnych ścieżkach awaryjnych.
rollback_and_start_blocky() {
    rollback_if_pending
    # Nieudany start nie może przerwać skryptu bez komunikatu: o wyniku decyduje
    # komunikat tego, kto wywołał tę funkcję.
    start_blocky_again || true
    return 0
}

# Gotowość Blocky po starcie: kilka prób healthcheck zamiast pełnej dwuminutowej kolejki
# wait_blocky. W ścieżce awaryjnej liczy się szybka odpowiedź, a nie pełna kontrola
# wdrożenia — wyjątkiem jest start po odtworzeniu, tam czekamy do końca.
blocky_ready() {
    local attempt
    for ((attempt=0; attempt<15; attempt++)); do
        if docker exec blocky /app/blocky healthcheck >/dev/null 2>&1; then return 0; fi
        sleep 1
    done
    return 1
}

# Blocky zatrzymany przez ten skrypt wraca do życia. Zwraca 0, gdy kontener wstał
# (albo gdy nie trzeba było go włączać), 1 — gdy start się nie powiódł. Wynik trafia do
# blocky_restart_note: komunikat o powrocie musi zależeć od tego, czy DNS naprawdę wrócił.
start_blocky_again() {
    $blocky_stopped_by_script || return 0
    blocky_stopped_by_script=false
    # `docker stop` wraca, gdy kontener dopiero wszedł w stan „stopping". `docker start`
    # w tym oknie jest cichym no-opem (kod 0, kontener zostaje zatrzymany), więc DNS
    # zniknąłby bez powodu. Czekamy na faktyczne zatrzymanie; przekroczenie budżetu to
    # brak potwierdzenia — wtedy nie startujemy, bo cichy sukces gorszy jest od jawnego.
    if ! wait_container_stopped blocky; then
        blocky_restart_note='Nie udało się potwierdzić zatrzymania kontenera blocky: DNS pozostaje wyłączony.'
        return 1
    fi
    if ! docker start blocky >/dev/null 2>&1; then
        blocky_restart_note='Nie udało się uruchomić ponownie kontenera blocky: DNS nie wrócił. Uruchom go ręcznie: docker start blocky'
        return 1
    fi
    blocky_restart_note='Blocky uruchomiony ponownie.'
    return 0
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
    if ! start_blocky_again; then
        echo "$blocky_restart_note" >&2
        echo 'Uruchom go ręcznie: docker start blocky' >&2
        return 1
    fi
    # Start kontenera to nie to samo co działający DNS: sprawdzamy gotowość, zanim
    # obiecamy, że sieć znów ma resolver.
    if ! blocky_ready; then
        echo 'Blocky uruchomiony ponownie, ale healthcheck jeszcze nie przechodzi: DNS może jeszcze nie działać.' >&2
        echo 'Sprawdź stan kontenera: docker logs blocky' >&2
        return 1
    fi
    echo 'Blocky uruchomiony ponownie: DNS znów działa.' >&2
}

on_interrupt() {
    trap - INT TERM EXIT ERR
    echo 'Przerwano.' >&2
    cleanup_grafana_workdir
    rollback_if_pending
    # Odzyskiwanie i uzgodnienie wolumenu same wypisują, co się nie udało. Nie mogą jednak
    # przerwać handlera: `set -e` zatrzymałoby go na pierwszym błędzie, więc `exit 130` nigdy
    # by nie zadziałał, a uzgodnienie wolumenu Grafany mogłoby w ogóle nie nastąpić.
    recover_blocky || true
    grafana_reconcile_volume || true
    exit 130
}

on_error() {
    local status=$1
    trap - ERR
    rollback_if_pending
    recover_blocky || true
    grafana_reconcile_volume || true
    exit "$status"
}

on_exit() {
    local status=$1
    trap - EXIT ERR
    cleanup_grafana_workdir
    if (( status != 0 )); then
        rollback_if_pending
        recover_blocky || true
        grafana_reconcile_volume || true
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
        restored_password=$(env_password "$base/monitoring/mariadb.env" MARIADB_PASSWORD) || {
            die "Plik $base/monitoring/mariadb.env ma więcej niż jedną definicję MARIADB_PASSWORD; nie odtwarzam." \
                'Duplikat klucza hasła oznacza dwie różne wartości — nie wiem, której użyć.'
        }
        if [[ -n $restored_password ]] && ! printf '%s\n' "$restored_password" |
                docker exec -i blocky-db sh -c 'IFS= read -r MYSQL_PWD && export MYSQL_PWD && exec mariadb --user=blocky --database=blocky -N -B -e "SELECT 1"' >/dev/null 2>&1; then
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
    db_blocky_status=$(blocky_container_status)
    if [[ $db_blocky_status == unknown ]]; then
        die 'Nie udało się ustalić stanu kontenera blocky; baza pozostaje nietknięta.' \
            'Nieznany stan to nie "kontener zatrzymany": odtwarzanie musi wiedzieć, czy Blocky jeszcze odpowiada.'
    fi
    db_blocky_running=false
    if [[ $db_blocky_status == running ]]; then db_blocky_running=true; fi
    blocky_restart_note='Blocky pozostaje zatrzymany (tak jak przed odtwarzaniem).'
    if $db_blocky_running; then blocky_restart_note='Blocky uruchomiony ponownie.'; fi
    if $db_blocky_running; then
        # Zamiar zapamiętujemy PRZED `docker stop`: klient może zginąć albo zwrócić błąd,
        # gdy kontener już leży, a wtedy DNS ma wrócić razem z resztą skryptu.
        blocky_stopped_by_script=true
        if ! docker stop blocky >/dev/null 2>&1; then
            # Błąd klienta nie musi oznaczać, że kontener działa: stan uzgadniamy z demonem.
            blocky_state=$(docker inspect --format '{{.State.Running}}' blocky 2>/dev/null) || blocky_state=''
            if [[ $blocky_state == false ]]; then
                die 'Klient docker stop zwrócił błąd, ale kontener blocky jest zatrzymany; nic nie zaimportowano.' \
                    'Baza pozostaje nietknięta. Pułapka skryptu podniesie Blocky, żeby DNS wrócił.'
            fi
            if [[ $blocky_state == true ]]; then
                # Kontener nadal działa: skrypt go nie zatrzymał, więc DNS nigdy nie leżał
                # i nie ma czego podnosić.
                blocky_stopped_by_script=false
                die 'Nie udało się zatrzymać kontenera blocky; baza pozostaje nietknięta.' \
                    'Kontener blocky nadal działa, więc DNS pozostaje dostępny.'
            fi
            # Stanu nie dało się ustalić z `inspect`: pytamy demona drugi, niezależny
            # sposób. Bez tego skrypt musiałby zgadywać, a zgadywanie wybierało
            # wariant, w którym DNS zostaje wyłączony.
            blocky_state=$(docker container ls -a --filter 'name=^/blocky$' --format '{{.State}}' 2>/dev/null) ||
                blocky_state=''
            case $blocky_state in
                running)
                    blocky_stopped_by_script=false
                    die 'Nie udało się zatrzymać kontenera blocky; baza pozostaje nietknięta.' \
                        'Kontener blocky nadal działa, więc DNS pozostaje dostępny.'
                    ;;
                exited|created|dead)
                    die 'Klient docker stop zwrócił błąd, ale kontener blocky jest zatrzymany; nic nie zaimportowano.' \
                        'Baza pozostaje nietknięta. Pułapka skryptu podniesie Blocky, żeby DNS wrócił.'
                    ;;
                *)
                    # Stanu nadal nie wiadomo: zamiar zatrzymania zostaje zapisany, żeby
                    # pułapka podniosła Blocky. Brak potwierdzenia to brak podstawy do
                    # uznania, że DNS działa.
                    die 'Nie udało się zatrzymać kontenera blocky ani ustalić jego stanu; baza pozostaje nietknięta.' \
                        'Stan kontenera jest nieznany, więc DNS pozostaje wyłączony, dopóki Blocky nie wróci.' \
                        'Pułapka skryptu spróbuje podnieść Blocky. Sprawdź stan kontenera: docker ps -a blocky'
                    ;;
            esac
        fi
        # Zatrzymanie zapamiętujemy: gdy skrypt przerwie się albo zawiedzie, DNS ma wrócić.
        # `docker stop` wraca, gdy kontener dopiero wszedł w stan „stopping" — wtedy Blocky
        # jeszcze działa na żywej bazie, a `docker start` w tym oknie jest cichym no-opem.
        # Czekamy na faktyczne zatrzymanie; przekroczenie budżetu to brak potwierdzenia,
        # więc import nie rusza.
        if ! wait_container_stopped blocky; then
            die 'Kontener blocky wciąż działa po docker stop (nie zatrzymał się w wyznaczonym czasie); baza pozostaje nietknięta.' \
                'Nie uruchamiam Blocky automatycznie — sprawdź stan kontenera: docker ps -a blocky'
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
        rollback_and_start_blocky
        die 'Zrzut bezpieczeństwa bazy nie powiódł się; nic nie zaimportowano.' \
            "$blocky_restart_note" \
            "Plik: $safety_dump"
    fi
    if ! grep -q '^-- Dump completed on' "$safety_dump"; then
        rollback_and_start_blocky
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
        # Błąd klienta to nie informacja o stanie schematu: DROP mógł się wykonać, a klient
        # zginął albo zwrócił błąd.
        db_schema_probe=$(db_mariadb mariadb "-u $db_user -N -B -e \"SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name = 'blocky'\"" 2>&1) ||
            db_schema_probe=''
        db_schema_state=unknown
        if [[ $db_schema_probe =~ ^[0-9]+$ ]]; then
            if [[ $db_schema_probe == 0 ]]; then db_schema_state=gone; else db_schema_state=present; fi
        fi
        case $db_schema_state in
            gone)
                # Schemat zniknął: baza jest zniszczona, więc Blocky zostaje zatrzymany
                # i wskazujemy zrzut bezpieczeństwa.
                die 'Usunięcie schematu blocky przed importem nie powiodło się, ale schematu blocky już nie ma.' \
                    'Blocky pozostaje zatrzymany: baza blocky nie istnieje.' \
                    "Zrzut bezpieczeństwa stanu sprzed odtworzenia: $safety_dir" \
                    "$safety_hint"
                ;;
            present)
                # Schemat jest, a DROP nic nie zniszczył: obecne zachowanie.
                db_destruction_started=false
                rollback_and_start_blocky
                die 'Usunięcie schematu blocky przed importem nie powiodło się; nic nie zaimportowano.' \
                    "$blocky_restart_note" \
                    "Zrzut bezpieczeństwa stanu sprzed odtworzenia: $safety_dir"
                ;;
            *)
                # Nie wiemy, czy schemat istnieje: nie uruchamiamy Blocky automatycznie.
                die 'Usunięcie schematu blocky przed importem nie powiodło się, a stanu schematu nie dało się ustalić.' \
                    'Blocky pozostaje zatrzymany: baza mogła zostać usunięta albo nietknięta.' \
                    'Sprawdź schemat ręcznie: docker exec blocky-db mariadb -e "SHOW DATABASES"' \
                    "Zrzut bezpieczeństwa stanu sprzed odtworzenia: $safety_dir" \
                    "$safety_hint"
                ;;
        esac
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
    restored_db_password=$(env_password "$db_env_file" MARIADB_PASSWORD) || {
        die "Plik $db_env_file ma więcej niż jedną definicję MARIADB_PASSWORD; nie odtwarzam." \
            'Duplikat klucza hasła oznacza dwie różne wartości — nie wiem, której użyć.' \
            "Zrzut bezpieczeństwa stanu sprzed odtworzenia: $safety_dir"
    }
    password_source='kontenera (zmienna MARIADB_PASSWORD)'
    if [[ -n $restored_db_password ]]; then
        password_source="pliku $db_env_file"
    fi
    if [[ -n $restored_db_password ]]; then
        tables=$(printf '%s\n' "$restored_db_password" |
            docker exec -i blocky-db sh -c 'IFS= read -r MYSQL_PWD && export MYSQL_PWD && exec mariadb --user=blocky --database=blocky --batch --skip-column-names -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()"') || tables=''
    else
        tables=$(docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD" mariadb --user=blocky --database=blocky --batch --skip-column-names -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()"') || tables=''
    fi
    if [[ ! $tables =~ ^[0-9]+$ ]]; then
        # Wycofanie pary musi poprzedzać start Blocky: proces ma czytać pliki, które
        # wróciły na dysku, a nie te z odtwarzanej kopii. `rollback_and_start_blocky`
        # startuje Blocky także wtedy, gdy start się nie powiedzie — dzięki temu die
        # poniżej wypisuje przyczynę, zamiast kończyć się bez komunikatu.
        rollback_and_start_blocky
        if $db_grants_restored; then
            die 'Po odtworzeniu użytkownik blocky nie loguje się hasłem z mariadb.env.' \
                "$blocky_restart_note" \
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
            rollback_and_start_blocky
            die "Schemat blocky ma $tables tabel po odtworzeniu; odtworzenie uznaję za nieudane." \
                "$blocky_restart_note" \
                'Jeśli pusty schemat jest oczekiwany, powtórz odtwarzanie z flagą --allow-empty-schema.' \
                "Zrzut bezpieczeństwa stanu sprzed odtwarzania: $safety_dir"
        fi
    fi
    echo "Kontrola hasła po odtworzeniu: hasło z $password_source."
    # Tabela historii DNS musi naprawdę być w odtworzonym schemacie: bramka przed importem
    # oceniała treść zrzutu, a import mógł ją pominąć (warunki w skrypcie, wykonywalne
    # komentarze). Bez log_entries historia zniknęłaby bezgłośnie, a Blocky dostałby DSN
    # do pustej tabeli. Gdy operator zaakceptował brak tabeli (--allow-missing-log-entries),
    # nie wymagamy jej obecności — zniknie i tak.
    if [[ $live_log_entries =~ ^[1-9][0-9]*$ ]] && ! $db_log_entries_waived; then
        # Znacznik w zapytaniu odróżnia tę kontrolę od zapytania sprzed odtworzenia.
        log_entries_query="SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'blocky' AND table_name = 'log_entries' /* po odtworzeniu */"
        if [[ -n $restored_db_password ]]; then
            restored_log_entries=$(printf '%s\n' "$restored_db_password" |
                docker exec -i blocky-db sh -c "IFS= read -r MYSQL_PWD && export MYSQL_PWD && exec mariadb --user=blocky --database=blocky -N -B -e \"$log_entries_query\"" 2>&1) ||
                restored_log_entries=''
        else
            restored_log_entries=$(docker exec blocky-db sh -c "MYSQL_PWD=\"\$MARIADB_PASSWORD\" mariadb --user=blocky --database=blocky -N -B -e \"$log_entries_query\"" 2>&1) ||
                restored_log_entries=''
        fi
        if [[ ! $restored_log_entries =~ ^[0-9]+$ ]]; then
            die 'Nie udało się sprawdzić tabeli log_entries w odtworzonej bazie.' \
                'Blocky pozostaje zatrzymany: nie wiadomo, czy historia DNS jest w bazie.' \
                "Zrzut bezpieczeństwa stanu sprzed odtworzenia: $safety_dir" \
                "$safety_hint"
        fi
        if [[ $restored_log_entries == 0 ]]; then
            die 'Po odtworzeniu schemat blocky nie ma tabeli log_entries; historia DNS zniknęła.' \
                'Blocky pozostaje zatrzymany: tabela historii DNS jest potrzebna.' \
                "Zrzut bezpieczeństwa stanu sprzed odtworzenia: $safety_dir" \
                "$safety_hint"
        fi
    fi
    # DSN w config.yml niesie hasło z mariadb.env: po odtworzeniu para musi wskazywać hasło,
    # które działa na żywej bazie. Inaczej Blocky działałby z DSN-em, który nic nie zapisuje
    # (historia DNS), a operator nie ma żadnego ostrzeżenia. Wolimy zatrzymać Blocky i wskazać
    # naprawę, niż zostawić go z DSN-em, który nie działa.
    # Sprawdzamy obie strony pary: hasło w DSN (config.yml) i hasło w mariadb.env. Wcześniej
    # porównywano tylko pliki env, a DSN mógł nieść inne hasło — blokada przepuszczała
    # kopię, w której DSN i mariadb.env mówiły o różnych hasłach.
    db_env_password=$(env_password "$base/monitoring/mariadb.env" MARIADB_PASSWORD) || {
        die "Plik $base/monitoring/mariadb.env ma więcej niż jedną definicję MARIADB_PASSWORD; nie odtwarzam." \
            'Duplikat klucza hasła oznacza dwie różne wartości — nie wiem, której użyć.' \
            "Zrzut bezpieczeństwa stanu sprzed odtworzenia: $safety_dir"
    }
    db_dsn_password=''
    db_dsn_state=''
    if db_dsn_password=$(config_dsn_password "$base/config.yml"); then
        db_dsn_state=found
    else
        db_dsn_state=$?
    fi
    # Sekcję queryLog szukamy parserem YAML: zapis `"queryLog":` jest poprawnym YAML-em,
    # a dopasowanie tekstowe go nie widziało — kontrola DSN przeszła bez porównania.
    db_query_log_state=0
    config_has_query_log "$base/config.yml" || db_query_log_state=$?
    if [[ $db_query_log_state == 2 ]]; then
        die "Nie udało się ustalić, czy $base/config.yml ma sekcję queryLog; nie odtwarzam." \
            'Nie mogę porównać hasła DSN z hasłem odtworzonej bazy, więc Blocky zostaje zatrzymany.'
    fi
    if [[ $db_query_log_state == 0 ]]; then
        if [[ $db_dsn_state == 4 ]]; then
            # Sekcja queryLog jest, a hasła DSN nie da się z niej odczytać: nie potrafimy
            # potwierdzić spójności pary, więc odmawiamy (ostrzeżenie zostawiłoby DSN,
            # którego nikt nie sprawdził — ta sama zasada co w bramce kopii).
            die "$base/config.yml ma sekcję queryLog, ale nie udało się z niej odczytać hasła DSN." \
                'Nie mogę porównać hasła DSN z hasłem z mariadb.env, więc nie odtwarzam.' \
                "Blocky pozostaje zatrzymany. Popraw DSN w $base/config.yml i uruchom: docker start blocky"
        fi
        # Spójność pary sprawdzamy niezależnie od hasła odtworzonej bazy: puste hasło
        # w env nie może wyłączać kontroli — para, której nie da się porównać, nie jest
        # parą spójną, a Blocky dostałby DSN, który nic nie zapisuje.
        if [[ $db_dsn_state == found && $db_dsn_password != "$db_env_password" ]]; then
            config_restore_pending=''
            env_replaced=false
            die 'Hasło w DSN (queryLog) nie pasuje do hasła w mariadb.env.' \
                "Hasło w DSN z $base/config.yml różni się od hasła w $base/monitoring/mariadb.env." \
                "Blocky pozostaje zatrzymany. Ustaw to samo hasło w $base/monitoring/mariadb.env i popraw DSN w $base/config.yml, potem uruchom: docker start blocky"
        fi
    fi
    if [[ -n $restored_db_password && $db_query_log_state == 0 ]]; then
        if [[ $db_dsn_state == found && $db_dsn_password != "$restored_db_password" ]]; then
            # Odtworzona konfiguracja zostaje: naprawę DSN robi operator, a wycofanie całej
            # konfiguracji po odtworzeniu baza zrobiłoby więcej szkody.
            config_restore_pending=''
            env_replaced=false
            die 'Hasło w DSN (queryLog) nie pasuje do odtworzonej bazy.' \
                "Hasło w DSN z $base/config.yml różni się od hasła odtworzonej bazy (źródło: hasło z $db_env_file)." \
                "Blocky pozostaje zatrzymany. Ustaw hasło z $db_env_file w $base/monitoring/mariadb.env i popraw DSN w $base/config.yml, potem uruchom: docker start blocky"
        fi
        if [[ -n $db_env_password && $db_env_password != "$restored_db_password" ]]; then
            config_restore_pending=''
            env_replaced=false
            die 'Hasło w DSN (queryLog) nie pasuje do odtworzonej bazy.' \
                "Hasło w $base/monitoring/mariadb.env różni się od hasła odtworzonej bazy (źródło: hasło z $db_env_file)." \
                'Zrzut nie przywrócił tabel uprawnień, a hasło zmieniło się od chwili kopii.' \
                "Blocky pozostaje zatrzymany. Ustaw hasło z $db_env_file w $base/monitoring/mariadb.env i popraw DSN w $base/config.yml, potem uruchom: docker start blocky"
        fi
    fi
    # Baza odtworzona, a para z kopii opisuje już żywą bazę: wycofywanie konfiguracji nie ma
    # już sensu i psułoby DSN.
    config_restore_pending=''
    env_replaced=false
    if ! start_blocky_again; then
        die 'Odtworzono bazę, ale nie udało się uruchomić ponownie kontenera blocky: DNS nie wrócił.' \
            'Uruchom go ręcznie: docker start blocky' \
            "Zrzut bezpieczeństwa stanu sprzed odtworzenia: $safety_dir"
    fi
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
    grafana_was_running=false
    # Stan Grafany musi być znany: nieznany stan to nie "kontener zatrzymany". Traktując
    # go jak zatrzymany, pominęlibyśmy zatrzymanie i kontrolę gotowości, a zapis żywej
    # Grafany trafiłby do usuwanego katalogu. Nie da się ustalić stanu — przerywamy,
    # zanim cokolwiek zmienimy na wolumenie.
    grafana_state=$(docker inspect --format '{{.State.Running}}' blocky-grafana 2>/dev/null) || grafana_state=''
    case $grafana_state in
        true) grafana_was_running=true ;;
        false) ;;
        *)
            die 'Nie udało się ustalić stanu kontenera blocky-grafana; nie ruszam wolumenu.' \
                "Nieznany stan to nie \"kontener zatrzymany\": zapis żywej Grafany trafiłby do usuwanego katalogu."
            ;;
    esac
    grafana_swap_active=true
    if $grafana_was_running; then
        docker stop blocky-grafana >/dev/null
    else
        echo 'Kontener blocky-grafana był zatrzymany przed odtwarzaniem — zostawiam go zatrzymanym.' >&2
    fi
    # Wolumen musi być wolny, zanim podmienimy pliki: inny kontener, który go trzyma,
    # dostałby dane z kopii pod nosem, a jego zapis trafiłby do usuwanego katalogu.
    # Kontrolujemy to także wtedy, gdy Grafana była zatrzymana: obcy kontener na wolumenie
    # dostałby dane z kopii, a jego zapis trafiłby do usuwanego katalogu.
    if ! grafana_wait_volume_free; then
        if [[ -n $grafana_volume_holders ]]; then
            echo "Wolumen Grafany trzymają: $grafana_volume_holders." >&2
        fi
        # Grafana leży (bo zatrzymaliśmy ją przed podmianą): podnosimy ją, zanim przerwiemy,
        # żeby monitoring nie zniknął z powodu bramki, a nie z powodu awarii. Celowo
        # zatrzymana Grafana ma zostać zatrzymana.
        if $grafana_was_running; then
            docker start blocky-grafana >/dev/null 2>&1 || true
        fi
        die "Nie udało się potwierdzić, że wolumen Grafany jest wolny; nie podmieniam danych." \
            "Wolumen: $grafana_volume." \
            "Sprawdź, kto go trzyma: docker ps --filter volume=$grafana_volume"
    fi
    swap_status=0
    grafana_volume_run "$grafana_swap_script" "$grafana_owner" with-source || swap_status=$?
    case $swap_status in
        0) ;;
        3)
            # Pozostałości z wcześniejszej, przerwanej próby: w tej rundzie nic nie zmieniliśmy,
            # więc pułapki nie mają czego uzgadniać — te pozostałości rozstrzyga operator.
            grafana_swap_active=false
            grafana_start_if_was_running
            die "Wolumen $grafana_volume zawiera pozostałości przerwanego odtwarzania; nic nie zmieniono."
            ;;
        11)
            if grafana_volume_run "$grafana_rollback_swap_script" ''; then
                grafana_swap_active=false
                grafana_start_if_was_running
                die 'Podmiana wolumenu Grafany nie powiodła się; przywrócono dane sprzed odtwarzania.'
            fi
            grafana_rollback_failed=true
            die 'Podmiana wolumenu Grafany nie powiodła się i powrót do poprzednich danych też się nie udał.' \
                "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume. Grafana pozostaje zatrzymana."
            ;;
        125)
            grafana_swap_active=false
            grafana_start_if_was_running
            die 'Nie udało się uruchomić kontenera podmieniającego wolumen Grafany; wolumen nie był zmieniany.'
            ;;
        *)
            if grafana_volume_run "$grafana_rollback_prepare_script" ''; then
                grafana_swap_active=false
                grafana_start_if_was_running
                die "Kopiowanie danych Grafany nie powiodło się (kod $swap_status); wolumen nie został zmieniony."
            fi
            grafana_rollback_failed=true
            die "Kopiowanie danych Grafany nie powiodło się (kod $swap_status) i sprzątanie też się nie udało." \
                "Sprawdź /var/lib/grafana/.restore-tmp w wolumenie $grafana_volume. Grafana pozostaje zatrzymana."
            ;;
    esac
    grafana_healthy=true
    if $grafana_was_running; then
        if ! docker start blocky-grafana >/dev/null; then
            # Dane z kopii są już na miejscu, ale Grafana nie wstała: poprzednie dane w .restore-old
            # są nienaruszone, więc wracamy do nich zamiast zostawiać niedziałający monitoring.
            if grafana_restore_old; then
                grafana_swap_active=false
                grafana_start_if_was_running
                die 'Kontener blocky-grafana nie wystartował na odtworzonych danych; przywrócono dane sprzed odtworzenia.' \
                    "Kopia nadal jest w $grafana_data."
            fi
            grafana_rollback_failed=true
            die 'Kontener blocky-grafana nie wystartował na odtworzonych danych i powrót do poprzednich też się nie udał.' \
                "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume. Grafana pozostaje zatrzymana."
        fi
        wait_grafana || grafana_healthy=false
    else
        # Grafana była zatrzymana celowo: nie uruchamiamy jej, ale treść odtworzonych danych
        # i tak porównujemy — pliki na wolumenie da się sprawdzić bez działającej Grafany.
        echo 'Grafana była zatrzymana przed odtwarzaniem — przywracam dane, ale jej nie uruchamiam.' >&2
    fi
    if $grafana_healthy; then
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
        elif [[ $content_state == unknown ]]; then
            # Treści nie dało się porównać — zostaje sama kontrola rozmiaru, ale mówimy
            # to wprost: operator musi wiedzieć, że kontrola treści nie zadziałała.
            echo 'Nie udało się porównać treści bazy Grafany z kopią (brak tabel dashboard lub data_source);' \
                 'sprawdzam tylko rozmiar pliku bazy.' >&2
            if (( volume_db_size * 10 < backup_db_size * 9 )); then
                rollback_needed=true
            fi
        fi
        if $rollback_needed; then
            # Grafana odpowiada, ale ze świeżą bazą zamiast odtworzonej: .restore-old jest
            # jedyną ocalałą kopią danych, więc nie wolno jej teraz usunąć.
            if grafana_restore_old; then
                grafana_swap_active=false
                grafana_start_if_was_running
                die 'Grafana wstała ze świeżą bazą zamiast odtworzonej; przywrócono dane sprzed odtwarzania.' \
                    "Kopia nadal jest w $grafana_data."
            fi
            grafana_rollback_failed=true
            die 'Grafana wstała ze świeżą bazą zamiast odtworzonej, a powrót do poprzednich danych się nie udał.' \
                "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume. Grafana pozostaje zatrzymana."
        fi
        # Weryfikacja przeszła (zdrowie i treść): od tej chwili .restore-old nie jest już
        # jedyną kopią danych sprzed odtworzenia, więc wolno ją usunąć.
        grafana_verified=true
        if grafana_volume_run "$grafana_cleanup_script" ''; then
            grafana_swap_active=false
            echo "Odtworzono dane Grafany z $grafana_data (wolumen $grafana_volume)."
        else
            # Dane z kopii są już na miejscu: sprzątanie się nie udało, ale odtworzenia nie
            # cofamy, więc pułapki nie mogą już nic uzgadniać na tym wolumenie.
            grafana_swap_active=false
            die "Odtworzono dane Grafany z $grafana_data (wolumen $grafana_volume), ale nie udało się usunąć .restore-old." \
                "Usuń je ręcznie przed kolejnym odtwarzaniem: docker run --rm --user 0 --entrypoint sh --mount type=volume,src=$grafana_volume,dst=/dst $grafana_image -c 'rm -rf /dst/.restore-old /dst/.restore-tmp /dst/.restore-phase /dst/.restore-commit'"
        fi
    else
        # Odtworzone dane nie wstały: poprzednie są nienaruszone w .restore-old, więc wracamy.
        if grafana_restore_old; then
            grafana_swap_active=false
            grafana_start_if_was_running
            if wait_grafana; then
                die 'Grafana nie odpowiada na http://127.0.0.1:3001/api/health po odtworzeniu; przywrócono dane sprzed odtwarzania.' \
                    "Kopia nadal jest w $grafana_data."
            fi
            die 'Grafana nie odpowiada po odtworzeniu i po powrocie do poprzednich danych też nie.' \
                "Kopia: $grafana_data."
        fi
        grafana_rollback_failed=true
        die 'Grafana nie odpowiada po odtworzeniu, a powrót do poprzednich danych się nie udał.' \
            "Poprzednie dane: /var/lib/grafana/.restore-old w wolumenie $grafana_volume. Grafana pozostaje zatrzymana."
    fi
fi
