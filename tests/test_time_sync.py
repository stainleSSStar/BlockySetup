import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / 'scripts' / 'time-sync.sh'
BASH = shutil.which('bash') or '/bin/bash'

TIMEDATECTL = """#!/bin/sh
echo "timedatectl $*" >> "$LOG"
case "$1" in
  show)
    IFS= read -r value < "$STATE/sync"
    case "$*" in
      *--value*) printf '%s\\n' "$value" ;;
      *NTPSynchronized*) printf 'NTPSynchronized=%s\\n' "$value" ;;
      *) printf '\\n' ;;
    esac
    exit 0 ;;
  set-ntp)
    if [ -f "$STATE/installed" ] || [ "$FAKE_SETNTP" = ok ]; then exit 0; fi
    echo 'Failed to set ntp: NTP not supported' >&2
    exit 1 ;;
  *) echo 'fake timedatectl status'; exit 0 ;;
esac
"""

SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$LOG"
case "$1" in
  is-active)
    for unit in $FAKE_ACTIVE; do
      [ "$3" = "$unit" ] && exit 0
    done
    exit 3 ;;
esac
exit 0
"""

APT_GET = """#!/bin/sh
echo "apt-get $*" >> "$LOG"
if [ "$FAKE_APT" != ok ]; then
  echo 'E: Unable to fetch packages' >&2
  exit 100
fi
: > "$STATE/installed"
exit 0
"""

SLEEP = """#!/bin/sh
echo "sleep $*" >> "$LOG"
IFS= read -r count < "$STATE/sleeps"
count=$(( count + 1 ))
printf '%s\\n' "$count" > "$STATE/sleeps"
if [ "$count" -ge "${FAKE_SYNC_AFTER:-1}" ]; then
  printf 'yes\\n' > "$STATE/sync"
fi
exit 0
"""

DATE = """#!/bin/sh
echo '2026-12-10 12:00:00 UTC'
exit 0
"""


class TimeSyncTests(unittest.TestCase):
    """scripts/time-sync.sh: włącza NTP tylko wtedy, gdy nic nie synchronizuje zegara."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.bin = self.folder / 'bin'
        self.bin.mkdir()
        self.state = self.folder / 'state'
        self.state.mkdir()
        (self.state / 'sync').write_text('no\n')
        (self.state / 'sleeps').write_text('0\n')
        self.log = self.folder / 'calls.log'
        for name, body in (('timedatectl', TIMEDATECTL), ('systemctl', SYSTEMCTL),
                           ('apt-get', APT_GET), ('sleep', SLEEP), ('date', DATE)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)

    def run_helper(self, *args, **overrides):
        env = {'PATH': str(self.bin), 'LOG': str(self.log), 'STATE': str(self.state),
               'FAKE_SETNTP': 'ok', 'FAKE_APT': 'ok', 'FAKE_ACTIVE': '', 'FAKE_SYNC_AFTER': '1'}
        env.update(overrides)
        result = subprocess.run([BASH, str(HELPER), *args], env=env,
                                capture_output=True, text=True)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return result, calls

    def test_synchronised_clock_passes_without_touching_services(self):
        (self.state / 'sync').write_text('yes\n')
        result, calls = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('zsynchronizowany', result.stdout)
        self.assertFalse(any('set-ntp' in call for call in calls))
        self.assertFalse(any(call.startswith('apt-get') for call in calls))
        self.assertFalse(any(call.startswith('sleep') for call in calls))

    def test_enables_timesyncd_when_nothing_synchronises(self):
        result, calls = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('timedatectl set-ntp true', calls)
        self.assertIn('sleep 2', calls)
        self.assertFalse(any(call.startswith('apt-get') for call in calls))
        self.assertIn('systemd-timesyncd', result.stdout)

    def test_installs_timesyncd_when_ntp_is_unsupported(self):
        result, calls = self.run_helper(FAKE_SETNTP='fail')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('apt-get install -y --no-install-recommends systemd-timesyncd', calls)
        self.assertEqual(len([call for call in calls if 'set-ntp' in call]), 2)

    def test_package_install_refreshes_apt_lists_first(self):
        # Świeży system ma puste listy pakietów: bez `apt-get update` instalacja kończy się
        # „Unable to locate package”, a instalator przerywa pracę przed własnym `apt-get update`.
        result, calls = self.run_helper(FAKE_SETNTP='fail')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('apt-get update', calls)
        self.assertLess(calls.index('apt-get update'),
                        calls.index('apt-get install -y --no-install-recommends systemd-timesyncd'))

    def test_check_mode_reports_unsynchronised_clock_without_changing_anything(self):
        result, calls = self.run_helper('--check')
        self.assertEqual(result.returncode, 1)
        self.assertIn('tryb --check', result.stderr)
        self.assertFalse(any('set-ntp' in call for call in calls))
        self.assertFalse(any(call.startswith(('apt-get', 'sleep', 'systemctl')) for call in calls))

    def test_check_mode_passes_on_a_synchronised_clock(self):
        (self.state / 'sync').write_text('yes\n')
        result, calls = self.run_helper('--check')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('zsynchronizowany', result.stdout)
        self.assertFalse(any(call.startswith(('apt-get', 'sleep')) for call in calls))
        self.assertFalse(any('set-ntp' in call for call in calls))

    def test_check_mode_cannot_be_combined_with_wait(self):
        result, calls = self.run_helper('--check', '--wait', '30')
        self.assertEqual(result.returncode, 2)
        self.assertIn('Użycie', result.stderr)
        self.assertEqual(calls, [])

    def test_fails_when_the_package_cannot_be_installed(self):
        result, _ = self.run_helper(FAKE_SETNTP='fail', FAKE_APT='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się zainstalować', result.stderr)

    def test_running_chrony_is_left_alone_and_waited_for(self):
        result, calls = self.run_helper(FAKE_ACTIVE='chrony', FAKE_SYNC_AFTER='2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any('set-ntp' in call for call in calls))
        self.assertFalse(any(call.startswith('apt-get') for call in calls))
        self.assertFalse(any('restart' in call for call in calls))
        self.assertEqual(len([call for call in calls if call == 'sleep 2']), 2)
        self.assertIn('chrony', result.stdout)

    def test_unsynchronised_clock_aborts_with_diagnostics(self):
        result, calls = self.run_helper(FAKE_ACTIVE='chrony', FAKE_SYNC_AFTER='99')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie został zsynchronizowany', result.stderr)
        self.assertIn('chrony', result.stderr)
        self.assertFalse(any('set-ntp' in call for call in calls))
        self.assertFalse(any('restart' in call for call in calls))

    def test_zero_wait_checks_once_without_sleeping(self):
        result, calls = self.run_helper('--wait', '0', FAKE_ACTIVE='chrony', FAKE_SYNC_AFTER='99')
        self.assertEqual(result.returncode, 1)
        self.assertFalse(any(call.startswith('sleep') for call in calls))

    def test_missing_wait_value_is_a_usage_error(self):
        result, calls = self.run_helper('--wait')
        self.assertEqual(result.returncode, 2)
        self.assertIn('Użycie', result.stderr)
        self.assertEqual(calls, [])

    def test_invalid_wait_value_is_a_usage_error(self):
        result, _ = self.run_helper('--wait', 'abc')
        self.assertEqual(result.returncode, 2)

    def test_missing_timedatectl_is_refused(self):
        (self.bin / 'timedatectl').unlink()
        result, calls = self.run_helper()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Brak timedatectl', result.stderr)
        self.assertEqual(calls, [])

    def test_skip_variable_bypasses_the_check(self):
        result, calls = self.run_helper(BLOCKYSETUP_SKIP_TIME_CHECK='1')
        self.assertEqual(result.returncode, 0)
        self.assertIn('Pominięto kontrolę czasu', result.stderr)
        self.assertEqual(calls, [])

    def test_helper_never_sets_the_clock_by_hand(self):
        source = HELPER.read_text()
        for forbidden in ('set-time', 'hwclock', 'systemctl restart', 'date -s', 'date --set'):
            self.assertNotIn(forbidden, source)

    def test_install_checks_time_before_any_change(self):
        script = (ROOT / 'install.sh').read_text()
        self.assertIn('time-sync.sh', script)
        self.assertLess(script.index('time-sync.sh'), script.index('dietpi-software'))
        self.assertLess(script.index('time-sync.sh'), script.index('systemctl enable --now docker'))

    def test_restore_checks_time_before_touching_containers(self):
        script = (ROOT / 'restore.sh').read_text()
        self.assertIn('time-sync.sh', script)
        self.assertLess(script.index('time-sync.sh'), script.index('docker inspect blocky'))
        self.assertLess(script.index('time-sync.sh'), script.index('stamp=$(date -u'))

    def test_update_checks_time_before_the_first_docker_call(self):
        source = (ROOT / 'scripts' / 'update.py').read_text()
        self.assertIn('check_clock(read_only=args.check)', source)
        self.assertLess(source.index('check_clock(read_only=args.check)'),
                        source.index("context = docker('context'"))

    def test_migrate_checks_time_before_reading_state(self):
        source = (ROOT / 'scripts' / 'migrate.py').read_text()
        self.assertIn('check_clock(read_only=not args.apply)', source)
        self.assertLess(source.index('check_clock(read_only=not args.apply)'),
                        source.index('state = detect()'))


if __name__ == '__main__':
    unittest.main()
