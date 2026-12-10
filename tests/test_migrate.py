import contextlib
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('migrate', Path(__file__).parents[1] / 'scripts/migrate.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def container(name, image=None, running=True, network='host', volume=None,
             config_source='/opt/blocky/config.yml'):
    image = image or {'blocky': 'ghcr.io/0xerr0r/blocky:v0.35.0', 'blocky-db': 'mariadb:11.4.13',
                      'blocky-prometheus': 'prom/prometheus:v3.5.0',
                      'blocky-grafana': 'grafana/grafana:12.1.1'}[name]
    mounts = []
    if name == 'blocky':
        mounts = [{'Source': config_source, 'Destination': '/app/config.yml'},
                  {'Name': 'blocky_cache', 'Destination': '/app/cache'}]
    elif volume:
        mounts = [{'Name': volume, 'Destination': '/var/lib/mysql'}]
    return {'Config': {'Image': image}, 'HostConfig': {'NetworkMode': network},
            'Mounts': mounts, 'State': {'Running': running}}


class MigrateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.monitoring = self.base / 'monitoring'
        self.monitoring.mkdir()
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 4000}\n'
            'blocking: {loading: {strategy: failOnError}}\n')
        (self.monitoring / 'mariadb.env').write_text('MARIADB_PASSWORD=secret\n')
        (self.monitoring / 'mariadb.env').chmod(0o600)
        self.config_source = str(self.base / 'config.yml')

    @contextlib.contextmanager
    def env(self, containers, volumes=(), retired=()):
        def fake_container_state(name):
            return containers.get(name)

        def fake_run(*args):
            if args[:2] == ('volume', 'inspect'):
                return (0 if args[2] in volumes else 1, '')
            if args[:2] == ('ps', '-a'):
                return (0, '\n'.join(retired))
            return (1, '')

        with patch.object(m, 'BASE', self.base), patch.object(m, 'MONITORING', self.monitoring), \
                patch.object(m, 'container_state', side_effect=fake_container_state), \
                patch.object(m, 'run', side_effect=fake_run):
            yield m.detect()

    def test_plans_hardening_for_legacy_configuration(self):
        with self.env({'blocky': container('blocky', config_source=self.config_source)}, volumes=('blocky_cache',)) as state:
            self.assertEqual(m.blocking_issues(state), [])
            self.assertEqual([step[0] for step in m.plan(state)], ['harden-config'])

    def test_api_binding_is_only_planned_when_requested(self):
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'pprof: {enable: false}\n'
            'queryLog: {type: mysql}\n')
        with self.env({'blocky': container('blocky', config_source=self.config_source)}) as state:
            self.assertEqual(m.plan(state), [])
            self.assertEqual([step[0] for step in m.plan(state, bind_api_local=True)], ['harden-config'])

    def test_nothing_to_do_when_already_hardened(self):
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 127.0.0.1:4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'pprof: {enable: false}\n'
            'queryLog: {type: mysql}\n')
        with self.env({'blocky': container('blocky', config_source=self.config_source)}, volumes=('blocky_cache',)) as state:
            self.assertEqual(m.plan(state), [])

    def test_retired_container_is_planned_for_recovery(self):
        with self.env({}, volumes=('blocky_db_data',),
                      retired=('blocky-db-before-20260101T000000000000Z',)) as state:
            self.assertEqual(m.blocking_issues(state), [])
            self.assertIn('recover-blocky-db', [step[0] for step in m.plan(state)])

    def test_orphan_database_volume_blocks_migration(self):
        with self.env({}, volumes=('blocky_db_data',)) as state:
            self.assertTrue(any('wolumen bazy' in issue for issue in m.blocking_issues(state)))

    def test_unexpected_image_or_network_blocks_migration(self):
        with self.env({'blocky': container('blocky', image='unrelated:1.0', config_source=self.config_source)}) as state:
            self.assertTrue(any('nieoczekiwany obraz' in issue for issue in m.blocking_issues(state)))
        with self.env({'blocky': container('blocky', network='bridge', config_source=self.config_source)}) as state:
            self.assertTrue(any('host network' in issue for issue in m.blocking_issues(state)))

    def test_database_with_foreign_volume_blocks_migration(self):
        with self.env({'blocky': container('blocky', config_source=self.config_source),
                       'blocky-db': container('blocky-db', volume='other_volume')}) as state:
            self.assertTrue(any('nieoczekiwany wolumen' in issue for issue in m.blocking_issues(state)))

    def test_loose_credentials_block_migration(self):
        (self.monitoring / 'mariadb.env').chmod(0o644)
        with self.env({'blocky': container('blocky', config_source=self.config_source)}) as state:
            self.assertTrue(any('mariadb.env' in issue for issue in m.blocking_issues(state)))

    def test_old_blocky_does_not_plan_endless_pprof_hardening(self):
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'queryLog: {type: mysql}\n')
        with self.env({'blocky': container('blocky', config_source=self.config_source)}) as state:
            self.assertEqual(m.plan(state), [])
        with self.env({'blocky': container('blocky', image='ghcr.io/0xerr0r/blocky:v0.38.0',
                                           config_source=self.config_source)}) as state:
            self.assertEqual([step[0] for step in m.plan(state)], ['harden-config'])

    def test_recovery_refuses_container_with_foreign_volume(self):
        action = m._recover('blocky-db-before-20260101T000000000000Z', 'blocky-db')
        foreign = {'Config': {'Image': 'mariadb:11.4.13'},
                   'Mounts': [{'Name': 'other', 'Destination': '/var/lib/mysql'}]}
        with patch.object(m, 'container_state', return_value=foreign):
            with self.assertRaises(ValueError):
                action()

    def test_version_is_read_from_the_running_image(self):
        self.assertEqual(m.image_version('ghcr.io/0xerr0r/blocky:v0.38.0'), 'v0.38.0')
        self.assertIsNone(m.image_version('ghcr.io/0xerr0r/blocky@sha256:abc'))
        self.assertIsNone(m.image_version('sha256:abc'))


if __name__ == '__main__':
    unittest.main()
