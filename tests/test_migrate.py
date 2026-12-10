import contextlib
import importlib.util
import io
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('migrate', Path(__file__).parents[1] / 'scripts/migrate.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
configure = m.load('configure')


def container(name, image=None, running=True, network='host', volume=None,
             config_source='/opt/blocky/config.yml', env=None, mounts=None, labels=None):
    image = image or {'blocky': 'ghcr.io/0xerr0r/blocky:v0.35.0', 'blocky-db': 'mariadb:11.4.13',
                      'blocky-prometheus': 'prom/prometheus:v3.5.0',
                      'blocky-grafana': 'grafana/grafana:12.1.1'}[name]
    if mounts is None:
        mounts = []
        if name == 'blocky':
            mounts = [{'Source': config_source, 'Destination': '/app/config.yml'},
                      {'Name': 'blocky_cache', 'Destination': '/app/cache'}]
        elif volume:
            mounts = [{'Name': volume, 'Destination': '/var/lib/mysql'}]
    config = {'Image': image, 'Env': env or []}
    if labels is not None:
        config['Labels'] = labels
    return {'Config': config, 'HostConfig': {'NetworkMode': network},
            'Mounts': mounts, 'State': {'Running': running}, 'Image': f'sha256:image-{name}'}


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
    def env(self, containers, volumes=(), retired=(), labels=None):
        labels = labels or {}

        def fake_container_state(name):
            return containers.get(name)

        def fake_run(*args):
            if args[:2] == ('volume', 'inspect'):
                return (0 if args[2] in volumes else 1, '')
            if args[:2] == ('ps', '-a'):
                return (0, '\n'.join(retired))
            if args[:2] == ('inspect', '--format'):
                return labels.get(args[-1], (1, ''))
            return (1, '')

        with patch.object(m, 'BASE', self.base), patch.object(m, 'MONITORING', self.monitoring), \
                patch.object(m, 'container_state', side_effect=fake_container_state), \
                patch.object(m, 'run', side_effect=fake_run):
            yield m.detect()

    def retired_db(self, name, password='secret', volume='blocky_db_data'):
        return container('blocky-db', volume=volume, env=[f'MARIADB_PASSWORD={password}'])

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
        name = 'blocky-db-before-20260101T000000000000Z'
        with self.env({name: self.retired_db(name)}, volumes=('blocky_db_data',), retired=(name,)) as state:
            self.assertEqual(m.blocking_issues(state), [])
            self.assertIn('recover-blocky-db', [step[0] for step in m.plan(state)])

    def test_recovery_prefers_newest_retired_container(self):
        # Różna szerokość stempla: sortowanie po napisie wybrałoby krótszy (starszy) kontener.
        older = 'blocky-db-before-20260101T000000Z'
        newer = 'blocky-db-before-20260101T000000123456Z'
        states = {older: self.retired_db(older), newer: self.retired_db(newer)}
        with self.env(states, volumes=('blocky_db_data',), retired=(older, newer)) as state:
            self.assertEqual(m.blocking_issues(state), [])
            steps = m.plan(state)
            self.assertEqual(steps[0][0], 'recover-blocky-db')
            self.assertIn(newer, steps[0][1])
            with patch.object(m.subprocess, 'run') as run:
                steps[0][2]()
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(['docker', 'rename', newer, 'blocky-db'], commands)
        self.assertIn(['docker', 'update', '--restart=unless-stopped', 'blocky-db'], commands)
        self.assertIn(['docker', 'start', 'blocky-db'], commands)

    def test_recovery_refuses_password_mismatch(self):
        name = 'blocky-db-before-20260101T000000000000Z'
        with self.env({name: self.retired_db(name, password='other')},
                      volumes=('blocky_db_data',), retired=(name,)) as state:
            self.assertTrue(any('hasło' in issue for issue in m.blocking_issues(state)))
            with self.assertRaises(ValueError):
                m._recover(name, 'blocky-db')()

    def test_recovery_refuses_vanished_retired_container(self):
        name = 'blocky-db-before-20260101T000000000000Z'
        with self.env({}, volumes=('blocky_db_data',), retired=(name,)) as state:
            self.assertTrue(any('zniknął' in issue for issue in m.blocking_issues(state)))

    def test_recovery_renames_back_when_start_fails(self):
        name = 'blocky-db-before-20260101T000000000000Z'
        with self.env({name: self.retired_db(name)}, volumes=('blocky_db_data',), retired=(name,)):
            calls = []

            def fake_run(command, **kwargs):
                calls.append(command)
                if command[:2] == ['docker', 'start']:
                    raise subprocess.CalledProcessError(1, command)
                return types.SimpleNamespace(returncode=0)

            with patch.object(m.subprocess, 'run', side_effect=fake_run):
                with self.assertRaises(subprocess.CalledProcessError):
                    m._recover(name, 'blocky-db')()
        self.assertIn(['docker', 'rename', 'blocky-db', name], calls)

    def test_orphan_database_volume_blocks_migration(self):
        with self.env({}, volumes=('blocky_db_data',)) as state:
            self.assertTrue(any('wolumen bazy' in issue for issue in m.blocking_issues(state)))

    def test_unexpected_image_or_network_blocks_migration(self):
        with self.env({'blocky': container('blocky', image='unrelated:1.0', config_source=self.config_source)}) as state:
            self.assertTrue(any('nieoczekiwany obraz' in issue for issue in m.blocking_issues(state)))
        with self.env({'blocky': container('blocky', network='bridge', config_source=self.config_source)}) as state:
            self.assertTrue(any('host network' in issue for issue in m.blocking_issues(state)))

    def test_updater_managed_image_id_is_accepted(self):
        # update.py tworzy kontenery z referencją po identyfikatorze obrazu i oznacza je etykietą
        # io.blockysetup.managed; bez tego migracja odrzucałaby stan po naszym własnym update.sh.
        blocky = container('blocky', image='sha256:04a5467be7b9', config_source=self.config_source,
                           labels={'io.blockysetup.managed': 'true'})
        with self.env({'blocky': blocky}, volumes=('blocky_cache',)) as state:
            self.assertEqual(m.blocking_issues(state), [])
            self.assertEqual([step[0] for step in m.plan(state)], ['harden-config'])

    def test_image_id_without_the_updater_label_is_still_refused(self):
        blocky = container('blocky', image='sha256:04a5467be7b9', config_source=self.config_source)
        with self.env({'blocky': blocky}, volumes=('blocky_cache',)) as state:
            self.assertTrue(any('nieoczekiwany obraz' in issue for issue in m.blocking_issues(state)))

    def test_missing_cache_volume_blocks_migration(self):
        blocky = container('blocky', config_source=self.config_source,
                           mounts=[{'Source': self.config_source, 'Destination': '/app/config.yml'}])
        with self.env({'blocky': blocky}) as state:
            self.assertTrue(any('blocky_cache' in issue for issue in m.blocking_issues(state)))

    def test_database_with_foreign_volume_blocks_migration(self):
        with self.env({'blocky': container('blocky', config_source=self.config_source),
                       'blocky-db': container('blocky-db', volume='other_volume')}) as state:
            self.assertTrue(any('nieoczekiwany wolumen' in issue for issue in m.blocking_issues(state)))

    def test_loose_credentials_block_migration(self):
        (self.monitoring / 'mariadb.env').chmod(0o644)
        with self.env({'blocky': container('blocky', config_source=self.config_source)}) as state:
            self.assertTrue(any('mariadb.env' in issue for issue in m.blocking_issues(state)))

    def test_grafana_credentials_are_checked(self):
        (self.monitoring / 'grafana.env').write_text('GF_SECURITY_ADMIN_PASSWORD=secret\n')
        (self.monitoring / 'grafana.env').chmod(0o644)
        with self.env({'blocky': container('blocky', config_source=self.config_source)}) as state:
            self.assertTrue(any('grafana.env' in issue for issue in m.blocking_issues(state)))

    def test_missing_grafana_credentials_block_migration_when_grafana_runs(self):
        with self.env({'blocky': container('blocky', config_source=self.config_source),
                       'blocky-grafana': container('blocky-grafana')}) as state:
            self.assertTrue(any('grafana.env' in issue for issue in m.blocking_issues(state)))

    def test_broken_configuration_is_reported_instead_of_ignored(self):
        (self.base / 'config.yml').write_text('ports: [53, 4000]\n')
        with self.env({'blocky': container('blocky', config_source=self.config_source)}) as state:
            self.assertTrue(any('config.yml' in issue for issue in m.blocking_issues(state)))
            self.assertEqual(m.plan(state), [])
        (self.base / 'config.yml').write_text('ports: {dns: 53\n')
        with self.env({'blocky': container('blocky', config_source=self.config_source)}) as state:
            self.assertTrue(any('config.yml' in issue for issue in m.blocking_issues(state)))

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

    def test_version_label_is_used_for_digest_pinned_image(self):
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'queryLog: {type: mysql}\n')
        blocky = container('blocky', image='ghcr.io/0xerr0r/blocky@sha256:abc',
                           config_source=self.config_source)
        with self.env({'blocky': blocky}, volumes=('blocky_cache',),
                      labels={'sha256:image-blocky': (0, 'v0.38.0')}) as state:
            self.assertEqual([step[0] for step in m.plan(state)], ['harden-config'])
        with self.env({'blocky': blocky}, volumes=('blocky_cache',)) as state:
            self.assertEqual(m.plan(state), [])

    def test_recovery_refuses_container_with_foreign_volume(self):
        action = m._recover('blocky-db-before-20260101T000000000000Z', 'blocky-db')
        foreign = {'Config': {'Image': 'mariadb:11.4.13'},
                   'Mounts': [{'Name': 'other', 'Destination': '/var/lib/mysql'}]}
        with patch.object(m, 'container_state', return_value=foreign):
            with self.assertRaises(ValueError):
                action()

    def test_harden_config_applies_fast_pprof_and_keeps_api_binding(self):
        recorded = []
        stub_update = types.SimpleNamespace(ready=lambda name: recorded.append(('ready', name)))

        def fake_load(name):
            return configure if name == 'configure' else stub_update

        def fake_run(command, **kwargs):
            recorded.append(tuple(command))
            return types.SimpleNamespace(returncode=0)

        blocky = container('blocky', image='ghcr.io/0xerr0r/blocky:v0.38.0',
                           config_source=self.config_source)
        with self.env({'blocky': blocky}, volumes=('blocky_cache',)) as state:
            steps = m.plan(state)
            self.assertEqual([step[0] for step in steps], ['harden-config'])
            with patch.object(m, 'load', side_effect=fake_load), \
                    patch.object(m.subprocess, 'run', side_effect=fake_run):
                steps[0][2]()
        config = configure.yaml.safe_load((self.base / 'config.yml').read_text())
        self.assertEqual(config['blocking']['loading']['strategy'], 'fast')
        self.assertEqual(config['pprof'], {'enable': False})
        self.assertEqual(config['ports']['http'], 4000)
        self.assertIn('queryLog', config)
        self.assertTrue(any('validate' in ' '.join(call) for call in recorded))
        self.assertIn(('docker', 'restart', 'blocky'), recorded)
        self.assertIn(('ready', 'blocky'), recorded)
        self.assertTrue(list(self.base.glob('config.yml.backup-*')))

    def test_harden_config_rolls_back_when_validation_fails(self):
        original = (self.base / 'config.yml').read_text()
        stub_update = types.SimpleNamespace(ready=lambda name: None)

        def fake_load(name):
            return configure if name == 'configure' else stub_update

        def fake_run(command, **kwargs):
            if 'validate' in command:
                raise subprocess.CalledProcessError(1, command)
            return types.SimpleNamespace(returncode=0)

        blocky = container('blocky', image='ghcr.io/0xerr0r/blocky:v0.38.0',
                           config_source=self.config_source)
        with self.env({'blocky': blocky}, volumes=('blocky_cache',)) as state:
            action = m.plan(state)[0][2]
            with patch.object(m, 'load', side_effect=fake_load), \
                    patch.object(m.subprocess, 'run', side_effect=fake_run), \
                    patch.object(m.sys, 'stderr', io.StringIO()):
                with self.assertRaises(subprocess.CalledProcessError):
                    action()
        self.assertEqual((self.base / 'config.yml').read_text(), original)
        self.assertEqual(list(self.base.glob('config.yml.backup-*')), [])

    def test_version_is_read_from_the_running_image(self):
        self.assertEqual(m.image_version('ghcr.io/0xerr0r/blocky:v0.38.0'), 'v0.38.0')
        self.assertIsNone(m.image_version('ghcr.io/0xerr0r/blocky@sha256:abc'))
        self.assertIsNone(m.image_version('sha256:abc'))

    def test_retired_stamps_sort_numerically(self):
        self.assertLess(m.retired_stamp('blocky-before-20260101T000000Z'),
                        m.retired_stamp('blocky-before-20260101T000000123456Z'))

    def test_stopped_container_is_planned_for_start(self):
        # Odzysk przerwany między zmianą nazwy a startem zostawia kontener zatrzymany
        # z --restart=no: bez tego kroku migrate wypisuje „brak zmian”, a baza leży.
        stopped = container('blocky-db', running=False, volume='blocky_db_data')
        with self.env({'blocky': container('blocky', config_source=self.config_source),
                       'blocky-db': stopped}, volumes=('blocky_cache', 'blocky_db_data')) as state:
            self.assertEqual(m.blocking_issues(state), [])
            self.assertIn('start-blocky-db', [step[0] for step in m.plan(state)])

    def test_running_container_is_not_planned_for_start(self):
        with self.env({'blocky': container('blocky', config_source=self.config_source)},
                      volumes=('blocky_cache',)) as state:
            self.assertFalse([step for step in m.plan(state) if step[0].startswith('start-')])

    def test_start_step_restores_autostart_and_waits_for_readiness(self):
        recorded = []
        stub_update = types.SimpleNamespace(ready=lambda name: recorded.append(('ready', name)))

        def fake_run(command, **kwargs):
            recorded.append(tuple(command))
            return types.SimpleNamespace(returncode=0)

        with patch.object(m, 'load', side_effect=lambda name: stub_update), \
                patch.object(m.subprocess, 'run', side_effect=fake_run):
            m._start('blocky-db')()
        self.assertIn(('docker', 'update', '--restart=unless-stopped', 'blocky-db'), recorded)
        self.assertIn(('docker', 'start', 'blocky-db'), recorded)
        self.assertIn(('ready', 'blocky-db'), recorded)

    def run_main(self, argv, lock=None, containers=None):
        recorded = []
        stub_update = types.SimpleNamespace(
            check_clock=lambda read_only, ensure_deps=False: recorded.append(
                ('clock', read_only, ensure_deps)),
            ready=lambda name: recorded.append(('ready', name)))
        stub_retention = types.SimpleNamespace(
            acquire_lock=lambda: (recorded.append(('lock', 'acquired')) or lock))
        modules = {'configure': configure, 'update': stub_update, 'retention': stub_retention}
        containers = containers or {'blocky': container('blocky', config_source=self.config_source)}

        def fake_run(*args):
            if args[:2] == ('volume', 'inspect'):
                return (0 if args[2] in ('blocky_cache',) else 1, '')
            if args[:2] == ('ps', '-a'):
                return (0, '')
            return (1, '')

        with patch.object(m, 'BASE', self.base), patch.object(m, 'MONITORING', self.monitoring), \
                patch.object(m, 'container_state', side_effect=lambda name: containers.get(name)), \
                patch.object(m, 'run', side_effect=fake_run), \
                patch.object(m, 'load', side_effect=lambda name: modules[name]), \
                patch.object(m.sys, 'argv', list(argv)):
            result = m.main()
        return result, recorded

    def test_preview_reports_the_plan_without_touching_the_host(self):
        result, recorded = self.run_main(('migrate.py',))
        self.assertEqual(result, 0)
        # Tryb podglądu nie może włączać usług NTP ani instalować pakietów.
        self.assertEqual(recorded, [('clock', True, False)])

    def test_apply_checks_the_clock_before_changes_and_holds_the_lock(self):
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'queryLog: {type: mysql}\n')
        lock = types.SimpleNamespace(close=lambda: None)
        result, recorded = self.run_main(('migrate.py', '--apply'), lock=lock)
        self.assertEqual(result, 0)
        # `--apply` doinstalowuje pakiety zegara (dbus, systemd-timesyncd) przed pierwszą zmianą.
        self.assertEqual(recorded[0], ('clock', False, True))
        self.assertIn(('lock', 'acquired'), recorded)

    def test_apply_refuses_when_another_update_holds_the_lock(self):
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'queryLog: {type: mysql}\n')
        with self.assertRaises(ValueError) as caught:
            self.run_main(('migrate.py', '--apply'), lock=None)
        self.assertIn('Inna aktualizacja', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
