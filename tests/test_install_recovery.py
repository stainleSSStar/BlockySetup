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
  inspect)
    last=""
    for arg in "$@"; do last=$arg; done
    case "$*" in
      *'{{.State.Running}}'*) echo "${FAKE_RUNNING-false}" ;;
      *'io.blockysetup.managed'*) [ -f "$FIXTURES/$last.foreign" ] && echo '' || echo true ;;
    esac
    [ -f "$FIXTURES/$last.exists" ] && exit 0 || exit 1 ;;
  start) [ "$FAKE_START" = fail ] && exit 1; exit 0 ;;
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
case "$*" in
  *'io.blockysetup.managed'*) echo true ;;
esac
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
                    + container_helpers(script)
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
        # Kontener o nazwie blocky-db to nasz niedokończony następca: wycofanie
        # kasuje go, ale tylko po potwierdzeniu, że należy do tej instalacji.
        result, calls = self.run_fragment(['blocky-db'], retired_exists=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('rm -f blocky-db', calls)
        self.assertIn('rename blocky-db-before-STAMP blocky-db', calls)
        self.assertIn('update --restart=unless-stopped blocky-db', calls)
        self.assertIn('start blocky-db', calls)

    def test_recover_without_previous_container_only_removes_the_new_one(self):
        self.command = 'recover blocky-db'
        result, calls = self.run_fragment(['blocky-db'])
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
  inspect)
    last=""
    for arg in "$@"; do last=$arg; done
    case "$*" in
      *'{{.State.Running}}'*) echo "${FAKE_RUNNING-false}" ;;
      *'io.blockysetup.managed'*) [ -f "$FIXTURES/$last.foreign" ] && echo '' || echo true ;;
    esac
    [ -f "$FIXTURES/$last.exists" ] && exit 0 || exit 1 ;;
  run)
    # Demon tworzy kontener, zanim start się powiedzie albo nie: po
    # nieudanym `docker run` nazwa wciąż może należeć do naszego kontenera.
    name=""
    previous=""
    for arg in "$@"; do
      [ "$previous" = "--name" ] && name=$arg
      previous=$arg
    done
    [ -n "$name" ] && touch "$FIXTURES/$name.exists"
    [ "$FAKE_RUN" = fail ] && exit 1
    exit 0 ;;
  stop) [ "$FAKE_STOP" = fail ] && exit 1; exit 0 ;;
  update) [ "$FAKE_UPDATE" = fail ] && exit 1; exit 0 ;;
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


def monitoring_functions(script):
    """Funkcje wycofania monitoringu: stan usługi i przywracanie plików."""
    return (function(script, 'service_replaced') + function(script, 'service_removed')
            + function(script, 'restore_monitoring'))


def journal_reader(script):
    """Odczyt dziennika odzysku: pomija nazwy kontenerów, które już zniknęły."""
    return function(script, 'read_recovery_journal')


def container_helpers(script):
    """Pomocnicze odczyty stanu kontenera: fail closed, gdy stanu nie da się potwierdzić."""
    return '\n'.join([function(script, 'container_status'),
                      function(script, 'container_is_managed'),
                      function(script, 'wait_container_stopped'),
                      function(script, 'remove_new_container')])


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
        # python3 z tego samego środowiska co test (z PyYAML dla dashboardów).
        env = dict(os.environ,
                   PATH=f'{self.folder}:{Path(sys.executable).parent}:{os.environ["PATH"]}',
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
        fragment = '\n'.join([function(self.script, 'on_abort'),
                              function(self.script, 'something_touched'),
                              function(self.script, 'abort_run'), journal_reader(self.script),
                           container_helpers(self.script), function(self.script, 'recover'),
                              function(self.script, 'restore_config'),
                              monitoring_functions(self.script)])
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


# --- atrapy dla rundy 2 ----------------------------------------------------

# `install`, które kopiuje tylko część pliku (symulacja braku miejsca na dysku).
INSTALL_PARTIAL = """#!/bin/sh
echo "install $*" >> "$LOG"
src=$3 dst=$4
head -c 4 "$src" > "$dst"
exit 0
"""

# `install`, które kopiuje plik w całości.
INSTALL_FULL = """#!/bin/sh
echo "install $*" >> "$LOG"
src=$3 dst=$4
cat "$src" > "$dst"
exit 0
"""

# `cp`, które tworzy miejsce docelowe, ale niczego nie kopiuje (przerwane `cp`).
CP_EMPTY = """#!/bin/sh
echo "cp $*" >> "$LOG"
for last; do :; done
case "$last" in
  *.yml) : > "$last" ;;
  *) mkdir -p "$last" ;;
esac
exit 0
"""

# `cp`, które kopiuje w całości i loguje wywołanie (kolejność wycofania).
CP_LOG = """#!/bin/sh
echo "cp $*" >> "$LOG"
exec /bin/cp "$@"
"""

# `sync` — na macOS `sync` nie przyjmuje argumentów.
SYNC = """#!/bin/sh
exit 0
"""

# `ss` udający zajęty port.
SS = """#!/bin/sh
echo "ss $*" >> "$LOG"
case "$*" in
  *":$FAKE_SS_PORT"*) echo "udp UNCONN 0 0 127.0.0.1:$FAKE_SS_PORT 0.0.0.0:*" ;;
esac
exit 0
"""

# `stat`, który zwraca własność i tryb zależne od nazwy pliku.
STAT_BY_NAME = """#!/bin/sh
name=$(basename "$4")
case "$2" in
  '%U') [ -f "$FIXTURES/$name.owner" ] && cat "$FIXTURES/$name.owner" || echo root ;;
  '%a') [ -f "$FIXTURES/$name.mode" ] && cat "$FIXTURES/$name.mode" || echo 755 ;;
esac
exit 0
"""

try:
    import yaml  # noqa: F401
    HAVE_YAML = True
except ImportError:  # pragma: no cover - zależne od środowiska
    HAVE_YAML = False


class InstallRound2Tests(unittest.TestCase):
    """Runda 2: atomowe kopie, kolejność wycofania, bramki flag i kontrole."""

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
        # python3 z tego samego środowiska co test (z PyYAML dla dashboardów).
        env = dict(os.environ,
                   PATH=f'{self.folder}:{Path(sys.executable).parent}:{os.environ["PATH"]}',
                   LOG=str(self.folder / 'calls.log'), FIXTURES=str(self.folder))
        env.update({key.upper(): value for key, value in fakes.items()})
        return env

    def run_bash(self, body, preamble='set -euo pipefail\n', **fakes):
        return subprocess.run(['bash', '-c', preamble + body],
                              env=self.env(**fakes), capture_output=True, text=True)

    # --- 1. atomowa kopia konfiguracji --------------------------------------
    def config_backup_source(self):
        return region(self.script, 'config_backup_local=', '\ndns_baseline=')

    def run_config_backup(self, install_body):
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        (base / 'config.yml').write_text('stara konfiguracja\n')
        self.fake('install', install_body)
        self.fake('sync', SYNC)
        body = self.config_backup_source() + '\nprintf "%s\\n" "$config_backup_ready"\n'
        preamble = ('set -euo pipefail\n'
                    f'base={base}\n'
                    'stamp=STAMP\n'
                    'config_backup_ready=false\n')
        return self.run_bash(body, preamble), base

    def test_incomplete_config_backup_aborts_the_install(self):
        # Przerwane `install` zostawia uciętą kopię — bez niej configure.py zmieni
        # aktywną konfigurację bez bufora, więc instalacja musi się przerwać.
        result, base = self.run_config_backup(INSTALL_PARTIAL)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('przerywam instalację', result.stderr)
        self.assertFalse((base / 'config.yml.backup-STAMP').exists())
        self.assertFalse((base / '.config.yml.backup.tmp').exists())
    def test_complete_config_backup_is_marked_ready(self):
        result, base = self.run_config_backup(INSTALL_FULL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('true', result.stdout)
        backup = base / 'config.yml.backup-STAMP'
        self.assertTrue(backup.exists())
        self.assertEqual(backup.read_text(), 'stara konfiguracja\n')

    def test_incomplete_config_backup_does_not_touch_the_live_configuration(self):
        base = self.folder / 'base'
        base.mkdir()
        (base / 'config.yml').write_text('nowa konfiguracja\n')
        partial = self.folder / 'config.yml.backup-STAMP'
        partial.write_text('sta')
        body = (function(self.script, 'restore_config')
                + '\nrestore_config "$config_backup_local" || exit 3\n')
        preamble = ('set -euo pipefail\n'
                    f'base={base}\n'
                    f"config_backup_local='{partial}'\n"
                    'config_backup_ready=false\n'
                    "backup=''\n")
        result = self.run_bash(body, preamble)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((base / 'config.yml').read_text(), 'nowa konfiguracja\n')

    # --- 2. atomowa kopia monitoringu ---------------------------------------
    def monitoring_backup_source(self):
        return (function(self.script, 'copy_directory_complete') + '\n'
                + region(self.script, 'monitoring_backup=', '\nprometheus_new='))

    def run_monitoring_backup(self, cp_body):
        monitoring = self.folder / 'monitoring'
        (monitoring / 'grafana' / 'provisioning').mkdir(parents=True)
        (monitoring / 'grafana' / 'provisioning' / 'ds.yml').write_text('live\n')
        (monitoring / 'grafana' / 'dashboards').mkdir(parents=True)
        (monitoring / 'prometheus.yml').write_text('live prometheus\n')
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        self.fake('cp', cp_body)
        body = (self.monitoring_backup_source()
                + '\nprintf "%s\\n" "$monitoring_backup_ready"\n')
        preamble = ('set -euo pipefail\n'
                    f'base={base}\n'
                    f'monitoring={monitoring}\n'
                    'stamp=STAMP\n'
                    'monitoring_backup_ready=false\n')
        return self.run_bash(body, preamble), base

    def test_incomplete_monitoring_backup_aborts_the_install(self):
        # Niekompletna kopia nie może być buforem wycofania: podmiana plików
        # monitoringu musi dać się cofnąć, więc instalacja przerywa.
        result, base = self.run_monitoring_backup(CP_EMPTY)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('przerywam instalację', result.stderr)
        self.assertFalse((base / 'monitoring.pre-install-STAMP').exists())
        self.assertFalse((base / '.monitoring.pre-install.tmp').exists())
    def test_complete_monitoring_backup_is_marked_ready(self):
        result, base = self.run_monitoring_backup(CP_LOG)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('true', result.stdout)
        backup = base / 'monitoring.pre-install-STAMP'
        self.assertTrue(backup.exists())
        self.assertTrue((backup / 'provisioning' / 'ds.yml').exists())

    def test_incomplete_monitoring_backup_does_not_touch_the_live_files(self):
        monitoring = self.folder / 'monitoring'
        (monitoring / 'grafana' / 'provisioning').mkdir(parents=True)
        (monitoring / 'grafana' / 'provisioning' / 'ds.yml').write_text('live\n')
        backup = self.folder / 'backup'
        (backup / 'provisioning').mkdir(parents=True)
        (backup / 'provisioning' / 'old.yml').write_text('old\n')
        body = monitoring_functions(self.script) + '\nrestore_monitoring\n'
        preamble = ('set -euo pipefail\n'
                    f'monitoring={monitoring}\n'
                    f'monitoring_backup={backup}\n'
                    'monitoring_backup_ready=false\n')
        result = self.run_bash(body, preamble)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((monitoring / 'grafana' / 'provisioning' / 'ds.yml').read_text(),
                         'live\n')
        self.assertFalse((monitoring / 'grafana' / 'provisioning' / 'old.yml').exists())

    def test_monitoring_restore_keeps_the_mounted_directory_and_writes_in_place(self):
        monitoring = self.folder / 'monitoring'
        (monitoring / 'grafana' / 'provisioning').mkdir(parents=True)
        (monitoring / 'grafana' / 'provisioning' / 'live.yml').write_text('live\n')
        (monitoring / 'grafana' / 'dashboards').mkdir(parents=True)
        (monitoring / 'prometheus.yml').write_text('live prometheus\n')
        backup = self.folder / 'backup'
        (backup / 'provisioning').mkdir(parents=True)
        (backup / 'provisioning' / 'old.yml').write_text('old\n')
        (backup / 'prometheus.yml').write_text('old prometheus\n')
        directory_inode = (monitoring / 'grafana' / 'provisioning').stat().st_ino
        file_inode = (monitoring / 'prometheus.yml').stat().st_ino
        body = monitoring_functions(self.script) + '\nrestore_monitoring\n'
        preamble = ('set -euo pipefail\n'
                    f'monitoring={monitoring}\n'
                    f'monitoring_backup={backup}\n'
                    'monitoring_backup_ready=true\n')
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Katalog jest zamontowany przez Grafanę: podmiana inode'u zerwałaby mount.
        self.assertEqual((monitoring / 'grafana' / 'provisioning').stat().st_ino,
                         directory_inode)
        self.assertEqual((monitoring / 'prometheus.yml').stat().st_ino, file_inode)
        self.assertEqual((monitoring / 'grafana' / 'provisioning' / 'old.yml').read_text(),
                         'old\n')
        self.assertFalse((monitoring / 'grafana' / 'provisioning' / 'live.yml').exists())
        self.assertEqual((monitoring / 'prometheus.yml').read_text(), 'old prometheus\n')

    # --- 3. kolejność wycofania i kontenery archiwalne -----------------------
    def abort_fragment(self):
        return '\n'.join([function(self.script, 'on_abort'),
                           function(self.script, 'something_touched'),
                           function(self.script, 'abort_run'), journal_reader(self.script),
                           container_helpers(self.script),
                           function(self.script, 'restart_policy_of'),
                           function(self.script, 'policy_for'),
                           function(self.script, 'recover'),
                           function(self.script, 'restore_config'),
                           function(self.script, 'copy_directory_complete'),
                           monitoring_functions(self.script)])

    def abort_preamble(self, pending='', archival='', monitoring_backup='', ready='true'):
        return ('set -euo pipefail\n'
                'stamp=STAMP\n'
                f"pending_recovery='{pending}'\n"
                "backup=''\n"
                "config_backup_local=''\n"
                'config_backup_ready=false\n'
                f'monitoring_backup_ready={ready}\n'
                f"archival_stopped='{archival}'\n"
                'config_committed=false\n'
                'blocky_touched=false\n'
                'abort_handled=false\n'
                'completed=false\n'
                f'base={self.folder / "base"}\n'
                f'monitoring={self.folder / "monitoring"}\n'
                f'monitoring_backup={monitoring_backup}\n')

    def test_monitoring_files_are_restored_before_the_containers_are_recovered(self):
        self.fake('docker', DOCKER_LOG)
        self.fake('cp', CP_LOG)
        monitoring = self.folder / 'monitoring'
        (monitoring / 'grafana' / 'provisioning').mkdir(parents=True)
        (monitoring / 'grafana' / 'provisioning' / 'live.yml').write_text('live\n')
        backup = self.folder / 'backup'
        (backup / 'provisioning').mkdir(parents=True)
        (backup / 'provisioning' / 'old.yml').write_text('old\n')
        preamble = self.abort_preamble(pending=' blocky-db', monitoring_backup=backup)
        result = self.run_bash(self.abort_fragment() + '\non_abort 2\n', preamble)
        self.assertEqual(result.returncode, 130)
        calls = self.calls()
        copy_index = next(index for index, call in enumerate(calls) if call.startswith('cp '))
        rename_index = next(index for index, call in enumerate(calls)
                            if 'rename blocky-db-before-STAMP blocky-db' in call)
        self.assertLess(copy_index, rename_index)

    def test_stopped_archival_database_container_is_started_on_abort(self):
        self.fake('docker', DOCKER_FAKE)
        preamble = self.abort_preamble(
            archival=' blocky-db-before-20260101T000000Z')
        result = self.run_bash(self.abort_fragment() + '\non_abort 2\n', preamble)
        self.assertEqual(result.returncode, 130)
        self.assertIn('docker start blocky-db-before-20260101T000000Z', self.calls())

    def test_archival_database_container_is_left_stopped_when_the_successor_runs(self):
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-db.exists').write_text('')
        preamble = self.abort_preamble(
            archival=' blocky-db-before-20260101T000000Z')
        result = self.run_bash(self.abort_fragment() + '\non_abort 2\n', preamble,
                               fake_running='true')
        self.assertEqual(result.returncode, 130)
        self.assertNotIn('docker start blocky-db-before-20260101T000000Z', self.calls())

    # --- 4. kontrola własności plików wykonywanych jako root ---------------
    def fake_repo(self, executable_update=True):
        repo = self.folder / 'repo'
        (repo / 'scripts').mkdir(parents=True, exist_ok=True)
        (repo / 'systemd').mkdir(parents=True, exist_ok=True)
        (repo / 'update.sh').write_text('#!/bin/sh\nexit 0\n')
        (repo / 'update.sh').chmod(0o755 if executable_update else 0o644)
        (repo / 'restore.sh').write_text('#!/bin/sh\nexit 0\n')
        (repo / 'migrate.sh').write_text('#!/bin/sh\nexit 0\n')
        (repo / 'install.sh').write_text('#!/bin/sh\nexit 0\n')
        (repo / 'update-docker-engine.sh').write_text('#!/bin/sh\nexit 0\n')
        for name in ('update.py', 'watchdog.sh', 'time-sync.sh', 'retention.py',
                     'dnsprobe.py', 'prometheus_target.py', 'configure.py',
                     'check-containers.py', 'migrate.py'):
            (repo / 'scripts' / name).write_text('#!/bin/sh\nexit 0\n')
        for name in ('blockysetup-update-check.service', 'blockysetup-watchdog.service',
                     'blockysetup-update-check.timer', 'blockysetup-watchdog.timer'):
            (repo / 'systemd' / name).write_text('[Unit]\n')
        return repo

    def run_units_only(self, repo, stat_body=STAT_BY_NAME):
        self.fake('stat', stat_body)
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
        patched = repo / 'install-test.sh'
        patched.write_text(script)
        return subprocess.run(['bash', str(patched), '--units-only'],
                              capture_output=True, text=True, env=self.env())

    def test_update_script_without_the_execute_bit_is_refused(self):
        # Timer uruchamia update.sh przez `exec`: plik bez +x nie wstanie.
        repo = self.fake_repo(executable_update=False)
        result = self.run_units_only(repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie ma bitu wykonywania', result.stderr)

    def test_group_writable_script_executed_by_the_timer_is_refused(self):
        repo = self.fake_repo()
        (self.folder / 'retention.py.mode').write_text('775\n')
        result = self.run_units_only(repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn('zapisywalny', result.stderr)

    def test_script_owned_by_another_user_is_refused(self):
        repo = self.fake_repo()
        (self.folder / 'dnsprobe.py.owner').write_text('operator\n')
        result = self.run_units_only(repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn('musi należeć do roota', result.stderr)

    def test_root_owned_repository_is_accepted(self):
        repo = self.fake_repo()
        result = self.run_units_only(repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Zainstalowano jednostki systemd', result.stdout)

    def test_full_install_checks_the_ownership_before_installing_the_units(self):
        # Kontrola własności jest teraz przed pierwszą zmianą, więc jest też
        # przed instalacją jednostek systemd.
        guard = self.script.index('require_root_owned_paths || exit 1')
        units = self.script.index('install_units', guard)
        self.assertLess(guard, units)

    # --- 5. odzysk kontenera, który nie wstał ------------------------------
    def test_migrate_script_is_checked_for_ownership(self):
        # migrate.sh wykonuje scripts/migrate.py przez `exec`: oba pliki są kodem roota.
        repo = self.fake_repo()
        (self.folder / 'migrate.py.owner').write_text('operator\n')
        result = self.run_units_only(repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn('musi należeć do roota', result.stderr)

    def test_install_script_is_checked_for_ownership(self):
        repo = self.fake_repo()
        (self.folder / 'install.sh.owner').write_text('operator\n')
        result = self.run_units_only(repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn('musi należeć do roota', result.stderr)

    def test_engine_update_script_is_checked_for_ownership(self):
        repo = self.fake_repo()
        (self.folder / 'update-docker-engine.sh.owner').write_text('operator\n')
        result = self.run_units_only(repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn('musi należeć do roota', result.stderr)

    def test_writable_scripts_directory_is_refused(self):
        # Zapis w katalogu z kodem roota pozwala podmienić plik po kontroli własności.
        repo = self.fake_repo()
        (self.folder / 'scripts.mode').write_text('777\n')
        result = self.run_units_only(repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn('zapisywalny', result.stderr)

    def test_writable_systemd_directory_is_refused(self):
        repo = self.fake_repo()
        (self.folder / 'systemd.mode').write_text('777\n')
        result = self.run_units_only(repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn('zapisywalny', result.stderr)

    def test_recover_reports_failure_when_the_old_container_does_not_start(self):
        self.fake('docker', DOCKER)
        script = self.script
        start = script.index('retire() {')
        end = script.index('\nretire blocky-db', start)
        fragment = (function(script, 'restart_policy_of') + function(script, 'policy_for')
                    + container_helpers(script) + script[start:end] + '\n')
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    'pending_recovery=""\n'
                    'retired_present=" blocky-db"\n'
                    'retired_policy=""\n')
        result = self.run_bash(fragment + '\nrecover blocky-db\n', preamble,
                               fake_start='fail')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('pozostał zatrzymany', result.stderr)

    # --- 6. porty: sprawdzamy także zatrzymany kontener ---------------------
    def test_port_is_checked_even_when_the_container_exists_but_is_stopped(self):
        self.fake('docker', DOCKER_FAKE)
        self.fake('ss', SS)
        (self.folder / 'blocky-db.exists').write_text('')
        body = region(self.script, 'for item in blocky-db:3307', '\ndone\n')
        result = self.run_bash(body, 'set -euo pipefail\n',
                               fake_ss_port='3307', fake_running='false')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Port 3307 zajęty', result.stdout)

    def test_port_of_a_running_container_is_not_checked(self):
        self.fake('docker', DOCKER_FAKE)
        self.fake('ss', SS)
        (self.folder / 'blocky-db.exists').write_text('')
        body = region(self.script, 'for item in blocky-db:3307', '\ndone\n')
        result = self.run_bash(body, 'set -euo pipefail\n',
                               fake_ss_port='3307', fake_running='true')
        self.assertEqual(result.returncode, 0, result.stderr)

    # --- 7. pozostały plik prometheus.yml.new --------------------------------
    @unittest.skipUnless(HAVE_YAML, 'brak PyYAML w środowisku testowym')
    def test_prometheus_new_is_removed_when_the_dashboards_are_broken(self):
        repo = self.folder / 'repo'
        (repo / 'monitoring' / 'grafana' / 'provisioning').mkdir(parents=True)
        (repo / 'monitoring' / 'grafana' / 'provisioning' / 'broken.json').write_text(
            '{to nie jest json')
        monitoring = self.folder / 'monitoring'
        monitoring.mkdir()
        prometheus_new = monitoring / 'prometheus.yml.new'
        prometheus_new.write_text('nowy\n')
        body = region(self.script, 'if ! python3 - "$repo/monitoring/grafana"', '\nfi\n')
        preamble = ('set -euo pipefail\n'
                    f'repo={repo}\n'
                    f'prometheus_new={prometheus_new}\n')
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(prometheus_new.exists())

    # --- 8. nieudany start kontenera blocky ---------------------------------
    def run_new_blocky(self, run_fails=False):
        self.fake('docker', DOCKER_BLOCKY)
        self.fake('sleep', SLEEP)
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        (base / 'config.yml').write_text('nowa konfiguracja\n')
        stub_repo = self.folder / 'stub-repo'
        (stub_repo / 'scripts').mkdir(parents=True, exist_ok=True)
        start = self.script.index('if docker inspect blocky >/dev/null 2>&1; then',
                                  self.script.index('validate --config /app/config.yml'))
        end = self.script.index('\nretire blocky-prometheus', start)
        fragment = self.script[start:end]
        preamble = ('set -euo pipefail\n'
                    f'repo={stub_repo}\n'
                    "dns_baseline=''\n"
                    'allow_no_dns=false\n'
                    'blocky_was_running=false\n'
                    "backup=''\n"
                    'blocky_touched=false\n'
                    'config_committed=false\n'
                    f'base={base}\n'
                    'log_opts=()\n'
                    'blocky_image=ghcr.io/0xerr0r/blocky:v0.38.0\n')
        result = self.run_bash(function(self.script, 'restore_config') + '\n'
                               + container_helpers(self.script) + '\n' + fragment,
                               preamble, fake_healthcheck='ok', fake_schema='ok',
                               fake_run='fail' if run_fails else 'ok')
        return result

    def test_failed_docker_run_leaves_no_blocky_container_behind(self):
        result = self.run_new_blocky(run_fails=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('rm -f blocky', self.calls())

    # --- 9. sonda DNS: ponowienia i --allow-no-dns --------------------------
    def run_dns_step(self, baseline, allow_no_dns='false', probe_ok=False):
        self.fake('docker', DOCKER_BLOCKY)
        self.fake('sleep', SLEEP)
        (self.folder / 'blocky.exists').write_text('')
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        (base / 'config.yml').write_text('nowa konfiguracja\n')
        backup_file = self.folder / 'backup.yml'
        backup_file.write_text('stara konfiguracja\n')
        stub_repo = self.folder / 'stub-repo'
        (stub_repo / 'scripts').mkdir(parents=True, exist_ok=True)
        probe = stub_repo / 'scripts' / 'dnsprobe.py'
        probe.write_text('import os, sys\n'
                         'open(os.environ["PROBE_LOG"], "a").write("probe\\n")\n'
                         'sys.exit(0 if os.environ.get("PROBE_OK") == "1" else 1)\n')
        probe.chmod(0o755)
        start = self.script.index('if docker inspect blocky >/dev/null 2>&1; then',
                                  self.script.index('validate --config /app/config.yml'))
        end = self.script.index('\nretire blocky-prometheus', start)
        fragment = self.script[start:end]
        preamble = ('set -euo pipefail\n'
                    f'repo={stub_repo}\n'
                    f"dns_baseline='{baseline}'\n"
                    f'allow_no_dns={allow_no_dns}\n'
                    'blocky_was_running=true\n'
                    f"backup='{backup_file}'\n"
                    'blocky_touched=false\n'
                    'config_committed=false\n'
                    f'base={base}\n'
                    'log_opts=()\n'
                    'blocky_image=ghcr.io/0xerr0r/blocky:v0.38.0\n')
        result = self.run_bash(function(self.script, 'restore_config') + '\n' + fragment,
                               preamble, fake_healthcheck='ok', fake_schema='ok',
                               probe_log=str(self.folder / 'probe.log'),
                               probe_ok='1' if probe_ok else '0')
        return result, base

    def test_fresh_install_rolls_back_when_the_resolver_does_not_work(self):
        result, base = self.run_dns_step(baseline='')
        self.assertEqual(result.returncode, 1)
        self.assertEqual((base / 'config.yml').read_text(), 'stara konfiguracja\n')
        self.assertIn('--allow-no-dns', result.stderr)

    def test_fresh_install_with_allow_no_dns_keeps_the_configuration(self):
        result, base = self.run_dns_step(baseline='', allow_no_dns='true')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((base / 'config.yml').read_text(), 'nowa konfiguracja\n')
        self.assertIn('Ostrzeżenie', result.stderr)

    def test_existing_installation_rolls_back_only_when_dns_worked_before(self):
        result, base = self.run_dns_step(baseline='ok')
        self.assertEqual(result.returncode, 1)
        self.assertEqual((base / 'config.yml').read_text(), 'stara konfiguracja\n')

    def test_dns_probe_is_repeated_three_times(self):
        result, _ = self.run_dns_step(baseline='')
        self.assertEqual(result.returncode, 1)
        probes = (self.folder / 'probe.log').read_text().splitlines()
        self.assertEqual(len(probes), 3)

    # --- 9b. rollback schematu resetuje zatwierdzenie konfiguracji ---------
    def test_schema_rollback_resets_the_committed_configuration(self):
        schema = self.script.index('if ! $schema_ready; then')
        reset = self.script.index('config_committed=false', schema)
        restore = self.script.index('restore_config', schema)
        self.assertLess(reset, restore)

    # --- 9c. trywialne wyjście nie woła o wycofywaniu ---------------------
    def test_trivial_exit_does_not_announce_a_rollback(self):
        body = (function(self.script, 'on_exit') + '\n'
                + function(self.script, 'something_touched')
                + "\ntrap 'on_exit' EXIT\nexit 1\n")
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    'pending_recovery=""\n'
                    'backup=""\n'
                    'config_backup_local=""\n'
                    'config_backup_ready=false\n'
                    'monitoring_backup_ready=false\n'
                    "archival_stopped=''\n"
                    'config_committed=false\n'
                    'blocky_touched=false\n'
                    'abort_handled=false\n'
                    'completed=false\n')
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn('Przywracam', result.stderr)

    # --- 10. wycofanie kończy się przed zwolnieniem blokady ----------------
    def test_the_run_is_committed_before_the_lock_is_released(self):
        commit = self.script.index('completed=true')
        release = self.script.index('exec 9>&-')
        self.assertLess(commit, release)
        # Po zatwierdzeniu wycofanie już nie działa.
        self.assertIn('if $completed; then exit "$status"; fi', self.script)


if __name__ == '__main__':
    unittest.main()


# --- atrapy dla nowych testów ---------------------------------------------

# Docker, który zna formaty inspect i potrafi zwrócić JSON kontenera.
DOCKER_FAKE = """#!/bin/sh
echo "docker $*" >> "$LOG"
case "$1" in
  ps) [ "$FAKE_DAEMON" = down ] && exit 1; [ -f "$FIXTURES/names" ] && cat "$FIXTURES/names" ;;
  run)
    # Po `docker run -d` demon utworzył kontener: modelujemy to plikiem-fixture,
    # żeby wycofanie widziało nazwę dokładnie tak, jak w rzeczywistości.
    name=""
    previous=""
    for arg in "$@"; do
      [ "$previous" = "--name" ] && name=$arg
      previous=$arg
    done
    [ -n "$name" ] && touch "$FIXTURES/$name.exists"
    exit 0 ;;
  inspect)
    last=""
    for arg in "$@"; do last=$arg; done
    case "$*" in
      *'{{.Image}}'*) echo "${FAKE_IMAGE-sha256:deadbeef}" ;;
      *'RestartPolicy.Name'*) echo "${FAKE_POLICY-unless-stopped}" ;;
      *'MaximumRetryCount'*) echo "${FAKE_RETRY-0}" ;;
      *'{{.State.Running}}'*) echo "${FAKE_RUNNING-false}" ;;
      *'io.blockysetup.managed'*) [ -f "$FIXTURES/$last.foreign" ] && echo '' || echo true ;;
    esac
    [ -f "$FIXTURES/$last.json" ] && { cat "$FIXTURES/$last.json"; exit 0; }
    [ -f "$FIXTURES/$last.exists" ] && exit 0
    exit 1 ;;
  info) [ "$FAKE_DAEMON" = down ] && exit 1; exit 0 ;;
  start) [ "$FAKE_DAEMON" = down ] && exit 1; exit 0 ;;
  stop) [ "$FAKE_STOP" = fail ] && exit 1; exit 0 ;;
  update) [ "$FAKE_UPDATE" = fail ] && exit 1; exit 0 ;;
  restart) [ "$FAKE_RESTART" = fail ] && exit 1; exit 0 ;;
  volume)
    [ "$FAKE_VOLUME" = missing ] && exit 1
    case "$*" in
      *'{{.Mountpoint}}'*) echo "${FAKE_MOUNTPOINT-}" ;;
      *blocky_grafana_data*) [ "$FAKE_GRAFANA_VOLUME" = present ] || exit 1 ;;
    esac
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
        # python3 z tego samego środowiska co test (z PyYAML dla dashboardów).
        env = dict(os.environ,
                   PATH=f'{self.folder}:{Path(sys.executable).parent}:{os.environ["PATH"]}',
                   LOG=str(self.folder / 'calls.log'), FIXTURES=str(self.folder))
        env.update({key.upper(): value for key, value in fakes.items()})
        return env

    def run_bash(self, body, preamble='set -euo pipefail\n', **fakes):
        return subprocess.run(['bash', '-c', preamble + body],
                              env=self.env(**fakes), capture_output=True, text=True)

    def trap_fragment(self):
        """Fragment trapu: on_exit/on_abort + abort_run + wszystko, z czego korzystają."""
        return '\n'.join([function(self.script, 'on_exit'), function(self.script, 'on_abort'),
                          function(self.script, 'something_touched'),
                          function(self.script, 'abort_run'), journal_reader(self.script),
                           container_helpers(self.script), function(self.script, 'recover'),
                          function(self.script, 'restore_config'),
                          monitoring_functions(self.script)])

    def state_preamble(self, base='/nonexistent'):
        return ('set -euo pipefail\n'
                'stamp=STAMP\n'
                'pending_recovery=""\n'
                'backup=""\n'
                'config_backup_local=""\n'
                # Kopia konfiguracji istnieje i jest kompletna: przebieg cofnie
                # konfigurację, więc komunikat o wycofywaniu ma prawo się pojawić.
                'config_backup_ready=true\n'
                'monitoring_backup_ready=false\n'
                "archival_stopped=''\n"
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
                                container_helpers(self.script),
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
                              container_helpers(self.script),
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

    def container_json(self, running=False, password='secret', volume=True,
                       user='blocky', database='blocky'):
        mounts = ([{'Type': 'volume', 'Name': 'blocky_db_data', 'Destination': '/var/lib/mysql'}]
                  if volume else [])
        return {'Config': {'Env': [f'MARIADB_PASSWORD={password}',
                                   f'MARIADB_USER={user}',
                                   f'MARIADB_DATABASE={database}']},
                'Mounts': mounts,
                'State': {'Running': running}}

    def run_db_recovery(self, payload, recover_data=True, stopped_file=''):
        self.fake('docker', DOCKER_FAKE)
        name = 'blocky-db-before-20260101T000000Z'
        (self.folder / 'names').write_text(name + '\n')
        (self.folder / f'{name}.json').write_text(json.dumps([payload]))
        env_file = self.folder / 'mariadb.env'
        env_file.write_text('MARIADB_PASSWORD=secret\n')
        # Instalator przekazuje jawną zgodę na odzysk; bez niej odzysk jest odmawiany.
        flag = 'recover-data' if recover_data else 'no-recover-data'
        return subprocess.run(
            [sys.executable, '-', str(env_file), str(ROOT / 'scripts' / 'retention.py'),
             flag, str(stopped_file)],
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

    def test_recovery_without_the_flag_is_refused(self):
        # Bez `--recover-data` archiwalna baza zostaje nietknięta: obraz mógłby
        # zmienić format danych na istniejącym katalogu.
        result = self.run_db_recovery(self.container_json(running=True), recover_data=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn('--recover-data', result.stderr)
        self.assertIn('blocky-db-before-20260101T000000Z', result.stderr)

    def test_recovery_with_the_flag_is_accepted(self):
        result = self.run_db_recovery(self.container_json(running=True), recover_data=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'blocky-db-before-20260101T000000Z')

    def test_recovery_candidate_with_another_user_is_refused(self):
        result = self.run_db_recovery(self.container_json(user='root'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie odtwarzam bazy automatycznie', result.stderr)

    def test_recovery_candidate_with_another_database_is_refused(self):
        result = self.run_db_recovery(self.container_json(database='other'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie odtwarzam bazy automatycznie', result.stderr)

    def test_stopped_archival_containers_are_recorded_for_the_rollback(self):
        stopped = self.folder / 'stopped.txt'
        result = self.run_db_recovery(self.container_json(running=True), stopped_file=stopped)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stopped.read_text().strip(), 'blocky-db-before-20260101T000000Z')

    # --- 1.5: stan bazy (--db-state) zamiast --require-root ------------------
    def credentials_source(self):
        # Bez samego wywołania configure.py — interesują nas tylko argumenty.
        start = self.script.index('db_volume_exists=false')
        credentials = self.script.index('credentials_args=(credentials', start)
        end = self.script.index('credentials_args+=(--db-state "$db_state")\n', credentials)
        end += len('credentials_args+=(--db-state "$db_state")\n')
        return self.script[start:end]

    def run_credentials(self, volume=True, mountpoint='', container=False, recover_data='false'):
        self.fake('docker', DOCKER_FAKE)
        if container:
            (self.folder / 'blocky-db.exists').write_text('')
        body = self.credentials_source() + 'printf "%s\\n" "${credentials_args[*]}"\n'
        return self.run_bash(body, 'set -euo pipefail\nmonitoring=/tmp\n'
                                   f'recover_data={recover_data}\n',
                             fake_volume='' if volume else 'missing',
                             fake_mountpoint=mountpoint)

    def test_fresh_volume_requires_the_root_option(self):
        # Wolumenu nie ma: baza inicjalizuje się od zera i potrzebuje hasła root.
        result = self.run_credentials(volume=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--db-state fresh', result.stdout)

    def test_fresh_volume_with_an_existing_container_requires_the_root_option(self):
        # Kontener istnieje, ale wolumen jest pusty: o stanie bazy mówi
        # katalog danych, a nie obecność kontenera.
        result = self.run_credentials(volume=False, container=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--db-state fresh', result.stdout)

    def test_empty_volume_requires_the_root_option(self):
        # Pusty wolumen dopiero się inicjalizuje — bez hasła root MariaDB
        # nie wstanie wcale.
        mountpoint = self.folder / 'volume'
        mountpoint.mkdir()
        result = self.run_credentials(volume=True, mountpoint=str(mountpoint))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--db-state fresh', result.stdout)

    def test_initialised_volume_does_not_require_the_root_option(self):
        # Wolumen z katalogiem mysql jest już zainicjalizowany: baza startuje
        # na istniejących danych, więc hasło root nie jest potrzebne.
        mountpoint = self.folder / 'volume'
        (mountpoint / 'mysql').mkdir(parents=True)
        result = self.run_credentials(volume=True, mountpoint=str(mountpoint))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--db-state initialised', result.stdout)

    def test_unreadable_mountpoint_requires_the_root_option(self):
        # Nie znamy punktu montowania: wolumenu nie ruszamy na ślepo.
        result = self.run_credentials(volume=True, mountpoint='')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--db-state unknown', result.stdout)

    def test_unreadable_mountpoint_with_recover_data_does_not_require_the_root_option(self):
        # Operator potwierdza dane flagą --recover-data: stan jest znany.
        result = self.run_credentials(volume=True, mountpoint='', recover_data='true')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--db-state initialised', result.stdout)

    def test_the_root_option_is_never_requested_automatically(self):
        # --require-root to jawne żądanie operatora; stan bazy zastępuje
        # automatyczne dodawanie tej flagi.
        mountpoint = self.folder / 'volume'
        (mountpoint / 'mysql').mkdir(parents=True)
        for kwargs in ({'volume': False},
                       {'volume': True, 'mountpoint': str(mountpoint)},
                       {'volume': True, 'mountpoint': ''}):
            result = self.run_credentials(**kwargs)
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
                              container_helpers(self.script),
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
                              container_helpers(self.script),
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
        fragment = (function(self.script, 'grafana_check')
                    + '\ngrafana_existed=false\ngrafana_volume_exists=false\ngrafana_check\n')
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
                    'config_backup_ready=true\n'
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
        fragment = (function(self.script, 'copy_directory_complete')
                    + region(self.script, 'monitoring_backup="$base/monitoring.pre-install-$stamp"',
                          'find "$monitoring/grafana" -type f -exec chmod 644 {} +\n'))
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


# --- fixy znalezisk weryfikatora -------------------------------------------


def db_recovery_python(script):
    """Ciało heredocu odzysku bazy (bez znacznika PY)."""
    start = script.index("<<'PY'\nimport importlib.util, json, re, subprocess, sys")
    start = script.index('\n', start) + 1
    end = script.index('\nPY\n', start) + 1
    return script[start:end]


# Docker, który zatrzymuje pierwszy kontener i odmawia przy drugim `docker stop`.
DOCKER_SECOND_STOP_FAILS = """#!/bin/sh
echo "docker $*" >> "$LOG"
case "$1" in
  ps) cat "$FIXTURES/names" ;;
  inspect)
    last=""
    for arg in "$@"; do last=$arg; done
    [ -f "$FIXTURES/$last.json" ] && { cat "$FIXTURES/$last.json"; exit 0; }
    exit 1 ;;
  stop)
    count=$(cat "$FIXTURES/stops" 2>/dev/null || echo 0)
    count=$((count + 1))
    echo "$count" > "$FIXTURES/stops"
    [ "$count" -ge 2 ] && exit 1
    exit 0 ;;
esac
exit 0
"""

# Docker, który zatrzymuje kontener, ale odmawia wyłączenia mu autostartu.
DOCKER_UPDATE_FAILS = """#!/bin/sh
echo "docker $*" >> "$LOG"
case "$1" in
  ps) cat "$FIXTURES/names" ;;
  inspect)
    last=""
    for arg in "$@"; do last=$arg; done
    [ -f "$FIXTURES/$last.json" ] && { cat "$FIXTURES/$last.json"; exit 0; }
    exit 1 ;;
  update) exit 1 ;;
esac
exit 0
"""

# python3, który zatrzymał jeden kontener bazy i wywrócił się na kolejnym.
PYTHON_PARTIAL_STOP = """#!/bin/sh
for last; do :; done
printf '%s ' 'blocky-db-before-20260101T000000Z' > "$last"
exit 1
"""


class InstallVerifierFixTests(unittest.TestCase):
    """Znaleziska weryfikatora: lista zatrzymanych kontenerów, flagi, katalogi, prometheus.yml.new."""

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
        # python3 z tego samego środowiska co test (z PyYAML dla dashboardów).
        env = dict(os.environ,
                   PATH=f'{self.folder}:{Path(sys.executable).parent}:{os.environ["PATH"]}',
                   LOG=str(self.folder / 'calls.log'), FIXTURES=str(self.folder))
        env.update({key.upper(): value for key, value in fakes.items()})
        return env

    def run_bash(self, body, preamble='set -euo pipefail\n', **fakes):
        return subprocess.run(['bash', '-c', preamble + body],
                              env=self.env(**fakes), capture_output=True, text=True)

    def container_json(self, running=False, policy='always'):
        return {'Config': {'Env': ['MARIADB_PASSWORD=secret', 'MARIADB_USER=blocky',
                                   'MARIADB_DATABASE=blocky']},
                'HostConfig': {'RestartPolicy': {'Name': policy}},
                'Mounts': [{'Type': 'volume', 'Name': 'blocky_db_data',
                            'Destination': '/var/lib/mysql'}],
                'State': {'Running': running}}

    def run_db_recovery(self, names, stopped_file, docker_body, running=True, policy='always',
                        env_content='MARIADB_PASSWORD=secret\n'):
        self.fake('docker', docker_body)
        (self.folder / 'names').write_text('\n'.join(names) + '\n')
        for name in names:
            (self.folder / f'{name}.json').write_text(
                json.dumps([self.container_json(running=running, policy=policy)]))
        env_file = self.folder / 'mariadb.env'
        env_file.write_text(env_content)
        return subprocess.run(
            [sys.executable, '-', str(env_file), str(ROOT / 'scripts' / 'retention.py'),
             'recover-data', str(stopped_file)],
            input=db_recovery_python(self.script), env=self.env(), capture_output=True, text=True)

    # --- W1: lista zatrzymanych kontenerów przeżywa błąd kolejnego `stop` ---
    def test_attempted_stops_are_recorded_even_when_the_second_stop_fails(self):
        # Nazwa trafia do pliku przed `docker stop`: błąd drugiego zatrzymania nie może
        # zgubić kontenera, który już zatrzymaliśmy.
        stopped = self.folder / 'stopped.txt'
        names = ['blocky-db-before-20260101T000000Z', 'blocky-db-before-20260102T000000Z']
        result = self.run_db_recovery(names, stopped, DOCKER_SECOND_STOP_FAILS)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się sprawdzić zachowanych kontenerów bazy', result.stderr)
        self.assertEqual(sorted(stopped.read_text().split()), sorted(names))
    def test_every_stopped_container_is_recorded(self):
        stopped = self.folder / 'stopped.txt'
        names = ['blocky-db-before-20260101T000000Z', 'blocky-db-before-20260102T000000Z']
        result = self.run_db_recovery(names, stopped, DOCKER_FAKE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(stopped.read_text().split()), sorted(names))

    # --- (b): zatrzymane archiwum nie może wstać samo po restarcie demona ----
    def test_the_autostart_of_a_stopped_archive_is_disabled(self):
        # Archiwum z polityką `always` wstałoby po restarcie demona obok nowej bazy na
        # tym samym wolumenie — odzysk wyłącza mu autostart zaraz po zatrzymaniu.
        stopped = self.folder / 'stopped.txt'
        name = 'blocky-db-before-20260101T000000Z'
        result = self.run_db_recovery([name], stopped, DOCKER_FAKE)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertIn(f'docker stop --timeout 60 {name}', calls)
        self.assertIn(f'docker update --restart=no {name}', calls)
        self.assertLess(calls.index(f'docker stop --timeout 60 {name}'),
                        calls.index(f'docker update --restart=no {name}'))

    def test_a_failed_autostart_change_refuses_the_recovery(self):
        # Nie udało się wyłączyć autostartu: archiwum jest już zatrzymane, więc odzysk
        # odmawia, a nazwa zostaje w dzienniku dla wycofania.
        stopped = self.folder / 'stopped.txt'
        name = 'blocky-db-before-20260101T000000Z'
        result = self.run_db_recovery([name], stopped, DOCKER_UPDATE_FAILS)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się wyłączyć autostartu archiwalnego kontenera bazy', result.stderr)
        self.assertIn(name, stopped.read_text())

    def test_a_stopped_archive_with_autostart_loses_it(self):
        # Archiwum, które już stało, też musi stracić autostart: `docker stop` niczego
        # w nim nie zmienia, a z polityką `always` wstałoby po restarcie demona obok
        # nowej bazy na tym samym wolumenie.
        stopped = self.folder / 'stopped.txt'
        name = 'blocky-db-before-20260101T000000Z'
        result = self.run_db_recovery([name], stopped, DOCKER_FAKE,
                                      running=False, policy='always')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertIn(f'docker update --restart=no {name}', calls)
        # Kontener już stał: zatrzymywać go nie było po co.
        self.assertNotIn(f'docker stop --timeout 60 {name}', calls)
        # Dziennik dotyczy tylko faktycznie zatrzymanych kontenerów.
        self.assertFalse(stopped.exists() and stopped.read_text().strip())

    def test_an_archive_without_autostart_is_left_alone(self):
        # Polityka `no` to już wyłączony autostart: `docker update` nie jest potrzebne.
        stopped = self.folder / 'stopped.txt'
        name = 'blocky-db-before-20260101T000000Z'
        result = self.run_db_recovery([name], stopped, DOCKER_FAKE,
                                      running=False, policy='no')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(f'docker update --restart=no {name}', self.calls())
        self.assertNotIn(f'docker stop --timeout 60 {name}', self.calls())

    def test_a_single_password_key_is_accepted(self):
        # Pojedynczy klucz hasła to stan jednoznaczny: odzysk rusza normalnie.
        stopped = self.folder / 'stopped.txt'
        name = 'blocky-db-before-20260101T000000Z'
        result = self.run_db_recovery([name], stopped, DOCKER_FAKE,
                                      env_content='MARIADB_PASSWORD=secret\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), name)

    def test_a_duplicate_password_key_is_refused(self):
        # Dwa przypisania tego samego klucza hasła to stan nieznany: `dict(...)` brałoby
        # ostatni wpis po cichu, a odzysk bazy zależy od tego, które hasło jest właściwe.
        # Odmowa następuje przed pierwszą komendą mutującą, więc nic nie zostaje
        # zatrzymane.
        stopped = self.folder / 'stopped.txt'
        name = 'blocky-db-before-20260101T000000Z'
        for key in ('MARIADB_PASSWORD', 'MARIADB_ROOT_PASSWORD'):
            with self.subTest(key=key):
                result = self.run_db_recovery(
                    [name], stopped, DOCKER_FAKE,
                    env_content=f'{key}=secret\n{key}=other\n')
                self.assertEqual(result.returncode, 1)
                self.assertIn(f'dwa przypisania {key}', result.stderr)
                self.assertNotIn(f'docker stop --timeout 60 {name}', self.calls())

    def test_failed_recovery_leaves_the_journal_for_the_rollback(self):
        self.fake('python3', PYTHON_PARTIAL_STOP)
        # Dziennik zawiera tylko nazwy kontenerów, które nadal istnieją:
        # wycofanie nie może startować nieistniejącego kontenera.
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-db-before-20260101T000000Z.exists').write_text('')
        base = self.folder / 'base'
        base.mkdir()
        body = (journal_reader(self.script) + container_helpers(self.script)
                + region(self.script, 'db_recovery_flag=no-recover-data',
                          '$db_recovery)."\nfi\n'))
        preamble = ('set -euo pipefail\n'
                    'recover_data=true\n'
                    f'base={base}\n'
                    f'monitoring={self.folder / "monitoring"}\n'
                    f'repo={self.folder / "repo"}\n'
                    "archival_stopped=''\n"
                    "trap 'printf \"ARCHIVAL=[%s]\\n\" \"$archival_stopped\"' EXIT\n")
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        # Ścieżka Pythona nie czyta i nie kasuje dziennika: robi to wycofanie, które
        # kasuje go dopiero po udanym podniesieniu wszystkich nazw. Wcześniej plik
        # znikał tutaj, więc nieudane wycofanie gubiło nazwy dla następnego przebiegu.
        self.assertIn('ARCHIVAL=[]', result.stdout)
        self.assertEqual((base / '.db-recovery-stopped.tmp').read_text().strip(),
                         'blocky-db-before-20260101T000000Z')

    def test_stopped_archival_container_alone_triggers_the_rollback(self):
        self.fake('docker', DOCKER_FAKE)
        fragment = '\n'.join([function(self.script, 'on_exit'), function(self.script, 'on_abort'),
                              function(self.script, 'something_touched'),
                              function(self.script, 'abort_run'), journal_reader(self.script),
                           container_helpers(self.script), function(self.script, 'recover'),
                              function(self.script, 'restore_config'),
                              monitoring_functions(self.script)])
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    'pending_recovery=""\n'
                    'backup=""\n'
                    'config_backup_local=""\n'
                    'config_backup_ready=false\n'
                    'monitoring_backup_ready=false\n'
                    "archival_stopped='blocky-db-before-20260101T000000Z'\n"
                    'config_committed=false\n'
                    'blocky_touched=false\n'
                    'abort_handled=false\n'
                    'completed=false\n'
                    'base=/nonexistent\n')
        result = self.run_bash(fragment + "\ntrap 'on_exit' EXIT\nexit 1\n", preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Przywracam', result.stderr)
        self.assertIn('docker start blocky-db-before-20260101T000000Z', self.calls())

    # --- W2: nieznana flaga i --help ----------------------------------------
    def test_unknown_flag_is_refused_instead_of_starting_the_install(self):
        self.fake('docker', DOCKER_LOG)
        result = subprocess.run(['bash', str(ROOT / 'install.sh'), '--nieznana-flaga'],
                                capture_output=True, text=True, env=self.env())
        self.assertEqual(result.returncode, 1)
        self.assertIn('Użycie: bash install.sh', result.stderr)
        # Parsowanie flag jest przed kontrolą roota: błędne wywołanie nie prosi o uprawnienia.
        self.assertNotIn('Uruchom jako root', result.stderr)
        self.assertEqual(self.calls(), [])

    def test_help_prints_usage_and_changes_nothing(self):
        self.fake('docker', DOCKER_LOG)
        result = subprocess.run(['bash', str(ROOT / 'install.sh'), '--help'],
                                capture_output=True, text=True, env=self.env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Użycie: bash install.sh', result.stderr)
        for flag in ('--monitoring-only', '--bind-api-local', '--with-watchdog',
                     '--with-update-timer', '--units-only', '--recover-data', '--allow-no-dns'):
            self.assertIn(flag, result.stderr)
        self.assertEqual(self.calls(), [])

    # --- D4: katalog spoza kopii wraca do stanu sprzed instalacji -----------
    def test_directories_missing_from_the_backup_are_emptied_in_place(self):
        # Usługa nie została jeszcze zastąpiona: wycofanie wraca do stanu sprzed
        # instalacji, więc katalog spoza kopii zostaje opróżniony.
        monitoring = self.folder / 'monitoring'
        (monitoring / 'grafana' / 'provisioning').mkdir(parents=True)
        (monitoring / 'grafana' / 'provisioning' / 'live.yml').write_text('live\n')
        (monitoring / 'grafana' / 'dashboards').mkdir(parents=True)
        (monitoring / 'grafana' / 'dashboards' / 'z-repo.json').write_text('{}\n')
        backup = self.folder / 'backup'
        (backup / 'provisioning').mkdir(parents=True)
        (backup / 'provisioning' / 'old.yml').write_text('old\n')
        dashboards_inode = (monitoring / 'grafana' / 'dashboards').stat().st_ino
        body = monitoring_functions(self.script) + '\nrestore_monitoring\n'
        preamble = ('set -euo pipefail\n'
                    f'monitoring={monitoring}\n'
                    f'monitoring_backup={backup}\n'
                    'monitoring_backup_ready=true\n'
                    "replaced_services=''\n")
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Katalogu nie było w kopii: podmiana utworzyła go z zawartością z repo.
        self.assertEqual(list((monitoring / 'grafana' / 'dashboards').iterdir()), [])
        # Grafana montuje katalog po inode, więc sam katalog musi zostać.
        self.assertEqual((monitoring / 'grafana' / 'dashboards').stat().st_ino, dashboards_inode)
        self.assertEqual((monitoring / 'grafana' / 'provisioning' / 'old.yml').read_text(),
                         'old\n')
        self.assertFalse((monitoring / 'grafana' / 'provisioning' / 'live.yml').exists())

    # --- D5: prometheus.yml.new nie przeżywa przerwania ---------------------
    def test_abort_removes_the_rendered_prometheus_file(self):
        self.fake('docker', DOCKER_FAKE)
        monitoring = self.folder / 'monitoring'
        monitoring.mkdir()
        prometheus_new = monitoring / 'prometheus.yml.new'
        prometheus_new.write_text('nowy\n')
        fragment = '\n'.join([function(self.script, 'on_abort'), function(self.script, 'abort_run'), journal_reader(self.script),
                              container_helpers(self.script),
                              function(self.script, 'recover'), function(self.script, 'restore_config'),
                              monitoring_functions(self.script)])
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    'pending_recovery=""\n'
                    'backup=""\n'
                    'config_backup_local=""\n'
                    'config_backup_ready=false\n'
                    'monitoring_backup_ready=false\n'
                    "archival_stopped=''\n"
                    'config_committed=false\n'
                    'blocky_touched=false\n'
                    'abort_handled=false\n'
                    'completed=false\n'
                    'base=/nonexistent\n'
                    f'monitoring={monitoring}\n'
                    f'prometheus_new={prometheus_new}\n')
        result = self.run_bash(fragment + '\non_abort 2\n', preamble)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertFalse(prometheus_new.exists())

    # --- P2: `docker stop`, który zwraca błąd po zatrzymaniu kontenera -------
    def test_end_to_end_failed_stop_still_rolls_back_the_archival_container(self):
        # Prawdziwy heredoc i prawdziwe pułapki: nazwa trafia na listę przed `docker stop`,
        # więc błąd zatrzymania nie zostawia kontenera bez ścieżki powrotu.
        docker_body = """#!/bin/sh
echo "docker $*" >> "$LOG"
case "$1" in
  ps) cat "$FIXTURES/names" ;;
  inspect)
    last=""
    for arg in "$@"; do last=$arg; done
    case "$*" in
      *'{{.State.Running}}'*) echo "${FAKE_RUNNING-false}"; exit 0 ;;
    esac
    [ -f "$FIXTURES/$last.json" ] && { cat "$FIXTURES/$last.json"; exit 0; }
    exit 1 ;;
  stop) exit 1 ;;
  start) exit 0 ;;
esac
exit 0
"""
        self.fake('docker', docker_body)
        name = 'blocky-db-before-20260101T000000Z'
        (self.folder / 'names').write_text(name + '\n')
        (self.folder / f'{name}.json').write_text(json.dumps([self.container_json(running=True)]))
        base = self.folder / 'base'
        base.mkdir()
        monitoring = self.folder / 'monitoring'
        monitoring.mkdir()
        (monitoring / 'mariadb.env').write_text('MARIADB_PASSWORD=secret\n')
        fragment = '\n'.join([function(self.script, 'on_exit'), function(self.script, 'on_abort'),
                              function(self.script, 'something_touched'),
                              function(self.script, 'abort_run'), journal_reader(self.script),
                           container_helpers(self.script), function(self.script, 'recover'),
                              function(self.script, 'restore_config'),
                              monitoring_functions(self.script)])
        body = (fragment + "\ntrap 'on_exit' EXIT\n"
                + journal_reader(self.script)
                + region(self.script, 'db_recovery_flag=no-recover-data', '$db_recovery)."\nfi\n'))
        preamble = ('set -euo pipefail\n'
                    'recover_data=true\n'
                    f'base={base}\n'
                    f'monitoring={monitoring}\n'
                    f'repo={ROOT}\n'
                    "archival_stopped=''\n"
                    'pending_recovery=""\n'
                    'backup=""\n'
                    'config_backup_local=""\n'
                    'config_backup_ready=false\n'
                    'monitoring_backup_ready=false\n'
                    'config_committed=false\n'
                    'blocky_touched=false\n'
                    'abort_handled=false\n'
                    'completed=false\n'
                    'stamp=STAMP\n')
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f'docker start {name}', self.calls())

    def test_archival_container_that_still_runs_is_not_started_again(self):
        # `docker stop` zwrócił błąd, a kontener wciąż działa: wycofanie go nie podnosi.
        self.fake('docker', DOCKER_FAKE)
        self.fake('sleep', SLEEP)
        (self.folder / 'blocky-db-before-20260101T000000Z.exists').write_text('')
        fragment = '\n'.join([function(self.script, 'on_exit'), function(self.script, 'on_abort'),
                              function(self.script, 'something_touched'),
                              function(self.script, 'abort_run'), journal_reader(self.script),
                           container_helpers(self.script), function(self.script, 'recover'),
                              function(self.script, 'restore_config'),
                              monitoring_functions(self.script)])
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    'pending_recovery=""\n'
                    'backup=""\n'
                    'config_backup_local=""\n'
                    'config_backup_ready=false\n'
                    'monitoring_backup_ready=false\n'
                    "archival_stopped='blocky-db-before-20260101T000000Z'\n"
                    'config_committed=false\n'
                    'blocky_touched=false\n'
                    'abort_handled=false\n'
                    'completed=false\n'
                    'base=/nonexistent\n')
        result = self.run_bash(fragment + "\ntrap 'on_exit' EXIT\nexit 1\n", preamble,
                               fake_running='true')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn('docker start blocky-db-before-20260101T000000Z', self.calls())


# --- atrapy dla rundy 3 ----------------------------------------------------

# `cp`, które kopiuje drzewo, ale gubi plik w podkatalogu: dla płytkiej kontroli
# kopia wygląda kompletnie, a nie jest.
CP_DROP_NESTED = """#!/bin/sh
echo "cp $*" >> "$LOG"
for last; do :; done
/bin/cp "$@" || exit 1
rm -f "$last/datasources/nested.yml"
exit 0
"""


class InstallRound3Tests(unittest.TestCase):
    """Runda 3: bufor wycofania monitoringu, głęboka kontrola kopii, jeden restart usługi."""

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
        # python3 z tego samego środowiska co test (z PyYAML dla dashboardów).
        env = dict(os.environ,
                   PATH=f'{self.folder}:{Path(sys.executable).parent}:{os.environ["PATH"]}',
                   LOG=str(self.folder / 'calls.log'), FIXTURES=str(self.folder))
        env.update({key.upper(): value for key, value in fakes.items()})
        return env

    def run_bash(self, body, preamble='set -euo pipefail\n', **fakes):
        return subprocess.run(['bash', '-c', preamble + body],
                              env=self.env(**fakes), capture_output=True, text=True)

    # --- T6/T11: bufor wycofania monitoringu --------------------------------
    def monitoring_backup_source(self):
        return (function(self.script, 'copy_directory_complete') + '\n'
                + region(self.script, 'monitoring_backup=', '\nprometheus_new='))

    def run_monitoring_backup(self, cp_body):
        monitoring = self.folder / 'monitoring'
        (monitoring / 'grafana' / 'provisioning' / 'datasources').mkdir(parents=True)
        (monitoring / 'grafana' / 'provisioning' / 'datasources' / 'nested.yml').write_text(
            'live\n')
        (monitoring / 'grafana' / 'dashboards').mkdir(parents=True)
        (monitoring / 'prometheus.yml').write_text('live prometheus\n')
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        self.fake('cp', cp_body)
        body = self.monitoring_backup_source()
        preamble = ('set -euo pipefail\n'
                    f'base={base}\n'
                    f'monitoring={monitoring}\n'
                    'stamp=STAMP\n'
                    'monitoring_backup_ready=false\n')
        return self.run_bash(body, preamble), base, monitoring

    def test_incomplete_monitoring_copy_aborts_the_install(self):
        # Niekompletna kopia nie jest buforem wycofania: instalacja przerywa,
        # zanim podmieni pliki monitoringu.
        result, base, _ = self.run_monitoring_backup(CP_EMPTY)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('przerywam instalacj\u0119', result.stderr)
        self.assertFalse((base / 'monitoring.pre-install-STAMP').exists())
        self.assertFalse((base / '.monitoring.pre-install.tmp').exists())

    def test_monitoring_copy_missing_a_nested_file_aborts_the_install(self):
        # Kopia z katalogiem `datasources`, ale bez pliku w jego wnetrzu, wygląda
        # kompletnie dla płytkiej kontroli - taka kopia nie może być buforem.
        result, base, _ = self.run_monitoring_backup(CP_DROP_NESTED)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('przerywam instalacj\u0119', result.stderr)
        self.assertFalse((base / 'monitoring.pre-install-STAMP').exists())

    def test_complete_monitoring_copy_is_accepted(self):
        result, base, _ = self.run_monitoring_backup(CP_LOG)
        self.assertEqual(result.returncode, 0, result.stderr)
        backup = base / 'monitoring.pre-install-STAMP'
        self.assertTrue((backup / 'provisioning' / 'datasources' / 'nested.yml').exists())
        self.assertTrue((backup / 'prometheus.yml').exists())

    def test_incomplete_monitoring_copy_aborts_before_the_file_swap(self):
        abort = self.script.index('Kopia plik\u00f3w monitoringu jest niekompletna')
        exit_index = self.script.index('exit 1', abort)
        swap = self.script.index('install -m 0644 "$prometheus_new" "$monitoring/prometheus.yml"')
        self.assertLess(exit_index, swap)

    # --- T11: rekurencyjna kontrola kompletności kopii ----------------------
    def run_copy_check(self, nested='nested\n'):
        source = self.folder / 'source'
        (source / 'datasources').mkdir(parents=True)
        (source / 'ds.yml').write_text('live\n')
        (source / 'datasources' / 'nested.yml').write_text('nested\n')
        copy = self.folder / 'copy'
        (copy / 'datasources').mkdir(parents=True)
        (copy / 'ds.yml').write_text('live\n')
        if nested is not None:
            (copy / 'datasources' / 'nested.yml').write_text(nested)
        body = (function(self.script, 'copy_directory_complete')
                + '\ncopy_directory_complete "$source" "$copy"\n')
        preamble = ('set -euo pipefail\n'
                    f'source={source}\n'
                    f'copy={copy}\n')
        return self.run_bash(body, preamble)

    def test_copy_without_a_nested_file_is_not_complete(self):
        result = self.run_copy_check(nested=None)
        self.assertNotEqual(result.returncode, 0)

    def test_copy_with_a_changed_nested_file_is_not_complete(self):
        # Sama lista plików nie wystarczy: tresc tez musi sie zgadzac.
        result = self.run_copy_check(nested='other\n')
        self.assertNotEqual(result.returncode, 0)

    def test_identical_copy_is_complete(self):
        result = self.run_copy_check()
        self.assertEqual(result.returncode, 0, result.stderr)

    # --- T13: nieudana kopia konfiguracji przerywa instalacje --------------
    def run_config_backup(self, install_body):
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        (base / 'config.yml').write_text('stara konfiguracja\n')
        self.fake('install', install_body)
        self.fake('sync', SYNC)
        body = region(self.script, 'config_backup_local=', '\ndns_baseline=')
        preamble = ('set -euo pipefail\n'
                    f'base={base}\n'
                    'stamp=STAMP\n'
                    'config_backup_ready=false\n')
        return self.run_bash(body, preamble), base

    def test_failed_config_backup_aborts_the_install(self):
        # configure.py zmienia aktywną konfigurację bez własnego bufora: bez
        # kompletnej kopii wycofanie byloby niemożliwe.
        result, base = self.run_config_backup(INSTALL_PARTIAL)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('przerywam instalacj\u0119', result.stderr)
        self.assertFalse((base / 'config.yml.backup-STAMP').exists())
        self.assertFalse((base / '.config.yml.backup.tmp').exists())

    def test_failed_config_backup_aborts_before_configure_py(self):
        abort = self.script.index('Nie uda\u0142o si\u0119 w ca\u0142o\u015bci skopiowa\u0107 konfiguracji')
        exit_index = self.script.index('exit 1', abort)
        configure = self.script.index('backup=$(python3 "$repo/scripts/configure.py"')
        self.assertLess(exit_index, configure)

    # --- T12/T28: pliki monitoringu tylko dla usług nie zastąpionych ---------
    def run_restore_monitoring(self, replaced='', with_prometheus=True):
        monitoring = self.folder / 'monitoring'
        (monitoring / 'grafana' / 'provisioning').mkdir(parents=True)
        (monitoring / 'grafana' / 'provisioning' / 'live.yml').write_text('live\n')
        (monitoring / 'grafana' / 'dashboards').mkdir(parents=True)
        (monitoring / 'grafana' / 'dashboards' / 'z-repo.json').write_text('{}\n')
        (monitoring / 'prometheus.yml').write_text('live prometheus\n')
        backup = self.folder / 'backup'
        (backup / 'provisioning').mkdir(parents=True)
        (backup / 'provisioning' / 'old.yml').write_text('old\n')
        if with_prometheus:
            (backup / 'prometheus.yml').write_text('old prometheus\n')
        body = monitoring_functions(self.script) + '\nrestore_monitoring\n'
        preamble = ('set -euo pipefail\n'
                    f'monitoring={monitoring}\n'
                    f'monitoring_backup={backup}\n'
                    'monitoring_backup_ready=true\n'
                    f"replaced_services='{replaced}'\n")
        return self.run_bash(body, preamble), monitoring

    def test_files_of_a_replaced_service_are_not_restored(self):
        # Usluga zastąpiona nowym kontenerem korzysta z nowych plików: stare pliki
        # nie wracają, bo podmieniłby konfigurację nowego kontenera.
        result, monitoring = self.run_restore_monitoring(replaced=' blocky-grafana')
        self.assertEqual(result.returncode, 0, result.stderr)
        live = monitoring / 'grafana' / 'provisioning' / 'live.yml'
        self.assertTrue(live.exists())
        self.assertEqual(live.read_text(), 'live\n')
        self.assertFalse((monitoring / 'grafana' / 'provisioning' / 'old.yml').exists())
        dashboards = monitoring / 'grafana' / 'dashboards' / 'z-repo.json'
        self.assertTrue(dashboards.exists())
        self.assertEqual(dashboards.read_text(), '{}\n')

    def test_prometheus_file_of_a_replaced_service_is_not_restored(self):
        result, monitoring = self.run_restore_monitoring(replaced=' blocky-prometheus')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((monitoring / 'prometheus.yml').read_text(), 'live prometheus\n')
        # Grafana nie została zastąpiona, więc jej pliki wracają do stanu sprzed.
        self.assertEqual((monitoring / 'grafana' / 'provisioning' / 'old.yml').read_text(),
                         'old\n')
        self.assertFalse((monitoring / 'grafana' / 'provisioning' / 'live.yml').exists())

    def test_prometheus_file_created_by_the_installer_is_removed(self):
        # Pliku nie bylo w kopii, czyli nie bylo go przed instalacja: wycofanie
        # musi go usunac (tak jak katalogi Grafany).
        result, monitoring = self.run_restore_monitoring(with_prometheus=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((monitoring / 'prometheus.yml').exists())

    # --- T27: jeden restart usługi monitoringu na wycofanie ----------------
    def run_abort(self, pending='', replaced='', **fakes):
        self.fake('docker', DOCKER_FAKE)
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        monitoring = self.folder / 'monitoring'
        monitoring.mkdir(exist_ok=True)
        (monitoring / 'prometheus.yml').write_text('live prometheus\n')
        backup = self.folder / 'backup'
        backup.mkdir(exist_ok=True)
        (backup / 'prometheus.yml').write_text('old prometheus\n')
        (self.folder / 'blocky-prometheus-before-STAMP.exists').write_text('')
        fragment = '\n'.join([function(self.script, 'on_abort'),
                               function(self.script, 'something_touched'),
                               function(self.script, 'abort_run'), journal_reader(self.script),
                           container_helpers(self.script),
                               function(self.script, 'restart_policy_of'),
                               function(self.script, 'policy_for'),
                               function(self.script, 'recover'),
                               function(self.script, 'restore_config'),
                               monitoring_functions(self.script)])
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    f"pending_recovery='{pending}'\n"
                    "backup=''\n"
                    "config_backup_local=''\n"
                    'config_backup_ready=false\n'
                    'monitoring_backup_ready=true\n'
                    f"monitoring_backup='{backup}'\n"
                    f"replaced_services='{replaced}'\n"
                    "archival_stopped=''\n"
                    'config_committed=false\n'
                    'blocky_touched=false\n'
                    'abort_handled=false\n'
                    'completed=false\n'
                    f'base={base}\n'
                    f'monitoring={monitoring}\n')
        return self.run_bash(fragment + '\non_abort 2\n', preamble, **fakes)

    def test_monitor_started_by_recover_is_not_restarted_again(self):
        # `recover` podnosi kontener juz z przywróconymi plikami monitoringu -
        # drugi raz go nie restartujemy.
        result = self.run_abort(pending=' blocky-prometheus', fake_running='true')
        self.assertEqual(result.returncode, 130, result.stderr)
        calls = self.calls()
        self.assertIn('docker start blocky-prometheus', calls)
        self.assertNotIn('docker restart blocky-prometheus', calls)

    def test_monitor_running_before_the_restore_is_restarted_once(self):
        # Kontener działał juz przed przywroceniem plików: musi je wczytać przy
        # starcie, więc restart jest konieczny - i tylko jeden.
        result = self.run_abort(pending='', fake_running='true')
        self.assertEqual(result.returncode, 130, result.stderr)
        restarts = [call for call in self.calls()
                    if call.startswith('docker restart blocky-prometheus')]
        self.assertEqual(restarts, ['docker restart blocky-prometheus'])


# --- ciag dalszy rundy 3: port 3307, archiwum, dziennik, wlasnosc ----------


# Docker, ktory odróżnia `docker container inspect` od `docker inspect`.
DOCKER_CONTAINER = """#!/bin/sh
echo "docker $*" >> "$LOG"
case "$1" in
  container)
    [ "$2" = inspect ] || exit 1
    [ -f "$FIXTURES/$3.exists" ] && exit 0 || exit 1 ;;
  inspect)
    last=""
    for arg in "$@"; do last=$arg; done
    case "$*" in
      *'{{.State.Running}}'*) echo "${FAKE_RUNNING-false}" ;;
    esac
    exit 0 ;;
esac
exit 0
"""


# python3, ktory dopisuje nazwe zatrzymanego kontenera do dziennika
# (prawdziwy skrypt otwiera plik w trybie "a").
PYTHON_APPEND_STOP = """#!/bin/sh
for last; do :; done
printf '%s ' 'blocky-db-before-20260101T000000Z ' >> "$last"
exit 1
"""


class InstallRound3FollowupTests(unittest.TestCase):
    """Runda 3 (ciąg dalszy): port 3307, świeży Blocky, dziennik odzysku, własność."""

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
        env = dict(os.environ,
                   PATH=f'{self.folder}:{Path(sys.executable).parent}:{os.environ["PATH"]}',
                   LOG=str(self.folder / 'calls.log'), FIXTURES=str(self.folder))
        env.update({key.upper(): value for key, value in fakes.items()})
        return env

    def run_bash(self, body, preamble='set -euo pipefail\n', **fakes):
        return subprocess.run(['bash', '-c', preamble + body],
                              env=self.env(**fakes), capture_output=True, text=True)

    # --- T14: port 3307 i polityka restartu archiwum -----------------------
    def test_the_database_port_is_checked_after_the_recovery(self):
        # Archiwalny kontener trzyma 3307 do czasu odzysku: wcześniejsza kontrola
        # odrzucałaby samą siebie komunikatem o zajętym porcie.
        recovery = self.script.index('Odtwarzam kontener blocky-db')
        ports = self.script.index('for item in blocky-db:3307')
        self.assertLess(recovery, ports)

    def abort_fragment(self):
        return '\n'.join([function(self.script, 'on_exit'), function(self.script, 'on_abort'),
                           function(self.script, 'something_touched'),
                           function(self.script, 'abort_run'), journal_reader(self.script),
                           container_helpers(self.script), function(self.script, 'recover'),
                           function(self.script, 'restore_config'),
                           function(self.script, 'restart_policy_of'),
                           function(self.script, 'policy_for'),
                           monitoring_functions(self.script)])

    def abort_preamble(self, base, journal=''):
        return ('set -euo pipefail\n'
                'stamp=STAMP\n'
                'pending_recovery=""\n'
                'backup=""\n'
                'config_backup_local=""\n'
                'config_backup_ready=false\n'
                'monitoring_backup_ready=false\n'
                "archival_stopped=''\n"
                'config_committed=false\n'
                'blocky_touched=false\n'
                'abort_handled=false\n'
                'completed=false\n'
                f'base={base}\n'
                'monitoring=/nonexistent\n'
                f'db_stopped_file={journal}\n')

    def test_the_archival_container_gets_its_restart_policy_back(self):
        # Archiwalna baza wraca z polityką restartu: z --restart=no nie wstałaby
        # sama po restarcie hosta.
        self.fake('docker', DOCKER_FAKE)
        base = self.folder / 'base'
        base.mkdir()
        preamble = self.abort_preamble(base)
        preamble = preamble.replace("archival_stopped=''\n",
                                    "archival_stopped='blocky-db-before-20260101T000000Z'\n")
        result = self.run_bash(self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n",
                               preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('docker start blocky-db-before-20260101T000000Z', self.calls())
        self.assertIn('docker update --restart=unless-stopped blocky-db-before-20260101T000000Z',
                      self.calls())

    # --- T15: świeży kontener blocky nie zostaje po nieudanej instalacji ---
    def run_blocky_step(self, exists=False, was_running='false'):
        self.fake('docker', DOCKER_BLOCKY)
        self.fake('sleep', SLEEP)
        if exists:
            (self.folder / 'blocky.exists').write_text('')
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        (base / 'config.yml').write_text('nowa konfiguracja\n')
        stub_repo = self.folder / 'stub-repo'
        (stub_repo / 'scripts').mkdir(parents=True, exist_ok=True)
        start = self.script.index('if docker inspect blocky >/dev/null 2>&1; then',
                                  self.script.index('validate --config /app/config.yml'))
        end = self.script.index('\nretire blocky-prometheus', start)
        fragment = self.script[start:end]
        preamble = ('set -euo pipefail\n'
                    'stamp=STAMP\n'
                    f'repo={stub_repo}\n'
                    "dns_baseline=''\n"
                    'allow_no_dns=false\n'
                    f'blocky_was_running={was_running}\n'
                    "backup=''\n"
                    "pending_recovery=''\n"
                    "retired_present=''\n"
                    "retired_policy=''\n"
                    'blocky_touched=false\n'
                    'config_committed=false\n'
                    'abort_handled=false\n'
                    'completed=false\n'
                    f'base={base}\n'
                    'monitoring=/nonexistent\n'
                    'log_opts=()\n'
                    'blocky_image=ghcr.io/0xerr0r/blocky:v0.38.0\n')
        body = (self.abort_fragment() + "\ntrap 'on_exit' EXIT\n" + fragment)
        return self.run_bash(body, preamble, fake_healthcheck='fail', fake_schema='ok')

    def test_a_failed_fresh_install_removes_the_new_blocky_container(self):
        # Świeży kontener z --restart unless-stopped podniósłby się po restarcie
        # hosta i serwował szablon konfiguracji bez DSN.
        result = self.run_blocky_step()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('rm -f blocky', self.calls())

    def test_an_existing_blocky_container_is_not_removed_by_the_rollback(self):
        # Kontener, który istniał przed instalacją, zostaje: to jedyna kopia
        # działającej usługi.
        result = self.run_blocky_step(exists=True, was_running='true')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn('rm -f blocky', self.calls())

    # --- T24: dziennik odzysku --------------------------------------------
    def test_abort_reads_the_recovery_journal(self):
        # Sygnał w trakcie Pythona: lista zatrzymanych kontenerów jest jeszcze
        # pusta, ale dziennik odzysku już istnieje — wycofanie musi go przeczytać.
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-db-before-20260101T000000Z.exists').write_text('')
        base = self.folder / 'base'
        base.mkdir()
        journal = base / '.db-recovery-stopped.tmp'
        journal.write_text('blocky-db-before-20260101T000000Z ')
        result = self.run_bash(self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n",
                               self.abort_preamble(base, journal))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('docker start blocky-db-before-20260101T000000Z', self.calls())
        self.assertFalse(journal.exists())

    def test_the_journal_alone_counts_as_a_change(self):
        # Sam dziennik odzysku oznacza zmianę: bez niego wycofanie nie wiedziałoby,
        # które kontenery podnieść.
        base = self.folder / 'base'
        base.mkdir()
        journal = base / '.db-recovery-stopped.tmp'
        journal.write_text('blocky-db-before-20260101T000000Z ')
        body = (function(self.script, 'something_touched')
                + '\nif something_touched; then echo "zmiana"; else echo "bez zmian"; fi\n')
        result = self.run_bash(body, self.abort_preamble(base, journal))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('zmiana', result.stdout)

    def test_an_old_journal_is_kept_for_the_rollback(self):
        # Dziennik po poprzednim przebiegu zawiera nazwy zatrzymanych kontenerów:
        # ścieżka Pythona dopisuje do niego i zostawia go dla wycofania, które czyta
        # cały plik — nazwy z poprzedniego przebiegu też muszą wrócić do pracy.
        self.fake('python3', PYTHON_APPEND_STOP)
        # Dziennik zawiera tylko nazwy kontenerów, które nadal istnieją.
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-db-before-20251231T000000Z.exists').write_text('')
        (self.folder / 'blocky-db-before-20260101T000000Z.exists').write_text('')
        base = self.folder / 'base'
        base.mkdir()
        journal = base / '.db-recovery-stopped.tmp'
        journal.write_text('blocky-db-before-20251231T000000Z ')
        body = (journal_reader(self.script) + container_helpers(self.script)
                + region(self.script, 'db_recovery_flag=no-recover-data',
                          '$db_recovery)."\nfi\n'))
        preamble = ('set -euo pipefail\n'
                    'recover_data=true\n'
                    f'base={base}\n'
                    f'monitoring={self.folder / "monitoring"}\n'
                    f'repo={self.folder / "repo"}\n'
                    "archival_stopped=''\n"
                    "trap 'printf \"ARCHIVAL=[%s]\\n\" \"$archival_stopped\"' EXIT\n")
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('ARCHIVAL=[]', result.stdout)
        self.assertIn('blocky-db-before-20251231T000000Z', journal.read_text())
        self.assertIn('blocky-db-before-20260101T000000Z', journal.read_text())

    # --- T26: kontrola własności przed pierwszą zmianą --------------------
    def test_the_ownership_is_checked_before_the_first_change(self):
        guard = self.script.index('require_root_owned_paths || exit 1')
        for change in ('exec 9>/run/blockysetup-update.lock',
                       'bash "$repo/scripts/time-sync.sh" --ensure-deps',
                       'install -m 0644 "$prometheus_new" "$monitoring/prometheus.yml"',
                       '\nretire blocky-db\n'):
            self.assertLess(guard, self.script.index(change))

    # --- T29: porty 53/4000 tylko przy starcie Blocky ----------------------
    def run_blocky_ports(self, exists=False, mode='all'):
        self.fake('docker', DOCKER_CONTAINER)
        self.fake('ss', SS)
        if exists:
            (self.folder / 'blocky.exists').write_text('')
        body = region(self.script, 'blocky_exists=false', 'db_volume_exists=false')
        preamble = ('set -euo pipefail\n'
                    f'mode={mode}\n')
        return self.run_bash(body, preamble, fake_ss_port='53', fake_running='false')

    def test_the_blocky_ports_are_checked_for_a_fresh_install(self):
        # Świeża instalacja uruchamia Blocky: obca usługa na 53 blokuje start.
        result = self.run_blocky_ports()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Port 53 lub 4000 zajęty', result.stdout)

    def test_the_blocky_ports_are_not_checked_when_blocky_stays_stopped(self):
        # Kontener, który był zatrzymany, zostaje zatrzymany — portu nie zajmie,
        # więc obca usługa na 53 nie jest przeszkodą.
        result = self.run_blocky_ports(exists=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('Port 53 lub 4000 zajęty', result.stdout)

    def test_the_blocky_ports_are_not_checked_in_the_monitoring_mode(self):
        result = self.run_blocky_ports(mode='monitoring')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('Port 53 lub 4000 zajęty', result.stdout)

    # --- T30: właściciel katalogu instalacji i config.yml -------------------
    def run_owner_check(self):
        self.fake('stat', STAT_BY_NAME)
        base = self.folder / 'base'
        base.mkdir()
        (base / 'config.yml').write_text('konfiguracja\n')
        repo = self.folder / 'repo'
        repo.mkdir()
        (repo / 'config.yml').write_text('szablon\n')
        body = (function(self.script, 'require_root_owner')
                + region(self.script, 'chmod 0700 "$base"',
                         'require_root_owner "$base/config.yml" || exit 1\n'))
        preamble = ('set -euo pipefail\n'
                    f'base={base}\n'
                    f'repo={repo}\n'
                    'mode=all\n')
        return self.run_bash(body, preamble)

    def test_the_installation_directory_must_belong_to_root(self):
        (self.folder / 'base.owner').write_text('operator\n')
        result = self.run_owner_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn('musi należeć do roota', result.stderr)

    def test_the_configuration_file_must_belong_to_root(self):
        (self.folder / 'config.yml.owner').write_text('operator\n')
        result = self.run_owner_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn('musi należeć do roota', result.stderr)

    def test_a_root_owned_installation_directory_is_accepted(self):
        result = self.run_owner_check()
        self.assertEqual(result.returncode, 0, result.stderr)


# --- atrapa rundy 4: curl, który nie odpowiada -----------------------------

CURL_FAIL = """#!/bin/sh
echo "curl $*" >> "$LOG"
exit 1
"""


class InstallRound4Tests(unittest.TestCase):
    """Runda 4: świeży kontener, monitoring bez poprzednika, baza, własność, dziennik."""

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
        env = dict(os.environ,
                   PATH=f'{self.folder}:{Path(sys.executable).parent}:{os.environ["PATH"]}',
                   LOG=str(self.folder / 'calls.log'), FIXTURES=str(self.folder))
        env.update({key.upper(): value for key, value in fakes.items()})
        return env

    def run_bash(self, body, preamble='set -euo pipefail\n', **fakes):
        return subprocess.run(['bash', '-c', preamble + body],
                              env=self.env(**fakes), capture_output=True, text=True)

    def abort_fragment(self):
        return '\n'.join([function(self.script, 'on_exit'), function(self.script, 'on_abort'),
                           function(self.script, 'something_touched'),
                           function(self.script, 'abort_run'), journal_reader(self.script),
                           container_helpers(self.script),
                           function(self.script, 'recover'),
                           function(self.script, 'restart_policy_of'),
                           function(self.script, 'policy_for'),
                           function(self.script, 'restore_config'),
                           monitoring_functions(self.script)])

    def state_preamble(self, base='/nonexistent', pending='', fresh='', journal='/nonexistent',
                       monitoring='/nonexistent', ready='false'):
        return ('set -euo pipefail\n'
                'stamp=STAMP\n'
                f"pending_recovery='{pending}'\n"
                "backup=''\n"
                "config_backup_local=''\n"
                f'config_backup_ready={ready}\n'
                'monitoring_backup_ready=false\n'
                "archival_stopped=''\n"
                "replaced_services=''\n"
                f"fresh_services='{fresh}'\n"
                "retired_present=''\n"
                "retired_policy=''\n"
                'config_committed=false\n'
                'blocky_touched=false\n'
                'abort_handled=false\n'
                'completed=false\n'
                f'base={base}\n'
                f'monitoring={monitoring}\n'
                f'db_stopped_file={journal}\n'
                'log_opts=()\n'
                'blocky_image=ghcr.io/0xerr0r/blocky:v0.38.0\n')

    def fresh_blocky_source(self):
        """Gałąź `else` tworzenia świeżego kontenera blocky (bez otaczającego `fi`)."""
        index = self.script.index('docker run -d --name blocky ')
        start = self.script.rindex('\nelse\n', 0, index) + len('\nelse\n')
        end = self.script.index('\nfi\n', index)
        return self.script[start:end]

    def monitoring_step_source(self):
        """Fragment wymiany kontenerów monitoringu wraz z kontrolą gotowości."""
        start = self.script.index('retire blocky-prometheus')
        end = self.script.index('\nif $with_watchdog || $with_update_timer; then', start)
        return self.script[start:end]

    def database_step_source(self):
        """Fragment wymiany kontenera bazy wraz z kontrolą gotowości."""
        start = self.script.index('retire blocky-db')
        end = self.script.index('\nif docker inspect blocky >/dev/null 2>&1; then', start)
        return self.script[start:end]

    # --- R4-12: świeży kontener blocky nie zostaje po przerwanej instalacji ---
    def test_a_signal_during_the_creation_of_a_fresh_blocky_removes_the_container(self):
        # Sygnał w oknie między utworzeniem kontenera przez demona a rejestracją
        # nazwy zostawiłoby świeży kontener z --restart unless-stopped.
        docker_function = """docker() {
    echo "docker $*" >> "$LOG"
    case "$1" in
        inspect)
            last=""
            for arg in "$@"; do last=$arg; done
            case "$*" in
                *'io.blockysetup.managed'*) echo true; return 0 ;;
                *'{{.State.Running}}'*) echo false; return 0 ;;
            esac
            [ "$last" = "blocky-before-STAMP" ] && return 0
            # Demon zdążył utworzyć kontener blocky, zanim przyszła komenda `run`.
            [ "$last" = "blocky" ] && return 0
            return 1 ;;
        run) on_abort 2 ;;
    esac
    return 0
}
"""
        body = docker_function + self.abort_fragment() + '\n' + self.fresh_blocky_source() + '\n'
        result = self.run_bash(body, self.state_preamble())
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertIn('docker rm -f blocky', self.calls())

    def test_a_failed_docker_run_goes_through_the_rollback(self):
        # Nazwa kontenera jest rejestrowana przed `docker run`, więc nieudany start
        # idzie przez wycofanie: niedokończony następca znika, a host nie podniesie
        # go po restarcie.
        docker_function = """docker() {
    echo "docker $*" >> "$LOG"
    case "$1" in
        inspect)
            case "$*" in
                *'io.blockysetup.managed'*) echo true ;;
                *'{{.State.Running}}'*) echo false ;;
            esac
            return 0 ;;
        run) return 1 ;;
    esac
    return 0
}
"""
        body = (docker_function + self.abort_fragment() + "\ntrap 'on_exit' EXIT\n"
                + self.fresh_blocky_source() + '\n')
        result = self.run_bash(body, self.state_preamble())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Przywracam', result.stderr)
        self.assertIn('docker rm -f blocky', self.calls())

    # --- R4-21: świeży monitoring nie dostaje pustych plików ------------------
    def test_the_rollback_keeps_the_files_of_a_fresh_monitoring_service(self):
        # Usługa bez poprzednika: jej kontener wycofanie usuwa, więc plików
        # monitoringu nie ruszamy (prometheus.yml musi zostać dla działającego
        # kontenera, a katalogi Grafany nie mogą zostać opróżnione).
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-prometheus.exists').write_text('')
        (self.folder / 'blocky-grafana.exists').write_text('')
        monitoring = self.folder / 'monitoring'
        (monitoring / 'grafana' / 'provisioning').mkdir(parents=True)
        (monitoring / 'grafana' / 'provisioning' / 'live.yml').write_text('live\n')
        (monitoring / 'grafana' / 'dashboards').mkdir(parents=True)
        (monitoring / 'prometheus.yml').write_text('live prometheus\n')
        backup = self.folder / 'backup'
        backup.mkdir()
        preamble = self.state_preamble(pending=' blocky-prometheus blocky-grafana',
                                       fresh=' blocky-prometheus blocky-grafana',
                                       monitoring=monitoring)
        preamble = preamble.replace('monitoring_backup_ready=false',
                                    f"monitoring_backup='{backup}'\nmonitoring_backup_ready=true")
        body = self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n"
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue((monitoring / 'prometheus.yml').exists())
        self.assertTrue((monitoring / 'grafana' / 'provisioning' / 'live.yml').exists())
        self.assertIn('docker rm -f blocky-prometheus', self.calls())
        self.assertIn('docker rm -f blocky-grafana', self.calls())

    def test_a_fresh_monitoring_container_is_removed_by_the_rollback(self):
        # Świeży monitoring bez poprzednika: nowy kontener musi trafić do kolejki
        # wycofania, bo nie ma do czego wracać.
        self.fake('docker', DOCKER_FAKE)
        self.fake('curl', CURL_FAIL)
        self.fake('sleep', SLEEP)
        base = self.folder / 'base'
        base.mkdir()
        monitoring = self.folder / 'monitoring'
        monitoring.mkdir()
        body = '\n'.join([function(self.script, 'retire'), function(self.script, 'recover'),
                          container_helpers(self.script),
                          function(self.script, 'mark_replaced'),
                          function(self.script, 'mark_recovered'),
                          function(self.script, 'remember_pending'),
                          function(self.script, 'restart_policy_of'),
                          function(self.script, 'policy_for'),
                          self.abort_fragment()])
        body += "\ntrap 'on_exit' EXIT\n" + self.monitoring_step_source() + '\n'
        preamble = self.state_preamble(base, monitoring=monitoring)
        preamble += ('log_opts=()\n'
                     'prom_image=prom/prometheus:v3.16.0\n'
                     'grafana_image=grafana/grafana:13.4.0\n')
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('docker rm -f blocky-prometheus', self.calls())
        self.assertIn('docker rm -f blocky-grafana', self.calls())

    # --- R4-22: nieudany start bazy nie zostawia kontenera z autostartem -----
    def test_a_failed_database_start_stops_the_new_container(self):
        # Nowy kontener bazy po nieudanym starcie zostaje wyłączony z autostartu:
        # inaczej podniósłby się po restarcie hosta i zajął wolumen bazy.
        self.fake('docker', DOCKER_BLOCKY)
        self.fake('sleep', SLEEP)
        base = self.folder / 'base'
        base.mkdir()
        body = '\n'.join([function(self.script, 'retire'), function(self.script, 'recover'),
                          container_helpers(self.script),
                          function(self.script, 'mark_replaced'),
                          function(self.script, 'mark_recovered'),
                          function(self.script, 'remember_pending'),
                          function(self.script, 'stop_new_database'),
                          function(self.script, 'db_guard_note'),
                          function(self.script, 'restart_policy_of'),
                          function(self.script, 'policy_for'),
                          self.abort_fragment()])
        body += "\ntrap 'on_exit' EXIT\n" + self.database_step_source() + '\n'
        preamble = self.state_preamble(base, ready='true')
        preamble += ('log_opts=()\n'
                     'db_image=mariadb:11.4.14\n')
        result = self.run_bash(body, preamble, fake_healthcheck='fail', fake_run='ok')
        self.assertEqual(result.returncode, 1, result.stderr)
        calls = self.calls()
        self.assertIn('stop --timeout 60 blocky-db', calls)
        self.assertIn('update --restart=no blocky-db', calls)
        self.assertIn('zatrzymany z wyłączonym autostartem', result.stderr)

    def test_the_rollback_disables_the_autostart_of_the_new_database(self):
        # Przed podniesieniem archiwum nowy blocky-db musi mieć wyłączony autostart:
        # inaczej po restarcie hosta wzniósłby się obok archiwum na tym samym wolumenie.
        self.fake('docker', DOCKER_FAKE)
        base = self.folder / 'base'
        base.mkdir()
        (self.folder / 'blocky-db.exists').write_text('')
        preamble = self.state_preamble(base)
        preamble = preamble.replace("archival_stopped=''\n",
                                    "archival_stopped='blocky-db-before-20260101T000000Z'\n")
        body = self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n"
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        calls = self.calls()
        self.assertIn('docker update --restart=no blocky-db', calls)
        self.assertIn('docker start blocky-db-before-20260101T000000Z', calls)
        self.assertLess(calls.index('docker update --restart=no blocky-db'),
                        calls.index('docker start blocky-db-before-20260101T000000Z'))
        self.assertIn('wrócił do pracy', result.stderr)

    def test_a_port_held_by_our_own_database_container_is_reported_clearly(self):
        # Port 3307 może trzymać nasz własny archiwalny kontener bazy: komunikat
        # musi o tym mówić wprost, a nie zrzucać winę na obcą usługę.
        self.fake('docker', DOCKER_FAKE)
        self.fake('ss', SS)
        (self.folder / 'names').write_text('blocky-db-before-20260101T000000Z\n')
        body = region(self.script, 'for item in blocky-db:3307', '\ndone\n')
        result = self.run_bash(body, 'set -euo pipefail\n',
                               fake_ss_port='3307', fake_running='false')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Port 3307 zajęty przez kontener bazy BlockySetup', result.stdout)

    # --- R4-24: pliki env z hasłami muszą należeć do roota -------------------
    def run_env_owner_check(self, owner='root', target='mariadb.env', create=True):
        self.fake('stat', STAT_BY_NAME)
        monitoring = self.folder / 'monitoring'
        monitoring.mkdir()
        if create:
            (monitoring / 'mariadb.env').write_text('MARIADB_PASSWORD=secret\n')
            (monitoring / 'grafana.env').write_text('GF_SECURITY_ADMIN_PASSWORD=secret\n')
        (self.folder / f'{target}.owner').write_text(owner + '\n')
        self.assertIn('require_root_owner "$monitoring/mariadb.env"', self.script)
        self.assertIn('require_root_owner "$monitoring/grafana.env"', self.script)
        body = (function(self.script, 'require_root_owner')
                + '\n' + region(self.script, 'require_root_owner "$monitoring/mariadb.env"',
                                'require_root_owner "$monitoring/grafana.env" || exit 1\n'))
        preamble = ('set -euo pipefail\n'
                    f'monitoring={monitoring}\n')
        return self.run_bash(body, preamble)

    def test_the_database_password_file_must_belong_to_root(self):
        result = self.run_env_owner_check(owner='operator', target='mariadb.env')
        self.assertEqual(result.returncode, 1)
        self.assertIn('musi należeć do roota', result.stderr)

    def test_the_grafana_password_file_must_belong_to_root(self):
        result = self.run_env_owner_check(owner='operator', target='grafana.env')
        self.assertEqual(result.returncode, 1)
        self.assertIn('musi należeć do roota', result.stderr)

    def test_root_owned_password_files_are_accepted(self):
        result = self.run_env_owner_check()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_missing_password_file_does_not_block_the_install(self):
        # Plik, którego jeszcze nie ma, nie może zatrzymać instalacji.
        result = self.run_env_owner_check(create=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_password_files_are_checked_after_configure_py(self):
        # configure.py tworzy pliki env — kontrola właściciela musi być po nim.
        self.assertIn('require_root_owner "$monitoring/mariadb.env"', self.script)
        configure = self.script.index('python3 "$repo/scripts/configure.py" "${credentials_args[@]}"')
        check = self.script.index('require_root_owner "$monitoring/mariadb.env"')
        self.assertLess(configure, check)
        self.assertLess(check, self.script.index('check-containers.py', configure))

    # --- R4-25: dziennik odzysku bez nieistniejących kontenerów -------------
    def test_the_rollback_does_not_start_a_container_that_no_longer_exists(self):
        # Stary wpis w dzienniku (kontener usunięty ręcznie) nie może skutkować
        # błędem `docker start` i niepokoić operatora.
        self.fake('docker', DOCKER_FAKE)
        base = self.folder / 'base'
        base.mkdir()
        journal = base / '.db-recovery-stopped.tmp'
        journal.write_text('blocky-db-before-20260101T000000Z ')
        (self.folder / 'blocky-db.exists').write_text('')
        preamble = self.state_preamble(base, journal=journal)
        body = self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n"
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn('docker start blocky-db-before-20260101T000000Z', self.calls())
        self.assertNotIn('Nie udało się podnieść archiwalnego kontenera bazy', result.stderr)

    def test_the_rollback_keeps_the_journal_entry_when_the_daemon_is_down(self):
        # Padly demon to nie to samo co usuniety kontener: wpis z dziennika zostaje,
        # a `docker start` zglasza blad zamiast milczec.
        self.fake('docker', DOCKER_FAKE)
        base = self.folder / 'base'
        base.mkdir()
        journal = base / '.db-recovery-stopped.tmp'
        journal.write_text('blocky-db-before-20260101T000000Z ')
        preamble = self.state_preamble(base, journal=journal)
        body = self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n"
        result = self.run_bash(body, preamble, fake_daemon='down')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('docker start blocky-db-before-20260101T000000Z', self.calls())
        self.assertIn('Nie udało się podnieść archiwalnego kontenera bazy', result.stderr)

    # --- R4-26: kopia monitoringu widzi symlinki i puste katalogi -------------
    def run_copy_check(self, build):
        source = self.folder / 'source'
        source.mkdir()
        copy = self.folder / 'copy'
        copy.mkdir()
        build(source, copy)
        body = (function(self.script, 'copy_directory_complete')
                + '\ncopy_directory_complete "$source" "$copy"\n')
        preamble = ('set -euo pipefail\n'
                    f'source={source}\n'
                    f'copy={copy}\n')
        return self.run_bash(body, preamble)

    def test_copy_missing_a_symlink_is_not_complete(self):
        def build(source, copy):
            (source / 'ds.yml').write_text('live\n')
            (source / 'link.yml').symlink_to('ds.yml')
            (copy / 'ds.yml').write_text('live\n')
        result = self.run_copy_check(build)
        self.assertNotEqual(result.returncode, 0)

    def test_copy_missing_an_empty_directory_is_not_complete(self):
        def build(source, copy):
            (source / 'empty').mkdir()
            (source / 'ds.yml').write_text('live\n')
            (copy / 'ds.yml').write_text('live\n')
        result = self.run_copy_check(build)
        self.assertNotEqual(result.returncode, 0)

    def test_copy_with_a_symlink_to_another_target_is_not_complete(self):
        def build(source, copy):
            (source / 'ds.yml').write_text('live\n')
            (source / 'link.yml').symlink_to('ds.yml')
            (copy / 'ds.yml').write_text('live\n')
            (copy / 'link.yml').symlink_to('other.yml')
        result = self.run_copy_check(build)
        self.assertNotEqual(result.returncode, 0)

    def test_identical_copy_with_a_symlink_is_complete(self):
        def build(source, copy):
            (source / 'ds.yml').write_text('live\n')
            (source / 'link.yml').symlink_to('ds.yml')
            (source / 'empty').mkdir()
            (copy / 'ds.yml').write_text('live\n')
            (copy / 'link.yml').symlink_to('ds.yml')
            (copy / 'empty').mkdir()
        result = self.run_copy_check(build)
        self.assertEqual(result.returncode, 0, result.stderr)

    # --- R4-13: odmowa odzysku bazy ma jawny komunikat ----------------------
    def test_the_refusal_of_the_database_recovery_explains_the_rollback(self):
        # Odmowa dotyczy automatycznego odtworzenia kontenera bazy: wycofanie
        # może jeszcze podnieść archiwalny kontener zatrzymany w tym lub
        # poprzednim przebiegu — operator musi o tym wiedzieć.
        self.fake('python3', PYTHON_PARTIAL_STOP)
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-db-before-20260101T000000Z.exists').write_text('')
        base = self.folder / 'base'
        base.mkdir()
        body = (journal_reader(self.script) + container_helpers(self.script)
                + region(self.script, 'db_recovery_flag=no-recover-data',
                          '$db_recovery)."\nfi\n'))
        preamble = ('set -euo pipefail\n'
                    'recover_data=true\n'
                    f'base={base}\n'
                    f'monitoring={self.folder / "monitoring"}\n'
                    f'repo={self.folder / "repo"}\n'
                    "archival_stopped=''\n")
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Odmowa dotyczy automatycznego odtworzenia kontenera bazy',
                      result.stderr)
        self.assertIn('archiwalny kontener', result.stderr)


# --- atrapy rundy 5 --------------------------------------------------------

# Demon nie odpowiada: `inspect` i `ps` zawodzą, więc stanu kontenera nie da
# się potwierdzić — wycofanie musi przerwać, a nie zgadywać.
DOCKER_NO_STATE = """#!/bin/sh
echo "docker $*" >> "$LOG"
case "$1" in
  inspect|ps|info) exit 1 ;;
esac
exit 0
"""

# Kontener, który nigdy nie zatrzymuje się (okno zatrzymywania, które się nie
# kończy): `State.Running` wciąż wynosi true, więc `docker start` byłby
# cichym no-op (304, kod 0).
DOCKER_NEVER_STOPS = """#!/bin/sh
echo "docker $*" >> "$LOG"
case "$1" in
  inspect)
    last=""
    for arg in "$@"; do last=$arg; done
    case "$*" in
      *'{{.State.Running}}'*) echo true ;;
      *'io.blockysetup.managed'*) echo true ;;
    esac
    [ -f "$FIXTURES/$last.exists" ] && exit 0 || exit 1 ;;
  ps) exit 0 ;;
esac
exit 0
"""

# Kontener zatrzymuje się dopiero po trzecim odpytaniu: model okna zatrzymywania.
DOCKER_STOPS_LATE = """#!/bin/sh
echo "docker $*" >> "$LOG"
case "$1" in
  inspect)
    last=""
    for arg in "$@"; do last=$arg; done
    case "$*" in
      *'{{.State.Running}}'*)
        count=$(cat "$FIXTURES/$last.count" 2>/dev/null || echo 0)
        count=$((count + 1))
        echo "$count" > "$FIXTURES/$last.count"
        [ "$count" -ge 3 ] && echo false || echo true ;;
      *'io.blockysetup.managed'*) echo true ;;
    esac
    [ -f "$FIXTURES/$last.exists" ] && exit 0 || exit 1 ;;
  ps) exit 0 ;;
esac
exit 0
"""

# `inspect` zawodzi, ale lista kontenerów odpowiada: stanu nie da się
# potwierdzić, więc nazwa musi zostać w dzienniku odzysku.
DOCKER_INSPECT_ERROR = """#!/bin/sh
echo "docker $*" >> "$LOG"
case "$1" in
  inspect) exit 1 ;;
  ps)
    [ "$FAKE_DAEMON" = down ] && exit 1
    echo "blocky-db-before-20260101T000000Z"
    exit 0 ;;
  start) [ "$FAKE_DAEMON" = down ] && exit 1; exit 0 ;;
esac
exit 0
"""


class InstallRound5Tests(unittest.TestCase):
    """Runda 5: wycofanie nie usuwa cudzych kontenerów, bramki są fail-closed."""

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
        env = dict(os.environ,
                   PATH=f'{self.folder}:{Path(sys.executable).parent}:{os.environ["PATH"]}',
                   LOG=str(self.folder / 'calls.log'), FIXTURES=str(self.folder))
        env.update({key.upper(): value for key, value in fakes.items()})
        return env

    def run_bash(self, body, preamble='set -euo pipefail\n', **fakes):
        return subprocess.run(['bash', '-c', preamble + body],
                              env=self.env(**fakes), capture_output=True, text=True)

    def abort_fragment(self):
        return '\n'.join([function(self.script, 'on_exit'), function(self.script, 'on_abort'),
                          function(self.script, 'something_touched'),
                          function(self.script, 'abort_run'), journal_reader(self.script),
                          container_helpers(self.script),
                          function(self.script, 'recover'),
                          function(self.script, 'restart_policy_of'),
                          function(self.script, 'policy_for'),
                          function(self.script, 'restore_config'),
                          monitoring_functions(self.script)])

    def state_preamble(self, base='/nonexistent', pending='', archival='', journal='/nonexistent',
                       monitoring='/nonexistent', ready='false'):
        return ('set -euo pipefail\n'
                'stamp=STAMP\n'
                f"pending_recovery='{pending}'\n"
                "backup=''\n"
                "config_backup_local=''\n"
                f'config_backup_ready={ready}\n'
                'monitoring_backup_ready=false\n'
                f"archival_stopped='{archival}'\n"
                "replaced_services=''\n"
                "fresh_services=''\n"
                "retired_present=''\n"
                "retired_policy=''\n"
                'config_committed=false\n'
                'blocky_touched=false\n'
                'abort_handled=false\n'
                'completed=false\n'
                f'base={base}\n'
                f'monitoring={monitoring}\n'
                f'db_stopped_file={journal}\n'
                'log_opts=()\n'
                'blocky_image=ghcr.io/0xerr0r/blocky:v0.38.0\n')

    def retire_fragment(self):
        """Fragment `retire`/`recover` wraz z pomocnikami stanu kontenera."""
        return '\n'.join([function(self.script, 'restart_policy_of'),
                          function(self.script, 'policy_for'),
                          container_helpers(self.script),
                          function(self.script, 'retire'),
                          function(self.script, 'recover')])

    def database_step_source(self):
        """Fragment wymiany kontenera bazy wraz z kontrolą gotowości."""
        start = self.script.index('retire blocky-db')
        end = self.script.index('\nif docker inspect blocky >/dev/null 2>&1; then', start)
        return self.script[start:end]

    def fresh_blocky_source(self):
        """Gałąź `else` tworzenia świeżego kontenera blocky (bez otaczającego `fi`)."""
        index = self.script.index('docker run -d --name blocky ')
        start = self.script.rindex('\nelse\n', 0, index) + len('\nelse\n')
        end = self.script.index('\nfi\n', index)
        return self.script[start:end]

    # --- R5-02: wycofanie nie usuwa cudzego kontenera ----------------------
    def test_retire_stops_when_the_container_state_cannot_be_confirmed(self):
        # Nie da się potwierdzić, czy kontener istnieje (demon nie odpowiada):
        # wycofanie musi przerwać, zanim cokolwiek zmutuje. Wcześniej `retire`
        # wracał sukcesem, a `recover` kasował potem kontener po nazwie.
        self.fake('docker', DOCKER_NO_STATE)
        body = self.retire_fragment() + '\nretire blocky-db\n'
        result = self.run_bash(body, self.state_preamble())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Nie udało się ustalić, czy kontener blocky-db istnieje',
                      result.stderr)
        calls = self.calls()
        self.assertFalse(any(call.startswith(('docker stop', 'docker rename', 'docker rm'))
                             for call in calls), calls)

    def test_retire_of_every_service_uses_the_same_fail_closed_gate(self):
        # Ten sam kod obsługuje bazę, Blocky i monitoring: bramka musi obowiązywać
        # wszystkie trzy usługi, inaczej obcy kontener ginie tylko w jednej z nich.
        self.fake('docker', DOCKER_NO_STATE)
        body = self.retire_fragment() + '\nfor name in blocky-db blocky blocky-prometheus; do\n'
        body += '    retire "$name" || true\ndone\n'
        result = self.run_bash(body, self.state_preamble())
        self.assertEqual(result.stderr.count('Nie udało się ustalić, czy kontener'), 3,
                         result.stderr)
        calls = self.calls()
        self.assertFalse(any(call.startswith(('docker stop', 'docker rename', 'docker rm'))
                             for call in calls), calls)

    def test_recover_does_not_remove_a_foreign_container(self):
        # Kontener pod naszą nazwą, ale bez naszego znacznika, należy do kogoś
        # innego: `docker rm -f` po nazwie skasowałby jego dane.
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-db.exists').write_text('')
        (self.folder / 'blocky-db.foreign').write_text('')
        (self.folder / 'blocky-db-before-STAMP.exists').write_text('')
        body = self.retire_fragment() + '\nrecover blocky-db\n'
        result = self.run_bash(body, self.state_preamble())
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('docker rm -f blocky-db', self.calls())
        self.assertIn('io.blockysetup.managed', result.stderr)

    def test_the_fresh_blocky_container_is_not_removed_when_a_foreign_container_holds_the_name(self):
        # Świeży Blocky: nazwa mogła zostać zajęta przez obcy kontener. Wycofanie
        # nie może go skasować, żeby odzyskać swoją nazwę.
        docker_function = """docker() {
    echo "docker $*" >> "$LOG"
    case "$1" in
        inspect)
            case "$*" in
                *'io.blockysetup.managed'*) echo ''; return 0 ;;
                *'{{.State.Running}}'*) echo false; return 0 ;;
            esac
            return 0 ;;
        run) return 1 ;;
    esac
    return 0
}
"""
        body = (docker_function + self.abort_fragment()
                + function(self.script, 'remember_pending')
                + "\ntrap 'on_exit' EXIT\n" + self.fresh_blocky_source() + '\n')
        result = self.run_bash(body, self.state_preamble())
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('docker rm -f blocky', self.calls())
        self.assertIn('io.blockysetup.managed', result.stderr)

    # --- A2: start dopiero po faktycznym zatrzymaniu -----------------------
    def test_retire_waits_for_the_container_to_actually_stop(self):
        # Kontener nie zatrzymuje się: po przekroczeniu budżetu stanu nie
        # potwierdziliśmy, więc wycofanie przerywa (fail closed) zamiast
        # zmieniać nazwę kontenera, który wciąż działa.
        self.fake('docker', DOCKER_NEVER_STOPS)
        self.fake('sleep', SLEEP)
        (self.folder / 'blocky-db.exists').write_text('')
        body = self.retire_fragment() + '\nretire blocky-db\n'
        result = self.run_bash(body, self.state_preamble())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('nie zatrzymał się w wyznaczonym czasie', result.stderr)
        self.assertNotIn('docker rename blocky-db blocky-db-before-STAMP', self.calls())

    def test_the_rollback_waits_for_a_container_that_is_still_stopping(self):
        # Kontener w oknie zatrzymywania: `docker start` byłby cichym no-op
        # (304, kod 0), więc wycofanie czeka na faktyczne zatrzymanie i dopiero
        # potem podnosi kontener.
        self.fake('docker', DOCKER_STOPS_LATE)
        self.fake('sleep', SLEEP)
        (self.folder / 'blocky-db-before-20260101T000000Z.exists').write_text('')
        preamble = self.state_preamble(
            archival='blocky-db-before-20260101T000000Z')
        body = self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n"
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('docker start blocky-db-before-20260101T000000Z', self.calls())
        self.assertIn('wrócił do pracy', result.stderr)

    # --- B1: dziennik odzysku nie gubi nazny przy błędzie inspect -----------
    def test_the_journal_keeps_the_name_when_the_state_cannot_be_confirmed(self):
        # Chwilowy błąd `inspect` przy żywym demonie nie może zgubić nazwy:
        # kontener zostałby zatrzymany na zawsze, a następny przebieg nie
        # wiedziałby, co podnieść.
        self.fake('docker', DOCKER_INSPECT_ERROR)
        base = self.folder / 'base'
        base.mkdir()
        journal = base / '.db-recovery-stopped.tmp'
        journal.write_text('blocky-db-before-20260101T000000Z ')
        preamble = self.state_preamble(base, journal=journal)
        body = self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n"
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('docker start blocky-db-before-20260101T000000Z', self.calls())

    # --- B2: stop_new_database mówi prawdę ---------------------------------
    def database_step(self, **fakes):
        self.fake('docker', DOCKER_BLOCKY)
        self.fake('sleep', SLEEP)
        base = self.folder / 'base'
        base.mkdir(exist_ok=True)
        body = '\n'.join([function(self.script, 'retire'), function(self.script, 'recover'),
                          container_helpers(self.script),
                          function(self.script, 'mark_replaced'),
                          function(self.script, 'mark_recovered'),
                          function(self.script, 'remember_pending'),
                          function(self.script, 'stop_new_database'),
                          function(self.script, 'db_guard_note'),
                          function(self.script, 'restart_policy_of'),
                          function(self.script, 'policy_for'),
                          self.abort_fragment()])
        body += "\ntrap 'on_exit' EXIT\n" + self.database_step_source() + '\n'
        preamble = self.state_preamble(base, ready='true')
        preamble += 'db_image=mariadb:11.4.14\n'
        return self.run_bash(body, preamble, fake_healthcheck='fail', fake_run='ok', **fakes)

    def test_stop_new_database_does_not_claim_a_stop_that_failed(self):
        # Nie udało się zatrzymać kontenera: komunikat nie może twierdzić, że
        # został zatrzymany, i musi wskazać ręczne działanie.
        result = self.database_step(fake_stop='fail')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn('został zatrzymany z wyłączonym autostartem', result.stderr)
        self.assertIn('nie udało się zatrzymać nowego kontenera blocky-db', result.stderr)
        self.assertIn('docker stop blocky-db', result.stderr)

    def test_stop_new_database_does_not_claim_a_disabled_autostart(self):
        # Nie udało się wyłączyć autostartu: komunikat musi o tym powiedzieć,
        # bo inaczej operator myśli, że kontener nie wstanie po restarcie hosta.
        result = self.database_step(fake_update='fail')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn('został zatrzymany z wyłączonym autostartem', result.stderr)
        self.assertIn('nie udało się wyłączyć mu autostartu', result.stderr)

    # --- B3: komunikat nie odsyła do logów usuniętego kontenera -------------
    def test_the_messages_do_not_point_at_the_logs_of_a_removed_container(self):
        # Wycofanie usuwa nowy kontener, więc odsyłanie operatora do
        # `docker logs` tego kontenera kazałoby mu szukać logów nieistniejącego
        # kontenera. Logi nowego kontenera wypisuje `wait_http` przed wycofaniem.
        for name in ('blocky-prometheus', 'blocky-grafana'):
            message = region(self.script, f'Brak zachowanego kontenera {name};', '\n')
            self.assertIn('logi wypisano powyżej', message)
            self.assertNotIn('docker logs', message)

    # --- #8: nieudane wyłączenie autostartu blokuje podniesienie archiwum ---
    def test_the_rollback_does_not_start_the_archive_when_the_autostart_cannot_be_disabled(self):
        # Nowy blocky-db i archiwum nie mogą wstać obok siebie na tym samym
        # wolumenie (dwie MariaDB na jednym datadirze). Bez potwierdzonego
        # wyłączenia autostartu wycofanie nie podnosi archiwum.
        self.fake('docker', DOCKER_FAKE)
        base = self.folder / 'base'
        base.mkdir()
        (self.folder / 'blocky-db.exists').write_text('')
        preamble = self.state_preamble(base, archival='blocky-db-before-20260101T000000Z')
        body = self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n"
        result = self.run_bash(body, preamble, fake_update='fail')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn('docker start blocky-db-before-20260101T000000Z', self.calls())
        self.assertIn('Nie udało się wyłączyć autostartu kontenera blocky-db',
                      result.stderr)
        self.assertNotIn('nowy blocky-db pozostaje zatrzymany z wyłączonym autostartem',
                         result.stderr)

    # --- #10: sygnał przy tworzeniu świeżej bazy ---------------------------
    def test_a_signal_during_the_creation_of_a_fresh_database_removes_the_container(self):
        # Sygnał w oknie między utworzeniem kontenera przez demona a
        # rejestracją nazwy zostawiłoby świeży kontener z --restart
        # unless-stopped: po restarcie hosta wstałby na wolumenie bazy.
        docker_function = """docker() {
    echo "docker $*" >> "$LOG"
    case "$1" in
        inspect)
            last=""
            for arg in "$@"; do last=$arg; done
            case "$*" in
                *'io.blockysetup.managed'*) echo true ;;
                *'{{.State.Running}}'*) echo false ;;
            esac
            [ -f "$FIXTURES/$last.exists" ] && return 0
            return 1 ;;
        run) touch "$FIXTURES/blocky-db.exists"; on_abort 2 ;;
    esac
    return 0
}
"""
        body = (docker_function + self.abort_fragment()
                + function(self.script, 'retire')
                + function(self.script, 'remember_pending')
                + function(self.script, 'mark_replaced')
                + function(self.script, 'mark_recovered')
                + "\ntrap 'on_exit' EXIT\n" + self.database_step_source() + '\n')
        preamble = self.state_preamble()
        preamble += 'db_image=mariadb:11.4.14\n'
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertIn('docker rm -f blocky-db', self.calls())

    def test_the_database_name_is_registered_before_the_container_is_created(self):
        # Sama kolejność w skrypcie: nazwa trafia do kolejki wycofania przed
        # `docker run`, a `mark_replaced` zdejmuje ją po udanym starcie.
        step = self.database_step_source()
        self.assertLess(step.index('remember_pending blocky-db'),
                        step.index('docker run -d --name blocky-db'))
        self.assertLess(step.index('docker run -d --name blocky-db'),
                        step.index('mark_replaced blocky-db'))

    # --- #11: dziennik przeżywa nieudane wycofanie -------------------------
    def test_the_journal_survives_a_failed_rollback(self):
        # Nieudany start archiwum (np. padły demon) nie może kasować dziennika:
        # bez niego następny przebieg nie dokończy odzysku.
        self.fake('docker', DOCKER_FAKE)
        base = self.folder / 'base'
        base.mkdir()
        journal = base / '.db-recovery-stopped.tmp'
        journal.write_text('blocky-db-before-20260101T000000Z ')
        preamble = self.state_preamble(base, journal=journal)
        body = self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n"
        result = self.run_bash(body, preamble, fake_daemon='down')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Nie udało się podnieść archiwalnego kontenera bazy', result.stderr)
        self.assertTrue(journal.exists(), 'dziennik odzysku zniknął po nieudanym wycofaniu')
        self.assertIn('blocky-db-before-20260101T000000Z', journal.read_text())

    def test_the_journal_is_removed_after_the_archive_is_back(self):
        # Po udanym podniesieniu archiwum dziennik jest zbędny i znika.
        self.fake('docker', DOCKER_FAKE)
        base = self.folder / 'base'
        base.mkdir()
        (self.folder / 'blocky-db-before-20260101T000000Z.exists').write_text('')
        journal = base / '.db-recovery-stopped.tmp'
        journal.write_text('blocky-db-before-20260101T000000Z ')
        preamble = self.state_preamble(base, journal=journal)
        body = self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n"
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('docker start blocky-db-before-20260101T000000Z', self.calls())
        self.assertFalse(journal.exists(), 'dziennik odzysku został po udanym wycofaniu')

    def test_the_journal_is_removed_when_the_install_is_completed(self):
        # Ścieżka Pythona zostawia dziennik dla wycofania, więc po udanym przebiegu
        # musi go sprzątnąć koniec instalacji — inaczej trafiłby do następnego
        # wycofania razem z nazwami archiwów, które celowo zostają zatrzymane.
        base = self.folder / 'base'
        base.mkdir()
        journal = base / '.db-recovery-stopped.tmp'
        journal.write_text('blocky-db-before-20260101T000000Z ')
        preamble = self.state_preamble(base, journal=journal)
        body = region(self.script, 'completed=true', 'exec 9>&-') + '\n'
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(journal.exists(), 'dziennik odzysku został po udanej instalacji')


# --- atrapy rundy 6 --------------------------------------------------------

# Następca (blocky-db) stoi, a archiwum wciąż działa: `docker stop` nie zdążył
# zatrzymać kontenera, więc wycofanie zostawia go w spokoju — nazwa musi jednak
# zostać w dzienniku odzysku.
DOCKER_ARCHIVE_STILL_RUNNING = """#!/bin/sh
echo "docker $*" >> "$LOG"
case "$1" in
  ps) [ -f "$FIXTURES/names" ] && cat "$FIXTURES/names"; exit 0 ;;
  inspect)
    last=""
    for arg in "$@"; do last=$arg; done
    case "$*" in
      *'{{.State.Running}}'*)
        case "$last" in
          blocky-db) echo false ;;
          *) echo true ;;
        esac ;;
    esac
    exit 0 ;;
esac
exit 0
"""

# `ss`, które zawodzi: pusty wynik przy kodzie wyjścia 1 to stan nieznany,
# a nie „port wolny".
SS_FAILS = """#!/bin/sh
echo "ss $*" >> "$LOG"
exit 1
"""


class InstallRound6Tests(unittest.TestCase):
    """Runda 6: dziennik odzysku, zachowany wolumen Grafany i kontrola portów."""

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
        env = dict(os.environ,
                   PATH=f'{self.folder}:{Path(sys.executable).parent}:{os.environ["PATH"]}',
                   LOG=str(self.folder / 'calls.log'), FIXTURES=str(self.folder))
        env.update({key.upper(): value for key, value in fakes.items()})
        return env

    def run_bash(self, body, preamble='set -euo pipefail\n', **fakes):
        return subprocess.run(['bash', '-c', preamble + body],
                              env=self.env(**fakes), capture_output=True, text=True)

    def abort_fragment(self):
        return '\n'.join([function(self.script, 'on_exit'), function(self.script, 'on_abort'),
                          function(self.script, 'something_touched'),
                          function(self.script, 'abort_run'), journal_reader(self.script),
                          container_helpers(self.script),
                          function(self.script, 'recover'),
                          function(self.script, 'restart_policy_of'),
                          function(self.script, 'policy_for'),
                          function(self.script, 'restore_config'),
                          monitoring_functions(self.script)])

    def state_preamble(self, base='/nonexistent', archival='', journal='/nonexistent'):
        return ('set -euo pipefail\n'
                'stamp=STAMP\n'
                "pending_recovery=''\n"
                "backup=''\n"
                "config_backup_local=''\n"
                'config_backup_ready=false\n'
                'monitoring_backup_ready=false\n'
                f"archival_stopped='{archival}'\n"
                "replaced_services=''\n"
                "fresh_services=''\n"
                "retired_present=''\n"
                "retired_policy=''\n"
                'config_committed=false\n'
                'blocky_touched=false\n'
                'abort_handled=false\n'
                'completed=false\n'
                f'base={base}\n'
                'monitoring=/nonexistent\n'
                f'db_stopped_file={journal}\n'
                'log_opts=()\n')

    # --- AI3-N02: nazwa archiwum nie ginie z dziennikiem odzysku -------------
    def test_the_journal_keeps_the_archive_left_stopped_by_the_successor(self):
        # Nowa baza przejęła już wolumen: archiwum zostaje zatrzymane, ale jego nazwa
        # musi zostać w dzienniku. Bez niego plik dziennika znikał (pusta lista
        # `journal_left`), a następny przebieg — `blocky-db` już istnieje, więc
        # ścieżka odzysku jest pomijana — nie mógł dokończyć odzysku.
        self.fake('docker', DOCKER_FAKE)
        (self.folder / 'blocky-db.exists').write_text('')
        (self.folder / 'blocky-db-before-20260101T000000Z.exists').write_text('')
        base = self.folder / 'base'
        base.mkdir()
        journal = base / '.db-recovery-stopped.tmp'
        journal.write_text('blocky-db-before-20260101T000000Z ')
        preamble = self.state_preamble(base, archival='blocky-db-before-20260101T000000Z',
                                       journal=journal)
        body = self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n"
        result = self.run_bash(body, preamble, fake_running='true')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('Baza działa na kontenerze blocky-db', result.stderr)
        self.assertTrue(journal.exists(), 'dziennik odzysku zniknął')
        self.assertIn('blocky-db-before-20260101T000000Z', journal.read_text())

    def test_the_journal_keeps_the_archive_that_is_still_running(self):
        # Kontener wciąż działa (okno zatrzymywania, które się nie kończy):
        # wycofanie zostawia go w spokoju, ale nazwa musi zostać w dzienniku —
        # inaczej droga odzysku ginie razem z plikiem.
        self.fake('docker', DOCKER_ARCHIVE_STILL_RUNNING)
        self.fake('sleep', SLEEP)
        (self.folder / 'names').write_text('blocky-db-before-20260101T000000Z\n')
        (self.folder / 'blocky-db-before-20260101T000000Z.exists').write_text('')
        base = self.folder / 'base'
        base.mkdir()
        journal = base / '.db-recovery-stopped.tmp'
        journal.write_text('blocky-db-before-20260101T000000Z ')
        preamble = self.state_preamble(base, archival='blocky-db-before-20260101T000000Z',
                                       journal=journal)
        preamble += 'stop_wait_attempts=1\n'
        body = self.abort_fragment() + "\ntrap 'on_exit' EXIT\nexit 1\n"
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('wciąż działa', result.stderr)
        self.assertTrue(journal.exists(), 'dziennik odzysku zniknął')
        self.assertIn('blocky-db-before-20260101T000000Z', journal.read_text())

    # --- AI1-N04: zachowany wolumen Grafany to nie nowa instalacja ---------
    def test_a_preserved_grafana_volume_without_a_password_is_refused(self):
        # Kontener Grafany zniknął, ale wolumen z danymi (i hasłem administratora
        # w bazie Grafany) został: to nie jest nowa instalacja. Bez pliku z hasłem
        # odmawiamy — nowe hasło nigdy nie zastąpi starego.
        self.fake('docker', DOCKER_FAKE)
        monitoring = self.folder / 'monitoring'
        monitoring.mkdir()
        fragment = (function(self.script, 'grafana_check')
                    + '\ngrafana_existed=false\ngrafana_volume_exists=false\ngrafana_check\n')
        result = self.run_bash(fragment,
                               'set -euo pipefail\n'
                               f'monitoring={monitoring}\n',
                               fake_grafana_volume='present')
        self.assertEqual(result.returncode, 1)
        self.assertIn('zachowany wolumen blocky_grafana_data', result.stderr)

    def test_a_preserved_grafana_volume_is_not_reported_as_a_fresh_installation(self):
        # Wolumen przetrwał, kontener nie: instalator nie może twierdzić, że to nowa
        # instalacja — hasło administratora zostało w bazie Grafany.
        self.fake('docker', DOCKER_FAKE)
        monitoring = self.folder / 'monitoring'
        monitoring.mkdir()
        (monitoring / 'grafana.env').write_text('GF_SECURITY_ADMIN_PASSWORD=secret\n')
        fragment = (function(self.script, 'grafana_check')
                    + '\ngrafana_existed=false\ngrafana_volume_exists=false\ngrafana_check\n')
        fragment += region(self.script, 'if $grafana_existed; then', '\nfi\n')
        result = self.run_bash(fragment,
                               'set -euo pipefail\n'
                               f'monitoring={monitoring}\n',
                               fake_grafana_volume='present')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('Nowa instalacja', result.stdout)
        self.assertIn('zachowany wolumen blocky_grafana_data', result.stdout)

    def test_a_fresh_installation_is_still_reported_as_new(self):
        # Bez kontenera i bez wolumenu to jest nowa instalacja — komunikat zostaje.
        self.fake('docker', DOCKER_FAKE)
        monitoring = self.folder / 'monitoring'
        monitoring.mkdir()
        fragment = (function(self.script, 'grafana_check')
                    + '\ngrafana_existed=false\ngrafana_volume_exists=false\ngrafana_check\n')
        fragment += region(self.script, 'if $grafana_existed; then', '\nfi\n')
        result = self.run_bash(fragment,
                               'set -euo pipefail\n'
                               f'monitoring={monitoring}\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Nowa instalacja', result.stdout)

    # --- AI1-N08: błąd `ss` to stan nieznany, nie wolny port ----------------
    def test_a_broken_ss_is_not_a_free_dns_port(self):
        # `ss` z kodem 1 i pustym stdout oznacza stan nieznany: bez potwierdzenia
        # nie wolno zakładać, że port 53 albo 4000 jest wolny.
        self.fake('docker', DOCKER_FAKE)
        self.fake('ss', SS_FAILS)
        body = region(self.script, 'if ! $blocky_running && ! $blocky_exists',
                      'db_volume_exists=false')
        preamble = ('set -euo pipefail\n'
                    'blocky_exists=false\n'
                    'blocky_running=false\n'
                    'mode=all\n')
        result = self.run_bash(body, preamble)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się sprawdzić portów 53 i 4000', result.stderr)

    def test_a_broken_ss_is_not_a_free_service_port(self):
        # Ta sama zasada przy kontenerach: błąd `ss` to odmowa, nie „port wolny".
        self.fake('docker', DOCKER_FAKE)
        self.fake('ss', SS_FAILS)
        body = region(self.script, 'for item in blocky-db:3307', '\ndone\n')
        result = self.run_bash(body)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się sprawdzić portu 3307', result.stderr)
