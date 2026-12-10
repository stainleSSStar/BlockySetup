import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

DOCKER = """#!/bin/sh
printf '%s\\n' "$*" >> "$LOG"
[ "$1" = exec ] && cat > /dev/null 2>&1
case "$1" in
  inspect)
    if [ "$2" = "--format" ]; then echo "ghcr.io/0xerr0r/blocky:v0.38.0"; exit 0; fi
    [ -f "$FIXTURES/$2.exists" ] && exit 0 || exit 1
    ;;
  run)
    case "$*" in
      *'id -u'*) printf '%s\\n' "${FAKE_OWNER-472:0}"; exit 0 ;;
      *blocky_grafana_data*) [ "$FAKE_GRAFANA" = ok ] && exit 0 || exit 1 ;;
      *) [ "$FAKE_VALIDATE" = ok ] && exit 0 || exit 1 ;;
    esac
    ;;
  exec)
    case "$*" in
      *'test -n'*) [ "$FAKE_ROOT_PASSWORD" = yes ] && exit 0 || exit 1 ;;
      *healthcheck*) [ "$FAKE_HEALTHCHECK" = ok ] && exit 0 || exit 1 ;;
      *skip-column-names*) [ "$FAKE_VERIFY" = ok ] || exit 1; echo "${FAKE_TABLES:-3}"; exit 0 ;;
      *) [ "$FAKE_RESTORE" = ok ] && exit 0 || exit 1 ;;
    esac
    ;;
esac
exit 0
"""

CURL = """#!/bin/sh
[ "$FAKE_GRAFANA_HEALTH" = ok ] && exit 0 || exit 1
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
    """restore.sh: strażniki, wycofanie konfiguracji i zakres odtwarzania bazy."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.base = self.folder / 'opt-blocky'
        self.base.mkdir()
        (self.base / 'config.yml').write_text('ports: {dns: 53, http: 4000}\n')
        self.backup = self.folder / 'backup'
        self.backup.mkdir()
        for name, body in (('docker', DOCKER), ('curl', CURL), ('sleep', SLEEP), ('flock', FLOCK)):
            (self.folder / name).write_text(body)
            (self.folder / name).chmod(0o755)
        # restore.sh sprawdza zegar hosta przed pierwszą zmianą; atrapa potwierdza wywołanie.
        (self.folder / 'scripts').mkdir()
        stub = self.folder / 'scripts' / 'time-sync.sh'
        stub.write_text('#!/bin/sh\necho "time-sync" >> "$LOG"\nexit 0\n')
        stub.chmod(0o755)

    def run_restore(self, *args, fixtures=(), **fakes):
        script = (ROOT / 'restore.sh').read_text()
        self.assertIn(GUARD, script)
        script = script.replace(GUARD, '# root guard usunięty w kopii testowej')
        self.assertIn('base=/opt/blocky', script)
        script = script.replace('base=/opt/blocky', f'base={self.base}')
        self.assertIn('/run/blockysetup-update.lock', script)
        script = script.replace('/run/blockysetup-update.lock', str(self.folder / 'update.lock'))
        patched = self.folder / 'restore-test.sh'
        patched.write_text(script)
        for name in fixtures:
            (self.folder / f'{name}.exists').write_text('')
        env = dict(os.environ, PATH=f'{self.folder}:{os.environ["PATH"]}',
                   LOG=str(self.folder / 'calls.log'), FIXTURES=str(self.folder),
                   FAKE_VALIDATE='ok', FAKE_ROOT_PASSWORD='yes', FAKE_RESTORE='ok',
                   FAKE_VERIFY='ok', FAKE_TABLES='3', FAKE_HEALTHCHECK='ok',
                   FAKE_GRAFANA='ok', FAKE_GRAFANA_HEALTH='ok')
        env.update({key.upper(): value for key, value in fakes.items()})
        return subprocess.run(['bash', str(patched), *args], env=env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL)

    def calls(self):
        log = self.folder / 'calls.log'
        return log.read_text().splitlines() if log.exists() else []

    def write_config_backup(self, text='ports: {dns: 53}\n'):
        (self.backup / 'config').mkdir(exist_ok=True)
        (self.backup / 'config' / 'config.yml').write_text(text)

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
        self.assertFalse(any(call.startswith('stop') for call in self.calls()))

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

    def test_time_is_checked_before_any_container_is_touched(self):
        self.write_config_backup()
        result = self.run_restore('--backup', str(self.backup), '--config', fixtures=('blocky',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[0], 'time-sync')

    def test_root_made_dump_without_root_password_is_refused(self):
        # Zrzut --databases blocky zawiera CREATE DATABASE, którego właściciel schematu nie wykona.
        (self.backup / 'mariadb.sql').write_text('CREATE DATABASE `blocky`;\nUSE `blocky`;\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_root_password='no')
        self.assertEqual(result.returncode, 1)
        self.assertIn('wymaga hasła root', result.stderr)
        self.assertFalse(any('mariadb -u' in call for call in self.calls()))

    def test_full_dump_without_root_password_is_refused(self):
        (self.backup / 'mariadb.sql').write_text(
            'CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;\nUSE `mysql`;\n'
            'CREATE DATABASE `blocky`;\nUSE `blocky`;\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_root_password='no')
        self.assertEqual(result.returncode, 1)
        self.assertIn('obejmuje wszystkie bazy i wymaga hasła root', result.stderr)
        self.assertFalse(any('mariadb -u' in call for call in self.calls()))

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
        restore_calls = [call for call in self.calls() if 'mariadb -u root' in call]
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
        restore_calls = [call for call in self.calls() if 'mariadb -u root' in call]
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
        restore_calls = [call for call in self.calls() if 'mariadb -u root' in call]
        self.assertTrue(restore_calls)
        self.assertFalse(any(call.endswith('blocky') for call in restore_calls))

    def test_failed_import_reports_error_and_restarts_blocky(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_restore='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie powiodło się', result.stderr)
        self.assertIn('start blocky', self.calls())

    def test_broken_credentials_after_restore_are_reported(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_verify='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie loguje się hasłem z mariadb.env', result.stderr)

    def test_empty_schema_after_restore_is_reported(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO x VALUES (1);\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',), fake_tables='0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('0 tabel', result.stderr)

    def test_failed_grafana_copy_keeps_volume_and_restarts_container(self):
        (self.backup / 'blocky-grafana-data').mkdir()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_grafana='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('dane pozostały bez zmian', result.stderr)
        self.assertIn('start blocky-grafana', self.calls())

    def test_grafana_restore_reports_failure_when_grafana_stays_down(self):
        (self.backup / 'blocky-grafana-data').mkdir()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_grafana_health='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie odpowiada', result.stderr)

    def test_grafana_restore_fixes_file_ownership(self):
        # Kopia z `docker cp` bez -a jest własnością roota: bez chown Grafana (UID 472) nie wstaje.
        (self.backup / 'blocky-grafana-data').mkdir()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',))
        self.assertEqual(result.returncode, 0, result.stderr)
        # Skrypt kontenera jest wielolinijkowy, więc szukamy w całym logu wywołań.
        self.assertIn('chown -R 472:0 /dst', '\n'.join(self.calls()))

    def test_grafana_restore_refuses_when_the_image_owner_is_unknown(self):
        (self.backup / 'blocky-grafana-data').mkdir()
        result = self.run_restore('--backup', str(self.backup), '--grafana', '--yes',
                                  fixtures=('blocky-grafana',), fake_owner='unknown')
        self.assertEqual(result.returncode, 1)
        self.assertIn('właściciela plików', result.stderr)
        self.assertFalse(any(call.startswith('stop') for call in self.calls()))

    def test_incomplete_backup_is_refused(self):
        (self.backup / 'mariadb.sql').write_text('INSERT INTO log_entries VALUES (1);\n')
        (self.backup / 'mariadb.sql.scope').write_text('incomplete\n')
        result = self.run_restore('--backup', str(self.backup), '--database', '--yes',
                                  fixtures=('blocky-db',))
        self.assertEqual(result.returncode, 1)
        self.assertIn('niekompletna', result.stderr)
        self.assertFalse(any('mariadb -u' in call for call in self.calls()))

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


if __name__ == '__main__':
    unittest.main()
