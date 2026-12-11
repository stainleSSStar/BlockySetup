import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]

# Atrapa dockera: prócz stanu kontenera obsługuje sondę MariaDB (docker exec) i liczy
# wywołania sond, żeby dało się odróżnić pojedyncze potknięcie od trwałej awarii.
DOCKER = r"""#!/bin/sh
printf '%s\n' "$*" >> "$FIXTURES/docker.log"
probe() {
  mode=$(cat "$FIXTURES/$1.probe" 2>/dev/null || echo ok)
  count=$(cat "$FIXTURES/$1.probe_calls" 2>/dev/null || echo 0)
  count=$((count + 1))
  printf '%s\n' "$count" > "$FIXTURES/$1.probe_calls"
  case "$mode" in
    fail) return 1 ;;
    flaky) [ "$count" -eq 1 ] && return 1; return 0 ;;
    *) return 0 ;;
  esac
}
case "$1" in
  info) exit 0 ;;
  inspect)
    if [ "$2" = "--format" ]; then
      fmt=$3; name=$4
      [ -f "$FIXTURES/$name.vanish" ] && exit 1
      case "$fmt" in
        *State.Running*) cat "$FIXTURES/$name.running" ;;
        *Health.Status*) cat "$FIXTURES/$name.health" ;;
        *FailingStreak*) cat "$FIXTURES/$name.streak" ;;
        *Config.Healthcheck*) cat "$FIXTURES/$name.healthcheck" 2>/dev/null || echo yes ;;
      esac
      exit 0
    fi
    [ -f "$FIXTURES/$2.exists" ] && exit 0 || exit 1
    ;;
  exec)
    case "$2" in
      blocky-db) probe blocky-db; exit $? ;;
      *) exit 1 ;;
    esac
    ;;
  start|restart)
    echo "$1 $2" >> "$FIXTURES/actions.log"
    # Atrapa odmawiająca restartu jednej usługi.
    [ -f "$FIXTURES/$2.restart-fails" ] && exit 1
    exit 0 ;;
esac
exit 0
"""

CURL = r"""#!/bin/sh
url=''
for arg in "$@"; do url=$arg; done
printf '%s\n' "$url" >> "$FIXTURES/curl.log"
case "$url" in
  *:9090*) name=blocky-prometheus ;;
  *:3001*) name=blocky-grafana ;;
  *) exit 1 ;;
esac
mode=$(cat "$FIXTURES/$name.probe" 2>/dev/null || echo ok)
count=$(cat "$FIXTURES/$name.probe_calls" 2>/dev/null || echo 0)
count=$((count + 1))
printf '%s\n' "$count" > "$FIXTURES/$name.probe_calls"
case "$mode" in
  fail) exit 1 ;;
  flaky) [ "$count" -eq 1 ] && exit 1; exit 0 ;;
  *) exit 0 ;;
esac
"""

LOGGER = """#!/bin/sh
echo "logger $*" >> "$FIXTURES/actions.log"
exit 0
"""

SLEEP = """#!/bin/sh
exit 0
"""

# flock(1) nie istnieje na macOS: atrapa pozwala sprawdzić, że watchdog bierze wspólną blokadę.
FLOCK = """#!/bin/sh
[ "$FAKE_LOCK" = busy ] && exit 1
exit 0
"""


class WatchdogTests(unittest.TestCase):
    def run_watchdog(self, fixtures, runs=1, final=None, no_curl=False, state_blocked=False,
                     state_unwritable=False, **env_overrides):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            fakes = {'docker': DOCKER, 'logger': LOGGER, 'sleep': SLEEP, 'flock': FLOCK}
            if not no_curl:
                fakes['curl'] = CURL
            for name, body in fakes.items():
                (folder / name).write_text(body)
                (folder / name).chmod(0o755)
            if no_curl:
                # Bez curl w PATH watchdog ma zrezygnować z sond HTTP, a nie uznać usługi za zepsutą.
                for tool in ('cat', 'mkdir', 'rm'):
                    source = shutil.which(tool)
                    self.assertIsNotNone(source, tool)
                    (folder / tool).symlink_to(source)
                path = str(folder)
            else:
                path = f'{folder}:{os.environ["PATH"]}'

            def apply(values):
                for name, items in values.items():
                    for key, value in items.items():
                        (folder / f'{name}.{key}').write_text(f'{value}\n')

            state = folder / 'state'
            env = dict(os.environ, PATH=path, FIXTURES=str(folder),
                       BLOCKYSETUP_WATCHDOG_STATE=str(state),
                       BLOCKYSETUP_LOCK=str(folder / 'update.lock'))
            if state_blocked:
                # Ścieżka stanu prowadzi przez zwykły plik, więc `mkdir -p` musi się nie powieść.
                blocker = folder / 'state-blocked'
                blocker.write_text('to jest plik, nie katalog\n')
                env['BLOCKYSETUP_WATCHDOG_STATE'] = str(blocker / 'state')
            if state_unwritable:
                # Katalog stanu istnieje, ale jest niezapisywalny: licznik nie może
                # powstać (katalog o tej nazwie blokuje zapis także dla roota), więc
                # watchdog nie może udawać, że pilnuje usług.
                state.mkdir(exist_ok=True)
                (state / 'blocky').mkdir(exist_ok=True)
                state.chmod(0o500)
            env.update(env_overrides)
            apply(fixtures)
            result = None
            for _ in range(runs):
                result = subprocess.run(['/bin/bash', str(ROOT / 'scripts/watchdog.sh')],
                                        capture_output=True, text=True, env=env)
            if final:
                apply(final)
                result = subprocess.run(['/bin/bash', str(ROOT / 'scripts/watchdog.sh')],
                                        capture_output=True, text=True, env=env)

            def read(name):
                path_ = folder / name
                return path_.read_text() if path_.exists() else ''

            if state.exists():
                # Katalog stanu mógł zostać zamknięty dla zapisu — sprzątanie musi mieć do
                # niego prawo, więc przywracamy tryb zapisu.
                state.chmod(0o700)
            counters = ({path_.name: path_.read_text().strip() for path_ in state.glob('*')
                         if path_.is_file()}
                        if state.exists() else {})
            return SimpleNamespace(result=result, actions=read('actions.log'), counters=counters,
                                   docker=read('docker.log'), curl=read('curl.log'))

    def hung_grafana(self):
        # Obraz Grafany nie ma HEALTHCHECK: Docker widzi „running", a usługa w środku wisi.
        return {'blocky-grafana': {'exists': 1, 'health': 'none', 'streak': 0,
                                   'running': 'true', 'probe': 'fail'}}

    def test_restarts_only_persistently_unhealthy_containers(self):
        run = self.run_watchdog({
            'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 4, 'running': 'true'},
            'blocky-db': {'exists': 1, 'health': 'none', 'streak': 0, 'running': 'true'},
            'blocky-prometheus': {'exists': 1, 'health': 'unhealthy', 'streak': 1, 'running': 'true'},
            'blocky-grafana': {'exists': 1, 'health': 'healthy', 'streak': 0, 'running': 'true'},
        })
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertIn('restart blocky', run.actions)
        self.assertNotIn('blocky-prometheus', run.actions)
        self.assertNotIn('blocky-grafana', run.actions)
        self.assertNotIn('blocky-db', run.actions)
        self.assertFalse(any(line.startswith('start ') for line in run.actions.splitlines()))

    def test_stopped_container_is_never_resurrected(self):
        # Docker keeps the last health status on a stopped container, so the watchdog must
        # not treat "unhealthy and stopped" as a reason to restart — ani nawet sondować.
        run = self.run_watchdog({
            'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 5, 'running': 'false'},
            'blocky-grafana': {'exists': 1, 'health': 'none', 'streak': 0, 'running': 'false',
                               'probe': 'fail'},
        })
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions, '')
        self.assertEqual(run.counters, {})
        self.assertEqual(run.curl, '')

    def test_missing_containers_are_ignored(self):
        run = self.run_watchdog({})
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions, '')

    def test_vanished_container_does_not_stop_the_remaining_checks(self):
        # Kontener może zniknąć między wywołaniami (aktualizacja, sprzątanie historii):
        # pozostałe usługi nadal muszą zostać sprawdzone w tej iteracji.
        run = self.run_watchdog({
            'blocky-db': {'exists': 1, 'vanish': 1},
            'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 4, 'running': 'true'},
        })
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertIn('restart blocky', run.actions)

    def test_restart_counter_is_kept_between_runs(self):
        unhealthy = {'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 4, 'running': 'true'}}
        run = self.run_watchdog(unhealthy, runs=2)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions.count('restart blocky'), 2)
        self.assertEqual(run.counters.get('blocky'), '2')
        self.assertNotIn('user.err', run.actions)

    def test_repeated_restarts_escalate_and_a_healthy_run_resets_the_counter(self):
        unhealthy = {'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 4, 'running': 'true'}}
        healthy = {'blocky': {'exists': 1, 'health': 'healthy', 'streak': 0, 'running': 'true'}}
        run = self.run_watchdog(unhealthy, runs=3, final=healthy)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions.count('restart blocky'), 3)
        self.assertIn('user.err', run.actions)
        self.assertEqual(run.counters, {})

    def test_single_failing_probe_run_does_not_restart(self):
        run = self.run_watchdog(self.hung_grafana(), runs=1)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions, '')
        self.assertEqual(run.counters, {'blocky-grafana.probe': '1'})

    def test_hung_grafana_is_restarted_after_two_failing_probe_runs(self):
        run = self.run_watchdog(self.hung_grafana(), runs=2)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions.count('restart blocky-grafana'), 1)
        self.assertIn('sonda nie odpowiada (2 kontrole)', run.actions)
        # Po restarcie licznik sond znika, a licznik restartów rośnie.
        self.assertEqual(run.counters, {'blocky-grafana': '1'})

    def test_probe_retries_three_times_before_counting_a_failure(self):
        run = self.run_watchdog(self.hung_grafana(), runs=1)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.curl.count('3001'), 3)

    def test_transient_probe_failure_within_a_run_is_not_counted(self):
        fixtures = self.hung_grafana()
        fixtures['blocky-grafana']['probe'] = 'flaky'
        run = self.run_watchdog(fixtures, runs=1)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions, '')
        self.assertEqual(run.counters, {})
        # Pierwsza próba nie przeszła, druga przeszła — sonda uznaje usługę za zdrową.
        self.assertEqual(run.curl.count('3001'), 2)

    def test_successful_probe_resets_the_failure_counter(self):
        failing = self.hung_grafana()
        healthy = self.hung_grafana()
        healthy['blocky-grafana']['probe'] = 'ok'
        run = self.run_watchdog(failing, runs=1, final=healthy)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions, '')
        self.assertEqual(run.counters, {})

    def test_mariadb_probe_uses_the_container_healthcheck_script(self):
        fixtures = {'blocky-db': {'exists': 1, 'health': 'none', 'streak': 0,
                                  'running': 'true', 'probe': 'fail'}}
        run = self.run_watchdog(fixtures, runs=2)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertIn('exec blocky-db healthcheck.sh --connect --innodb_initialized', run.docker)
        self.assertEqual(run.actions.count('restart blocky-db'), 1)

    def test_prometheus_probe_uses_the_ready_endpoint(self):
        fixtures = {'blocky-prometheus': {'exists': 1, 'health': 'none', 'streak': 0,
                                          'running': 'true', 'probe': 'fail'}}
        run = self.run_watchdog(fixtures, runs=2)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertIn('http://127.0.0.1:9090/-/ready', run.curl)
        self.assertEqual(run.actions.count('restart blocky-prometheus'), 1)

    def test_probe_failures_escalate_after_repeated_restarts(self):
        run = self.run_watchdog(self.hung_grafana(), runs=6)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        # Sześć kontroli: restart po 2., 4. i 6. Trzeci restart podnosi wagę wpisu w journalu.
        self.assertEqual(run.actions.count('restart blocky-grafana'), 3)
        self.assertIn('user.err', run.actions)
        self.assertEqual(run.counters.get('blocky-grafana'), '3')

    def test_failed_restart_is_reported_and_keeps_the_probe_counter(self):
        # Nieudany restart nie może wyglądać jak sukces: skrypt ma zgłosić błąd i
        # zakończyć się kodem błędu, a licznik sond ma zostać — inaczej kolejna próba
        # wymagałaby dwóch nowych nieudanych kontroli.
        fixtures = self.hung_grafana()
        fixtures['blocky-grafana']['restart-fails'] = 1
        run = self.run_watchdog(fixtures, runs=2)
        self.assertEqual(run.result.returncode, 1)
        self.assertIn('nie powiódł się', run.actions)
        self.assertIn('user.err', run.actions)
        # Licznik sond nie jest zerowany, licznik restartów zlicza nieudaną próbę.
        self.assertEqual(run.counters.get('blocky-grafana.probe'), '2')
        self.assertEqual(run.counters.get('blocky-grafana'), '1')

    def test_a_failed_restart_does_not_skip_the_remaining_services(self):
        # Nieudany restart jednej usługi nie może zostawić pozostałych bez próby: pętla ma
        # dojść do końca, a skrypt zakończyć się błędem. blocky-db zawodzi z restartem,
        # blocky-grafana (później w pętli) dostaje swoją próbę i pełną obsługę.
        fixtures = {
            'blocky-db': {'exists': 1, 'health': 'unhealthy', 'streak': 3, 'running': 'true',
                          'restart-fails': 1},
            'blocky-grafana': {'exists': 1, 'health': 'none', 'streak': 0, 'running': 'true',
                               'probe': 'fail'},
        }
        run = self.run_watchdog(fixtures, runs=2)
        self.assertEqual(run.result.returncode, 1)
        self.assertEqual(run.actions.count('restart blocky-db'), 2)
        self.assertEqual(run.actions.count('restart blocky-grafana'), 1)
        self.assertIn('nie powiódł się', run.actions)
        # blocky-grafana przeszła pełną obsługę: licznik restartów wzrósł, a licznik sond
        # po udanym restarcie zniknął.
        self.assertEqual(run.counters.get('blocky-grafana'), '1')
        self.assertNotIn('blocky-grafana.probe', run.counters)
        # Licznik restartów blocky-db liczy nieudane próby.
        self.assertEqual(run.counters.get('blocky-db'), '2')

    def test_missing_curl_disables_http_probes_without_restarting(self):
        run = self.run_watchdog(self.hung_grafana(), runs=2, no_curl=True)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions, '')
        self.assertEqual(run.counters, {})

    def test_watchdog_skips_the_run_while_an_update_holds_the_lock(self):
        run = self.run_watchdog(
            {'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 5, 'running': 'true'}},
            FAKE_LOCK='busy')
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        # Blokada jest sprawdzana przed pierwszym wywołaniem dockera.
        self.assertEqual(run.docker, '')
        self.assertEqual(run.counters, {})
        self.assertIn('Inna operacja BlockySetup trwa', run.actions)

    def test_missing_probe_keeps_the_escalation_counters(self):
        # Brak sondy (stan 2) to brak obserwacji, a nie sukces: licznik restartów
        # musi zostać, inaczej eskalacja zniknęłaby sama przy braku sondy.
        run = self.run_watchdog(
            {'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 4, 'running': 'true'}},
            runs=1,
            final={'blocky': {'health': 'none', 'streak': 0, 'running': 'true',
                              'healthcheck': 'no'}})
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions.count('restart blocky'), 1)
        # Obraz bez HEALTHCHECK = brak sondy w drugim przebiegu: licznik nie znika.
        self.assertEqual(run.counters.get('blocky'), '1')

    def test_unusable_state_directory_fails_loudly(self):
        # Brak katalogu stanu to brak liczników, a więc brak progu restartu: watchdog
        # nie może wtedy udawać, że pilnuje usług.
        run = self.run_watchdog({}, state_blocked=True)
        self.assertEqual(run.result.returncode, 1)
        self.assertIn('user.err', run.actions)
        self.assertIn('katalogu stanu', run.actions)
        self.assertEqual(run.counters, {})
        self.assertNotIn('restart', run.actions)

    def test_missing_healthcheck_in_the_blocky_image_is_reported(self):
        # Blocky nie ma sondy hosta: bez HEALTHCHECK obrazu watchdog nie zauważy
        # zawieszonego kontenera, więc musi o tym ostrzec.
        run = self.run_watchdog({'blocky': {'exists': 1, 'health': 'healthy', 'streak': 0,
                                            'running': 'true', 'healthcheck': 'no'}})
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertIn('user.err', run.actions)
        self.assertIn('HEALTHCHECK', run.actions)
        # Ostrzeżenie nie może samo w sobie restartować kontenera.
        self.assertNotIn('restart blocky', run.actions)
        self.assertNotIn('restart blocky', run.docker)

    def test_missing_healthcheck_warning_is_not_repeated_on_every_run(self):
        # Timer chodzi co 5 minut: ostrzeżenie lecące przy każdym przebiegu zalewało
        # journal. Teraz wpis powstaje raz na dobę.
        fixtures = {'blocky': {'exists': 1, 'health': 'healthy', 'streak': 0,
                               'running': 'true', 'healthcheck': 'no'}}
        run = self.run_watchdog(fixtures, runs=3)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions.count('HEALTHCHECK'), 1)
        self.assertNotIn('restart blocky', run.actions)

    def test_unwritable_state_directory_fails_loudly(self):
        # Licznika, którego nie da się zapisać, nie wolno traktować jak zera: próg
        # eskalacji przestałby działać, a watchdog udawałby, że pilnuje usług.
        run = self.run_watchdog(
            {'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 4, 'running': 'true'}},
            state_unwritable=True)
        self.assertEqual(run.result.returncode, 1)
        self.assertIn('user.err', run.actions)
        self.assertIn('licznika', run.actions)
        self.assertNotIn('restart blocky', run.actions)

    def test_healthcheck_in_the_blocky_image_silences_the_warning(self):
        run = self.run_watchdog({'blocky': {'exists': 1, 'health': 'healthy', 'streak': 0,
                                            'running': 'true', 'healthcheck': 'yes'}})
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions, '')

    def test_stopped_container_gets_no_healthcheck_warning(self):
        run = self.run_watchdog({'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 5,
                                            'running': 'false', 'healthcheck': 'no'}})
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        self.assertEqual(run.actions, '')


if __name__ == '__main__':
    unittest.main()
