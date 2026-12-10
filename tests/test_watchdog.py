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
    def run_watchdog(self, fixtures):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'docker').write_text(DOCKER)
            (folder / 'docker').chmod(0o755)
            (folder / 'logger').write_text(LOGGER)
            (folder / 'logger').chmod(0o755)
            for name, values in fixtures.items():
                for key, value in values.items():
                    (folder / f'{name}.{key}').write_text(f'{value}\n')
            env = dict(os.environ, PATH=f'{folder}:{os.environ["PATH"]}', FIXTURES=str(folder))
            result = subprocess.run(['bash', str(ROOT / 'scripts/watchdog.sh')],
                                    capture_output=True, text=True, env=env)
            actions = (folder / 'actions.log').read_text() if (folder / 'actions.log').exists() else ''
            return result, actions

    def test_restarts_only_persistently_unhealthy_containers(self):
        result, actions = self.run_watchdog({
            'blocky': {'exists': 1, 'health': 'unhealthy', 'streak': 4},
            'blocky-db': {'exists': 1, 'health': 'none', 'streak': 0},
            'blocky-prometheus': {'exists': 1, 'health': 'unhealthy', 'streak': 1},
            'blocky-grafana': {'exists': 1, 'health': 'healthy', 'streak': 0},
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('restart blocky', actions)
        self.assertNotIn('blocky-prometheus', actions)
        self.assertNotIn('blocky-grafana', actions)
        self.assertNotIn('blocky-db', actions)
        self.assertFalse(any(line.startswith('start ') for line in actions.splitlines()))

    def test_missing_containers_are_ignored(self):
        result, actions = self.run_watchdog({})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, '')


if __name__ == '__main__':
    unittest.main()
