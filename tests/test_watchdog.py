import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

DOCKER = """#!/bin/sh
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
      esac
      exit 0
    fi
    [ -f "$FIXTURES/$2.exists" ] && exit 0 || exit 1
    ;;
  start|restart) echo "$1 $2" >> "$FIXTURES/actions.log"; exit 0 ;;
esac
exit 0
"""

LOGGER = """#!/bin/sh
echo "logger $*" >> "$FIXTURES/actions.log"
exit 0
"""


class WatchdogTests(unittest.TestCase):
    def run_watchdog(self, fixtures, runs=1, final=None):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'docker').write_text(DOCKER)
            (folder / 'docker').chmod(0o755)
            (folder / 'logger').write_text(LOGGER)
            (folder / 'logger').chmod(0o755)

            def apply(values):
                for name, items in values.items():
                    for key, value in items.items():
                        (folder / f'{name}.{key}').write_text(f'{value}\n')

            state = folder / 'state'
            env = dict(os.environ, PATH=f'{folder}:{os.environ["PATH"]}', FIXTURES=str(folder),
                       BLOCKYSETUP_WATCHDOG_STATE=str(state))
            apply(fixtures)
            result = None
            for _ in range(runs):
                result = subprocess.run(['bash', str(ROOT / 'scripts/watchdog.sh')],
                                        capture_output=True, text=True, env=env)
            if final:
                apply(final)
                result = subprocess.run(['bash', str(ROOT / 'scripts/watchdog.sh')],
                                        capture_output=True, text=True, env=env)
            actions = (folder / 'actions.log').read_text() if (folder / 'actions.log').exists() else ''
            counters = {path.name: path.read_text().strip() for path in state.glob('*')} if state.exists() else {}
            return result, actions, counters

    def test_restarts_only_persistently_unhealthy_containers(self):
        result, actions, _ = self.run_watchdog({
            'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 4, 'running': 'true'},
            'blocky-db': {'exists': 1, 'health': 'none', 'streak': 0, 'running': 'true'},
            'blocky-prometheus': {'exists': 1, 'health': 'unhealthy', 'streak': 1, 'running': 'true'},
            'blocky-grafana': {'exists': 1, 'health': 'healthy', 'streak': 0, 'running': 'true'},
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('restart blocky', actions)
        self.assertNotIn('blocky-prometheus', actions)
        self.assertNotIn('blocky-grafana', actions)
        self.assertNotIn('blocky-db', actions)
        self.assertFalse(any(line.startswith('start ') for line in actions.splitlines()))

    def test_stopped_container_is_never_resurrected(self):
        # Docker keeps the last health status on a stopped container, so the watchdog must
        # not treat "unhealthy and stopped" as a reason to restart.
        result, actions, counters = self.run_watchdog({
            'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 5, 'running': 'false'},
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, '')
        self.assertEqual(counters, {})

    def test_missing_containers_are_ignored(self):
        result, actions, _ = self.run_watchdog({})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, '')

    def test_vanished_container_does_not_stop_the_remaining_checks(self):
        # Kontener może zniknąć między wywołaniami (aktualizacja, sprzątanie historii):
        # pozostałe usługi nadal muszą zostać sprawdzone w tej iteracji.
        result, actions, _ = self.run_watchdog({
            'blocky-db': {'exists': 1, 'vanish': 1},
            'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 4, 'running': 'true'},
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('restart blocky', actions)

    def test_restart_counter_is_kept_between_runs(self):
        unhealthy = {'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 4, 'running': 'true'}}
        result, actions, counters = self.run_watchdog(unhealthy, runs=2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions.count('restart blocky'), 2)
        self.assertEqual(counters.get('blocky'), '2')
        self.assertNotIn('user.err', actions)

    def test_repeated_restarts_escalate_and_a_healthy_run_resets_the_counter(self):
        unhealthy = {'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 4, 'running': 'true'}}
        healthy = {'blocky': {'exists': 1, 'health': 'healthy', 'streak': 0, 'running': 'true'}}
        result, actions, counters = self.run_watchdog(unhealthy, runs=3, final=healthy)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions.count('restart blocky'), 3)
        self.assertIn('user.err', actions)
        self.assertEqual(counters, {})


if __name__ == '__main__':
    unittest.main()
