import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]

LIVE_CONFIG = 'ports: {dns: 53, http: 4000}\n'
BACKUP_CONFIG = 'ports: {dns: 53, http: 4000}\n# z kopii\n'
DUMP_FOOTER = '-- Dump completed on 2026-12-10 12:00:00\n'
# Sekcja queryLog z DSN-em. Skrypt porównuje hasło z DSN z hasłem w mariadb.env kopii,
# więc sekcja bez odczytywalnego hasła oznacza odmowę — w teście hasło musi się zgadzać.
QUERY_LOG = 'queryLog: {type: mysql, target: "blocky:z-kopii@tcp(127.0.0.1:3307)/blocky"}\n'


def dump_text(body):
    """Zrzut z znacznikiem końca: restore.sh odmawia odtworzenia kopii bez znacznika."""
    return body if '-- Dump completed on' in body else body + DUMP_FOOTER


BLOCKY_JSON = json.dumps([{
    'Config': {'Image': 'ghcr.io/0xerr0r/blocky:v0.38.0'},
    'HostConfig': {'NetworkMode': 'host'},
    'Mounts': [{'Type': 'bind', 'Source': '@BASE@/config.yml', 'Destination': '/app/config.yml'},
               {'Type': 'volume', 'Name': 'blocky_cache', 'Destination': '/app/cache'}]}])
DB_JSON = json.dumps([{
    'Config': {'Image': 'mariadb:11.4.13'},
    'Mounts': [{'Type': 'volume', 'Name': 'blocky_db_data', 'Destination': '/var/lib/mysql'}]}])

# Atrapa dockera. Skrypty podmiany wolumenu (blockysetup:swap i powroty) wykonują się
# naprawdę na katalogach tymczasowych: /dst i /src są podmieniane na FAKE_DST i FAKE_SRC,
# a mv i chown dostają własne atrapy w FAKE_BIN, żeby wstrzyknąć porażkę w wybranej fazie.
DOCKER = r"""#!/bin/sh
printf '%s\n' "$*" >> "$LOG"

run_real() {
  script=''; owner=''; state=0
  for arg in "$@"; do
    case $state in
      0) [ "$arg" = "-c" ] && state=1 ;;
      1) script=$arg; state=2 ;;
      2) state=3 ;;
      3) owner=$arg; state=4 ;;
    esac
  done
  printf '%s\n' "$script" > "$FAKE_TMP/script.raw"
  # Pauza testowa: wstrzykujemy `/bin/sleep` przed wskazaną linią skryptu, żeby test
  # zdążył przerwać odtwarzanie w wybranej fazie podmiany wolumenu. Markery szukamy
  # w surowym skrypcie, bo podmiana /dst na katalog atrapy następuje później.
  if [ -n "$pause_marker" ]; then
    awk -v marker="$pause_marker" -v secs="$FAKE_SWAP_PAUSE_SECONDS" \
        -v flag="$FAKE_PAUSE_MARKER" '
      !done && index($0, marker) {
        print "touch \"" flag "\""
        print "/bin/sleep " secs
        done=1
      }
      { print }' "$FAKE_TMP/script.raw" > "$FAKE_TMP/script.paused.sh"
    mv "$FAKE_TMP/script.paused.sh" "$FAKE_TMP/script.raw"
  fi
  # Wstrzyknięcie porażki zapisu znacznika .restore-commit (np. pełny dysk): linia zapisu
  # znika, a skrypt kończy się kodem 11, czyli „porażka po zakończeniu kroku 2".
  if [ "$FAKE_SWAP_FAIL" = phase3 ]; then
    sed -e "s#^.*\.restore-commit || exit 11\$#exit 11#" "$FAKE_TMP/script.raw" > "$FAKE_TMP/script.failed.sh"
    mv "$FAKE_TMP/script.failed.sh" "$FAKE_TMP/script.raw"
  fi
  sed -e "s#/dst#$FAKE_DST#g" -e "s#/src#$FAKE_SRC#g" "$FAKE_TMP/script.raw" > "$FAKE_TMP/script.sh"
  PATH="$FAKE_BIN:$PATH" sh "$FAKE_TMP/script.sh" "$owner"
  result=$?
  # Pauza po zakończeniu skryptu: test przerwie odtwarzanie, gdy podmiana już się
  # skończyła, a skrypt jeszcze trwa.
  if [ -n "$pause_after" ]; then
    touch "$FAKE_PAUSE_MARKER"
    /bin/sleep "$FAKE_SWAP_PAUSE_SECONDS"
  fi
  return $result
}

case "$1" in
  inspect)
    if [ "$2" = "--format" ]; then
      case "$3" in
        *'.Mounts'*) printf '%s\n' "${FAKE_GRAFANA_MOUNT-volume blocky_grafana_data}"; exit 0 ;;
        *'.Config.Image'*)
          case "$4" in
            blocky-grafana) echo 'grafana/grafana:13.3.2' ;;
            *) echo 'ghcr.io/0xerr0r/blocky:v0.38.0' ;;
          esac
          exit 0 ;;
        *'.State.Running'*)
          # Stan kontenera trzymamy w pliku: docker stop musi naprawdę zatrzymać Blocky.
          # `FAKE_STATE_INSPECT=fail` udaje, że inspect zawiódł mimo istniejącego kontenera.
          # `FAKE_STATE_INSPECT_AFTER_STOP=fail` udaje awarię inspect dopiero po próbie
          # zatrzymania — to okno między `docker stop` a drugim odczytem stanu.
          [ "$FAKE_STATE_INSPECT" = fail ] && exit 1
          if [ "$FAKE_STATE_INSPECT_AFTER_STOP" = fail ] && [ -f "$FAKE_STOP_ATTEMPTED" ]; then
            exit 1
          fi
          case "$4" in
            blocky-grafana)
              # Grafana ma własny stan: kontener celowo zatrzymany ma zostać zatrzymany.
              # `fail` udaje awarię demona, `counter_fail` — awarię od drugiego odpytania.
              [ "$FAKE_GRAFANA_STATE_INSPECT" = fail ] && exit 1
              if [ "$FAKE_GRAFANA_STATE_INSPECT" = counter_fail ]; then
                count=$(cat "$FAKE_GRAFANA_INSPECT_COUNT" 2>/dev/null || echo 0)
                count=$((count + 1))
                printf '%s\n' "$count" > "$FAKE_GRAFANA_INSPECT_COUNT"
                [ "$count" -le 1 ] || exit 1
              fi
              if [ -f "$FAKE_GRAFANA_STATE" ]; then cat "$FAKE_GRAFANA_STATE"; else printf '%s\n' "${FAKE_GRAFANA_RUNNING-true}"; fi
              exit 0 ;;
          esac
          # `first_fail`: pierwsze pytanie o stan blocky zawodzi, kolejne już nie. `docker inspect`
          # potrafi zwrócić błąd przy istniejącym kontenerze, a drugie pytanie (`container ls`)
          # stan wtedy potwierdza.
          if [ "$FAKE_STATE_INSPECT" = first_fail ]; then
            count=$(cat "$FAKE_STATE_INSPECT_COUNT" 2>/dev/null || echo 0)
            count=$((count + 1))
            printf '%s\n' "$count" > "$FAKE_STATE_INSPECT_COUNT"
            [ "$count" -gt 1 ] || exit 1
          fi
          # Stan trzymamy w pliku: `stopping` oznacza, że kontener jeszcze pracuje,
          # a kontener zatrzymany (`false`) dopiero po zakończeniu.
          if [ -f "$FAKE_STATE" ]; then
            state=$(cat "$FAKE_STATE")
            if [ "$state" = stopping ]; then
              # Kontener wciąż się zatrzymuje: .State.Running zostaje true, dopóki
              # proces nie wyjdzie. Po kilku odpytykach stan się ustabilizuje.
              count=$(cat "$FAKE_STOPPING_COUNT" 2>/dev/null || echo 0)
              count=$((count + 1))
              printf '%s\n' "$count" > "$FAKE_STOPPING_COUNT"
              if [ "$FAKE_STOP_STUCK" = yes ] || [ "$count" -lt 3 ]; then
                printf '%s\n' true
                exit 0
              fi
              printf '%s\n' false > "$FAKE_STATE"
            fi
            printf '%s\n' "$state"
            exit 0
          fi
          printf '%s\n' "${FAKE_BLOCKY_RUNNING-true}"
          exit 0 ;;
      esac
    fi
    [ -f "$FIXTURES/$2.exists" ] || exit 1
    case "$2" in
      blocky) printf '%s\n' "$FAKE_BLOCKY_JSON" | sed -e "s#@BASE@#$FAKE_BASE#g" ;;
      blocky-db) printf '%s\n' "$FAKE_DB_JSON" ;;
    esac
    exit 0
    ;;
  context)
    case "$2" in
      show) printf '%s\n' "${FAKE_CONTEXT-default}" ;;
      inspect) printf '%s\n' "${FAKE_ENDPOINT-unix:///var/run/docker.sock}" ;;
    esac
    exit 0 ;;
  container)
    # `docker container ls -a --filter name=... --format {{.Names}}`: lista kontenerów.
    # `empty` udaje brak kontenera, `fail` — awarię demona.
    # Format `{{.State}}` zwraca stan kontenera: FAKE_CONTAINER_STATE ma pierwszeństwo,
    # inaczej stan czytamy z pliku FAKE_STATE (tak jak `docker inspect`).
    [ "$FAKE_CONTAINER_LS" = fail ] && exit 1
    [ "$FAKE_CONTAINER_LS" = empty ] && exit 0
    case "$*" in
      *'{{.State}}'*)
        if [ -n "$FAKE_CONTAINER_STATE" ]; then
          printf '%s\n' "$FAKE_CONTAINER_STATE"
        elif [ -f "$FAKE_STATE" ]; then
          state=$(cat "$FAKE_STATE")
          if [ "$state" = false ]; then printf '%s\n' exited; else printf '%s\n' running; fi
        else
          printf '%s\n' "${FAKE_BLOCKY_RUNNING-true}" | sed -e 's/^true$/running/' -e 's/^false$/exited/'
        fi
        exit 0 ;;
    esac
    printf '%s\n' blocky
    exit 0 ;;
  run)
    case "$*" in
      *'id -u'*) printf '%s\n' "${FAKE_OWNER-472:0}"; exit 0 ;;
      *'blockysetup:leftovers'*) [ "$FAKE_LEFTOVERS" = yes ] && exit 1; exit 0 ;;
      *'blockysetup:rollback-swap'*)
        [ "$FAKE_ROLLBACK_FAIL" = yes ] && exit 1
        pause_marker="$FAKE_ROLLBACK_PAUSE"; pause_after="$FAKE_ROLLBACK_PAUSE_AFTER"; run_real "$@"
        exit $? ;;
      *'blockysetup:rollback-prepare'*) run_real "$@"; exit $? ;;
      *'blockysetup:cleanup'*)
        [ "$FAKE_CLEANUP_FAIL" = yes ] && exit 1
        run_real "$@"
        exit $? ;;
      *'blockysetup:size'*)
        printf '%s\n' "${FAKE_VOLUME_DB_SIZE:-$(wc -c < "$FAKE_DST/grafana.db" 2>/dev/null || echo 0)}"
        exit 0 ;;
      *'blockysetup:content'*)
        # Zawartość wolumenu: restore.sh prosi o jeden plik naraz (grafana.db albo
        # grafana.db-wal), a brak pliku zgłasza kodem 3. FAKE_CONTENT_DB zastępuje całą
        # bazę wolumenu, więc przy nim pliku WAL nie ma.
        last=''
        for arg in "$@"; do last=$arg; done
        case "$last" in
          *-wal)
            if [ -n "$FAKE_CONTENT_DB" ]; then exit 3; fi
            if [ -f "$FAKE_DST/grafana.db-wal" ]; then cat "$FAKE_DST/grafana.db-wal"; exit 0; fi
            exit 3 ;;
          *)
            if [ -n "$FAKE_CONTENT_DB" ]; then cat "$FAKE_CONTENT_DB" 2>/dev/null; exit 0; fi
            if [ -f "$FAKE_DST/grafana.db" ]; then cat "$FAKE_DST/grafana.db"; exit 0; fi
            exit 3 ;;
        esac
        exit 0 ;;
      *'blockysetup:swap'*) pause_marker="$FAKE_SWAP_PAUSE"; pause_after="$FAKE_SWAP_PAUSE_AFTER"; run_real "$@"; exit $? ;;
      *'blockysetup:state'*) pause_marker=''; pause_after=''; run_real "$@"; exit $? ;;
      *)
        if [ -n "$FAKE_VALIDATE_MARKER" ]; then : > "$FAKE_VALIDATE_MARKER"; fi
        if [ -n "$FAKE_VALIDATE_SLEEP" ]; then /bin/sleep "$FAKE_VALIDATE_SLEEP"; fi
        [ "$FAKE_VALIDATE" = ok ] && exit 0 || exit 1 ;;
    esac
    ;;
  start)
    [ "$FAKE_GRAFANA_START" = fail ] && [ "$2" = blocky-grafana ] && exit 1
    [ "$FAKE_BLOCKY_START" = fail ] && [ "$2" = blocky ] && exit 1
    if [ "$2" = blocky ]; then
      printf 'true\n' > "$FAKE_STATE"
      # Stan config.yml w chwili startu: test sprawdza, czy wycofanie pary wyprzedziło
      # start Blocky (proces ma czytać pliki, które wróciły na dysk).
      [ -n "$FAKE_CONFIG_AT_START" ] && cp "$FAKE_BASE/config.yml" "$FAKE_CONFIG_AT_START" 2>/dev/null
    fi
    [ "$2" = blocky-grafana ] && printf 'true\n' > "$FAKE_GRAFANA_STATE"
    exit 0 ;;
  stop)
    case "$2" in
      blocky)
        # Próba zatrzymania zostawia ślad: atrapa może potem udawać awarię `inspect`.
        touch "$FAKE_STOP_ATTEMPTED" 2>/dev/null
        [ "$FAKE_STOP_FAIL" = yes ] && exit 1
        # Kontener leży, a klient zwraca błąd: tak wygląda zgubiony klient dockera.
        [ "$FAKE_STOP_FAIL_AFTER_STOP" = yes ] && { printf 'false\n' > "$FAKE_STATE"; exit 1; }
        [ "$FAKE_STOP_NOOP" = yes ] && exit 0
        # `stopping`: kontener jeszcze działa, dopóki proces nie wyjdzie.
        if [ "$FAKE_STOP_STOPPING" = yes ]; then printf 'stopping\n' > "$FAKE_STATE"; exit 0; fi
        printf 'false\n' > "$FAKE_STATE"
        # Pauza w trakcie zatrzymywania: test zdąży przerwać skrypt, zanim klient wróci.
        [ -n "$FAKE_STOP_SLEEP" ] && /bin/sleep "$FAKE_STOP_SLEEP"
        exit 0 ;;
      blocky-grafana)
        [ "$FAKE_GRAFANA_STOP_FAIL" = yes ] && exit 1
        # Po podmianie stop zawodzi i kontener zostaje w stanie „running”: powrót do
        # .restore-old nie może przenosić plików bez potwierdzonego zatrzymania.
        if [ "$FAKE_GRAFANA_STOP_FAIL_AFTER_SWAP" = yes ] && [ -e "$FAKE_DST/.restore-commit" ]; then
          printf 'true\n' > "$FAKE_GRAFANA_STATE"
          exit 1
        fi
        printf 'false\n' > "$FAKE_GRAFANA_STATE"
        exit 0 ;;
    esac
    exit 0 ;;
  ps)
    [ "$FAKE_PS_FAIL" = yes ] && exit 1
    # Kontenery korzystające z wolumenu: atrapa zwraca listę z FAKE_VOLUME_USERS.
    # FAKE_VOLUME_BUSY_AFTER_SWAP: wolumen jest zajęty dopiero od rozpoczęcia podmiany —
    # przed podmianą skrypt ma prawo go zająć.
    if [ "$FAKE_VOLUME_BUSY_AFTER_SWAP" = yes ] && [ ! -e "$FAKE_DST/.restore-tmp" ]; then
      exit 0
    fi
    printf '%s\n' "${FAKE_VOLUME_USERS-}" | sed '/^$/d'
    exit 0 ;;
  restart)
    [ "$2" = blocky ] && printf 'true\n' > "$FAKE_STATE"
    exit 0 ;;
  exec)
    # Atrupa odtwarza polecenie kontenera. Hasło czytane `read -r MYSQL_PWD` ma dotrzeć
    # do bazy dosłownie, więc odczyt wykonujemy tak samo, jak zrobiłby to kontener
    # (z IFS= albo bez), a do logu zapisujemy wartość zmiennej, nie surowe bajty.
    case "$*" in
      *'read -r MYSQL_PWD'*)
        case "$*" in
          *'IFS= read -r MYSQL_PWD'*) IFS= read -r MYSQL_PWD ;;
          *) read -r MYSQL_PWD ;;
        esac
        printf '%s\n' "$MYSQL_PWD" >> "$FAKE_STDIN_LOG" 2>/dev/null
        # Resztę wejścia (zrzut) trzeba dobrać, żeby pisanie po drugiej stronie
        # nie dostało SIGPIPE.
        cat >/dev/null 2>&1 || true
        ;;
      *)
        cat >> "$FAKE_STDIN_LOG" 2>/dev/null
        ;;
    esac
    case "$*" in
      *'test -n'*) [ "$FAKE_ROOT_PASSWORD" = yes ] && exit 0 || exit 1 ;;
      *healthcheck*) [ "$FAKE_HEALTHCHECK" = ok ] && exit 0 || exit 1 ;;
      *mariadb-dump*)
        case "$FAKE_SAFETY_DUMP" in
          ok)
            printf '%s\n' '-- MariaDB dump 10.11.6' 'CREATE TABLE `log_entries` (`id` int);' \
              '-- Dump completed on 2026-12-10 12:00:00'
            exit 0 ;;
          truncated) printf '%s\n' '-- MariaDB dump 10.11.6' 'CREATE TABLE `log_ent'; exit 0 ;;
        esac
        exit 1 ;;
      *skip-column-names*) [ "$FAKE_VERIFY" = ok ] || exit 1; echo "${FAKE_TABLES:-3}"; exit 0 ;;
      *'DROP DATABASE'*) [ "$FAKE_SCHEMA_DROP" = ok ] && exit 0 || exit 1 ;;
      *information_schema.schemata*)
        # Stan schematu blocky po nieudanym DROP: `present` — schemat stoi, `gone` — zniknął,
        # `fail` — nie da się sprawdzić.
        case "$FAKE_SCHEMA_STATE" in
          gone) printf '0\n'; exit 0 ;;
          present) printf '1\n'; exit 0 ;;
          fail) printf '%s\n' 'ERROR 1045 (28000): Access denied' >&2; exit 1 ;;
          garbage) printf '%s\n' 'nie-liczba'; exit 0 ;;
          *) printf '1\n'; exit 0 ;;
        esac ;;
      *'CREATE DATABASE'*) [ "$FAKE_SCHEMA_CREATE" = ok ] && exit 0 || exit 1 ;;
      *information_schema*log_entries*)
        # Zapytanie o żywą tabelę: atrapa odtwarza zachowanie serwera, a nie zwraca
        # gotowej liczby dla każdej komendy ze słowem log_entries.
        case "${FAKE_LIVE_LOG_ENTRIES}" in
          fail) printf '%s\n' 'ERROR 1146 (42S02): Table does not exist' >&2; exit 1 ;;
          garbage) printf '%s\n' 'nie-liczba'; exit 0 ;;
          *)
            # Backtick w SQL to cudzysłów identyfikatora: `blocky` nie jest kolumną
            # information_schema.tables, więc takie zapytanie kończy się błędem.
            case "$*" in
              *'`'*) printf '%s\n' 'ERROR 1054 (42S22): Unknown column in where clause' >&2; exit 1 ;;
            esac
            # Zapytanie z znacznikiem „po odtworzeniu” pyta o stan po imporcie.
            case "$*" in
              *'po odtworzeniu'*)
                printf '%s\n' "${FAKE_LOG_ENTRIES_AFTER-${FAKE_LIVE_LOG_ENTRIES:-0}}"
                exit 0 ;;
            esac
            printf '%s\n' "${FAKE_LIVE_LOG_ENTRIES:-0}"
            exit 0 ;;
        esac ;;
      *'read -r MYSQL_PWD'*'SELECT 1'*)
        # Hasło z pliku env (podane na standardowym wejściu): kontrola konta przed
        # importem, gdy hasło z kontenera już nie pasuje. Kontrola hasła w configu
        # (--user=blocky) zostaje przy haśle z kontenera.
        case "$*" in
          *'--user='*) [ "$FAKE_CREDENTIALS" = ok ] && exit 0 || exit 1 ;;
          *) [ "$FAKE_FILE_CREDENTIALS" = fail ] && exit 1; exit 0 ;;
        esac ;;
      *'SELECT 1'*) [ "$FAKE_CREDENTIALS" = ok ] && exit 0 || exit 1 ;;
      *) [ "$FAKE_RESTORE" = ok ] && exit 0 || exit 1 ;;
    esac
    ;;
esac
exit 0
"""

# Wstrzyknięcie porażki: phase1 psuje przenoszenie starych danych do .restore-old,
# phase2 psuje przenoszenie nowych danych z .restore-tmp. Powroty z .restore-old nietknięte.
MV = r"""#!/bin/sh
case "$1" in
  *restore-tmp*) [ "$FAKE_SWAP_FAIL" = phase2 ] && exit 1 ;;
esac
case "$2" in
  *restore-old*) [ "$FAKE_SWAP_FAIL" = phase1 ] && exit 1 ;;
esac
exec /bin/mv "$@"
"""

CHOWN = r"""#!/bin/sh
printf 'chown %s\n' "$*" >> "$FAKE_CHOWN_LOG"
exit 0
"""

CURL = """#!/bin/sh
case "$FAKE_GRAFANA_HEALTH" in
  ok) exit 0 ;;
  pause)
    # Pauza w oknie `wait_grafana`: test przerywa skrypt, gdy Grafana już wstała na
    # odtworzonych danych, ale weryfikacja treści jeszcze nie nastąpiła.
    touch "$FAKE_PAUSE_MARKER"
    /bin/sleep "$FAKE_SWAP_PAUSE_SECONDS"
    exit 0 ;;
  fail) exit 1 ;;
  old-only)
    # Zdrowa tylko na poprzednich danych: dopóki w wolumenie leży .restore-old, na miejscu
    # jest odtworzona zawartość i Grafana nie wstaje. wait_grafana próbuje 60 razy, więc
    # liczy się stan wolumenu, a nie pojedyncze zapytanie.
    [ -e "$FAKE_DST/.restore-old" ] && exit 1
    exit 0 ;;
esac
exit 1
"""

SLEEP = """#!/bin/sh
exit 0
"""

# flock(1) nie istnieje na macOS: atrapa pozwala sprawdzić, że skrypt bierze blokadę.
FLOCK = """#!/bin/sh
[ "$FAKE_LOCK" = busy ] && exit 1
exit 0
"""

GUARD = "[[ $EUID -eq 0 ]] || { echo 'Uruchom jako root.' >&2; exit 1; }"

# `cp`, które ucina kopię i kończy się sukcesem (przerwane kopiowanie migawki).
CP_TRUNCATE = """#!/bin/sh
head -c 4 "$2" > "$3"
exit 0
"""

# `cp`, które ucina tylko migawkę mariadb.env; konfigurację kopiuje w całości.
CP_TRUNCATE_ENV = """#!/bin/sh
case "$3" in
  *mariadb.env.pre-restore-*) head -c 4 "$2" > "$3" ;;
  *) exec /bin/cp "$@" ;;
esac
exit 0
"""


# Pomiar szczytu pamięci procesów pomocniczych: baza Grafany nie może trafić do RAM-u.
RSS_PROBE = r"""
import resource
import subprocess
import sys

result = subprocess.run(sys.argv[1:], capture_output=True, text=True)
sys.stderr.write(result.stderr)
print(result.returncode)
print(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
"""


class RestoreTests(unittest.TestCase):
    """restore.sh: kontrola wstępna, wycofanie konfiguracji, zrzut bezpieczeństwa i podmiana wolumenu."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.base = self.folder / 'opt-blocky'
        self.base.mkdir()
        (self.base / 'monitoring').mkdir()
        (self.base / 'config.yml').write_text(LIVE_CONFIG)
        # python3 z testów ma PyYAML i sqlite3: kontrola pochodzenia kopii, portów i integralności.
        wrapper = self.folder / 'python3'
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        wrapper.chmod(0o755)
        self.backup = self.folder / 'backup'
        self.backup.mkdir()
        # Atrapa wolumenu Grafany: żywe dane, które podmiana ma zastąpić.
        self.volume = self.folder / 'volume'
        (self.volume / 'plugins').mkdir(parents=True)
        (self.volume / 'grafana.db').write_text('żywa baza\n')
        (self.volume / 'plugins' / 'live.txt').write_text('żywa wtyczka\n')
        (self.volume / 'plugins' / 'nazwa ze spacją.txt').write_text('żywy plik ze spacją\n')
        self.live_state = self.snapshot(self.volume)
        self.backup_state = None
        self.bin = self.folder / 'bin'
        self.bin.mkdir()
        for name, body in (('docker', DOCKER), ('curl', CURL), ('sleep', SLEEP), ('flock', FLOCK),
                           ('mv', MV), ('chown', CHOWN)):
            path = self.bin / name if name in ('mv', 'chown') else self.folder / name
            path.write_text(body)
            path.chmod(0o755)
        # restore.sh sprawdza zegar hosta przed pierwszą zmianą; atrapa potwierdza wywołanie.
        (self.folder / 'scripts').mkdir()
        stub = self.folder / 'scripts' / 'time-sync.sh'
        stub.write_text('#!/bin/sh\necho "time-sync" >> "$LOG"\nexit 0\n')
        stub.chmod(0o755)

    def snapshot(self, root):
        state = {}
        for path in sorted(root.rglob('*')):
            state[str(path.relative_to(root))] = path.read_bytes() if path.is_file() else '<katalog>'
        return state

    def prepare(self, fixtures=(), **fakes):
        """Przygotowuje kopię restore.sh i środowisko testu (bez uruchamiania)."""
        script = (ROOT / 'restore.sh').read_text()
        self.assertIn(GUARD, script)
        script = script.replace(GUARD, '# root guard usunięty w kopii testowej')
        self.assertIn('base=/opt/blocky', script)
        script = script.replace('base=/opt/blocky', f'base={self.base}')
        self.assertIn('safety_root=/opt/blocky-backups', script)
        script = script.replace('safety_root=/opt/blocky-backups', f'safety_root={self.folder / "blocky-backups"}')
        self.assertIn('/run/blockysetup-update.lock', script)
        script = script.replace('/run/blockysetup-update.lock', str(self.folder / 'update.lock'))
        patched = self.folder / 'restore-test.sh'
        patched.write_text(script)
        for name in fixtures:
            (self.folder / f'{name}.exists').write_text('')
        env = dict(os.environ, PATH=f'{self.folder}:{os.environ["PATH"]}',
                   DOCKER_HOST='', DOCKER_CONTEXT='',
                   LOG=str(self.folder / 'calls.log'), FIXTURES=str(self.folder),
                   FAKE_TMP=str(self.folder), FAKE_BIN=str(self.bin),
                   FAKE_DST=str(self.volume), FAKE_SRC=str(self.backup / 'blocky-grafana-data'),
                   FAKE_CHOWN_LOG=str(self.folder / 'chown.log'),
                   FAKE_VALIDATE='ok', FAKE_ROOT_PASSWORD='yes', FAKE_RESTORE='ok',
                   FAKE_CREDENTIALS='ok', FAKE_SAFETY_DUMP='ok', FAKE_VERIFY='ok',
                   FAKE_TABLES='3', FAKE_HEALTHCHECK='ok', FAKE_GRAFANA_HEALTH='ok',
                   FAKE_LEFTOVERS='no', FAKE_SWAP_FAIL='none', FAKE_ROLLBACK_FAIL='no',
                   FAKE_CLEANUP_FAIL='no', FAKE_BLOCKY_JSON=BLOCKY_JSON, FAKE_DB_JSON=DB_JSON,
                   FAKE_BLOCKY_RUNNING='true', FAKE_GRAFANA_START='ok', FAKE_VOLUME_DB_SIZE='',
                   FAKE_STATE_INSPECT='ok', FAKE_CONTAINER_LS='blocky',
                   FAKE_CONTAINER_STATE='', FAKE_ROLLBACK_PAUSE='',
                   FAKE_ROLLBACK_PAUSE_AFTER='', FAKE_STATE_INSPECT_AFTER_STOP='',
                   FAKE_STOP_ATTEMPTED=str(self.folder / 'stop-attempted'),
                   FAKE_FILE_CREDENTIALS='ok',
                   FAKE_CONTEXT='default', FAKE_ENDPOINT='unix:///var/run/docker.sock',
                   FAKE_SCHEMA_DROP='ok', FAKE_SCHEMA_CREATE='ok',
                   FAKE_STATE=str(self.folder / 'blocky.state'),
                   FAKE_GRAFANA_STATE=str(self.folder / 'grafana.state'),
                   FAKE_CONFIG_AT_START=str(self.folder / 'config-at-start.yml'),
                   FAKE_PAUSE_MARKER=str(self.folder / 'swap.paused'),
                   FAKE_SWAP_PAUSE='', FAKE_SWAP_PAUSE_AFTER='', FAKE_SWAP_PAUSE_SECONDS='30',
                   FAKE_VOLUME_USERS='', FAKE_STOP_FAIL_AFTER_STOP='', FAKE_STOP_SLEEP='',
                   FAKE_BLOCKY_START='ok', FAKE_GRAFANA_RUNNING='true',
                   FAKE_STDIN_LOG=str(self.folder / 'stdin.log'),
                   FAKE_STOPPING_COUNT=str(self.folder / 'stopping.count'),
                   FAKE_GRAFANA_INSPECT_COUNT=str(self.folder / 'grafana-inspect.count'),
                   FAKE_STATE_INSPECT_COUNT=str(self.folder / 'state-inspect.count'),
                   FAKE_BASE=str(self.base))
        env.update({key.upper(): value for key, value in fakes.items()})
        return patched, env

    def run_restore(self, *args, fixtures=(), **fakes):
        patched, env = self.prepare(fixtures=fixtures, **fakes)
        return subprocess.run(['bash', str(patched), *args], env=env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL)

    def log_text(self):
        log = self.folder / 'calls.log'
        return log.read_text() if log.exists() else ''

    def calls(self):
        return self.log_text().splitlines()

    def chown_calls(self):
        log = self.folder / 'chown.log'
        return log.read_text() if log.exists() else ''

    def imports(self):
        return [call for call in self.calls()
                if 'mariadb -u' in call and 'SELECT 1' not in call and 'mariadb-dump' not in call
                and 'DROP DATABASE' not in call and 'CREATE DATABASE blocky' not in call
                and 'information_schema' not in call]

    def mutations(self):
        return [call for call in self.calls()
                if call.startswith(('stop', 'start', 'restart')) or 'blockysetup:swap' in call
                or 'mariadb-dump' in call]

    def control_query_calls(self):
        """Wywołania z zapytaniem o żywą tabelę log_entries."""
        return [call for call in self.calls()
                if 'information_schema' in call and 'log_entries' in call]

    def without_pyyaml(self):
        """Podmienia python3 w PATH na interpreter bez PyYAML: oba helpery DSN
        (config_dsn_password i config_has_query_log) schodzą wtedy na skan tekstowy."""
        wrapper = self.folder / 'python3'
        wrapper.write_text(
            f'''#!{sys.executable}
import os
import sys
sys.modules['yaml'] = None
if sys.argv[1:2] == ["-"]:
    source = sys.stdin.read()
    sys.argv = ["-"] + sys.argv[2:]
    exec(compile(source, '<stdin>', 'exec'), {{'__name__': '__main__'}})
elif sys.argv[1:2] == ["-c"]:
    code = sys.argv[2]
    sys.argv = ["-c"] + sys.argv[3:]
    exec(compile(code, '<string>', 'exec'), {{'__name__': '__main__'}})
else:
    os.execv(sys.executable, [sys.executable] + sys.argv[1:])
''')
        wrapper.chmod(0o755)

    def write_config_backup(self, text=BACKUP_CONFIG, env=None, cache_volume='blocky_cache'):
        (self.backup / 'config').mkdir(exist_ok=True)
        (self.backup / 'config' / 'config.yml').write_text(text)
        # `containers.json` i `plan.json` z update.py: restore.sh sprawdza po nich, czy kopia
        # pochodzi z tej instalacji.
        (self.backup / 'containers.json').write_text(json.dumps({
            'blocky': {'HostConfig': {'NetworkMode': 'host'},
                       'Mounts': [{'Type': 'bind', 'Source': str(self.base / 'config.yml'),
                                   'Destination': '/app/config.yml'},
                                  {'Type': 'volume', 'Name': cache_volume,
                                   'Destination': '/app/cache'}]},
            'blocky-db': {'Mounts': [{'Type': 'volume', 'Name': 'blocky_db_data',
                                      'Destination': '/var/lib/mysql'}]}}))
        (self.backup / 'plan.json').write_text(json.dumps(
            {'blocky': 'ghcr.io/0xerr0r/blocky:v0.38.0'}))
        if env is not None:
            monitoring = self.backup / 'config' / 'monitoring'
            monitoring.mkdir(exist_ok=True)
            (monitoring / 'mariadb.env').write_text(env)

    def write_grafana_backup(self, scope=None, with_data=False, datasource_table='data_source'):
        data = self.backup / 'blocky-grafana-data'
        (data / 'plugins').mkdir(parents=True, exist_ok=True)
        # Prawdziwa baza SQLite: restore.sh sprawdza jej integralność przed podmianą wolumenu.
        with sqlite3.connect(data / 'grafana.db') as connection:
            connection.execute('CREATE TABLE user (id INTEGER PRIMARY KEY)')
            if with_data:
                # Dashboardy i datasourcy: ich wiersze odróżniają bazę odtworzoną od świeżej.
                # Starsze kopie Grafany trzymają datasourcy w tabeli `datasource`.
                connection.execute('CREATE TABLE dashboard (id INTEGER PRIMARY KEY)')
                connection.execute(f'CREATE TABLE {datasource_table} (id INTEGER PRIMARY KEY)')
                connection.execute('INSERT INTO dashboard VALUES (1)')
                connection.execute(f'INSERT INTO {datasource_table} VALUES (1)')
        if scope is not None:
            (self.backup / 'blocky-grafana-data.scope').write_text(scope)
        (data / 'plugins' / 'backup.txt').write_text('wtyczka z kopii\n')
        (data / 'plugins' / 'nazwa ze spacją.txt').write_text('plik ze spacją z kopii\n')
        (data / '.hidden').write_text('ukryty plik z kopii\n')
        self.backup_state = self.snapshot(data)

    @unittest.skipIf(os.geteuid() == 0, 'Test wymaga nieuprzywilejowanego użytkownika')
    def test_original_script_refuses_to_run_without_root(self):
        result = subprocess.run(['bash', str(ROOT / 'restore.sh'), '--backup', str(self.backup), '--config'],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Uruchom jako root', result.stderr)

    def test_database_restore_requires_confirmation(self):
        result = self.run_restore('--backup', str(self.backup), '--database')
        self.assertEqual(result.returncode, 1)
        self.assertIn('--yes', result.stderr)
        self.assertEqual(self.calls(), [])

    def test_grafana_restore_requires_confirmation(self):
        result = self.run_restore('--backup', str(self.backup), '--grafana')
        self.assertEqual(result.returncode, 1)
        self.assertIn('--yes', result.stderr)
        self.assertEqual(self.calls(), [])

    def test_missing_dump_is_reported_before_touching_containers(self):
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Brak lub pusty plik', result.stderr)
        self.assertEqual(self.mutations(), [])

    def test_missing_config_in_backup_is_reported(self):
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Brak pliku', result.stderr)

    def test_invalid_config_is_rolled_back(self):
        self.write_config_backup()
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',),
                                  fake_validate='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('przywrócono poprzednią konfigurację', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), 'ports: {dns: 53, http: 4000}\n')
        self.assertFalse(any(call.startswith('restart') for call in self.calls()))

    def test_config_that_does_not_start_is_rolled_back(self):
        self.write_config_backup()
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',),
                                  fake_healthcheck='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('przywrócono poprzednią', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), 'ports: {dns: 53, http: 4000}\n')
        self.assertEqual(len([call for call in self.calls() if call.startswith('restart')]), 2)

    def test_valid_config_is_restored_and_blocky_restarted(self):
        self.write_config_backup()
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), BACKUP_CONFIG)
        self.assertIn('restart blocky', self.calls())

    def test_a_running_blocky_is_restarted_when_the_first_state_read_fails(self):
        # `docker inspect` potrafi zawieść przy istniejącym kontenerze. Gdy zawiedzie tylko
        # pierwszy odczyt stanu, a wczesna bramka stan potwierdzi, odtworzona konfiguracja musi
        # trafić do działającego Blocky'ego: bez restartu skrypt zgłosiłby sukces, wypisał
        # fałszywe „był zatrzymany", a Blocky działałby dalej na starej konfiguracji.
        self.write_config_backup()
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',),
                                  fake_state_inspect='first_fail',
                                  fake_state_inspect_count=str(self.folder / 'state-inspect.count'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), BACKUP_CONFIG)
        self.assertIn('restart blocky', self.calls())
        self.assertNotIn('był zatrzymany', result.stderr)

    def test_remote_docker_is_refused(self):
        self.write_config_backup()
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',),
                                  docker_host='tcp://10.0.0.5:2375')
        self.assertEqual(result.returncode, 1)
        self.assertIn('lokalny Docker', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)

        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',),
                                  fake_endpoint='tcp://10.0.0.5:2375')
        self.assertEqual(result.returncode, 1)
        self.assertIn('/var/run/docker.sock', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)

    def test_backup_without_provenance_is_refused(self):
        (self.backup / 'config').mkdir()
        (self.backup / 'config' / 'config.yml').write_text(BACKUP_CONFIG)
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie wygląda na kopię tej instalacji', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)

    def test_backup_with_another_cache_volume_is_refused(self):
        self.write_config_backup(cache_volume='other_cache')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('wolumen cache', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)

    def test_changed_ports_require_confirmation(self):
        self.write_config_backup(text='ports: {dns: 5353, http: 4000}\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('zmienia porty nasłuchu', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)

        result = self.run_restore('--backup', str(self.backup), '--config', '--yes',
                                  fixtures=('blocky',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), 'ports: {dns: 5353, http: 4000}\n')

    def test_stopped_blocky_is_not_started(self):
        self.write_config_backup()
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',),
                                  fake_blocky_running='false')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), BACKUP_CONFIG)
        self.assertIn('zostawiam go zatrzymanym', result.stderr)
        self.assertFalse(any(call.startswith(('restart', 'start')) for call in self.calls()))

    def test_mariadb_env_is_restored_with_the_configuration(self):
        self.write_config_backup(text=BACKUP_CONFIG + QUERY_LOG,
                                 env='MARIADB_PASSWORD=z-kopii\n')
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 0, result.stderr)
        restored = self.base / 'monitoring' / 'mariadb.env'
        self.assertEqual(restored.read_text(), 'MARIADB_PASSWORD=z-kopii\n')
        self.assertEqual(oct(restored.stat().st_mode & 0o777), '0o600')
        previous = list((self.base / 'monitoring').glob('mariadb.env.pre-restore-*'))
        self.assertEqual([item.read_text() for item in previous], ['MARIADB_PASSWORD=obecne\n'])

    def test_restored_password_that_the_database_rejects_is_reported(self):
        self.write_config_backup(text=BACKUP_CONFIG + QUERY_LOG,
                                 env='MARIADB_PASSWORD=z-kopii\n')
        result = self.run_restore('--backup', str(self.backup), '--config',
                                  fixtures=('blocky', 'blocky-db'), fake_credentials='fail')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('nie działa w działającej bazie', result.stderr)

    def test_query_log_without_env_in_the_backup_is_refused(self):
        self.write_config_backup(text=BACKUP_CONFIG + 'queryLog: {type: mysql}\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie zawiera config/monitoring/mariadb.env', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)

    def test_owner_dump_scope_warns_about_missing_routines(self):
        (self.backup / 'mariadb.sql').write_text(
            dump_text('INSERT INTO log_entries VALUES (1);\n'))
        (self.backup / 'mariadb.sql.scope').write_text('blocky-only-no-routines\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        # Zrzut właściciela nie ma procedur ani zdarzeń, ale wyzwalacze zachowuje
        # (mariadb-dump dołącza je domyślnie).
        self.assertIn('bez procedur i zdarzeń, ale z wyzwalaczami', result.stderr)
        self.assertNotIn('bez procedur, zdarzeń i wyzwalaczy', result.stderr)

    def test_schema_is_dropped_before_the_import(self):
        (self.backup / 'mariadb.sql').write_text(
            dump_text('INSERT INTO log_entries VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.log_text()
        import_line = self.imports()[0]
        self.assertLess(log.index('DROP DATABASE IF EXISTS blocky'), log.index(import_line))
        # Zrzut właściciela nie zawiera CREATE DATABASE: pusty schemat zakładamy sami.
        self.assertLess(log.index('CREATE DATABASE blocky'), log.index(import_line))

    def test_incomplete_grafana_marker_is_refused(self):
        self.write_grafana_backup(scope='incomplete\n')
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('niekompletna', result.stderr)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_corrupt_grafana_database_in_the_backup_is_refused(self):
        self.write_grafana_backup()
        (self.backup / 'blocky-grafana-data' / 'grafana.db').write_text('ucięta baza\n')
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('uszkodzona albo ucięta', result.stderr)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_grafana_start_failure_rolls_back_to_the_live_volume(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_grafana_start='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie wystartował na odtworzonych danych', result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_fresh_grafana_database_after_restore_rolls_back(self):
        # Grafana odpowiada, ale ze świeżą bazą: .restore-old jest jedyną kopią danych.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_volume_db_size='1')
        self.assertEqual(result.returncode, 1)
        self.assertIn('ze świeżą bazą', result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_time_is_checked_before_any_service_is_touched(self):
        # Kontrola wstępna wolno czyta stan (inspect, próba hasła), ale zegar musi być
        # sprawdzony przed pierwszą zmianą: zatrzymaniem usług, zrzutem albo podmianą.
        self.write_config_backup()
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertIn('time-sync', calls)
        first_mutation = next((index for index, call in enumerate(calls) if call in self.mutations()),
                              len(calls))
        self.assertLess(calls.index('time-sync'), first_mutation)

    def test_all_refuses_before_touching_the_configuration_when_the_dump_is_missing(self):
        self.write_config_backup()
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db', 'blocky-grafana'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Brak lub pusty plik', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), 'ports: {dns: 53, http: 4000}\n')
        self.assertEqual(self.mutations(), [])

    def test_all_refuses_before_touching_the_configuration_when_grafana_data_is_missing(self):
        self.write_config_backup()
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db', 'blocky-grafana'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Brak katalogu', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), 'ports: {dns: 53, http: 4000}\n')
        self.assertEqual(self.mutations(), [])

    def test_all_restores_configuration_database_and_grafana(self):
        self.write_config_backup()
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db', 'blocky-grafana'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), BACKUP_CONFIG)
        self.assertEqual(self.snapshot(self.volume), self.backup_state)
        self.assertIn('restart blocky', self.calls())
        self.assertEqual(len(self.imports()), 1)

    def test_garbage_dump_is_refused(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('<html>502 Bad Gateway</html>\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie wygląda na zrzut MariaDB', result.stderr)
        self.assertEqual(self.mutations(), [])

    def test_dump_without_completion_marker_is_refused(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie ma znacznika końca zrzutu', result.stderr)
        self.assertEqual(self.mutations(), [])

    def test_dump_without_completion_marker_can_be_forced_explicitly(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  '--allow-incomplete-dump', fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_root_made_dump_without_root_password_is_refused(self):
        # Zrzut --databases blocky zawiera CREATE DATABASE, którego właściciel schematu nie wykona.
        (self.backup / 'mariadb.sql').write_text(dump_text('CREATE DATABASE `blocky`;\nUSE `blocky`;\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_root_password='no')
        self.assertEqual(result.returncode, 1)
        self.assertIn('wymaga hasła root', result.stderr)
        self.assertEqual(self.imports(), [])

    def test_full_dump_without_root_password_is_refused(self):
        (self.backup / 'mariadb.sql').write_text(dump_text(
            'CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;\nUSE `mysql`;\n'
            'CREATE DATABASE `blocky`;\nUSE `blocky`;\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_root_password='no')
        self.assertEqual(result.returncode, 1)
        self.assertIn('obejmuje wszystkie bazy i wymaga hasła root', result.stderr)
        self.assertEqual(self.imports(), [])

    def test_broken_credentials_are_reported_before_blocky_is_stopped(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_credentials='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie loguje się hasłem z mariadb.env', result.stderr)
        self.assertEqual(self.mutations(), [])

    def test_single_database_dump_restores_as_owner(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('-- blocky only\nINSERT INTO log_entries VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_root_password='no')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertTrue(any('mariadb -u blocky blocky' in call for call in calls))
        self.assertIn('stop blocky', calls)
        self.assertIn('start blocky', calls)

    def test_blocky_only_marker_restores_schema_without_touching_grants(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('CREATE DATABASE `blocky`;\nUSE `blocky`;\n'))
        (self.backup / 'mariadb.sql.scope').write_text('blocky-only\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('uprawnień', result.stderr)
        restore_calls = [call for call in self.calls() if 'mariadb -u root' in call and 'SELECT 1' not in call]
        self.assertTrue(restore_calls)
        self.assertFalse(any('blocky blocky' in call for call in restore_calls))

    def test_blocky_only_dump_without_use_selects_the_database(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO log_entries VALUES (1);\n'))
        (self.backup / 'mariadb.sql.scope').write_text('blocky-only\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any('mariadb -u root blocky' in call for call in self.calls()))

    def test_legacy_full_dump_restores_everything_with_a_warning(self):
        (self.backup / 'mariadb.sql').write_text(dump_text(
            'CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;\nUSE `mysql`;\n'
            'CREATE DATABASE `blocky`;\nUSE `blocky`;\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('uprawnień', result.stderr)
        restore_calls = [call for call in self.calls() if 'mariadb -u root' in call and 'SELECT 1' not in call]
        self.assertTrue(restore_calls)
        self.assertFalse(any(call.endswith('blocky') for call in restore_calls))

    def test_root_made_single_schema_dump_without_marker_is_not_treated_as_full(self):
        # Bez znacznika zrzut --databases blocky ma CREATE DATABASE, ale nie obejmuje schematu mysql.
        (self.backup / 'mariadb.sql').write_text(dump_text('CREATE DATABASE `blocky`;\nUSE `blocky`;\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('uprawnień', result.stderr)
        self.assertIn('blocky-only', result.stdout)
        restore_calls = [call for call in self.calls() if 'mariadb -u root' in call and 'SELECT 1' not in call]
        self.assertTrue(restore_calls)
        self.assertFalse(any(call.endswith('blocky') for call in restore_calls))

    def test_safety_dump_is_written_before_the_import(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        text = self.log_text()
        self.assertLess(text.index('mariadb-dump'), text.index('mariadb -u root blocky'))
        dumps = sorted((self.folder / 'blocky-backups').glob('pre-restore-*/mariadb.sql'))
        self.assertEqual(len(dumps), 1)
        self.assertIn('-- Dump completed on', dumps[0].read_text())
        self.assertEqual(dumps[0].parent.joinpath('mariadb.sql.scope').read_text(), 'blocky-only\n')
        self.assertEqual(oct(dumps[0].parent.stat().st_mode & 0o777), '0o700')
        self.assertIn('Zrzut bezpieczeństwa', result.stdout)

    def test_full_scope_safety_dump_covers_every_database(self):
        (self.backup / 'mariadb.sql').write_text(dump_text(
            'CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;\nUSE `mysql`;\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('mariadb-dump -u root --all-databases', self.log_text())

    def test_failed_safety_dump_aborts_before_the_import_and_restarts_blocky(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_safety_dump='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Zrzut bezpieczeństwa bazy nie powiódł się', result.stderr)
        self.assertIn('start blocky', self.calls())
        self.assertEqual(self.imports(), [])
        dumps = sorted((self.folder / 'blocky-backups').glob('pre-restore-*/mariadb.sql.scope'))
        self.assertEqual([dump.read_text() for dump in dumps], ['incomplete\n'])

    def test_truncated_safety_dump_aborts_before_the_import(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_safety_dump='truncated')
        self.assertEqual(result.returncode, 1)
        self.assertIn('jest niekompletny', result.stderr)
        self.assertIn('start blocky', self.calls())
        self.assertEqual(self.imports(), [])

    def test_failed_import_keeps_blocky_stopped_and_points_at_the_safety_dump(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_restore='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie powiodło się', result.stderr)
        self.assertIn('Blocky pozostaje zatrzymany', result.stderr)
        self.assertIn('pre-restore-', result.stderr)
        self.assertNotIn('start blocky', self.calls())
        self.assertIn('stop blocky', self.calls())

    def test_failed_schema_drop_restarts_blocky_and_imports_nothing(self):
        # Bez własnej obsługi błędu `set -e` zakończyłby skrypt bez komunikatu.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_schema_drop='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Usunięcie schematu blocky przed importem nie powiodło się', result.stderr)
        self.assertIn('start blocky', self.calls())
        self.assertEqual(self.imports(), [])

    def test_failed_schema_recreation_keeps_blocky_stopped(self):
        # Schemat został usunięty, więc start Blocky na pustej bazie tylko utrudniłby powrót.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_schema_create='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie udało się utworzyć go ponownie', result.stderr)
        self.assertIn('Blocky pozostaje zatrzymany', result.stderr)
        self.assertIn('pre-restore-', result.stderr)
        self.assertNotIn('start blocky', self.calls())
        self.assertEqual(self.imports(), [])

    def test_broken_credentials_after_restore_are_reported(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_verify='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie loguje się hasłem z mariadb.env', result.stderr)
        # Import się skończył, więc baza nie jest w połowie: Blocky wraca, żeby DNS działał.
        self.assertIn('start blocky', self.calls())

    def test_empty_schema_after_restore_is_an_error(self):
        # Pusty schemat to nie sukces: import skończył się, ale baza jest pusta.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_tables='0')
        self.assertEqual(result.returncode, 1)
        self.assertIn('0 tabel', result.stderr)
        self.assertIn('--allow-empty-schema', result.stderr)

    def test_allow_empty_schema_permits_an_empty_schema(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  '--allow-empty-schema', fixtures=('blocky-db',),
                                  fake_tables='0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('0 tabel', result.stderr)
        self.assertIn('start blocky', self.calls())

    def test_dump_without_log_entries_is_refused_before_the_drop(self):
        # Żywa baza ma log_entries, a zrzut jej nie zawiera: po DROP historia zniknęłaby.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie zawiera tabeli log_entries', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])
        self.assertEqual(self.mutations(), [])

    def test_dump_with_log_entries_is_restored(self):
        (self.backup / 'mariadb.sql').write_text(
            dump_text('CREATE TABLE `log_entries` (`id` int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('DROP DATABASE', self.log_text())

    def test_failed_stop_aborts_before_the_database_is_touched(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_stop_fail='yes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się zatrzymać', result.stderr)
        self.assertNotIn('mariadb-dump', self.log_text())
        self.assertEqual(self.imports(), [])

    def test_stop_that_does_not_take_effect_aborts_before_the_database(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_stop_noop='yes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('wciąż działa', result.stderr)
        self.assertNotIn('mariadb-dump', self.log_text())
        self.assertEqual(self.imports(), [])

    def test_stopped_blocky_stays_stopped_after_the_database_restore(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_blocky_running='false')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('start blocky', self.calls())
        self.assertNotIn('stop blocky', self.calls())

    def test_password_check_after_restore_uses_the_restored_env(self):
        # Zrzut wszystkich baz przywraca tabele uprawnień: hasło z odtworzonego mariadb.env
        # musi być tym, którym logujemy się po imporcie.
        (self.backup / 'mariadb.sql').write_text(dump_text(
            'CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;\nUSE `mysql`;\n'))
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=z-pliku\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        stdin = (self.folder / 'stdin.log').read_text()
        self.assertIn('z-pliku', stdin)
        self.assertNotIn('MYSQL_PWD="$MARIADB_PASSWORD"', self.log_text())
        # Skrypt mówi, skąd wziął hasło.
        self.assertIn(f'hasło z pliku {self.base / "monitoring" / "mariadb.env"}', result.stdout)

    def test_all_databases_dump_warns_about_grafana_env(self):
        (self.backup / 'mariadb.sql').write_text(dump_text(
            'CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;\nUSE `mysql`;\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('grafana.env', result.stderr)
        self.assertIn('BlockyLogs', result.stderr)

    def test_safety_directory_contains_the_mariadb_env(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        safety = sorted((self.folder / 'blocky-backups').glob('pre-restore-*'))
        self.assertEqual(len(safety), 1)
        copied = safety[0] / 'mariadb.env'
        self.assertEqual(copied.read_text(), 'MARIADB_PASSWORD=obecne\n')
        self.assertEqual(oct(copied.stat().st_mode & 0o777), '0o600')
        self.assertIn('mariadb.env', result.stdout)

    def test_schema_empty_grafana_database_in_the_backup_is_refused(self):
        self.write_grafana_backup()
        (self.backup / 'blocky-grafana-data' / 'grafana.db').write_bytes(b'')
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie zawiera żadnej tabeli', result.stderr)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_grafana_database_without_the_user_table_is_refused(self):
        self.write_grafana_backup()
        with sqlite3.connect(self.backup / 'blocky-grafana-data' / 'grafana.db') as connection:
            connection.execute('DROP TABLE user')
            connection.execute('CREATE TABLE dashboard (id INTEGER PRIMARY KEY)')
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie zawiera tabeli user', result.stderr)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_compacted_grafana_database_does_not_roll_back(self):
        # Nowa Grafana potrafi skompaktować bazę: rozmiar mniejszy niż kopia, ale treść ta sama.
        self.write_grafana_backup(with_data=True)
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_volume_db_size='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.backup_state)
        self.assertNotIn('ze świeżą bazą', result.stderr)

    def test_grafana_with_an_empty_database_in_the_volume_rolls_back(self):
        # Wolumen ma świeżą bazę: tabele są, ale bez wierszy z kopii.
        self.write_grafana_backup(with_data=True)
        fresh = self.folder / 'fresh.db'
        with sqlite3.connect(fresh) as connection:
            connection.execute('CREATE TABLE dashboard (id INTEGER PRIMARY KEY)')
            connection.execute('CREATE TABLE data_source (id INTEGER PRIMARY KEY)')
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_content_db=str(fresh))
        self.assertEqual(result.returncode, 1)
        self.assertIn('ze świeżą bazą', result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_grafana_table_missing_in_the_volume_rolls_back(self):
        # Kopia ma dashboardy i datasourcy, a wolumen ma tylko dashboardy: porównanie
        # per tabela musi zauważyć brak tabeli data_source.
        self.write_grafana_backup(with_data=True)
        partial = self.folder / 'partial.db'
        with sqlite3.connect(partial) as connection:
            connection.execute('CREATE TABLE dashboard (id INTEGER PRIMARY KEY)')
            connection.execute('CREATE TABLE data_source (id INTEGER PRIMARY KEY)')
            connection.execute('INSERT INTO dashboard VALUES (1)')
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_content_db=str(partial))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie zawiera tabeli data_source z kopii', result.stderr)
        self.assertIn('ze świeżą bazą', result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_grafana_rows_only_in_the_backup_wal_are_counted(self):
        # Kopia to surowy `docker cp` katalogu Grafany: dane mogą być tylko w pliku WAL.
        # Bez policzenia WAL-a kopia wyglądałaby na bazę bez tabel i wierszy nie brakowałoby.
        data = self.backup / 'blocky-grafana-data'
        (data / 'plugins').mkdir(parents=True, exist_ok=True)
        source = self.folder / 'wal.db'
        connection = sqlite3.connect(source)
        try:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute('CREATE TABLE user (id INTEGER PRIMARY KEY)')
            connection.execute('CREATE TABLE dashboard (id INTEGER PRIMARY KEY)')
            connection.execute('CREATE TABLE data_source (id INTEGER PRIMARY KEY)')
            connection.execute('INSERT INTO dashboard VALUES (1)')
            connection.execute('INSERT INTO data_source VALUES (1)')
            connection.commit()
            # WAL zostaje w pliku, dopóki połączenie jest otwarte.
            shutil.copyfile(source, data / 'grafana.db')
            shutil.copyfile(str(source) + '-wal', data / 'grafana.db-wal')
        finally:
            connection.close()
        fresh = self.folder / 'fresh.db'
        with sqlite3.connect(fresh) as connection:
            connection.execute('CREATE TABLE dashboard (id INTEGER PRIMARY KEY)')
            connection.execute('CREATE TABLE data_source (id INTEGER PRIMARY KEY)')
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_content_db=str(fresh))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie zawiera tabeli dashboard z kopii', result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_grafana_database_is_not_loaded_into_memory(self):
        # T32: baza może być duża — wiersze liczymy na pliku, bez wczytania całej bazy
        # do pamięci. Szczyt pamięci procesów pomocniczych musi zostać poniżej rozmiaru
        # bazy (wcześniej baza trafiała do RAM-u w całości, razem z kopią w TMPDIR).
        data = self.backup / 'blocky-grafana-data'
        (data / 'plugins').mkdir(parents=True, exist_ok=True)
        database = data / 'grafana.db'
        connection = sqlite3.connect(database)
        try:
            connection.execute('CREATE TABLE user (id INTEGER PRIMARY KEY)')
            connection.execute('CREATE TABLE dashboard (id INTEGER PRIMARY KEY)')
            connection.execute('CREATE TABLE data_source (id INTEGER PRIMARY KEY)')
            connection.execute('INSERT INTO dashboard VALUES (1)')
            connection.execute('INSERT INTO data_source VALUES (1)')
            connection.execute('CREATE TABLE blob (id INTEGER PRIMARY KEY, data BLOB)')
            for index in range(48):
                connection.execute('INSERT INTO blob VALUES (?, zeroblob(1048576))', (index,))
            connection.commit()
        finally:
            connection.close()
        size = database.stat().st_size
        self.assertGreater(size, 32 * 1024 * 1024)
        volume_db = self.folder / 'volume-ok.db'
        with sqlite3.connect(volume_db) as connection:
            connection.execute('CREATE TABLE dashboard (id INTEGER PRIMARY KEY)')
            connection.execute('CREATE TABLE data_source (id INTEGER PRIMARY KEY)')
            connection.execute('INSERT INTO dashboard VALUES (1)')
            connection.execute('INSERT INTO data_source VALUES (1)')
        patched, env = self.prepare(fixtures=('blocky-grafana',), fake_content_db=str(volume_db))
        probe = subprocess.run([sys.executable, '-c', RSS_PROBE, 'bash', str(patched),
                                '--backup', str(self.backup), '--grafana', '--yes'],
                               env=env, capture_output=True, text=True)
        lines = probe.stdout.split()
        self.assertEqual(lines[0], '0', probe.stderr)
        peak = int(lines[1])
        if sys.platform != 'darwin':
            peak *= 1024  # Linux podaje kilobajty
        self.assertLess(peak, size, f'szczyt pamięci {peak} B przy bazie {size} B')

    def test_backup_is_refused_when_the_live_container_does_not_mount_the_config(self):
        self.write_config_backup()
        live = json.dumps([{
            'Config': {'Image': 'ghcr.io/0xerr0r/blocky:v0.38.0'},
            'HostConfig': {'NetworkMode': 'host'},
            'Mounts': [{'Type': 'volume', 'Name': 'blocky_cache',
                        'Destination': '/app/cache'}]}])
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',),
                                  fake_blocky_json=live)
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie wygląda na kopię tej instalacji', result.stderr)
        self.assertIn('nie montuje', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)

    def test_restored_config_is_readable_by_the_blocky_image(self):
        # Obraz Blocky działa jako UID 100: config 0600 wywala walidację i start.
        self.write_config_backup()
        (self.base / 'config.yml').chmod(0o600)
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(oct((self.base / 'config.yml').stat().st_mode & 0o777), '0o644')
        self.assertEqual(oct(self.base.stat().st_mode & 0o777), '0o700')

    @unittest.skipIf(os.geteuid() == 0, 'Test wymaga nieuprzywilejowanego użytkownika')
    def test_failed_rollback_is_reported_as_a_failure(self):
        # Nie da się zapisać configu ani przywrócić poprzedniego: skrypt musi to powiedzieć
        # i wskazać kopię, zamiast raportować sukces.
        self.write_config_backup()
        (self.base / 'config.yml').chmod(0o444)
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się', result.stderr)
        self.assertIn('config.yml.pre-restore-', result.stderr)
        self.assertNotIn('przywrócono poprzednią', result.stderr)

    def test_signal_rolls_back_the_configuration_and_the_password_file(self):
        # Sygwał w trakcie walidacji: para config.yml + mariadb.env musi wrócić razem.
        self.write_config_backup(text=BACKUP_CONFIG + QUERY_LOG,
                                 env='MARIADB_PASSWORD=z-kopii\n')
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        marker = self.folder / 'validate.marker'
        patched, env = self.prepare(fixtures=('blocky',), fake_validate_marker=str(marker),
                                    fake_validate_sleep='30')
        process = subprocess.Popen(['bash', str(patched), '--backup', str(self.backup), '--config'],
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
        deadline = time.time() + 30
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.exists(), 'restore.sh nie doszedł do walidacji')
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        try:
            _, err = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            self.fail('restore.sh nie zakończył się po sygnale')
        self.assertEqual(process.returncode, 130, err)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual((self.base / 'monitoring' / 'mariadb.env').read_text(),
                         'MARIADB_PASSWORD=obecne\n')

    def reset_grafana_environment(self):
        """Wracamy do stanu sprzed odtwarzania: świeży wolumen i pusty log wywołań."""
        for item in sorted(self.volume.rglob('*'), reverse=True):
            if item.is_file():
                item.unlink()
            else:
                item.rmdir()
        (self.volume / 'plugins').mkdir(parents=True, exist_ok=True)
        (self.volume / 'grafana.db').write_text('żywa baza\n')
        (self.volume / 'plugins' / 'live.txt').write_text('żywa wtyczka\n')
        (self.volume / 'plugins' / 'nazwa ze spacją.txt').write_text('żywy plik ze spacją\n')
        for name in ('calls.log', 'swap.paused'):
            (self.folder / name).unlink(missing_ok=True)
        self.live_state = self.snapshot(self.volume)

    def run_grafana_with_signal(self, marker=None, health_pause=False, rollback_pause=False,
                                 **extra):
        """Odtwarza Grafanę i przerywa skrypt w wybranej fazie podmiany wolumenu.

        $1: fragment linii skryptu podmiany, przed którą skrypt ma zaczekać;
        None oznacza pauzę po zakończeniu podmiany. `health_pause` zatrzymuje skrypt
        w oknie `wait_grafana`, gdy Grafana już wstała na odtworzonych danych.
        `rollback_pause` zatrzymuje skrypt w kroku 4 powrotu do .restore-old.
        """
        fakes = {'fake_swap_pause': marker or '', 'fake_swap_pause_seconds': '30'}
        if marker is None and not health_pause and not rollback_pause:
            fakes['fake_swap_pause_after'] = 'yes'
        if health_pause:
            fakes['fake_grafana_health'] = 'pause'
        if rollback_pause:
            # Krok 4 powrotu: pętla przywracająca stare pliki. Ten fragment jest
            # jednoznaczny dla skryptu powrotu (krok 3 używa innej ścieżki).
            fakes['fake_rollback_pause'] = 'for item in /dst/.restore-old/'
        fakes.update(extra)
        patched, env = self.prepare(fixtures=('blocky-grafana',), **fakes)
        process = subprocess.Popen(['bash', str(patched), '--backup', str(self.backup),
                                    '--grafana', '--yes'],
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
        deadline = time.time() + 30
        while not (self.folder / 'swap.paused').exists() and time.time() < deadline:
            time.sleep(0.05)
        if not (self.folder / 'swap.paused').exists():
            process.kill()
            process.communicate(timeout=30)
            self.fail('restore.sh nie doszedł do wybranej fazy podmiany')
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        try:
            _, err = process.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            process.kill()
            self.fail('restore.sh nie zakończył się po sygnale')
        return process.returncode, err

    def test_log_entries_defined_in_another_schema_is_refused_before_the_drop(self):
        # Definicja log_entries w obcym schemacie: po imporcie blocky.log_entries nie
        # istnieje, a historia DNS zniknęłaby.
        (self.backup / 'mariadb.sql').write_text(dump_text(
            'USE `inny_schemat`;\nCREATE TABLE `log_entries` (`id` int);\n'
            'USE `blocky`;\nCREATE TABLE `queries` (`id` int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 1)
        self.assertIn('schemacie inny_schemat', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])

    def test_log_entries_defined_in_the_blocky_schema_is_restored(self):
        # Ta sama definicja, ale po `USE blocky` — taka należy do odtwarzanego schematu.
        (self.backup / 'mariadb.sql').write_text(dump_text(
            'USE `blocky`;\nCREATE TABLE `log_entries` (`id` int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('DROP DATABASE', self.log_text())

    def test_backup_with_a_dsn_that_contradicts_the_env_file_is_refused_before_the_import(self):
        # Kopia, w której DSN niesie inne hasło niż mariadb.env: po odtworzeniu Blocky
        # dostałby DSN, który nic nie zapisuje. Odbieramy to przed importem bazy.
        self.write_config_backup(text=BACKUP_CONFIG + 'queryLog:\n  type: mysql\n'
                                 '  target: "blocky:inne-haslo@tcp(127.0.0.1:3307)/blocky"\n',
                                 env='MARIADB_PASSWORD=z-kopii\n')
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('niespójne hasła', result.stderr)
        self.assertEqual(self.imports(), [])

    def test_backup_with_a_consistent_dsn_is_restored(self):
        # Ta sama kopia, ale zgodna: DSN i mariadb.env niosą to samo hasło.
        text = BACKUP_CONFIG + 'queryLog:\n  type: mysql\n' \
                             '  target: "blocky:z-kopii@tcp(127.0.0.1:3307)/blocky"\n'
        self.write_config_backup(text=text, env='MARIADB_PASSWORD=z-kopii\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), text)

    def test_stop_that_fails_but_stops_blocky_brings_dns_back(self):
        # Klient `docker stop` zwrócił błąd, a kontener mimo to leży: skrypt musi uzgodnić
        # stan z demonem, inaczej DNS zostaje martwy.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_stop_fail_after_stop='yes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('zwrócił błąd, ale kontener blocky jest zatrzymany', result.stderr)
        self.assertIn('start blocky', self.calls())
        self.assertEqual((self.folder / 'blocky.state').read_text().strip(), 'true')
        self.assertEqual(self.imports(), [])

    def test_signal_during_the_stop_brings_blocky_back(self):
        # Sygnał w trakcie `docker stop`: skrypt musi pamiętać, że zamierzał zatrzymać
        # Blocky, bo inaczej DNS zostaje martwy.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        patched, env = self.prepare(fixtures=('blocky-db',), fake_stop_sleep='30')
        process = subprocess.Popen(['bash', str(patched), '--backup', str(self.backup),
                                    '--database', '--yes'],
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
        deadline = time.time() + 30
        state = self.folder / 'blocky.state'
        while time.time() < deadline:
            if state.exists() and state.read_text().strip() == 'false':
                break
            time.sleep(0.05)
        self.assertTrue(state.exists() and state.read_text().strip() == 'false',
                        'restore.sh nie zatrzymał kontenera blocky')
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        try:
            _, err = process.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            process.kill()
            self.fail('restore.sh nie zakończył się po sygnale')
        self.assertEqual(process.returncode, 130, err)
        self.assertIn('start blocky', self.calls())
        self.assertEqual(state.read_text().strip(), 'true')
        self.assertEqual(self.imports(), [])

    def test_failed_start_is_not_reported_as_a_working_dns(self):
        # Kontener nie wstał: komunikat nie może obiecywać, że DNS znów działa.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_safety_dump='fail',
                                  fake_blocky_start='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('DNS nie wrócił', result.stderr)
        self.assertNotIn('DNS znów działa', result.stderr)

    def test_rollback_of_the_pair_happens_before_blocky_is_started_again(self):
        # Wycofanie pary musi poprzedzać start Blocky: inaczej proces działa na DSN-ie
        # z odtwarzanej kopii, a na dysku leży stara para.
        self.write_config_backup(text=BACKUP_CONFIG + QUERY_LOG,
                                 env='MARIADB_PASSWORD=z-kopii\n')
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db', 'blocky-grafana'),
                                  fake_safety_dump='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('start blocky', self.calls())
        # W chwili startu Blocky na dysku była już stara para config.yml + mariadb.env.
        self.assertEqual((self.folder / 'config-at-start.yml').read_text(), LIVE_CONFIG)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual((self.base / 'monitoring' / 'mariadb.env').read_text(),
                         'MARIADB_PASSWORD=obecne\n')

    def test_grafana_hint_does_not_promise_the_datasource_password(self):
        # --grafana odtwarza bazę Grafany wraz z hasłem administratora, ale hasła
        # datasource nie zmienia: naprawa to grafana.env i nowy kontener Grafany.
        (self.backup / 'mariadb.sql').write_text(dump_text(
            'CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;\nUSE `mysql`;\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('grafana.env', result.stderr)
        self.assertIn('hasła datasource nie zmienia', result.stderr)
        self.assertIn('install.sh', result.stderr)

    def test_backup_with_the_older_datasource_table_is_checked_by_content(self):
        # Starsza kopia trzyma datasourcy w tabeli `datasource`: kontrola treści musi ją
        # objąć, inaczej zostaje sama kontrola rozmiaru.
        self.write_grafana_backup(with_data=True, datasource_table='datasource')
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_volume_db_size='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.backup_state)
        self.assertNotIn('ze świeżą bazą', result.stderr)

    def test_backup_without_the_content_tables_says_the_content_cannot_be_compared(self):
        # Kopia bez tabel dashboard/data_source: treści nie da się porównać i skrypt ma
        # powiedzieć to wprost, zamiast po cichu sprawdzać tylko rozmiar.
        data = self.backup / 'blocky-grafana-data'
        (data / 'plugins').mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(data / 'grafana.db') as connection:
            connection.execute('CREATE TABLE user (id INTEGER PRIMARY KEY)')
        (data / 'plugins' / 'backup.txt').write_text('wtyczka z kopii\n')
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Nie udało się porównać treści', result.stderr)

    def test_grafana_that_was_stopped_is_not_started_after_the_restore(self):
        # Kontener celowo zatrzymany ma zostać zatrzymany — także po odtworzeniu.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_grafana_running='false')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.backup_state)
        self.assertNotIn('start blocky-grafana', self.calls())
        self.assertIn('zostawiam go zatrzymanym', result.stderr)

    def test_signal_during_every_phase_of_the_grafana_swap(self):
        # Sygnał w każdej fazie podmiany: wolumen musi zostać spójny, a Grafana —
        # uruchomiona ponownie, o ile działała przed odtwarzaniem. Po zakończeniu podmiany
        # nowe dane leżą już na miejscu, ale nie przeszły weryfikacji, więc .restore-old
        # (jedyna kopia danych sprzed odtworzenia) musi zostać razem ze znacznikami.
        self.write_grafana_backup()
        phases = (
            # (fragment linii skryptu podmiany, oczekiwany stan wolumenu po uzgodnieniu)
            ('chown -R', 'live'),
            ('mv "$item" /dst/.restore-old/', 'live'),
            ('mv "$item" /dst/ || exit 11', 'live'),
            ('rm -f /dst/.restore-phase', 'unverified-phase'),
            (None, 'unverified'),
        )
        for marker, expected in phases:
            with self.subTest(phase=marker or 'po zakończeniu podmiany'):
                self.reset_grafana_environment()
                status, err = self.run_grafana_with_signal(marker)
                err_text = err.decode('utf-8', errors='replace')
                self.assertEqual(status, 130, err)
                leftovers = sorted(item.name for item in self.volume.iterdir()
                                   if item.name.startswith('.restore-'))
                if expected == 'live':
                    self.assertEqual(self.snapshot(self.volume), self.live_state)
                    self.assertEqual(leftovers, [])
                else:
                    # Nowe dane na miejscu, stare w całości w .restore-old, znaczniki zostają.
                    kept = dict(self.backup_state)
                    kept['.restore-old'] = '<katalog>'
                    for name, content in self.live_state.items():
                        kept[f'.restore-old/{name}'] = content
                    kept['.restore-commit'] = b'committed\n'
                    if expected == 'unverified-phase':
                        kept['.restore-phase'] = b'old-moved\n'
                    self.assertEqual(self.snapshot(self.volume), kept)
                    self.assertEqual(leftovers, sorted(name for name in kept
                                                       if name.startswith('.restore-')
                                                       and '/' not in name))
                    self.assertIn('nie zostały zweryfikowane', err_text)
                    self.assertIn('rm -rf /dst/.restore-old', err_text)
                self.assertIn('start blocky-grafana', self.calls())

    def test_failed_commit_marker_rolls_back_instead_of_mixing_data(self):
        # Błąd zapisu znacznika .restore-commit (np. pełny dysk) to porażka po zakończeniu
        # kroku 2: nowe dane leżą już na miejscu, więc wracać musi rollback-swap. Powrót
        # „rollback-prepare" włożyłby stare dane między nowe.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_swap_fail='phase3')
        self.assertEqual(result.returncode, 1)
        self.assertIn('przywrócono dane sprzed odtwarzania', result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.live_state)
        self.assertIn('start blocky-grafana', self.calls())

    def test_swap_writes_the_commit_marker_before_dropping_the_phase_marker(self):
        # Kolejność znaczników: .restore-phase znika dopiero po zapisie .restore-commit.
        # Gdyby zniknął pierwszy, przerwanie między liniami dałoby stan „old" z nowymi danymi
        # na miejscu, a powrót „rollback-prepare" wymieszałby stare dane z nowymi.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',))
        self.assertEqual(result.returncode, 0, result.stderr)
        text = self.log_text()
        swap = text[text.index('# blockysetup:swap'):text.index('# blockysetup:cleanup')]
        self.assertLess(swap.index("printf 'committed\\n' > /dst/.restore-commit || exit 11"),
                        swap.index('rm -f /dst/.restore-phase || exit 11'))

    def test_signal_with_a_busy_volume_still_exits_with_the_signal_code(self):
        # Uzgodnienie wolumenu kończy się błędem, gdy inny kontener trzyma wolumen. Nie może to
        # przerwać handlera pułapki: `set -e` zatrzymałoby go na pierwszym błędzie, więc
        # `exit 130` nigdy by nie zadziałał, a w `on_exit` uzgodnienie w ogóle by nie nastąpiło.
        self.write_grafana_backup()
        status, err = self.run_grafana_with_signal('chown -R', fake_volume_users='inny-kontener',
                                                   fake_volume_busy_after_swap='yes')
        err_text = err.decode('utf-8', errors='replace')
        self.assertEqual(status, 130, err_text)
        self.assertIn('nierozstrzygnięta', err_text)
        # Uzgodnienie się poddało, więc wolumen został tak, jak zastała go przerwana podmiana.
        self.assertTrue((self.volume / '.restore-tmp').is_dir())
        self.assertFalse((self.volume / '.restore-old').exists())

    def test_signal_while_grafana_is_starting_keeps_the_previous_data(self):
        # Grafana wstała już na odtworzonych danych, ale weryfikacja (zdrowie i treść) jeszcze
        # nie przeszła. Uzgodnienie nie może się poddać tylko dlatego, że kontener trzyma
        # wolumen: podmiana jest dokończona, więc nic w /dst nie ruszamy, a .restore-old
        # (jedyna kopia danych sprzed odtworzenia) musi zostać.
        self.write_grafana_backup()
        status, err = self.run_grafana_with_signal(None, health_pause=True)
        err_text = err.decode('utf-8', errors='replace')
        self.assertEqual(status, 130, err_text)
        kept = dict(self.backup_state)
        kept['.restore-old'] = '<katalog>'
        for name, content in self.live_state.items():
            kept[f'.restore-old/{name}'] = content
        kept['.restore-commit'] = b'committed\n'
        self.assertEqual(self.snapshot(self.volume), kept)
        self.assertIn('nie zostały zweryfikowane', err_text)
        self.assertIn('start blocky-grafana', self.calls())

    def test_incomplete_backup_is_refused(self):
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO log_entries VALUES (1);\n'))
        (self.backup / 'mariadb.sql.scope').write_text('incomplete\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('niekompletna', result.stderr)
        self.assertEqual(self.imports(), [])

    def test_backup_option_without_value_is_a_usage_error(self):
        result = self.run_restore('--backup')
        self.assertEqual(result.returncode, 2)
        self.assertIn('Użycie', result.stderr)
        self.assertEqual(self.calls(), [])

    def test_restore_refuses_to_run_while_another_update_holds_the_lock(self):
        self.write_config_backup()
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',),
                                  fake_lock='busy')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Inna aktualizacja', result.stderr)
        self.assertEqual(self.mutations(), [])

    def test_grafana_volume_name_comes_from_the_container(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',),
                                  fake_grafana_mount='volume blocky_grafana_custom')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('src=blocky_grafana_custom', self.log_text())
        self.assertEqual(self.snapshot(self.volume), self.backup_state)

    def test_bind_mounted_grafana_data_is_refused(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_grafana_mount='bind ')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie montuje wolumenu', result.stderr)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_missing_grafana_data_mount_is_refused(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_grafana_mount='')
        self.assertEqual(result.returncode, 1)
        self.assertIn('odczyt: brak', result.stderr)
        self.assertEqual(self.mutations(), [])

    def test_empty_grafana_backup_is_refused(self):
        (self.backup / 'blocky-grafana-data').mkdir()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('jest pusty', result.stderr)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_grafana_restore_refuses_when_the_image_owner_is_unknown(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_owner='unknown')
        self.assertEqual(result.returncode, 1)
        self.assertIn('właściciela plików', result.stderr)
        self.assertEqual(self.mutations(), [])

    def test_leftovers_from_an_interrupted_restore_are_never_deleted(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_leftovers='yes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('pozostałości przerwanego odtwarzania', result.stderr)
        self.assertIn('ls -la /dst/.restore-old', result.stderr)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_successful_swap_replaces_the_volume_and_cleans_up(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.backup_state)
        self.assertIn('Odtworzono dane Grafany', result.stdout)
        self.assertIn('blocky_grafana_data', result.stdout)

    def test_swap_fixes_ownership_before_touching_live_data(self):
        # Kopia z `docker cp` bez -a jest własnością roota: bez chown Grafana (UID 472) nie wstaje.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'chown -R 472:0 {self.volume}/.restore-tmp', self.chown_calls())
        text = self.log_text()
        swap = text[text.index('# blockysetup:swap'):text.index('# blockysetup:cleanup')]
        self.assertLess(swap.index('chown -R "$owner"'), swap.index('mkdir /dst/.restore-old'))
        self.assertNotIn('rm -rf', swap)

    def test_failed_prepare_keeps_the_live_volume(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_swap_fail='phase1')
        self.assertEqual(result.returncode, 1)
        self.assertIn('wolumen nie został zmieniony', result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.live_state)
        self.assertIn('start blocky-grafana', self.calls())

    def test_failed_swap_restores_the_live_volume(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_swap_fail='phase2')
        self.assertEqual(result.returncode, 1)
        self.assertIn('przywrócono dane sprzed odtwarzania', result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.live_state)
        self.assertIn('start blocky-grafana', self.calls())

    def test_grafana_health_failure_rolls_back_to_the_live_volume(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_grafana_health='old-only')
        self.assertEqual(result.returncode, 1)
        self.assertIn('przywrócono dane sprzed odtwarzania', result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.live_state)
        self.assertIn('start blocky-grafana', self.calls())

    def test_grafana_that_stays_down_after_the_rollback_is_reported(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_grafana_health='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('po powrocie do poprzednich danych też nie', result.stderr)
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_failed_rollback_reports_that_the_previous_data_survives(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_grafana_health='fail',
                                  fake_rollback_fail='yes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('.restore-old', result.stderr)
        self.assertIn('Grafana pozostaje zatrzymana', result.stderr)
        self.assertTrue((self.volume / '.restore-old').is_dir())
        # Grafana wystartowała raz — na odtworzonych danych; po nieudanym powrocie już nie.
        self.assertEqual([call for call in self.calls() if call == 'start blocky-grafana'],
                         ['start blocky-grafana'])

    def test_cleanup_failure_is_reported_without_claiming_data_loss(self):
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_cleanup_fail='yes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Odtworzono dane Grafany', result.stderr)
        self.assertIn('nie udało się usunąć .restore-old', result.stderr)
        self.assertTrue((self.volume / '.restore-old').is_dir())

    def test_dump_with_another_table_ending_in_log_entries_is_refused(self):
        # `log_entries_archive` to inna tabela: bramka po nazwie nie może jej przyjąć.
        (self.backup / 'mariadb.sql').write_text(
            dump_text('CREATE TABLE `log_entries_archive` (`id` int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie zawiera tabeli log_entries', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])
        self.assertEqual(self.mutations(), [])

    def test_dump_with_log_entries_without_backticks_is_restored(self):
        (self.backup / 'mariadb.sql').write_text(
            dump_text('CREATE TABLE IF NOT EXISTS log_entries (id int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('DROP DATABASE', self.log_text())

    def test_live_log_entries_query_uses_quoted_literals(self):
        # Zapytanie o żywą tabelę musi używać literałów tekstowych: backtick w SQL to
        # cudzysłów identyfikatora, a `blocky` nie jest kolumną information_schema.tables.
        (self.backup / 'mariadb.sql').write_text(
            dump_text('CREATE TABLE `log_entries` (`id` int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        queries = self.control_query_calls()
        # Dwa zapytania: kontrola żywej bazy przed importem i kontrola po odtworzeniu.
        self.assertEqual(len(queries), 2)
        live = [query for query in queries if 'po odtworzeniu' not in query]
        self.assertEqual(len(live), 1)
        self.assertIn("table_schema = 'blocky'", live[0])
        self.assertIn("table_name = 'log_entries'", live[0])
        self.assertNotIn('`', live[0])

    def test_failed_live_log_entries_query_aborts_before_the_drop(self):
        # Zapytanie, które się nie wykonało, nie może przejść jako "nie ma log_entries".
        (self.backup / 'mariadb.sql').write_text(
            dump_text('CREATE TABLE `log_entries` (`id` int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się sprawdzić tabeli log_entries', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])
        self.assertEqual(self.mutations(), [])

    def test_unparsable_live_log_entries_query_aborts_before_the_drop(self):
        # Wynik, którego nie da się odczytać jako liczby, też przerywa odtwarzanie.
        (self.backup / 'mariadb.sql').write_text(
            dump_text('CREATE TABLE `log_entries` (`id` int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='garbage')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie umiem odczytać', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])
        self.assertEqual(self.mutations(), [])

    def test_dump_with_log_entries_only_in_a_comment_is_refused(self):
        # Komentarz w zrzucie nie definiuje tabeli: bramka musi go odrzucić.
        (self.backup / 'mariadb.sql').write_text(dump_text(
            '-- MariaDB dump 10.11.6\n-- CREATE TABLE `log_entries` (\nINSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie zawiera tabeli log_entries', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])
        self.assertEqual(self.mutations(), [])

    def test_dump_with_only_inserts_into_log_entries_is_refused(self):
        # Same dane bez definicji tabeli nie wystarczą: po DROP zniknąłby schemat historii.
        (self.backup / 'mariadb.sql').write_text(dump_text(
            '-- MariaDB dump 10.11.6\nINSERT INTO `log_entries` VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie zawiera tabeli log_entries', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])
        self.assertEqual(self.mutations(), [])

    def test_allow_missing_log_entries_permits_a_dump_without_the_table(self):
        # Kopia sprzed włączenia queryLog nie ma tabeli log_entries: flaga omija bramkę.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  '--allow-missing-log-entries', fixtures=('blocky-db',),
                                  fake_live_log_entries='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--allow-missing-log-entries', result.stderr)
        self.assertIn('UWAGA', result.stderr)
        self.assertIn('DROP DATABASE', self.log_text())

    def test_help_lists_the_allow_missing_log_entries_flag(self):
        result = subprocess.run(['bash', str(ROOT / 'restore.sh'), '--help'],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--allow-missing-log-entries', result.stdout + result.stderr)

    def test_truncated_config_snapshot_is_refused_before_any_change(self):
        self.write_config_backup()
        (self.folder / 'cp').write_text(CP_TRUNCATE)
        (self.folder / 'cp').chmod(0o755)
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('kopii poprzedniej konfiguracji', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual(list(self.base.glob('config.yml.pre-restore-*')), [])
        self.assertEqual(self.mutations(), [])

    def test_unknown_blocky_state_aborts_before_the_database_is_touched(self):
        # `docker inspect` zawiódł, a kontener istnieje: nieznany stan to nie "kontener
        # zatrzymany", więc odtwarzanie nie może ruszyć DROP DATABASE na żywej bazie.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_state_inspect='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się ustalić stanu kontenera blocky', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])
        self.assertEqual(self.mutations(), [])

    def test_absent_blocky_container_lets_the_database_restore_proceed(self):
        # Kontenera blocky nie ma wcale: nikt nie odpowiada na DNS, więc odtwarzanie bazy
        # jest bezpieczne i nie ma czego zatrzymywać.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_state_inspect='fail',
                                  fake_container_ls='empty')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('stop blocky', self.calls())
        self.assertIn('DROP DATABASE', self.log_text())

    def test_failure_after_stopping_blocky_starts_blocky_again(self):
        # Katalog bezpieczeństwa nie powstaje, ale baza pozostaje nietknięta: DNS musi wrócić.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        (self.folder / 'blocky-backups').write_text('plik, a nie katalog\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('stop blocky', self.calls())
        self.assertIn('start blocky', self.calls())
        self.assertNotIn('DROP DATABASE', self.log_text())

    def test_failed_import_explains_how_to_start_blocky_again(self):
        # Od rozpoczęcia importu baza może być w połowie: Blocky zostaje zatrzymany, ale
        # operator musi dostać instrukcję, jak go uruchomić.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_restore='fail')
        self.assertEqual(result.returncode, 1)
        self.assertNotIn('start blocky', self.calls())
        self.assertIn('docker start blocky', result.stderr)

    def test_safety_root_is_private_even_when_it_already_exists(self):
        # Katalog bezpieczeństwa trzyma kopie haseł, więc musi być zamknięty także wtedy,
        # gdy istniał wcześniej.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        root = self.folder / 'blocky-backups'
        root.mkdir()
        root.chmod(0o755)
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(oct(root.stat().st_mode & 0o777), '0o700')

    def test_safety_copy_describes_the_live_database_in_all_mode(self):
        # W trybie --all plik env zostaje podmieniony na hasło z kopii, ale zrzut
        # bezpieczeństwa opisuje żywą bazę: kopia hasła musi pochodzić ze stanu sprzed
        # odtworzenia.
        self.write_config_backup(env='MARIADB_PASSWORD=z-kopii\n')
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db', 'blocky-grafana'))
        self.assertEqual(result.returncode, 0, result.stderr)
        safety = sorted((self.folder / 'blocky-backups').glob('pre-restore-*'))
        self.assertEqual(len(safety), 1)
        self.assertEqual((safety[0] / 'mariadb.env').read_text(), 'MARIADB_PASSWORD=obecne\n')
        self.assertEqual(oct((safety[0] / 'mariadb.env').stat().st_mode & 0o777), '0o600')

    def test_password_from_the_env_file_is_used_when_the_container_password_is_stale(self):
        # Po odtworzeniu wszystkich baz hasło z kontenera przestaje pasować (tabele
        # uprawnień wróciły do stanu z kopii): skrypt loguje się wtedy hasłem z pliku env,
        # który opisuje żywą bazę.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        (self.base / 'monitoring' / 'mariadb.env').write_text(
            'MARIADB_PASSWORD=obecne\nMARIADB_ROOT_PASSWORD=obecne-root\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_credentials='fail')
        self.assertEqual(result.returncode, 0, result.stderr)
        # Do bazy logujemy się jako root, więc skrypt bierze hasło root z pliku env.
        self.assertIn('obecne-root', (self.folder / 'stdin.log').read_text())

    def test_database_restore_reads_the_password_next_to_the_dump(self):
        # Kopia bezpieczeństwa trzyma hasło obok zrzutu: hasło z kopii opisuje bazę zapisaną
        # w zrzucie, więc kontrolę po odtworzeniu prowadzimy właśnie nim.
        (self.backup / 'mariadb.sql').write_text(dump_text(
            'CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;\nUSE `mysql`;\n'))
        (self.backup / 'mariadb.sql.scope').write_text('all-databases\n')
        (self.backup / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('obecne', (self.folder / 'stdin.log').read_text())
        self.assertIn(f'hasło z pliku {self.backup / "mariadb.env"}', result.stdout)

    def test_post_restore_check_uses_the_live_password_when_grants_are_not_restored(self):
        # Zrzut jednej bazy nie przywraca tabel uprawnień: hasło w bazie zostaje takie jak
        # przed odtworzeniem, więc kontrolę hasła prowadzimy hasłem żywej bazy.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'hasło z pliku {self.base / "monitoring" / "mariadb.env"}', result.stdout)

    def test_failed_import_in_all_rolls_back_the_configuration_pair(self):
        # Import bazy zawiódł: /opt/blocky ma trzymać parę opisującą bazę sprzed
        # odtworzenia (zrzut bezpieczeństwa), a nie parę z kopii.
        self.write_config_backup(text=BACKUP_CONFIG + QUERY_LOG,
                                 env='MARIADB_PASSWORD=z-kopii\n')
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db', 'blocky-grafana'),
                                  fake_restore='fail')
        self.assertEqual(result.returncode, 1)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual((self.base / 'monitoring' / 'mariadb.env').read_text(),
                         'MARIADB_PASSWORD=obecne\n')

    def test_safety_scope_describes_the_safety_dump(self):
        # Kopia właściciela (bez procedur) odtwarzana przez root: zrzut bezpieczeństwa ma
        # procedury, więc plik .scope nie może mówić, że ich nie ma.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO log_entries VALUES (1);\n'))
        (self.backup / 'mariadb.sql.scope').write_text('blocky-only-no-routines\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        scopes = sorted((self.folder / 'blocky-backups').glob('pre-restore-*/mariadb.sql.scope'))
        self.assertEqual([item.read_text() for item in scopes], ['blocky-only\n'])

    def test_safety_scope_of_an_owner_dump_has_no_routines(self):
        # Zrzut właściciela nie ma procedur ani zdarzeń: plik .scope musi to odzwierciedlać.
        # Wyzwalacze zrzut zachowuje (mariadb-dump dołącza je domyślnie), więc nazwa
        # zakresu mówi tylko o procedurach i zdarzeniach.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO log_entries VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_root_password='no')
        self.assertEqual(result.returncode, 0, result.stderr)
        scopes = sorted((self.folder / 'blocky-backups').glob('pre-restore-*/mariadb.sql.scope'))
        self.assertEqual([item.read_text() for item in scopes], ['blocky-only-no-routines\n'])

    def test_grant_hint_is_printed_only_when_the_dump_restores_the_grants(self):
        # Zrzut jednej bazy nie przywraca tabel uprawnień: komunikat o hasłach wracających
        # do stanu z kopii byłby wtedy fałszywy.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_verify='fail')
        self.assertEqual(result.returncode, 1)
        self.assertNotIn('Pełny zrzut przywraca też tabele uprawnień', result.stderr)
        self.assertIn('tabele uprawnień zostały bez zmian', result.stderr)

        (self.backup / 'mariadb.sql').write_text(dump_text(
            'CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;\nUSE `mysql`;\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_verify='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Pełny zrzut przywraca też tabele uprawnień', result.stderr)

    def test_blocky_is_not_left_running_with_a_dsn_that_does_not_match_the_database(self):
        # Zrzut jednej bazy nie przywraca tabel uprawnień, a hasło zmieniło się od chwili
        # kopii: DSN z kopii nie pasuje do żywej bazy, więc Blocky nie zostaje uruchomiony.
        self.write_config_backup(text=BACKUP_CONFIG + QUERY_LOG,
                                 env='MARIADB_PASSWORD=z-kopii\n')
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db', 'blocky-grafana'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Hasło w DSN (queryLog) nie pasuje do odtworzonej bazy', result.stderr)
        self.assertNotIn('start blocky', self.calls())
        self.assertIn('restart blocky', self.calls())

    def test_truncated_password_snapshot_is_refused_before_any_change(self):
        self.write_config_backup(text=BACKUP_CONFIG + QUERY_LOG,
                                 env='MARIADB_PASSWORD=z-kopii\n')
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        (self.folder / 'cp').write_text(CP_TRUNCATE_ENV)
        (self.folder / 'cp').chmod(0o755)
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('kopii poprzedniego mariadb.env', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual((self.base / 'monitoring' / 'mariadb.env').read_text(),
                         'MARIADB_PASSWORD=obecne\n')
        self.assertEqual(list(self.base.glob('config.yml.pre-restore-*')), [])
        self.assertEqual(list((self.base / 'monitoring').glob('mariadb.env.pre-restore-*')), [])
        self.assertEqual(self.mutations(), [])




    # ------------------------------------------------------------------
    # Runda 5: bramki fail-closed. Gdy nie da się potwierdzić stanu,
    # operacja się nie zaczyna (albo nie kończy sukcesem).
    # ------------------------------------------------------------------

    def path_without_python(self):
        """PATH bez Pythona: brak interpretera w ścieżce bazy musi być widoczny."""
        tools = self.folder / 'tools'
        tools.mkdir(exist_ok=True)
        wanted = ('awk', 'bash', 'cat', 'chmod', 'cmp', 'cp', 'date', 'dirname', 'grep',
                  'head', 'install', 'ln', 'ls', 'mkdir', 'sync', 'tar', 'tr', 'wc',
                  'r' + 'm', 'rmd' + 'ir', 'sle' + 'ep')
        for name in wanted:
            source = shutil.which(name)
            if source:
                (tools / name).symlink_to(source)
        # Atrapy Dockera, kurla, snu i blokady (oraz mv i chown dla skryptów podmiany).
        for name in ('docker', 'curl', 'flock'):
            (tools / name).symlink_to(self.folder / name)
        for name in ('mv', 'chown'):
            (tools / name).symlink_to(self.bin / name)
        return str(tools)

    def test_unknown_grafana_state_aborts_before_the_volume_is_touched(self):
        # R5-01: `docker inspect` zawiódł. Nieznany stan to nie "kontener zatrzymany" —
        # bez potwierdzenia zapis żywej Grafany trafiłby do usuwanego katalogu.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',),
                                  fake_grafana_state_inspect='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się ustalić stanu kontenera blocky-grafana', result.stderr)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_failed_rollback_does_not_start_grafana(self):
        # R5-03: powrót do .restore-old się nie udał, więc Grafana nie może wstać na
        # danych, których treści nie znamy. .restore-old zostaje jako jedyna kopia.
        self.write_grafana_backup()
        status, err = self.run_grafana_with_signal('mv "$item" /dst/ || exit 11',
                                                   fake_rollback_fail='yes')
        err_text = err.decode('utf-8', errors='replace')
        self.assertEqual(status, 130, err_text)
        self.assertIn('Nie udało się wycofać podmiany wolumenu Grafany', err_text)
        self.assertNotIn('start blocky-grafana', self.calls())

    def test_broken_docker_ps_blocks_the_grafana_swap(self):
        # R5-04: `docker ps` zawiódł, więc nie wiemy, kto trzyma wolumen — podmiana nie rusza.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_ps_fail='yes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('wolumen Grafany jest wolny', result.stderr)
        self.assertNotIn('blockysetup:swap', self.log_text())
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_unknown_grafana_state_blocks_the_grafana_swap(self):
        # R5-04: stan Grafany przestaje być znany w trakcie podmiany — wolumenu nie ruszamy.
        # Od rundy 6 stan czytamy też wcześniej (przed fazą konfiguracji), więc nieznany
        # stan wychodzi na jaw wcześniej: podmiana i tak nie może się odbyć.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',),
                                  fake_grafana_state_inspect='counter_fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się ustalić stanu kontenera blocky-grafana', result.stderr)
        self.assertNotIn('blockysetup:swap', self.log_text())
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_dump_with_log_entries_only_in_a_block_comment_is_refused(self):
        # R5-05: komentarz /* ... */ nie definiuje tabeli. Definicja w jego wnętrzu musi
        # być pominięta, inaczej bramka przepuszcza zrzut bez tabeli historii DNS.
        (self.backup / 'mariadb.sql').write_text(dump_text(
            '-- MariaDB dump 10.11.6\n/*\nCREATE TABLE `log_entries` (`id` int);\n*/\n'
            'INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie zawiera tabeli log_entries', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])
        self.assertEqual(self.mutations(), [])

    def test_log_entries_missing_after_the_import_is_reported(self):
        # R5-05: bramka widziała definicję w zrzucie, ale po imporcie tabeli nie ma —
        # historia DNS zniknęłaby bezgłośnie, więc odtworzenie musi się nie udać.
        (self.backup / 'mariadb.sql').write_text(
            dump_text('CREATE TABLE `log_entries` (`id` int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1',
                                  fake_log_entries_after='0')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie ma tabeli log_entries', result.stderr)
        self.assertIn('pre-restore-', result.stderr)
        self.assertNotIn('start blocky', self.calls())

    def test_log_entries_in_another_schema_does_not_invalidate_the_blocky_definition(self):
        # R5-06: obca definicja w innym schemacie nie unieważnia poprawnej definicji
        # w schemacie blocky — po imporcie blocky.log_entries istnieje.
        (self.backup / 'mariadb.sql').write_text(dump_text(
            'USE `inny_schemat`;\nCREATE TABLE `log_entries` (`id` int);\n'
            'USE `blocky`;\nCREATE TABLE `log_entries` (`id` int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('DROP DATABASE', self.log_text())

    def test_log_entries_in_another_schema_after_the_blocky_definition_is_allowed(self):
        # R5-06: ta sama sytuacja w odwrotnej kolejności — wynik musi być taki sam.
        (self.backup / 'mariadb.sql').write_text(dump_text(
            'USE `blocky`;\nCREATE TABLE `log_entries` (`id` int);\n'
            'USE `inny_schemat`;\nCREATE TABLE `log_entries` (`id` int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('DROP DATABASE', self.log_text())

    def test_two_definitions_of_log_entries_in_the_blocky_schema_are_refused(self):
        # R5-06: dwie definicje w schemacie blocky to niejednoznaczny kontekst — odmowa.
        (self.backup / 'mariadb.sql').write_text(dump_text(
            'USE `blocky`;\nCREATE TABLE `log_entries` (`id` int);\n'
            'CREATE TABLE `log_entries` (`id` int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 1)
        self.assertIn('więcej niż raz', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])

    def test_quoted_query_log_key_is_seen_by_the_backup_gate(self):
        # R5-07: `"queryLog":` to poprawny YAML. Bramka szuka sekcji parserem, więc musi
        # ją zobaczyć — inaczej kopia bez mariadb.env przeszłaby bez DSN-u.
        self.write_config_backup(text=BACKUP_CONFIG + '"queryLog": {type: mysql}\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie zawiera config/monitoring/mariadb.env', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual(self.mutations(), [])

    def test_quoted_query_log_key_is_seen_by_the_dsn_gate_after_the_restore(self):
        # R5-07: ta sama bramka po odtworzeniu bazy. DSN zapisany w cudzysłowie musi
        # zostać porównany z hasłem bazy — inaczej Blocky wstaje z DSN-em, który nic
        # nie zapisuje, a skrypt kończy się sukcesem.
        self.write_config_backup(
            text=BACKUP_CONFIG + '"queryLog": {type: mysql, target: "blocky:z-kopii@tcp(127.0.0.1:3307)/blocky"}\n',
            env='MARIADB_PASSWORD=z-kopii\n')
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db', 'blocky-grafana'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Hasło w DSN (queryLog) nie pasuje do odtworzonej bazy', result.stderr)
        self.assertNotIn('start blocky', self.calls())

    def test_copy_with_an_unreadable_dsn_password_is_refused(self):
        # R5-07: sekcja queryLog jest, ale hasła DSN nie da się z niej odczytać. Nie
        # potrafimy potwierdzić spójności pary config.yml + mariadb.env, więc odmawiamy
        # zamiast ostrzegać i iść dalej.
        self.write_config_backup(text=BACKUP_CONFIG + 'queryLog: {type: mysql}\n',
                                 env='MARIADB_PASSWORD=z-kopii\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie udało się z niej odczytać hasła DSN', result.stderr)
        self.assertNotIn('Uwaga', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual(self.mutations(), [])

    def test_the_backup_gate_works_without_pyyaml(self):
        # Przegląd: bez PyYAML oba helpery DSN schodzą na skan tekstowy. Niespójna para
        # w kopii musi zostać odrzucona także wtedy, gdy interpreter nie ma PyYAML.
        self.without_pyyaml()
        self.write_config_backup(text=BACKUP_CONFIG + QUERY_LOG, env='MARIADB_PASSWORD=inne\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('niespójne hasła', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual(self.mutations(), [])

    def test_a_quoted_query_log_key_is_seen_by_the_backup_gate_without_pyyaml(self):
        # Przegląd: `"queryLog":` to poprawny YAML, a skan tekstowy w config_dsn_password
        # widział tylko zapis bez cudzysłowów — bez PyYAML bramka pary sama się wyłączała
        # i niespójna para przechodziła bez porównania haseł.
        self.without_pyyaml()
        self.write_config_backup(
            text=BACKUP_CONFIG + '"queryLog": {type: mysql, target: "blocky:z-kopii@tcp(127.0.0.1:3307)/blocky"}\n',
            env='MARIADB_PASSWORD=inne\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('niespójne hasła', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual(self.mutations(), [])

    def test_a_quoted_query_log_key_in_its_own_lines_is_seen_without_pyyaml(self):
        # Przegląd: sekcja w osobnych liniach, klucze w cudzysłowach. Skan tekstowy ma
        # zobaczyć sekcję i odczytać hasło — inaczej bramka pary znowu się wyłączy.
        self.without_pyyaml()
        self.write_config_backup(
            text=BACKUP_CONFIG + '"queryLog":\n  type: mysql\n  "target": "blocky:z-kopii@tcp(127.0.0.1:3307)/blocky"\n',
            env='MARIADB_PASSWORD=inne\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('niespójne hasła', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual(self.mutations(), [])

    def test_a_matching_pair_with_quoted_keys_is_restored_without_pyyaml(self):
        # Przegląd: poprawna para z kluczami w cudzysłowach nie może trafić w odmowę
        # „nie udało się odczytać hasła DSN”. Bez PyYAML porównanie portów jest niemożliwe,
        # więc skrypt wymaga --yes.
        self.without_pyyaml()
        self.write_config_backup(
            text=BACKUP_CONFIG + '"queryLog":\n  type: mysql\n  "target": "blocky:z-kopii@tcp(127.0.0.1:3307)/blocky"\n',
            env='MARIADB_PASSWORD=z-kopii\n')
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        result = self.run_restore('--backup', str(self.backup), '--config', '--yes', fixtures=('blocky',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.base / 'monitoring' / 'mariadb.env').read_text(), 'MARIADB_PASSWORD=z-kopii\n')

    def test_a_quoted_query_log_key_is_seen_without_pyyaml_when_the_backup_has_no_env(self):
        # Przegląd: druga strona tej samej rodziny — kopia bez mariadb.env z `"queryLog":`
        # musi zostać odrzucona także bez PyYAML (config_has_query_log, skan tekstowy).
        self.without_pyyaml()
        self.write_config_backup(text=BACKUP_CONFIG + '"queryLog": {type: mysql}\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie zawiera config/monitoring/mariadb.env', result.stderr)
        self.assertEqual(self.mutations(), [])

    def test_dsn_password_with_an_at_sign_is_read_in_full(self):
        # A1: sterownik bazy bierze ostatni `@` jako separator, więc hasło z własnym `@`
        # (dopuszczalnym w mariadb.env) musi zostać w całości.
        self.write_config_backup(
            text=BACKUP_CONFIG + 'queryLog: {type: mysql, target: "blocky:ha@s@tcp(127.0.0.1:3307)/blocky"}\n',
            env='MARIADB_PASSWORD=ha@s\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('niespójne hasła', result.stderr)

    def test_grafana_restore_old_refuses_to_move_files_when_the_container_does_not_stop(self):
        # R5-10: powrót do .restore-old przenosi pliki na wolumenie. Bez potwierdzonego
        # zatrzymania Grafany zapis trafiłby do usuwanego katalogu.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_grafana_start='fail',
                                  fake_grafana_stop_fail_after_swap='yes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się potwierdzić zatrzymania kontenera blocky-grafana',
                      result.stderr)
        # Pliki zostały tam, gdzie były: nic nie przeniesiono do .restore-old.
        self.assertTrue((self.volume / '.restore-old').is_dir())
        self.assertNotEqual((self.volume / 'grafana.db').read_bytes(), 'żywa baza\n'.encode())

    def test_a_busy_volume_stops_the_swap_before_it_starts(self):
        # #4: inny kontener trzyma wolumen Grafany — podmiana nie rusza danych, do których
        # ten kontener może zapisywać, a skrypt mówi, kto wolumen trzyma.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_volume_users='inny-kontener')
        self.assertEqual(result.returncode, 1)
        self.assertIn('wolumen Grafany jest wolny', result.stderr)
        self.assertIn('inny-kontener', result.stderr)
        self.assertNotIn('blockysetup:swap', self.log_text())
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_failed_drop_with_a_missing_schema_keeps_blocky_stopped(self):
        # #14: DROP DATABASE mógł się wykonać, a klient zwrócił błąd. Schematu już nie ma,
        # więc Blocky zostaje zatrzymany, a operator dostaje wskazówkę zrzutu bezpieczeństwa.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_schema_drop='fail',
                                  fake_schema_state='gone')
        self.assertEqual(result.returncode, 1)
        self.assertIn('schematu blocky już nie ma', result.stderr)
        self.assertIn('pre-restore-', result.stderr)
        self.assertNotIn('start blocky', self.calls())
        self.assertEqual(self.imports(), [])

    def test_failed_drop_with_an_unknown_schema_keeps_blocky_stopped(self):
        # #14: stanu schematu nie da się ustalić — Blocky nie startuje automatycznie.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_schema_drop='fail',
                                  fake_schema_state='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('stanu schematu nie dało się ustalić', result.stderr)
        self.assertNotIn('start blocky', self.calls())
        self.assertEqual(self.imports(), [])

    def test_blocky_is_started_only_after_it_actually_stopped(self):
        # A2: `docker stop` wraca, zanim kontener leży. Skrypt musi poczekać na faktyczne
        # zatrzymanie, inaczej `docker start` w tym oknie byłby cichym no-opem.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_stop_stopping='yes')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('start blocky', self.calls())
        self.assertIn('DROP DATABASE', self.log_text())

    def test_a_container_that_never_stops_blocks_the_import_and_the_start(self):
        # A2: budżet czekania się wyczerpał, więc import nie rusza, a Blocky nie startuje
        # automatycznie — stan kontenera jest nieznany.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_stop_stopping='yes',
                                  fake_stop_stuck='yes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('wciąż działa', result.stderr)
        self.assertNotIn('mariadb-dump', self.log_text())
        self.assertNotIn('start blocky', self.calls())
        self.assertEqual(self.imports(), [])

    def test_the_pair_is_rolled_back_before_blocky_is_started_again(self):
        # A4: hasło z mariadb.env nie pasuje do odtworzonej bazy. Para wraca do stanu
        # sprzed odtworzenia, a dopiero potem startuje Blocky — inaczej proces czytałby
        # DSN z odtwarzanej kopii, a na dysku leżałaby stara para.
        self.write_config_backup(text=BACKUP_CONFIG + QUERY_LOG, env='MARIADB_PASSWORD=z-kopii\n')
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db', 'blocky-grafana'),
                                  fake_verify='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie loguje się hasłem z mariadb.env', result.stderr)
        # W chwili startu Blocky na dysku była już stara para config.yml + mariadb.env.
        self.assertEqual((self.folder / 'config-at-start.yml').read_text(), LIVE_CONFIG)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual((self.base / 'monitoring' / 'mariadb.env').read_text(),
                         'MARIADB_PASSWORD=obecne\n')

    def test_database_restore_without_python_is_refused(self):
        # B4: bez Pythona ścieżka bazy nie ma jak sprawdzić DSN-u. Kontrola musi odmówić,
        # a nie przejść po cichu do importu.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        patched, env = self.prepare(fixtures=('blocky-db',))
        env['PATH'] = self.path_without_python()
        result = subprocess.run(['bash', str(patched), '--backup', str(self.backup),
                                 '--database', '--yes'], env=env, capture_output=True, text=True,
                                stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Brak programu: python3', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])

    def test_database_restore_without_pyyaml_is_refused(self):
        # B4: bez PyYAML nie ma parsera DSN-u — kontrola musi odmówić.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        broken = self.folder / 'python3'
        broken.write_text('#!/bin/sh\nexit 1\n')
        broken.chmod(0o755)
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Brak modułu PyYAML', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])

    def test_the_grafana_volume_is_reconciled_only_once(self):
        # B7: on_error kończy się wyjściem, które uruchamia pułapkę EXIT. Uzgodnienie
        # wolumenu wykonuje się co najwyżej raz na przebieg — powtórka przenosiłaby pliki
        # na wolumenie po raz drugi.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_grafana_stop_fail='yes')
        self.assertEqual(result.returncode, 1)
        reconciliations = [call for call in self.calls() if 'blockysetup:state' in call]
        self.assertEqual(len(reconciliations), 1)

    # ------------------------------------------------------------------
    # Runda 6: bramki fail-closed, które w rundzie 5 były zbyt późne albo
    # zbyt miękkie (AI1-N01, AI1-N03, AI1-N05, AI1-N07, AI3-N01, AI3-N06,
    # AI3-N08, AI3-N09 + F-02, AI2-N03, AI2-N04, AI2-N07) oraz kruchość
    # powrotu do .restore-old.
    # ------------------------------------------------------------------

    def test_a_block_comment_inside_a_string_does_not_hide_the_definition(self):
        # R6-AI1-N01: `/*` wewnątrz wartości tekstowej nie otwiera komentarza. Bez śledzenia
        # cudzysłowów skaner gubił definicję tabeli i odrzucał poprawną kopię.
        (self.backup / 'mariadb.sql').write_text(dump_text(
            "INSERT INTO x VALUES ('a /* b /* c');\n"
            'CREATE TABLE `log_entries` (`id` int);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_live_log_entries='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('DROP DATABASE', self.log_text())

    def test_an_unknown_scope_marker_is_refused_before_the_safety_dump(self):
        # R6-AI1-N03: nieznana wartość znacznika zakresu oznacza, że nie wiemy, co obejmuje
        # kopia. Odmowa musi przyjść przed zrzutem bezpieczeństwa, a nie po nim.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        (self.backup / 'mariadb.sql.scope').write_text('pelny-zrzut\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nieznana wartość znacznika zakresu', result.stderr)
        self.assertNotIn('mariadb-dump', self.log_text())
        self.assertEqual(self.imports(), [])
        self.assertEqual(list((self.folder / 'blocky-backups').glob('pre-restore-*')), [])

    def test_a_duplicated_password_key_in_the_env_is_refused(self):
        # R6-AI1-N07: plik env z dwiema definicjami MARIADB_PASSWORD opisuje dwie różne
        # bazy. Ciche wzięcie pierwszego wpisu dawało hasło, którego nikt nie wybrał.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        (self.base / 'monitoring' / 'mariadb.env').write_text(
            'MARIADB_PASSWORD=pierwsze\nMARIADB_PASSWORD=drugie\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('więcej niż jedną definicję MARIADB_PASSWORD', result.stderr)
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])

    def test_a_single_password_key_in_the_env_is_used(self):
        # R6-AI1-N07: pojedynczy klucz hasła działa jak dotąd — duplikat odrzucamy tylko
        # wtedy, gdy klucz powtarza się.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        (self.base / 'monitoring' / 'mariadb.env').write_text(
            'MARIADB_PASSWORD=jedyne\nMARIADB_ROOT_PASSWORD=root\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('DROP DATABASE', self.log_text())

    def test_a_password_with_a_trailing_space_reaches_the_database_unchanged(self):
        # R6-AI1-N05: hasło z pliku env musi trafić do kontenera dosłownie. Domyślny IFS
        # przy `read` ucinał skrajne białe znaki, więc hasło ze spacją na końcu nie działało.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        (self.base / 'monitoring' / 'mariadb.env').write_text(
            'MARIADB_ROOT_PASSWORD=hasło ze spacją \n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_credentials='fail')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('hasło ze spacją \n', (self.folder / 'stdin.log').read_text())

    def test_a_broken_docker_ps_does_not_leave_grafana_stopped(self):
        # R6-AI3-N01: trwała awaria `docker ps` nie może zostawić Grafany wyłączoną.
        # Uzgodnienie wolumenu nie wymaga potwierdzenia wolnego wolumenu w stanie
        # „clean" (podmiana się nie odbyła), więc Grafana wraca do życia.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_ps_fail='yes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('wolumen Grafany jest wolny', result.stderr)
        self.assertIn('start blocky-grafana', self.calls())
        self.assertNotIn('blockysetup:swap', self.log_text())
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_a_dsn_with_an_at_sign_in_the_database_name_is_read_correctly(self):
        # R6-AI3-N06: separatorem hasła jest ostatni `@` przed ostatnim `/`, tak jak robi
        # sterownik bazy. `@` w nazwie bazy nie jest separatorem.
        self.write_config_backup(
            text=BACKUP_CONFIG
                 + 'queryLog: {type: mysql, target: "blocky:z-kopii@tcp(127.0.0.1:3307)/blocky@db"}\n',
            env='MARIADB_PASSWORD=z-kopii\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('niespójne hasła', result.stderr)

    def test_a_stopped_grafana_does_not_skip_the_volume_check(self):
        # R6-AI3-N08: Grafana zatrzymana przed odtwarzaniem nie zwalnia bramki wolnego
        # wolumenu. Obcy kontener na wolumenie dostałby dane z kopii, a jego zapis trafiłby
        # do usuwanego katalogu.
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_grafana_running='false',
                                  fake_volume_users='inny-kontener')
        self.assertEqual(result.returncode, 1)
        self.assertIn('wolumen Grafany jest wolny', result.stderr)
        self.assertIn('inny-kontener', result.stderr)
        self.assertNotIn('blockysetup:swap', self.log_text())
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_the_dsn_pair_is_checked_even_when_the_restored_password_is_empty(self):
        # R6-AI3-N09: porównanie DSN ↔ mariadb.env nie zależy od hasła odtworzonej bazy.
        # Puste hasło w env wyłączało całą bramkę, a Blocky wstawał z DSN-em, który nic
        # nie zapisywał.
        (self.base / 'config.yml').write_text(BACKUP_CONFIG + QUERY_LOG)
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=\n')
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Hasło w DSN (queryLog) nie pasuje', result.stderr)
        self.assertNotIn('start blocky', self.calls())

    def test_an_empty_password_in_the_env_does_not_disable_the_pair_check(self):
        # R6-AI3-N09: puste hasło w env nie może wyłączać kontroli spójności kopii —
        # para, której nie da się porównać, nie jest parą spójną.
        self.write_config_backup(text=BACKUP_CONFIG + QUERY_LOG, env='MARIADB_PASSWORD=\n')
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('niespójne hasła', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual(self.mutations(), [])

    def test_an_unreadable_dsn_password_after_the_restore_is_refused(self):
        # R6-F-02: sekcja queryLog jest, ale hasła DSN nie da się z niej odczytać.
        # Ostrzeżenie zostawiałoby DSN, którego nikt nie sprawdził — odmawiamy.
        (self.base / 'config.yml').write_text(BACKUP_CONFIG + 'queryLog: {type: mysql, target: ""}\n')
        (self.base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=obecne\n')
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie udało się z niej odczytać hasła DSN', result.stderr)
        self.assertNotIn('Uwaga', result.stderr)
        self.assertNotIn('start blocky', self.calls())

    def test_all_refuses_before_any_change_when_the_grafana_state_is_unknown(self):
        # R6-AI2-N03: wczesny odczyt stanów kontenerów. W trybie --all konfiguracja i baza
        # były już podmienione, zanim bramka stanu Grafany zdążyłaby odmówić.
        self.write_config_backup()
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db', 'blocky-grafana'),
                                  fake_grafana_state_inspect='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się ustalić stanu kontenera blocky-grafana', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), LIVE_CONFIG)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.snapshot(self.volume), self.live_state)

    def test_the_database_restore_is_not_blocked_by_a_broken_grafana_inspect(self):
        # R6-AI2-N03: wczesny odczyt dotyczy tylko kontenerów istotnych dla żądanych faz.
        # Odtwarzanie samej bazy nie może blokować się o awarię odczytu Grafany.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_grafana_state_inspect='fail')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('DROP DATABASE', self.log_text())

    def test_the_allow_missing_log_entries_flag_waives_the_check_after_the_import(self):
        # R6-AI2-N04: flaga oznacza zgodę na brak tabeli log_entries także po imporcie.
        # Bez tego --allow-empty-schema i --allow-missing-log-entries nie działały razem:
        # bramka po imporcie kończyła się odmową mimo zgody operatora.
        (self.backup / 'mariadb.sql').write_text(
            dump_text('CREATE TABLE `log_entries` (`id` int);\n'))
        with self.subTest(bez='--allow-missing-log-entries'):
            result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                      '--allow-missing-log-entries',
                                      fixtures=('blocky-db',), fake_live_log_entries='1',
                                      fake_log_entries_after='0')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('nie wymagam tabeli log_entries po odtworzeniu', result.stderr)
        with self.subTest(bez='bez flagi'):
            result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                      fixtures=('blocky-db',), fake_live_log_entries='1',
                                      fake_log_entries_after='0')
            self.assertEqual(result.returncode, 1)
            self.assertIn('nie ma tabeli log_entries', result.stderr)

    def test_stop_and_inspect_failing_together_report_the_dns(self):
        # R6-AI2-N07: błąd `docker stop` i błąd `docker inspect` zostawiały DNS wyłączony
        # bez słowa. Skrypt pyta demona drugi, niezależny sposób i zawsze mówi o DNS.
        # Awaria `inspect` pojawia się dopiero po próbie zatrzymania — wcześniejsze odczyty
        # (wczesna bramka stanów i kontrola przed zrzutem) muszą działać, inaczej skrypt
        # odmówiłby, zanim zdąży zatrzymać Blocky.
        (self.backup / 'mariadb.sql').write_text(dump_text('INSERT INTO x VALUES (1);\n'))
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_stop_fail='yes',
                                  fake_state_inspect_after_stop='fail',
                                  fake_container_state='exited')
        self.assertEqual(result.returncode, 1)
        self.assertIn('DNS', result.stderr)
        # Drugie pytanie o stan: demon odpowiada samym stanem kontenera.
        self.assertTrue(any('container ls' in call and '{{.State}}' in call
                            for call in self.calls()))
        self.assertNotIn('DROP DATABASE', self.log_text())
        self.assertEqual(self.imports(), [])

    def test_the_rollback_markers_move_to_the_temporary_directory(self):
        # R6 (zadanie z rundy 5): powrót do .restore-old przenosi znaczniki do
        # .restore-tmp. To ratuje dane: stan wolumenu zmienia się z „swap" na „old",
        # więc uzgodnienie woła rollback-prepare, a nie drugi rollback-swap. Wyłączenie
        # znaczników w pętli włączyłoby mieszanie starych danych z nowymi.
        self.write_grafana_backup()
        status, err = self.run_grafana_with_signal(rollback_pause=True,
                                                   fake_swap_fail='phase2')
        err_text = err.decode('utf-8', errors='replace')
        self.assertEqual(status, 130, err_text)
        calls = self.calls()
        self.assertEqual(len([call for call in calls if 'blockysetup:rollback-swap' in call]), 1)
        self.assertTrue(any('blockysetup:rollback-prepare' in call for call in calls))
        # Stare dane wróciły na miejsce, a nowe z .restore-tmp zniknęły.
        self.assertEqual(self.snapshot(self.volume), self.live_state)


if __name__ == '__main__':
    unittest.main()
