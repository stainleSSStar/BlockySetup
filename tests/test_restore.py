import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

# Atrapa dockera. Skrypty podmiany wolumenu (blockysetup:swap i powroty) wykonują się
# naprawdę na katalogach tymczasowych: /dst i /src są podmieniane na FAKE_DST i FAKE_SRC,
# a mv i chown dostają własne atrapy w FAKE_BIN, żeby wstrzyknąć porażkę w wybranej fazie.
DOCKER = r"""#!/bin/sh
printf '%s\n' "$*" >> "$LOG"
[ "$1" = exec ] && cat > /dev/null 2>&1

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
  printf '%s\n' "$script" | sed -e "s#/dst#$FAKE_DST#g" -e "s#/src#$FAKE_SRC#g" > "$FAKE_TMP/script.sh"
  PATH="$FAKE_BIN:$PATH" sh "$FAKE_TMP/script.sh" "$owner"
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
      esac
    fi
    [ -f "$FIXTURES/$2.exists" ] && exit 0 || exit 1
    ;;
  run)
    case "$*" in
      *'id -u'*) printf '%s\n' "${FAKE_OWNER-472:0}"; exit 0 ;;
      *'blockysetup:leftovers'*) [ "$FAKE_LEFTOVERS" = yes ] && exit 1; exit 0 ;;
      *'blockysetup:rollback-swap'*)
        [ "$FAKE_ROLLBACK_FAIL" = yes ] && exit 1
        run_real "$@"
        exit $? ;;
      *'blockysetup:rollback-prepare'*) run_real "$@"; exit $? ;;
      *'blockysetup:cleanup'*)
        [ "$FAKE_CLEANUP_FAIL" = yes ] && exit 1
        run_real "$@"
        exit $? ;;
      *'blockysetup:swap'*) run_real "$@"; exit $? ;;
      *) [ "$FAKE_VALIDATE" = ok ] && exit 0 || exit 1 ;;
    esac
    ;;
  exec)
    case "$*" in
      *'test -n'*) [ "$FAKE_ROOT_PASSWORD" = yes ] && exit 0 || exit 1 ;;
      *healthcheck*) [ "$FAKE_HEALTHCHECK" = ok ] && exit 0 || exit 1 ;;
      *'SELECT 1'*) [ "$FAKE_CREDENTIALS" = ok ] && exit 0 || exit 1 ;;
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


class RestoreTests(unittest.TestCase):
    """restore.sh: kontrola wstępna, wycofanie konfiguracji, zrzut bezpieczeństwa i podmiana wolumenu."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.base = self.folder / 'opt-blocky'
        self.base.mkdir()
        (self.base / 'config.yml').write_text('ports: {dns: 53, http: 4000}\n')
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
            state[str(path.relative_to(root))] = path.read_text() if path.is_file() else '<katalog>'
        return state

    def run_restore(self, *args, fixtures=(), **fakes):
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
                   LOG=str(self.folder / 'calls.log'), FIXTURES=str(self.folder),
                   FAKE_TMP=str(self.folder), FAKE_BIN=str(self.bin),
                   FAKE_DST=str(self.volume), FAKE_SRC=str(self.backup / 'blocky-grafana-data'),
                   FAKE_CHOWN_LOG=str(self.folder / 'chown.log'),
                   FAKE_VALIDATE='ok', FAKE_ROOT_PASSWORD='yes', FAKE_RESTORE='ok',
                   FAKE_CREDENTIALS='ok', FAKE_SAFETY_DUMP='ok', FAKE_VERIFY='ok',
                   FAKE_TABLES='3', FAKE_HEALTHCHECK='ok', FAKE_GRAFANA_HEALTH='ok',
                   FAKE_LEFTOVERS='no', FAKE_SWAP_FAIL='none', FAKE_ROLLBACK_FAIL='no',
                   FAKE_CLEANUP_FAIL='no')
        env.update({key.upper(): value for key, value in fakes.items()})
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
                if 'mariadb -u' in call and 'SELECT 1' not in call and 'mariadb-dump' not in call]

    def mutations(self):
        return [call for call in self.calls()
                if call.startswith(('stop', 'start', 'restart')) or 'blockysetup:swap' in call
                or 'mariadb-dump' in call]

    def write_config_backup(self, text='ports: {dns: 53}\n'):
        (self.backup / 'config').mkdir(exist_ok=True)
        (self.backup / 'config' / 'config.yml').write_text(text)

    def write_grafana_backup(self):
        data = self.backup / 'blocky-grafana-data'
        (data / 'plugins').mkdir(parents=True, exist_ok=True)
        (data / 'grafana.db').write_text('baza z kopii\n')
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
        self.assertEqual((self.base / 'config.yml').read_text(), 'ports: {dns: 53}\n')
        self.assertIn('restart blocky', self.calls())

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
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db', 'blocky-grafana'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Brak katalogu', result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), 'ports: {dns: 53, http: 4000}\n')
        self.assertEqual(self.mutations(), [])

    def test_all_restores_configuration_database_and_grafana(self):
        self.write_config_backup()
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        self.write_grafana_backup()
        result = self.run_restore('--backup', str(self.backup), '--all', '--yes',
                                  fixtures=('blocky', 'blocky-db', 'blocky-grafana'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.base / 'config.yml').read_text(), 'ports: {dns: 53}\n')
        self.assertEqual(self.snapshot(self.volume), self.backup_state)
        self.assertIn('restart blocky', self.calls())
        self.assertEqual(len(self.imports()), 1)

    def test_garbage_dump_is_refused(self):
        (self.backup / 'mariadb.sql').write_text('<html>502 Bad Gateway</html>\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie wygląda na zrzut MariaDB', result.stderr)
        self.assertEqual(self.mutations(), [])

    def test_dump_without_completion_marker_is_restored_with_a_warning(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('kopia może być ucięta', result.stderr)

    def test_root_made_dump_without_root_password_is_refused(self):
        # Zrzut --databases blocky zawiera CREATE DATABASE, którego właściciel schematu nie wykona.
        (self.backup / 'mariadb.sql').write_text('CREATE DATABASE `blocky`;\nUSE `blocky`;\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_root_password='no')
        self.assertEqual(result.returncode, 1)
        self.assertIn('wymaga hasła root', result.stderr)
        self.assertEqual(self.imports(), [])

    def test_full_dump_without_root_password_is_refused(self):
        (self.backup / 'mariadb.sql').write_text(
            'CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;\nUSE `mysql`;\n'
            'CREATE DATABASE `blocky`;\nUSE `blocky`;\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_root_password='no')
        self.assertEqual(result.returncode, 1)
        self.assertIn('obejmuje wszystkie bazy i wymaga hasła root', result.stderr)
        self.assertEqual(self.imports(), [])

    def test_broken_credentials_are_reported_before_blocky_is_stopped(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_credentials='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie loguje się hasłem z mariadb.env', result.stderr)
        self.assertEqual(self.mutations(), [])

    def test_single_database_dump_restores_as_owner(self):
        (self.backup / 'mariadb.sql').write_text('-- blocky only\nINSERT INTO log_entries VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_root_password='no')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertTrue(any('mariadb -u blocky blocky' in call for call in calls))
        self.assertIn('stop blocky', calls)
        self.assertIn('start blocky', calls)

    def test_blocky_only_marker_restores_schema_without_touching_grants(self):
        (self.backup / 'mariadb.sql').write_text('CREATE DATABASE `blocky`;\nUSE `blocky`;\n')
        (self.backup / 'mariadb.sql.scope').write_text('blocky-only\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('uprawnień', result.stderr)
        restore_calls = [call for call in self.calls() if 'mariadb -u root' in call and 'SELECT 1' not in call]
        self.assertTrue(restore_calls)
        self.assertFalse(any('blocky blocky' in call for call in restore_calls))

    def test_blocky_only_dump_without_use_selects_the_database(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO log_entries VALUES (1);\n')
        (self.backup / 'mariadb.sql.scope').write_text('blocky-only\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any('mariadb -u root blocky' in call for call in self.calls()))

    def test_legacy_full_dump_restores_everything_with_a_warning(self):
        (self.backup / 'mariadb.sql').write_text(
            'CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;\nUSE `mysql`;\n'
            'CREATE DATABASE `blocky`;\nUSE `blocky`;\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('uprawnień', result.stderr)
        restore_calls = [call for call in self.calls() if 'mariadb -u root' in call and 'SELECT 1' not in call]
        self.assertTrue(restore_calls)
        self.assertFalse(any(call.endswith('blocky') for call in restore_calls))

    def test_root_made_single_schema_dump_without_marker_is_not_treated_as_full(self):
        # Bez znacznika zrzut --databases blocky ma CREATE DATABASE, ale nie obejmuje schematu mysql.
        (self.backup / 'mariadb.sql').write_text('CREATE DATABASE `blocky`;\nUSE `blocky`;\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('uprawnień', result.stderr)
        self.assertIn('blocky-only', result.stdout)
        restore_calls = [call for call in self.calls() if 'mariadb -u root' in call and 'SELECT 1' not in call]
        self.assertTrue(restore_calls)
        self.assertFalse(any(call.endswith('blocky') for call in restore_calls))

    def test_safety_dump_is_written_before_the_import(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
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
        (self.backup / 'mariadb.sql').write_text(
            'CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;\nUSE `mysql`;\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('mariadb-dump -u root --all-databases', self.log_text())

    def test_failed_safety_dump_aborts_before_the_import_and_restarts_blocky(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_safety_dump='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Zrzut bezpieczeństwa bazy nie powiódł się', result.stderr)
        self.assertIn('start blocky', self.calls())
        self.assertEqual(self.imports(), [])
        dumps = sorted((self.folder / 'blocky-backups').glob('pre-restore-*/mariadb.sql.scope'))
        self.assertEqual([dump.read_text() for dump in dumps], ['incomplete\n'])

    def test_truncated_safety_dump_aborts_before_the_import(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_safety_dump='truncated')
        self.assertEqual(result.returncode, 1)
        self.assertIn('jest niekompletny', result.stderr)
        self.assertIn('start blocky', self.calls())
        self.assertEqual(self.imports(), [])

    def test_failed_import_keeps_blocky_stopped_and_points_at_the_safety_dump(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_restore='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie powiodło się', result.stderr)
        self.assertIn('Blocky pozostaje zatrzymany', result.stderr)
        self.assertIn('pre-restore-', result.stderr)
        self.assertNotIn('start blocky', self.calls())
        self.assertIn('stop blocky', self.calls())

    def test_broken_credentials_after_restore_are_reported(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_verify='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie loguje się hasłem z mariadb.env', result.stderr)
        # Import się skończył, więc baza nie jest w połowie: Blocky wraca, żeby DNS działał.
        self.assertIn('start blocky', self.calls())

    def test_empty_schema_after_restore_is_reported(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_tables='0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('0 tabel', result.stderr)

    def test_incomplete_backup_is_refused(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO log_entries VALUES (1);\n')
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
        self.assertEqual(self.calls(), [])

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


if __name__ == '__main__':
    unittest.main()
