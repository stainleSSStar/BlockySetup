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



DOCKER_CONTEXT = """#!/bin/sh
echo "$*" >> "$LOG"
case "$1" in
  context)
    case "$2" in
      show) [ "$FAKE_CONTEXT_SHOW" = fail ] && exit 1; echo "${FAKE_CONTEXT_NAME-default}"; exit 0 ;;
      inspect) [ "$FAKE_CONTEXT_INSPECT" = fail ] && exit 1; echo "${FAKE_ENDPOINT-unix:///var/run/docker.sock}"; exit 0 ;;
    esac
    ;;
esac
exit 0
"""

DOCKER_BLOCKY = """#!/bin/sh
echo "$*" >> "$LOG"
case "$1" in
  inspect) [ -f "$FIXTURES/$2.exists" ] && exit 0 || exit 1 ;;
  exec)
    case "$*" in
      *healthcheck*) [ "$FAKE_HEALTHCHECK" = ok ] && exit 0 || exit 1 ;;
      *log_entries*) [ "$FAKE_SCHEMA" = ok ] && exit 0 || exit 1 ;;
    esac
    exit 1 ;;
esac
exit 0
"""

SLEEP = """#!/bin/sh
exit 0
"""


def function(script, name):
    """Funkcja z install.sh wraz z ciałem, aż do domykającego nawiasu w kolumnie zero."""
    start = script.index(f'{name}() {{')
    end = script.index('\n}\n', start) + len('\n}\n')
    return script[start:end]


class InstallGuardTests(unittest.TestCase):
    """Nowe zabezpieczenia instalatora: lokalny Docker, wycofanie po sygnale, zatrzymany blocky."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.script = (ROOT / 'install.sh').read_text()

    def fake(self, name, body):
        path = self.folder / name
        path.write_text(body)
        path.chmod(0o755)

    def calls(self):
        log = self.folder / 'calls.log'
        return log.read_text().splitlines() if log.exists() else []

    def env(self, **fakes):
        env = dict(os.environ, PATH=f'{self.folder}:{os.environ["PATH"]}',
                   LOG=str(self.folder / 'calls.log'), FIXTURES=str(self.folder))
        env.update({key.upper(): value for key, value in fakes.items()})
        return env

    def run_local_docker(self, **fakes):
        self.fake('docker', DOCKER_CONTEXT)
        fragment = function(self.script, 'require_local_docker')
        return subprocess.run(
            ['bash', '-c', 'set -euo pipefail\n' + fragment + '\nrequire_local_docker || exit 1\n'],
            env=self.env(**fakes), capture_output=True, text=True)

    def test_local_socket_is_accepted(self):
        result = self.run_local_docker()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_remote_endpoint_is_refused(self):
        result = self.run_local_docker(fake_endpoint='tcp://192.0.2.10:2375')
        self.assertEqual(result.returncode, 1)
        self.assertIn('wymaga lokalnego /var/run/docker.sock', result.stderr)

    def test_unreadable_context_is_refused(self):
        result = self.run_local_docker(fake_context_show='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się odczytać kontekstu', result.stderr)

    def test_unreadable_endpoint_is_refused(self):
        result = self.run_local_docker(fake_context_inspect='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('punktu końcowego', result.stderr)

    def test_remote_docker_environment_is_refused_before_the_clock_check(self):
        guard = 'if [[ -n ${DOCKER_HOST-} || -n ${DOCKER_CONTEXT-} ]]; then'
        self.assertIn(guard, self.script)
        self.assertLess(self.script.index(guard), self.script.index('time-sync.sh'))

    def run_abort(self, pending='', backup='', committed='false', touched='false', retired=()):
        self.fake('docker', DOCKER)
        for name in retired:
            (self.folder / f'{name}.exists').write_text('')
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        (base / 'config.yml').write_text('nowa konfiguracja\n')
        backup_file = ''
        if backup:
            backup_file = self.folder / 'backup.yml'
            backup_file.write_text('stara konfiguracja\n')
        fragment = '\n'.join([function(self.script, 'on_abort'), function(self.script, 'recover'),
                              function(self.script, 'restore_config')])
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    f'base={base}\n'
                    f"pending_recovery='{pending}'\n"
                    f"backup='{backup_file}'\n"
                    f'config_committed={committed}\n'
                    f'blocky_touched={touched}\n')
        result = subprocess.run(['bash', '-c', preamble + fragment + '\non_abort 2\n'],
                                env=self.env(), capture_output=True, text=True)
        return result, base

    def test_abort_restores_retired_containers_without_successors(self):
        result, _ = self.run_abort(pending='blocky-db blocky-prometheus',
                                   retired=('blocky-db-before-STAMP', 'blocky-prometheus-before-STAMP'))
        self.assertEqual(result.returncode, 130)
        calls = self.calls()
        self.assertIn('rename blocky-db-before-STAMP blocky-db', calls)
        self.assertIn('start blocky-db', calls)
        self.assertIn('rename blocky-prometheus-before-STAMP blocky-prometheus', calls)
        self.assertIn('start blocky-prometheus', calls)

    def test_abort_does_not_touch_replaced_containers(self):
        result, _ = self.run_abort(pending='', retired=('blocky-db-before-STAMP',))
        self.assertEqual(result.returncode, 130)
        self.assertEqual(self.calls(), [])

    def test_abort_restores_uncommitted_configuration_and_restarts_blocky(self):
        result, base = self.run_abort(backup='yes', touched='true')
        self.assertEqual(result.returncode, 130)
        self.assertEqual((base / 'config.yml').read_text(), 'stara konfiguracja\n')
        self.assertIn('restart blocky', self.calls())

    def test_abort_keeps_committed_configuration(self):
        # Blocky potwierdził nową konfigurację: przerwanie monitoringu jej nie cofa.
        result, base = self.run_abort(backup='yes', committed='true', touched='true')
        self.assertEqual(result.returncode, 130)
        self.assertEqual((base / 'config.yml').read_text(), 'nowa konfiguracja\n')
        self.assertNotIn('restart blocky', self.calls())

    def test_abort_never_starts_a_deliberately_stopped_blocky(self):
        result, base = self.run_abort(backup='yes', touched='false')
        self.assertEqual(result.returncode, 130)
        self.assertEqual((base / 'config.yml').read_text(), 'stara konfiguracja\n')
        self.assertNotIn('restart blocky', self.calls())
        self.assertNotIn('start blocky', self.calls())

    def run_blocky_step(self, was_running, backup='', fixtures=('blocky',), **fakes):
        self.fake('docker', DOCKER_BLOCKY)
        self.fake('sleep', SLEEP)
        for name in fixtures:
            (self.folder / f'{name}.exists').write_text('')
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        (base / 'config.yml').write_text('nowa konfiguracja\n')
        backup_file = ''
        if backup:
            backup_file = self.folder / 'backup.yml'
            backup_file.write_text('stara konfiguracja\n')
        # Kotwica musi wskazać blok startu, a nie wcześniejszy blok `validate_image`.
        start = self.script.index('if docker inspect blocky >/dev/null 2>&1; then',
                                  self.script.index('validate --config /app/config.yml'))
        end = self.script.index('\nretire blocky-prometheus', start)
        fragment = self.script[start:end]
        preamble = ('set -euo pipefail\n'
                    f'blocky_was_running={was_running}\n'
                    f"backup='{backup_file}'\n"
                    'blocky_touched=false\n'
                    'config_committed=false\n'
                    f'base={base}\n'
                    'log_opts=()\n'
                    'blocky_image=ghcr.io/0xerr0r/blocky:v0.38.0\n')
        # Domyślnie healthcheck i schemat przechodzą; test może je wywrócić.
        fakes = {'fake_healthcheck': 'ok', 'fake_schema': 'ok', **fakes}
        result = subprocess.run(['bash', '-c', preamble + function(self.script, 'restore_config')
                                 + '\n' + fragment],
                                env=self.env(**fakes), capture_output=True, text=True)
        return result, base

    def test_stopped_blocky_is_left_stopped(self):
        result, _ = self.run_blocky_step('false')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertNotIn('start blocky', calls)
        self.assertNotIn('restart blocky', calls)
        self.assertFalse(any('healthcheck' in call for call in calls))
        self.assertIn('zostawiam go zatrzymanym', result.stderr)
        self.assertIn('pominięta', result.stderr)

    def test_running_blocky_is_started_when_the_configuration_is_unchanged(self):
        result, _ = self.run_blocky_step('true')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertIn('start blocky', calls)
        self.assertNotIn('restart blocky', calls)
        self.assertTrue(any('healthcheck' in call for call in calls))

    def test_running_blocky_is_restarted_when_the_configuration_changed(self):
        result, _ = self.run_blocky_step('true', backup='yes')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('restart blocky', self.calls())

    def test_failed_healthcheck_restores_the_configuration(self):
        result, base = self.run_blocky_step('true', backup='yes', fake_healthcheck='fail')
        self.assertEqual(result.returncode, 1)
        self.assertEqual((base / 'config.yml').read_text(), 'stara konfiguracja\n')
        self.assertIn('restart blocky', self.calls())

    def test_new_blocky_container_is_created_with_the_managed_label(self):
        result, _ = self.run_blocky_step('true', fixtures=())
        self.assertEqual(result.returncode, 0, result.stderr)
        run_call = next(call for call in self.calls() if call.startswith('run -d --name blocky'))
        self.assertIn('--label io.blockysetup.managed=true', run_call)

    def test_new_blocky_container_is_created_with_hardened_flags(self):
        # Blocky dostaje wszystkie capability poza NET_BIND_SERVICE i limit procesów, ale bez
        # no-new-privileges: obraz wiąże port 53 przez file-caps na binarce (UID 100).
        result, _ = self.run_blocky_step('true', fixtures=())
        self.assertEqual(result.returncode, 0, result.stderr)
        run_call = next(call for call in self.calls() if call.startswith('run -d --name blocky'))
        self.assertIn('--cap-drop ALL', run_call)
        self.assertIn('--cap-add NET_BIND_SERVICE', run_call)
        self.assertIn('--pids-limit 512', run_call)
        self.assertNotIn('no-new-privileges', run_call)


class InstallHardeningTests(unittest.TestCase):
    """Flagi utwardzenia kontenerów: limity procesów, no-new-privileges, capability, telemetria."""

    LIMITS = (('blocky', 512), ('blocky-db', 1024), ('blocky-prometheus', 256), ('blocky-grafana', 512))

    def setUp(self):
        self.script = (ROOT / 'install.sh').read_text()

    def run_command(self, name):
        """Polecenie `docker run -d --name <name>` wraz z liniami kontynuacji."""
        start = self.script.index(f'docker run -d --name {name} ')
        lines = []
        for line in self.script[start:].splitlines():
            lines.append(line)
            if not line.rstrip().endswith('\\'):
                break
        return '\n'.join(lines)

    def test_every_container_has_a_process_limit(self):
        for name, limit in self.LIMITS:
            self.assertIn(f'--pids-limit {limit}', self.run_command(name))

    def test_only_blocky_runs_without_no_new_privileges(self):
        self.assertNotIn('no-new-privileges', self.run_command('blocky'))
        for name in ('blocky-db', 'blocky-prometheus', 'blocky-grafana'):
            self.assertIn('--security-opt no-new-privileges', self.run_command(name))

    def test_blocky_drops_every_capability_except_binding_port_53(self):
        command = self.run_command('blocky')
        self.assertIn('--cap-drop ALL', command)
        self.assertIn('--cap-add NET_BIND_SERVICE', command)
        # Powód braku no-new-privileges musi zostać w kodzie, nie tylko w dokumentacji.
        self.assertIn('file-caps', self.script)

    def test_grafana_telemetry_is_disabled(self):
        command = self.run_command('blocky-grafana')
        for variable in ('GF_ANALYTICS_REPORTING_ENABLED=false',
                         'GF_ANALYTICS_CHECK_FOR_UPDATES=false',
                         'GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false',
                         'GF_ANALYTICS_FEEDBACK_LINKS_ENABLED=false'):
            self.assertIn(variable, command)


if __name__ == '__main__':
    unittest.main()
