import json
import os
from pathlib import Path
import subprocess
import sys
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
        # retire() czyta polityke restartu, recover() z niej korzysta.
        fragment = (function(script, 'restart_policy_of') + function(script, 'policy_for')
                    + script[start:end] + '\n')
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
                               ('docker', DOCKER_LOG), ('stat', STAT)):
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
        clock = 'bash "$repo/scripts/time-sync.sh" --ensure-deps'
        self.assertLess(self.script.index(guard), self.script.index(clock))

    def run_abort(self, pending='', backup='', committed='false', touched='false', retired=(),
                  local_backup=''):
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
        # Wycofanie jest w abort_run; on_abort tylko wywołuje je po sygnale.
        fragment = '\n'.join([function(self.script, 'on_abort'), function(self.script, 'abort_run'),
                              function(self.script, 'recover'), function(self.script, 'restore_config'),
                              function(self.script, 'restore_monitoring')])
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    f'base={base}\n'
                    f"pending_recovery='{pending}'\n"
                    f"backup='{backup_file}'\n"
                    f"config_backup_local='{local_backup}'\n"
                    'abort_handled=false\n'
                    'completed=false\n'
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
        # Sondę DNS w fragmencie zastępuje atrapa: test nie pyta o realne nazwy.
        stub_repo = self.folder / 'stub-repo'
        (stub_repo / 'scripts').mkdir(parents=True, exist_ok=True)
        probe = stub_repo / 'scripts' / 'dnsprobe.py'
        probe.write_text('import sys\nsys.exit(0)\n')
        probe.chmod(0o755)
        # Kotwica musi wskazać blok startu, a nie wcześniejszy blok `validate_image`.
        start = self.script.index('if docker inspect blocky >/dev/null 2>&1; then',
                                  self.script.index('validate --config /app/config.yml'))
        end = self.script.index('\nretire blocky-prometheus', start)
        fragment = self.script[start:end]
        preamble = ('set -euo pipefail\n'
                    f'repo={stub_repo}\n'
                    "dns_baseline=''\n"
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


# --- atrapy dla nowych testów ---------------------------------------------

# Docker, który zna formaty inspect i potrafi zwrócić JSON kontenera.
DOCKER_FAKE = """#!/bin/sh
echo "docker $*" >> "$LOG"
case "$1" in
  ps) [ -f "$FIXTURES/names" ] && cat "$FIXTURES/names" ;;
  inspect)
    last=""
    for arg in "$@"; do last=$arg; done
    case "$*" in
      *'{{.Image}}'*) echo "${FAKE_IMAGE-sha256:deadbeef}" ;;
      *'RestartPolicy.Name'*) echo "${FAKE_POLICY-unless-stopped}" ;;
      *'MaximumRetryCount'*) echo "${FAKE_RETRY-0}" ;;
    esac
    [ -f "$FIXTURES/$last.json" ] && { cat "$FIXTURES/$last.json"; exit 0; }
    [ -f "$FIXTURES/$last.exists" ] && exit 0
    exit 1 ;;
  stop) [ "$FAKE_STOP" = fail ] && exit 1; exit 0 ;;
  restart) [ "$FAKE_RESTART" = fail ] && exit 1; exit 0 ;;
  volume)
    [ "$FAKE_VOLUME" = missing ] && exit 1
    exit 0 ;;
esac
exit 0
"""

# Stat udający własność pliku (na macOS `stat -c` nie istnieje).
STAT = """#!/bin/sh
case "$2" in
  '%U') echo "${FAKE_OWNER-root}" ;;
  '%a') echo "${FAKE_MODE-755}" ;;
esac
exit 0
"""

# df udające zależne od ścieżki.
DF = """#!/bin/sh
echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
case "$*" in
  */var/lib/docker*) echo "/dev/root 100000000 99000000 ${FAKE_DOCKER_FREE-50000000} 50% /var/lib/docker" ;;
  *) echo "/dev/root 100000000 50000000 ${FAKE_OPT_FREE-50000000} 50% /opt" ;;
esac
exit 0
"""


def region(script, start_marker, end_marker, start_from=0):
    """Fragment skryptu między dwoma znacznikami (oba ASCII)."""
    start = script.index(start_marker, start_from)
    end = script.index(end_marker, start) + len(end_marker)
    return script[start:end]


class InstallFixTests(unittest.TestCase):
    """Fixy 1.1-1.18 i 10.2: instalacja musi być odwracalna i zgodna z konfiguracją."""

    def setUp(self):
        self.script = (ROOT / 'install.sh').read_text()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)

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

    def run_bash(self, body, preamble='set -euo pipefail\n', **fakes):
        return subprocess.run(['bash', '-c', preamble + body],
                              env=self.env(**fakes), capture_output=True, text=True)

    def trap_fragment(self):
        """Fragment trapu: on_exit/on_abort + abort_run + wszystko, z czego korzystają."""
        return '\n'.join([function(self.script, 'on_exit'), function(self.script, 'on_abort'),
                          function(self.script, 'abort_run'), function(self.script, 'recover'),
                          function(self.script, 'restore_config'),
                          function(self.script, 'restore_monitoring')])

    def state_preamble(self, base='/nonexistent'):
        return ('set -euo pipefail\n'
                'stamp=STAMP\n'
                'pending_recovery=""\n'
                'backup=""\n'
                'config_backup_local=""\n'
                'config_committed=false\n'
                'blocky_touched=false\n'
                'abort_handled=false\n'
                'completed=false\n'
                f'base={base}\n')

    # --- 1.1: trap na ERR i EXIT --------------------------------------------
    def test_traps_cover_error_and_exit(self):
        for trap in ("trap 'on_abort 2' INT", "trap 'on_abort 15' TERM",
                     "trap 'on_error' ERR", "trap 'on_exit' EXIT"):
            self.assertIn(trap, self.script)

    def test_exit_trap_rolls_back_instead_of_leaving_half_installed_state(self):
        body = self.trap_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n"
        result = self.run_bash(body, self.state_preamble())
        self.assertEqual(result.returncode, 1)
        self.assertIn('Instalacja zakończyła się kodem 1', result.stderr)

    def test_successful_run_does_not_roll_back(self):
        preamble = self.state_preamble().replace('completed=false', 'completed=true')
        body = self.trap_fragment() + "\ntrap 'on_exit' EXIT\necho koniec\n"
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('Przywracam', result.stderr)

    # --- 1.2: retire() rejestruje kontener przed pierwszą mutacją ----------
    def test_retire_registers_the_container_before_the_first_mutation(self):
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-db.exists').write_text('')
        fragment = ('\n'.join([function(self.script, 'restart_policy_of'),
                                function(self.script, 'policy_for'),
                                function(self.script, 'retire')]))
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    'pending_recovery=""\n'
                    'retired_present=""\n'
                    'retired_renamed=""\n'
                    'retired_policy=""\n'
                    'trap \'echo "PENDING=$pending_recovery"\' EXIT\n')
        result = self.run_bash(fragment + '\nretire blocky-db\n', preamble, fake_stop='fail')
        # Nieudane `stop` nie może zostawić usługi bez ścieżki powrotu.
        self.assertIn('PENDING= blocky-db', result.stdout)
        self.assertNotIn('rename blocky-db blocky-db-before-STAMP', self.calls())

    # --- 1.3: mark_replaced dopiero po potwierdzeniu gotowości ------------
    def test_mark_replaced_comes_after_the_readiness_check(self):
        wait = self.script.index('wait_http http://127.0.0.1:9090/-/ready blocky-prometheus')
        mark = self.script.index('if $prometheus_ready; then mark_replaced blocky-prometheus; fi')
        self.assertLess(wait, mark)
        self.assertNotIn('mark_replaced blocky-prometheus\nretire blocky-grafana', self.script)

    def test_interrupt_in_the_readiness_window_restores_the_previous_container(self):
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-prometheus.exists').write_text('')
        (self.folder / 'blocky-prometheus-before-STAMP.exists').write_text('')
        fragment = '\n'.join([function(self.script, 'retire'), function(self.script, 'recover'),
                              function(self.script, 'mark_replaced'),
                              function(self.script, 'restart_policy_of'), function(self.script, 'policy_for'),
                              self.trap_fragment()])
        body = fragment + '\nretire blocky-prometheus\n' \
                       'docker run -d --name blocky-prometheus image\n' \
                       'on_abort 2\n'
        result = self.run_bash(body, self.state_preamble())
        self.assertEqual(result.returncode, 130)
        calls = self.calls()
        self.assertTrue(any('rename blocky-prometheus-before-STAMP blocky-prometheus' in call
                            for call in calls), calls)
        self.assertTrue(any(call.endswith('start blocky-prometheus') for call in calls), calls)

    # --- 1.4: odzysk bazy — stan kontenera i punkt montowania --------------
    def db_recovery_source(self):
        start = self.script.index("<<'PY'\nimport importlib.util, json, re, subprocess, sys")
        start = self.script.index('\n', start) + 1
        end = self.script.index('\nPY\n', start) + 1
        return self.script[start:end]

    def container_json(self, running=False, password='secret', volume=True):
        mounts = ([{'Type': 'volume', 'Name': 'blocky_db_data', 'Destination': '/var/lib/mysql'}]
                  if volume else [])
        return {'Config': {'Env': [f'MARIADB_PASSWORD={password}']},
                'Mounts': mounts,
                'State': {'Running': running}}

    def run_db_recovery(self, payload):
        self.fake('docker', DOCKER_FAKE)
        name = 'blocky-db-before-20260101T000000Z'
        (self.folder / 'names').write_text(name + '\n')
        (self.folder / f'{name}.json').write_text(json.dumps([payload]))
        env_file = self.folder / 'mariadb.env'
        env_file.write_text('MARIADB_PASSWORD=secret\n')
        return subprocess.run(
            [sys.executable, '-', str(env_file), str(ROOT / 'scripts' / 'retention.py')],
            input=self.db_recovery_source(), env=self.env(), capture_output=True, text=True)

    def test_running_retired_database_container_is_stopped_before_the_recovery(self):
        # Działający zachowany kontener na tym samym datadirze to drugi MariaDB.
        result = self.run_db_recovery(self.container_json(running=True))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'blocky-db-before-20260101T000000Z')
        self.assertTrue(any(call.startswith('docker stop') for call in self.calls()),
                        self.calls())

    def test_retired_database_container_without_the_volume_is_refused(self):
        result = self.run_db_recovery(self.container_json(volume=False))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie odtwarzam bazy automatycznie', result.stderr)

    def test_retired_database_container_with_another_password_is_refused(self):
        result = self.run_db_recovery(self.container_json(password='other'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie odtwarzam bazy automatycznie', result.stderr)

    # --- 1.5: --require-root tylko bez wolumenu bazy ------------------------
    def credentials_source(self):
        # Bez samego wywolania configure.py — interesują nas tylko argumenty.
        return region(self.script, 'db_volume_exists=false',
                      '    credentials_args+=(--require-root)\nfi\n')

    def run_credentials(self, volume=True):
        self.fake('docker', DOCKER_FAKE)
        body = self.credentials_source() + 'printf "%s\\n" "${credentials_args[@]}"\n'
        return self.run_bash(body, 'set -euo pipefail\nmonitoring=/tmp\n',
                             fake_volume='' if volume else 'missing')

    def test_require_root_is_requested_without_a_database_volume(self):
        result = self.run_credentials(volume=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--require-root', result.stdout)

    def test_require_root_is_not_requested_for_an_existing_volume(self):
        result = self.run_credentials(volume=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('--require-root', result.stdout)

    def test_database_state_is_recognised_before_configure_credentials(self):
        self.assertLess(self.script.index('db_volume_exists=false'),
                        self.script.index('credentials_args=(credentials'))

    # --- 1.6: walidacja configu przed wymianą bazy -------------------------
    def test_configuration_is_validated_before_the_database_is_replaced(self):
        validate = self.script.index('validate --config /app/config.yml')
        self.assertLess(validate, self.script.index('\nretire blocky-db\n'))

    # --- 1.7: lokalny kontekst Dockera przed --ensure-deps -----------------
    def test_local_docker_is_required_before_the_clock_check(self):
        clock = 'bash "$repo/scripts/time-sync.sh" --ensure-deps'
        self.assertLess(self.script.index('require_local_docker || exit 1'),
                        self.script.index(clock))

    # --- 1.8: miejsce w /var/lib/docker ------------------------------------
    def free_space_source(self):
        return region(self.script, 'free_kb=$(df -Pk /opt',
                      '    { echo "Za mało wolnego miejsca w /var/lib/docker (wymagane 2 GiB)."; exit 1; }\n'
                      'fi\n')

    def run_free_space(self, docker_free=50000000):
        self.fake('df', DF)
        body = self.free_space_source() + 'echo "wolne miejsce wystarcza"\n'
        return self.run_bash(body, 'set -euo pipefail\nmin_free_kb=$((2 * 1024 * 1024))\n',
                             fake_docker_free=str(docker_free))

    def test_missing_space_in_docker_directory_is_refused(self):
        result = self.run_free_space(docker_free=1000)
        self.assertEqual(result.returncode, 1)
        self.assertIn('/var/lib/docker', result.stdout + result.stderr)

    def test_enough_space_in_both_directories_passes(self):
        result = self.run_free_space()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('wolne miejsce wystarcza', result.stdout)

    # --- 1.9: polityka restartu odczytana przed retire() ------------------
    def test_restart_policy_of_the_previous_container_is_restored(self):
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-db.exists').write_text('')
        (self.folder / 'blocky-db-before-STAMP.exists').write_text('')
        fragment = '\n'.join([function(self.script, 'retire'), function(self.script, 'recover'),
                              function(self.script, 'restart_policy_of'),
                              function(self.script, 'policy_for')])
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    'pending_recovery=""\n'
                    'retired_present=""\n'
                    'retired_renamed=""\n'
                    'retired_policy=""\n')
        result = self.run_bash(fragment + '\nretire blocky-db\nrecover blocky-db\n', preamble,
                               fake_policy='on-failure', fake_retry='5')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any('update --restart=on-failure:5 blocky-db' in call
                            for call in self.calls()), self.calls())

    def test_explicit_no_restart_policy_is_restored(self):
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-db.exists').write_text('')
        (self.folder / 'blocky-db-before-STAMP.exists').write_text('')
        fragment = '\n'.join([function(self.script, 'retire'), function(self.script, 'recover'),
                              function(self.script, 'restart_policy_of'),
                              function(self.script, 'policy_for')])
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    'pending_recovery=""\n'
                    'retired_present=""\n'
                    'retired_renamed=""\n'
                    'retired_policy=""\n')
        result = self.run_bash(fragment + '\nretire blocky-db\nrecover blocky-db\n', preamble,
                               fake_policy='no')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any('update --restart=no blocky-db' in call for call in self.calls()),
                        self.calls())

    # --- 1.10: walidacja monitoringu przed podmianą ------------------------
    def test_monitoring_files_are_validated_before_the_swap(self):
        validate = self.script.index('check config /etc/prometheus/prometheus.yml')
        swap = self.script.index('install -m 0644 "$prometheus_new" "$monitoring/prometheus.yml"')
        backup = self.script.index('monitoring_backup="$base/monitoring.pre-install-$stamp"')
        self.assertLess(validate, swap)
        self.assertLess(backup, swap)

    # --- 1.11: sonda DNS po starcie Blocky ---------------------------------
    def test_functional_dns_probe_runs_after_the_healthcheck(self):
        probes = [index for index in range(len(self.script))
                  if self.script.startswith('dnsprobe.py', index)]
        self.assertTrue(probes)
        self.assertLess(self.script.index('docker exec blocky /app/blocky healthcheck'),
                        probes[-1])

    # --- 1.12: repozytorium musi należeć do roota --------------------------
    def run_units_only(self, owner='root', mode='755'):
        self.fake('stat', STAT)
        self.fake('install', INSTALL)
        self.fake('systemctl', SYSTEMCTL)
        self.fake('flock', FLOCK)
        self.fake('docker', DOCKER_LOG)
        guard = "[[ $EUID == 0 ]] || { echo 'Uruchom jako root.' >&2; exit 1; }"
        script = self.script.replace(guard, '# root guard usunięty w kopii testowej')
        script = script.replace('/etc/blockysetup', str(self.folder / 'etc-blockysetup'))
        script = script.replace('/usr/local/sbin/blockysetup-watchdog',
                                str(self.folder / 'blockysetup-watchdog'))
        script = script.replace('/etc/systemd/system/', str(self.folder / 'systemd') + '/')
        patched = self.folder / 'install-test.sh'
        patched.write_text(script)
        return subprocess.run(['bash', str(patched), '--units-only'],
                              capture_output=True, text=True,
                              env=self.env(fake_owner=owner, fake_mode=mode))

    def test_units_only_refuses_a_repository_owned_by_another_user(self):
        result = self.run_units_only(owner='operator')
        self.assertEqual(result.returncode, 1)
        self.assertIn('musi należeć do roota', result.stderr)

    def test_units_only_refuses_a_group_writable_repository(self):
        result = self.run_units_only(mode='775')
        self.assertEqual(result.returncode, 1)
        self.assertIn('zapisywalny', result.stderr)

    def test_units_only_accepts_a_root_owned_repository(self):
        result = self.run_units_only()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Zainstalowano jednostki systemd', result.stdout)

    # --- 1.13: katalog docelowy monitoringu ---------------------------------
    def test_stale_dashboards_are_removed_before_the_copy(self):
        removal = self.script.index('rm -rf "$monitoring/grafana/provisioning"')
        copy = self.script.index('cp -R "$repo/monitoring/grafana/provisioning"')
        self.assertLess(removal, copy)

    # --- 1.14: monitoring-only nie pobiera domyślnego obrazu Blocky ---------
    def test_monitoring_only_does_not_pull_the_default_blocky_image(self):
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky.exists').write_text('')
        fragment = region(self.script, 'blocky_pull_image=$blocky_image', 'done\n')
        preamble = ('set -euo pipefail\n'
                    'mode=monitoring\n'
                    'blocky_image=ghcr.io/0xerr0r/blocky:v0.38.0\n'
                    'prom_image=prom/prometheus:v3.16.0\n'
                    'grafana_image=grafana/grafana:13.4.0\n'
                    'db_image=mariadb:11.4.14\n')
        result = self.run_bash(fragment, preamble)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any('blocky:v0.38.0' in call for call in self.calls()), self.calls())

    # --- 1.15: nieudany restart nie zostawia nowej konfiguracji ------------
    def test_failed_restart_restores_the_previous_configuration(self):
        self.fake('docker', DOCKER_FAKE)
        self.fake('sleep', SLEEP)
        (self.folder / 'blocky.exists').write_text('')
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        (base / 'config.yml').write_text('nowa konfiguracja\n')
        backup_file = self.folder / 'backup.yml'
        backup_file.write_text('stara konfiguracja\n')
        start = self.script.index('if docker inspect blocky >/dev/null 2>&1; then',
                                  self.script.index('validate --config /app/config.yml'))
        end = self.script.index('\nretire blocky-prometheus', start)
        fragment = self.script[start:end]
        preamble = ('set -euo pipefail\n'
                    'blocky_was_running=true\n'
                    f"backup='{backup_file}'\n"
                    'blocky_touched=false\n'
                    'config_committed=false\n'
                    f'base={base}\n'
                    'log_opts=()\n'
                    'blocky_image=ghcr.io/0xerr0r/blocky:v0.38.0\n')
        result = self.run_bash(function(self.script, 'restore_config') + '\n' + fragment,
                               preamble, fake_restart='fail')
        self.assertEqual(result.returncode, 1)
        self.assertEqual((base / 'config.yml').read_text(), 'stara konfiguracja\n')

    # --- 1.16: tryb config.yml ---------------------------------------------
    def config_mode_source(self):
        return region(self.script, 'if [[ ! -f $base/config.yml ]]; then',
                      'chmod 0644 "$base/config.yml"\n')

    def run_config_mode(self, mode):
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        config = base / 'config.yml'
        config.write_text('ports:\n  dns: 53\n')
        config.chmod(mode)
        result = self.run_bash(self.config_mode_source(),
                               'set -euo pipefail\n'
                               f'base={base}\n'
                               f'repo={ROOT}\n'
                               'mode=all\n')
        return result, config

    def test_existing_configuration_gets_the_mode_blocky_can_read(self):
        result, config = self.run_config_mode(0o600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(config.stat().st_mode & 0o777, 0o644)

    def test_read_only_configuration_is_normalised_too(self):
        result, config = self.run_config_mode(0o400)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(config.stat().st_mode & 0o777, 0o644)

    # --- 1.17: hasło Grafany -----------------------------------------------
    def test_missing_grafana_password_with_existing_grafana_is_refused(self):
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-grafana.exists').write_text('')
        fragment = region(self.script, 'grafana_existed=false',
                          '        exit 1\n    fi\nfi\n')
        monitoring = self.folder / 'monitoring'
        monitoring.mkdir(exist_ok=True)
        result = self.run_bash(fragment,
                               'set -euo pipefail\n'
                               f'monitoring={monitoring}\n')
        self.assertEqual(result.returncode, 1)
        self.assertIn('grafana.env', result.stderr)

    def test_grafana_password_message_depends_on_the_previous_state(self):
        self.assertIn('if $grafana_existed; then', self.script)
        self.assertIn("echo 'Istniejąca Grafana: zachowano dotychczasowe hasło i dane.'",
                      self.script)

    # --- 1.18: trap zna ścieżkę kopii configu ------------------------------
    def run_abort_with_local_copy(self):
        self.fake('docker', DOCKER_FAKE)
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        (base / 'config.yml').write_text('nowa konfiguracja\n')
        local_copy = self.folder / 'config.yml.backup-STAMP'
        local_copy.write_text('stara konfiguracja\n')
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    'pending_recovery=""\n'
                    'backup=""\n'
                    f"config_backup_local='{local_copy}'\n"
                    'abort_handled=false\n'
                    'completed=false\n'
                    'config_committed=false\n'
                    'blocky_touched=false\n'
                    f'base={base}\n')
        body = self.trap_fragment() + '\non_abort 2\n'
        return self.run_bash(body, preamble), base

    def test_abort_restores_the_configuration_from_the_local_copy(self):
        # configure.py mógł zawiesić w trakcie zapisu: ścieżki jego kopii nie ma,
        # ale własna kopia sprzed wywołania jest.
        result, base = self.run_abort_with_local_copy()
        self.assertEqual(result.returncode, 130)
        self.assertEqual((base / 'config.yml').read_text(), 'stara konfiguracja\n')

    # --- 13.1: przerwanie w trakcie zapisu configu ------------------------
    def test_interrupted_configuration_write_is_rolled_back(self):
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        (base / 'config.yml').write_text('stara konfiguracja\n')
        local_copy = self.folder / 'config.yml.backup-STAMP'
        local_copy.write_text('stara konfiguracja\n')
        preamble = self.state_preamble(base).replace('config_backup_local=""',
                                                     f"config_backup_local='{local_copy}'")
        body = self.trap_fragment() + "\ntrap 'on_exit' EXIT\n" \
                                    "printf 'u' > \"$base/config.yml\"\nexit 1\n"
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1)
        self.assertEqual((base / 'config.yml').read_text(), 'stara konfiguracja\n')

    # --- 10.2: cel scrape'a z ports.http -----------------------------------
    def test_prometheus_target_comes_from_ports_http(self):
        self.fake('docker', DOCKER_FAKE)
        base = self.folder / 'base'
        monitoring = base / 'monitoring'
        monitoring.mkdir(parents=True)
        (base / 'config.yml').write_text('ports:\n  dns: 53\n  http: 192.168.1.5:4000\n')
        fragment = region(self.script, 'monitoring_backup="$base/monitoring.pre-install-$stamp"',
                          'find "$monitoring/grafana" -type f -exec chmod 644 {} +\n')
        preamble = ('set -euo pipefail\n'
                    f'base={base}\n'
                    f'monitoring={monitoring}\n'
                    f'repo={ROOT}\n'
                    'prom_image=prom/prometheus:v3.16.0\n'
                    'stamp=STAMP\n')
        result = self.run_bash(fragment, preamble)
        self.assertEqual(result.returncode, 0, result.stderr)
        deployed = (monitoring / 'prometheus.yml').read_text()
        self.assertIn("targets: ['192.168.1.5:4000']", deployed)
        self.assertEqual((monitoring / 'prometheus.yml').stat().st_mode & 0o777, 0o644)
