import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
import urllib.error
from unittest.mock import mock_open, patch

spec = importlib.util.spec_from_file_location('updater', Path(__file__).parents[1] / 'scripts/update.py')
u = importlib.util.module_from_spec(spec)
spec.loader.exec_module(u)


def container(name):
    repo, target, volume = u.SERVICES[name]
    mounts = [{'Type': 'volume', 'Name': volume, 'Source': '/docker/' + volume,
               'Destination': target, 'RW': True}]
    if name == 'blocky':
        mounts += [{'Type': 'bind', 'Source': '/opt/blocky/config.yml', 'Destination': '/app/config.yml', 'RW': False},
                   {'Type': 'bind', 'Source': '/root/blocky', 'Destination': '/app/lists', 'RW': False}]
    return {'Id': 'a' * 64, 'Image': 'sha256:old-' + name,
            'Config': {'Image': repo + ':1.2.3', 'Hostname': 'a' * 12,
                       'Env': ['SECRET=keep-me', 'TZ=Europe/Warsaw'], 'Cmd': ['--custom'],
                       'Entrypoint': ['/old'], 'Labels': {}},
            'HostConfig': {'NetworkMode': 'bridge' if name == 'blocky-db' else 'host',
                           'Binds': ['/root/blocky:/app/lists:ro'] if name == 'blocky' else None,
                           'RestartPolicy': {'Name': 'unless-stopped'},
                           'LogConfig': {'Type': 'json-file', 'Config': {'max-size': '10m'}},
                           'PortBindings': {'3306/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '3307'}]}},
            'Mounts': mounts, 'State': {'Running': True}}


class UpdateTests(unittest.TestCase):
    def test_payload_preserves_lists_credentials_network_and_volumes(self):
        c = container('blocky')
        original = copy.deepcopy(c)
        old = {'Config': {'Cmd': [], 'Entrypoint': ['/old']}}
        new = {'Id': 'sha256:new', 'Config': {'Cmd': [], 'Entrypoint': ['/new'], 'Env': ['NEW=yes']}}
        payload = u.create_payload(c, old, new)
        self.assertEqual(payload['Image'], 'sha256:new')
        self.assertEqual(payload['Cmd'], ['--custom'])
        self.assertEqual(payload['Entrypoint'], ['/new'])
        self.assertIn('SECRET=keep-me', payload['Env'])
        self.assertIn('NEW=yes', payload['Env'])
        self.assertNotIn('Hostname', payload)
        mounts = {m['Target']: m for m in payload['HostConfig']['Mounts']}
        self.assertEqual(mounts['/app/cache']['Source'], 'blocky_cache')
        self.assertEqual(mounts['/app/lists']['Source'], '/root/blocky')
        self.assertTrue(mounts['/app/lists']['ReadOnly'])
        self.assertEqual(payload['HostConfig']['RestartPolicy'], c['HostConfig']['RestartPolicy'])
        self.assertIsNone(payload['HostConfig']['Binds'])
        self.assertEqual(c, original)

    def test_ports_and_log_limits_preserved(self):
        c = container('blocky-db')
        payload = u.create_payload(c, {'Config': {}}, {'Id': 'new', 'Config': {}})
        for key in ('PortBindings', 'LogConfig', 'NetworkMode'):
            self.assertEqual(payload['HostConfig'][key], c['HostConfig'][key])

    def test_unrelated_container_and_wrong_volume_rejected(self):
        c = container('blocky')
        c['Config']['Image'] = 'unrelated:1.2.3'
        with self.assertRaises(ValueError):
            u.validate_container('blocky', c)
        c = container('blocky')
        c['Mounts'][0]['Name'] = 'unrelated'
        with self.assertRaises(ValueError):
            u.validate_container('blocky', c)

    def test_docker_hub_mirror_is_accepted_for_blocky(self):
        c = container('blocky')
        c['Config']['Image'] = 'spx01/blocky:v0.35.0'
        u.validate_container('blocky', c)
        self.assertEqual(u.current_versions('blocky', c, {'RepoTags': []}), [(0, 35, 0)])
        other = container('blocky')
        other['Config']['Image'] = 'unrelated/blocky:v1.0.0'
        with self.assertRaises(ValueError):
            u.validate_container('blocky', other)

    def test_managed_image_id_supported(self):
        c = container('blocky-db')
        c['Config']['Image'] = 'sha256:123'
        c['Config']['Labels'] = {'io.blockysetup.managed': 'true'}
        u.validate_container('blocky-db', c)

    def test_database_stays_in_series_and_ignores_rc(self):
        pages = [{'results': [{'name': '11.4.9'}, {'name': '11.4.14-rc'}, {'name': '12.1.1'}],
                  'next': 'https://hub.docker.com/page2'},
                 {'results': [{'name': '11.4.13'}], 'next': None}]
        with patch.object(u, 'get_json', side_effect=pages):
            self.assertEqual(u.database_tag('11.4'), '11.4.13')
        with self.assertRaises(ValueError):
            u.version('v1.2.3-rc1')

    def test_major_upgrade_requires_explicit_flag(self):
        with self.assertRaises(ValueError):
            u.check_major('blocky-grafana', [(12, 1, 1)], 'grafana/grafana:13.4.0', False)
        u.check_major('blocky-grafana', [(12, 1, 1)], 'grafana/grafana:13.4.0', True)
        # Blocky 0.35 -> 0.38 stays inside the same major line.
        u.check_major('blocky', [(0, 35, 0)], 'ghcr.io/0xerr0r/blocky:v0.38.0', False)
        with self.assertRaises(ValueError):
            u.check_major('blocky-grafana', [], 'grafana/grafana:13.4.0', False)
        # Nieznana wersja spoza Grafany nie blokuje aktualizacji.
        u.check_major('blocky', [], 'ghcr.io/0xerr0r/blocky:v0.38.0', False)

    def test_version_falls_back_to_image_label(self):
        c = container('blocky')
        c['Config']['Image'] = 'sha256:abc'
        self.assertEqual(u.current_versions('blocky', c, {'RepoTags': []}), [])
        labelled = {'RepoTags': [], 'Config': {'Labels': {'org.opencontainers.image.version': 'v0.35.0'}}}
        self.assertEqual(u.current_versions('blocky', c, labelled), [(0, 35, 0)])
        tagged = {'RepoTags': ['ghcr.io/0xerr0r/blocky:v0.36.0'], 'Config': {}}
        self.assertEqual(u.current_versions('blocky', c, tagged), [(0, 36, 0)])

    def test_metadata_uses_token_and_retries_without_leaking_it(self):
        calls = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({'tag_name': 'v1.2.3'}).encode()

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            if len(calls) == 1:
                raise urllib.error.URLError('temporary')
            return Response()

        with patch.dict(os.environ, {'BLOCKYSETUP_GITHUB_TOKEN': 'sekret-token'}), \
                patch.object(u.urllib.request, 'urlopen', side_effect=fake_urlopen), \
                patch.object(u.time, 'sleep'):
            self.assertEqual(u.get_json('https://api.github.com/repos/x/y/releases/latest'),
                             {'tag_name': 'v1.2.3'})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].get_header('Authorization'), 'Bearer sekret-token')

        with patch.dict(os.environ, {'BLOCKYSETUP_GITHUB_TOKEN': 'sekret-token'}), \
                patch.object(u.urllib.request, 'urlopen', side_effect=urllib.error.URLError('down')), \
                patch.object(u.time, 'sleep'):
            with self.assertRaises(ValueError) as caught:
                u.get_json('https://api.github.com/repos/x/y/releases/latest')
        self.assertNotIn('sekret-token', str(caught.exception))

    def test_free_space_guard_aborts_before_changes(self):
        usage = types.SimpleNamespace(free=1024)
        with patch.object(u.shutil, 'disk_usage', return_value=usage):
            with self.assertRaises(ValueError):
                u.require_free_space(2)

    def simulate(self, backup_failure=False, validate_failure=False, create_failure=False,
                 ready_failure=False, ready_failure_for=None, unchanged=False, allow_major=False,
                 releases=None, expect_failure=False, rename_failure=False, policy_failure=False,
                 rollback_failure=False, return_scope=False):
        calls = []
        containers = {name: container(name) for name in u.SERVICES}
        failed = set()
        self.last_error = None

        def fake_inspect(kind, name):
            if kind == 'container':
                return containers[name]
            is_old = name.startswith('sha256:old-')
            return {'Id': name if is_old else ('sha256:old-' + next(n for n, (repo, _, _) in u.SERVICES.items() if name.startswith(repo + ':'))) if unchanged else 'sha256:new', 'Config': {}}

        def fake_docker(*args, **kwargs):
            calls.append(args)
            if args[:3] == ('exec', 'blocky-db', 'mariadbd'):
                return types.SimpleNamespace(stdout='mariadbd Ver 11.4.13-MariaDB')
            if args[0] == 'run' and validate_failure:
                raise subprocess.CalledProcessError(1, args)
            if args[:3] == ('exec', 'blocky-db', 'sh') and 'test -n' in args[-1]:
                return types.SimpleNamespace(stdout='')
            if args[:3] == ('exec', 'blocky-db', 'sh'):
                if backup_failure:
                    raise subprocess.CalledProcessError(1, args)
                kwargs['stdout'].write(b'-- SQL backup')
            # Zmiana nazwy w przód (`name` -> `name-before-STAMP`) i powrót (`name-before-STAMP` -> `name`).
            if rename_failure and args[0] == 'rename' and args[2].startswith(args[1] + '-before-'):
                raise subprocess.CalledProcessError(1, args)
            if policy_failure and args[:2] == ('update', '--restart=no'):
                raise subprocess.CalledProcessError(1, args)
            if rollback_failure and args[0] == 'rename' and args[1].startswith(args[2] + '-before-'):
                raise subprocess.CalledProcessError(1, args)
            return types.SimpleNamespace(stdout='1.51')

        def fake_ready(name, timeout=600):
            calls.append(('ready', name))
            if ready_failure or (ready_failure_for == name and name not in failed):
                failed.add(name)
                raise RuntimeError('not ready')

        tags = releases or {'blocky': 'v1.2.4', 'prometheus': 'v1.2.4', 'grafana': 'v1.2.4'}

        def fake_json(url):
            repo = url.split('/')[-3]
            return {'tag_name': tags[repo], 'prerelease': False, 'draft': False}

        with tempfile.TemporaryDirectory() as directory:
            real_path = Path

            def fake_path(path):
                return real_path(directory) if path == '/opt/blocky-backups' else real_path(path)

            with patch.object(u, 'inspect', side_effect=fake_inspect), patch.object(u, 'docker', side_effect=fake_docker), \
                 patch.object(u, 'database_tag', return_value='11.4.13'), patch.object(u, 'get_json', side_effect=fake_json), \
                 patch.object(u, 'Path', side_effect=fake_path), patch.object(u.shutil, 'copytree'), patch.object(u.shutil, 'copy2'), \
                 patch.object(u, 'require_free_space'), patch.object(u, 'prune_history'), \
                 patch.object(u, 'create_container', return_value='new-id', side_effect=RuntimeError('create failed') if create_failure else None), \
                 patch.object(u, 'ready', side_effect=fake_ready):
                args = types.SimpleNamespace(check=False, allow_major=allow_major)
                if (backup_failure or validate_failure or create_failure or ready_failure
                        or ready_failure_for or expect_failure or rename_failure or policy_failure
                        or rollback_failure):
                    with self.assertRaises((subprocess.CalledProcessError, RuntimeError, ValueError)) as caught:
                        u.run_update(args)
                    self.last_error = caught.exception
                else:
                    u.run_update(args)
            # Katalog tymczasowy ginie przy wyjściu z bloku, więc znacznik czytamy od razu.
            scope_value = None
            if return_scope:
                backup_path = next((path for path in Path(directory).iterdir() if path.is_dir()), None)
                if backup_path is not None:
                    scope_value = (backup_path / 'mariadb.sql.scope').read_text().strip()
        return (calls, scope_value) if return_scope else calls

    def test_create_failure_restores_previous_container(self):
        calls = self.simulate(create_failure=True)
        renames = [c for c in calls if c[0] == 'rename']
        self.assertEqual(renames[-1][-1], 'blocky-db')
        self.assertIn(('start', 'blocky-db'), calls)
        self.assertEqual(len([c for c in calls if c[0] == 'stop']), 1)
        # Nazwa musi zostać zwolniona przed powrotem do poprzedniego kontenera.
        self.assertIn(('rm', '-f', 'blocky-db'), calls)
        last_rename = max(index for index, call in enumerate(calls) if call[0] == 'rename')
        self.assertLess(calls.index(('rm', '-f', 'blocky-db')), last_rename)

    def test_failed_rename_restarts_the_container_without_removing_it(self):
        # Kontener nadal nazywa się `name` — to on jest poprzednim kontenerem i nie wolno go usunąć.
        calls = self.simulate(rename_failure=True)
        self.assertNotIn(('rm', '-f', 'blocky-db'), calls)
        self.assertIn(('update', '--restart=unless-stopped', 'blocky-db'), calls)
        self.assertIn(('start', 'blocky-db'), calls)

    def test_failed_policy_update_renames_back_and_restarts(self):
        calls = self.simulate(policy_failure=True)
        renames = [c for c in calls if c[0] == 'rename']
        self.assertEqual(renames[-1][-1], 'blocky-db')
        self.assertIn(('start', 'blocky-db'), calls)
        self.assertIn(('rm', '-f', 'blocky-db'), calls)

    def test_failed_rollback_is_reported_instead_of_claiming_nothing_changed(self):
        self.simulate(create_failure=True, rollback_failure=True)
        self.assertIsInstance(self.last_error, RuntimeError)
        self.assertIn('nie udało się przywrócić', str(self.last_error))
        self.assertIn('docker ps -a', str(self.last_error))

    def test_interrupted_dump_leaves_a_backup_that_restore_refuses(self):
        _, scope = self.simulate(backup_failure=True, return_scope=True)
        self.assertEqual(scope, 'incomplete')

    def test_successful_dump_records_the_scope(self):
        _, scope = self.simulate(return_scope=True)
        self.assertEqual(scope, 'blocky-only')

    def test_data_copy_preserves_file_ownership(self):
        # Bez -a kopia jest własnością roota i odtworzony wolumen nie wstaje pod UID obrazu.
        calls = self.simulate()
        copies = [call for call in calls if call[0] == 'cp']
        self.assertTrue(copies)
        for call in copies:
            self.assertEqual(call[1], '-a')

    def test_clock_check_blocks_changes_but_only_warns_in_read_only_mode(self):
        commands = []

        def fake_run(command, **kwargs):
            commands.append((command, kwargs.get('check')))
            return types.SimpleNamespace(returncode=0 if kwargs.get('check') else 1)

        with patch.object(u.subprocess, 'run', side_effect=fake_run):
            u.check_clock(read_only=False)
        self.assertTrue(commands[0][0][-1].endswith('time-sync.sh'))
        self.assertNotIn('--check', commands[0][0])
        self.assertTrue(commands[0][1])

        commands.clear()
        with patch.object(u.subprocess, 'run', side_effect=fake_run), \
                patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
            u.check_clock(read_only=True)
        self.assertEqual(commands[0][0][-1], '--check')
        self.assertIsNone(commands[0][1])
        self.assertIn('Ostrzeżenie', stderr.getvalue())
        self.assertIn('nie jest zsynchronizowany', stderr.getvalue())

    def test_clock_check_installs_dependencies_only_when_asked(self):
        commands = []

        def fake_run(command, **kwargs):
            commands.append((command, kwargs.get('check')))
            return types.SimpleNamespace(returncode=0)

        with patch.object(u.subprocess, 'run', side_effect=fake_run):
            u.check_clock(read_only=False, ensure_deps=True)
        self.assertTrue(commands[0][0][-2].endswith('time-sync.sh'))
        self.assertEqual(commands[0][0][-1], '--ensure-deps')

        # Tryb tylko do odczytu nie może instalować pakietów.
        with self.assertRaises(ValueError):
            u.check_clock(read_only=True, ensure_deps=True)

    def test_failure_message_admits_that_services_were_stopped(self):
        with patch.object(u, 'TOUCHED_SERVICES', False), \
                patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
            u.report_failure(subprocess.CalledProcessError(1, ['docker']))
        self.assertIn('usług nie zmieniono', stderr.getvalue())

        with patch.object(u, 'TOUCHED_SERVICES', True), \
                patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
            u.report_failure(subprocess.CalledProcessError(1, ['docker']))
        self.assertIn('były zatrzymywane', stderr.getvalue())
        self.assertNotIn('usług nie zmieniono', stderr.getvalue())

        with patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
            u.report_failure(ValueError('czytelny komunikat'))
        self.assertIn('czytelny komunikat', stderr.getvalue())

    def test_check_mode_reports_versions_without_touching_services(self):
        calls = []
        containers = {name: container(name) for name in u.SERVICES}

        def fake_inspect(kind, name):
            if kind == 'container':
                return containers[name]
            return {'Id': 'sha256:new', 'Config': {}}

        def fake_docker(*args, **kwargs):
            calls.append(args)
            if args[:3] == ('exec', 'blocky-db', 'mariadbd'):
                return types.SimpleNamespace(stdout='mariadbd Ver 11.4.13-MariaDB')
            if args[:2] == ('context', 'show'):
                return types.SimpleNamespace(stdout='default')
            if args[:2] == ('context', 'inspect'):
                return types.SimpleNamespace(stdout='unix:///var/run/docker.sock')
            return types.SimpleNamespace(stdout='1.51')

        tags = {'blocky': 'v1.2.4', 'prometheus': 'v1.2.4', 'grafana': 'v1.2.4'}

        def fake_json(url):
            return {'tag_name': tags[url.split('/')[-3]], 'prerelease': False, 'draft': False}

        with patch.object(u.os, 'geteuid', return_value=0), \
                patch.object(u, 'check_clock') as clock, \
                patch.object(u, 'inspect', side_effect=fake_inspect), \
                patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u, 'database_tag', return_value='11.4.13'), \
                patch.object(u, 'get_json', side_effect=fake_json), \
                patch.object(u, 'open', mock_open()), \
                patch.object(u.fcntl, 'flock'), \
                patch.object(u.sys, 'argv', ['update.py', '--check']):
            u.main()
        clock.assert_called_once_with(read_only=True, ensure_deps=False)
        self.assertFalse(any(call[0] in ('pull', 'stop', 'rename', 'start', 'run', 'cp')
                             for call in calls))

    def test_failed_ready_does_not_start_old_database_on_migrated_volume(self):
        calls = self.simulate(ready_failure=True)
        self.assertNotIn(('start', 'blocky-db'), calls)
        self.assertEqual(len([c for c in calls if c[0] == 'stop']), 1)

    def test_failed_blocky_rolls_back_to_previous_container(self):
        calls = self.simulate(ready_failure_for='blocky')
        self.assertIn(('rm', '-f', 'new-id'), calls)
        renames = [c for c in calls if c[0] == 'rename']
        self.assertEqual(renames[-1][-1], 'blocky')
        self.assertIn(('start', 'blocky'), calls)
        last_rename = max(index for index, call in enumerate(calls) if call[0] == 'rename')
        self.assertGreater(calls.index(('ready', 'blocky'), last_rename), last_rename)

    def test_dump_falls_back_to_blocky_user_without_root_password(self):
        commands = []

        def fake_docker(*args, **kwargs):
            commands.append(args)
            return types.SimpleNamespace(stdout='')

        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u, 'has_root_password', return_value=False), \
                patch.object(u.sys, 'stderr'):
            self.assertEqual(u.dump_database(io.BytesIO()), 'blocky-only')
        dump = next(call for call in commands if 'mariadb-dump' in call[-1])
        self.assertIn('-u blocky', dump[-1])
        self.assertNotIn('--databases', dump[-1])

        commands.clear()
        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u, 'has_root_password', return_value=True):
            self.assertEqual(u.dump_database(io.BytesIO()), 'blocky-only')
        dump = next(call for call in commands if 'mariadb-dump' in call[-1])
        self.assertIn('--databases blocky', dump[-1])
        self.assertNotIn('--all-databases', dump[-1])

    def test_unchanged_images_skip_backups_and_restarts(self):
        calls = self.simulate(unchanged=True)
        self.assertFalse(any(c[0] in ('stop', 'run', 'rename', 'start') for c in calls))
        self.assertFalse(any(c[:3] == ('exec', 'blocky-db', 'sh') for c in calls))

    def test_failed_backup_never_stops_services(self):
        calls = self.simulate(backup_failure=True)
        self.assertFalse(any(c[0] in ('stop', 'rename', 'start') for c in calls))

    def test_failed_validation_never_stops_services(self):
        calls = self.simulate(validate_failure=True)
        self.assertFalse(any(c[0] in ('stop', 'rename', 'start') for c in calls))
        self.assertTrue(any('--volumes-from' in c and 'blocky:ro' in c for c in calls))

    def test_backup_precedes_replacement_and_old_containers_retained(self):
        calls = self.simulate()
        dump_index = next(i for i, c in enumerate(calls) if c[:3] == ('exec', 'blocky-db', 'sh'))
        stop_index = next(i for i, c in enumerate(calls) if c[0] == 'stop')
        self.assertLess(dump_index, stop_index)
        self.assertFalse(any(c[0] in ('rm', 'volume') for c in calls))
        self.assertEqual([c[-1] for c in calls if c[0] == 'stop'], list(u.SERVICES))

    def test_major_upgrade_is_refused_before_any_change(self):
        calls = self.simulate(expect_failure=True,
                              releases={'blocky': 'v1.2.4', 'prometheus': 'v1.2.4', 'grafana': 'v13.4.0'})
        self.assertFalse(any(c[0] in ('pull', 'stop', 'run', 'rename', 'start') for c in calls))


if __name__ == '__main__':
    unittest.main()
