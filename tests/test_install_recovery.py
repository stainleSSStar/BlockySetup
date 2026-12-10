import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

DOCKER = """#!/bin/sh
echo "$*" >> "$LOG"
case "$1" in
  inspect) [ -f "$FIXTURES/$2.exists" ] && exit 0 || exit 1 ;;
esac
exit 0
"""

# Atrapy dla trybu --units-only: install tworzy katalog dla repo.env, reszta tylko loguje.
INSTALL = """#!/bin/sh
echo "install $*" >> "$LOG"
[ "$1" = "-d" ] && mkdir -p "$4"
exit 0
"""

SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$LOG"
exit 0
"""

FLOCK = """#!/bin/sh
exit 0
"""

DOCKER_LOG = """#!/bin/sh
echo "docker $*" >> "$LOG"
exit 0
"""


class InstallRecoveryTests(unittest.TestCase):
    """retire()/recover() decide what survives an interrupted container replacement."""

    def run_fragment(self, existing, retired_exists=False):
        script = (ROOT / 'install.sh').read_text()
        start = script.index('retire() {')
        end = script.index('\nretire blocky-db', start)
        fragment = script[start:end] + '\n'
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'docker').write_text(DOCKER)
            (folder / 'docker').chmod(0o755)
            for name in existing:
                (folder / f'{name}.exists').write_text('')
            if retired_exists:
                (folder / 'blocky-db-before-STAMP.exists').write_text('')
            env = dict(os.environ, PATH=f'{folder}:{os.environ["PATH"]}',
                       LOG=str(folder / 'calls.log'), FIXTURES=str(folder))
            result = subprocess.run(
                ['bash', '-c', 'set -euo pipefail; stamp=STAMP\n' + fragment + '\n' + self.command],
                capture_output=True, text=True, env=env)
            calls = (folder / 'calls.log').read_text().splitlines() if (folder / 'calls.log').exists() else []
            return result, calls

    command = ''

    def test_retire_keeps_old_container_instead_of_removing_it(self):
        self.command = 'retire blocky-db'
        result, calls = self.run_fragment(['blocky-db'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('stop --timeout 60 blocky-db', calls)
        self.assertIn('rename blocky-db blocky-db-before-STAMP', calls)
        self.assertIn('update --restart=no blocky-db-before-STAMP', calls)
        self.assertFalse(any(call.startswith('rm ') for call in calls))

    def test_retire_is_a_no_op_without_container(self):
        self.command = 'retire blocky-db'
        result, calls = self.run_fragment([])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call.startswith(('stop ', 'rename ', 'update ', 'rm ')) for call in calls))

    def test_recover_restores_previous_container(self):
        self.command = 'recover blocky-db'
        result, calls = self.run_fragment([], retired_exists=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('rm -f blocky-db', calls)
        self.assertIn('rename blocky-db-before-STAMP blocky-db', calls)
        self.assertIn('update --restart=unless-stopped blocky-db', calls)
        self.assertIn('start blocky-db', calls)

    def test_recover_without_previous_container_only_removes_the_new_one(self):
        self.command = 'recover blocky-db'
        result, calls = self.run_fragment([])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('rm -f blocky-db', calls)
        self.assertFalse(any(call.startswith('rename ') for call in calls))

    def test_units_only_installs_units_without_touching_containers(self):
        # Włączenie watchdoga na działającym serwerze nie może odtwarzać kontenerów ani
        # instalować pakietów dla zegara — to byłaby przerwa w DNS.
        guard = "[[ $EUID == 0 ]] || { echo 'Uruchom jako root.' >&2; exit 1; }"
        script = (ROOT / 'install.sh').read_text()
        self.assertIn(guard, script)
        script = script.replace(guard, '# root guard usunięty w kopii testowej')
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            script = script.replace('/etc/blockysetup', str(folder / 'etc-blockysetup'))
            script = script.replace('/usr/local/sbin/blockysetup-watchdog',
                                    str(folder / 'blockysetup-watchdog'))
            script = script.replace('/etc/systemd/system/', str(folder / 'systemd') + '/')
            for name, body in (('install', INSTALL), ('systemctl', SYSTEMCTL), ('flock', FLOCK),
                               ('docker', DOCKER_LOG)):
                (folder / name).write_text(body)
                (folder / name).chmod(0o755)
            (folder / 'scripts').mkdir()
            stub = folder / 'scripts' / 'time-sync.sh'
            stub.write_text('#!/bin/sh\necho "time-sync" >> "$LOG"\nexit 0\n')
            stub.chmod(0o755)
            patched = folder / 'install-test.sh'
            patched.write_text(script)
            env = dict(os.environ, PATH=f'{folder}:{os.environ["PATH"]}', LOG=str(folder / 'calls.log'))
            result = subprocess.run(['bash', str(patched), '--units-only', '--with-watchdog'],
                                    capture_output=True, text=True, env=env)
            calls = (folder / 'calls.log').read_text().splitlines() if (folder / 'calls.log').exists() else []
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(call.startswith('install -m 0755') and 'scripts/watchdog.sh' in call
                            for call in calls))
        self.assertIn('systemctl daemon-reload', calls)
        self.assertIn('systemctl enable --now blockysetup-watchdog.timer', calls)
        self.assertFalse(any(call.startswith('docker') for call in calls))
        self.assertFalse(any(call.startswith('time-sync') for call in calls))
        self.assertFalse(any(call.startswith('flock') for call in calls))


if __name__ == '__main__':
    unittest.main()
