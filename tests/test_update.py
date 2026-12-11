import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
from unittest.mock import mock_open, patch

spec = importlib.util.spec_from_file_location('updater', Path(__file__).parents[1] / 'scripts/update.py')
u = importlib.util.module_from_spec(spec)
spec.loader.exec_module(u)

# Zrzut z nagłówkiem i znacznikiem końca: update.py nie uznaje już samego rozmiaru pliku.
REAL_DUMP = (b'-- MariaDB dump 11.4.13-MariaDB\n'
             b'CREATE DATABASE IF NOT EXISTS `blocky`;\n'
             b'USE `blocky`;\n'
             b'-- Dump completed on 2026-12-10 12:00:00\n')


def container(name):
    repo, target, volume = u.SERVICES[name]
    # Każda usługa ma własny identyfikator: `docker rename` go nie zmienia.
    identifier = (name.encode().hex() + '0' * 64)[:64]
    mounts = [{'Type': 'volume', 'Name': volume, 'Source': '/docker/' + volume,
               'Destination': target, 'RW': True}]
    if name == 'blocky':
        mounts += [{'Type': 'bind', 'Source': '/opt/blocky/config.yml', 'Destination': '/app/config.yml', 'RW': False},
                   {'Type': 'bind', 'Source': '/root/blocky', 'Destination': '/app/lists', 'RW': False}]
    return {'Id': identifier, 'Image': 'sha256:old-' + name,
            'Config': {'Image': repo + ':1.2.3', 'Hostname': identifier[:12],
                       'Env': ['SECRET=keep-me', 'TZ=Europe/Warsaw'], 'Cmd': ['--custom'],
                       'Entrypoint': ['/old'], 'Labels': {}},
            'HostConfig': {'NetworkMode': 'bridge' if name == 'blocky-db' else 'host',
                           'Binds': ['/root/blocky:/app/lists:ro'] if name == 'blocky' else None,
                           'RestartPolicy': {'Name': 'unless-stopped'},
                           'LogConfig': {'Type': 'json-file', 'Config': {'max-size': '10m'}},
                           'PortBindings': {'3306/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '3307'}]}},
            'Mounts': mounts, 'State': {'Running': True}}


class ReadyResponse:
    """Odpowiedź HTTP 200 dla sondy `urlopen` w `ready()` (używana jako kontekst)."""

    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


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
        image = {'RepoTags': [], 'RepoDigests': ['mariadb@sha256:abc']}
        with patch.object(u, 'inspect', return_value=image):
            u.validate_container('blocky-db', c)
        # Tag zniknie, gdy nowszy obraz zajmie jego miejsce; digest zostaje.
        with patch.object(u, 'inspect', return_value={'RepoTags': [], 'RepoDigests': ['registry:5000/mariadb@sha256:abc']}):
            with self.assertRaises(ValueError):
                u.validate_container('blocky-db', c)

    def test_managed_label_does_not_admit_a_foreign_image(self):
        c = container('blocky-grafana')
        c['Config']['Image'] = 'sha256:123'
        c['Config']['Labels'] = {'io.blockysetup.managed': 'true'}
        foreign = {'RepoTags': ['evil/grafana:13.4.0'], 'RepoDigests': ['evil/grafana@sha256:abc']}
        with patch.object(u, 'inspect', return_value=foreign):
            with self.assertRaises(ValueError) as caught:
                u.validate_container('blocky-grafana', c)
        self.assertIn('spoza znanych repozytoriów', str(caught.exception))
        dangling = {'RepoTags': [], 'RepoDigests': []}
        with patch.object(u, 'inspect', return_value=dangling):
            with self.assertRaises(ValueError):
                u.validate_container('blocky-grafana', c)

    def test_volumes_from_is_dropped_and_its_mounts_become_explicit(self):
        c = container('blocky-grafana')
        c['HostConfig']['VolumesFrom'] = ['blocky-grafana-old-20261210-084913']
        c['Mounts'].append({'Type': 'volume', 'Name': 'shared_data', 'Source': '/docker/shared_data',
                            'Destination': '/shared', 'RW': True})
        with patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
            payload = u.create_payload(c, {'Config': {}}, {'Id': 'new', 'Config': {}})
        self.assertNotIn('VolumesFrom', payload['HostConfig'])
        mounts = {m['Target']: m for m in payload['HostConfig']['Mounts']}
        self.assertEqual(mounts['/shared']['Source'], 'shared_data')
        self.assertEqual(mounts['/var/lib/grafana']['Source'], 'blocky_grafana_data')
        self.assertIn('blocky-grafana-old-20261210-084913', stderr.getvalue())

    def test_null_mount_lists_from_the_daemon_do_not_crash(self):
        c = container('blocky')
        c['HostConfig']['Mounts'] = None
        payload = u.create_payload(c, {'Config': {}}, {'Id': 'new', 'Config': {}})
        self.assertEqual({m['Target'] for m in payload['HostConfig']['Mounts']},
                         {'/app/cache', '/app/config.yml', '/app/lists'})
        c = container('blocky')
        c['HostConfig']['Mounts'] = [{'Target': '/app/config.yml', 'BindOptions': None}]
        payload = u.create_payload(c, {'Config': {}}, {'Id': 'new', 'Config': {}})
        options = {m['Target']: m['BindOptions'] for m in payload['HostConfig']['Mounts'] if m['Type'] == 'bind'}
        self.assertEqual(options['/app/config.yml'], {'Propagation': 'rprivate'})

    def test_create_reports_the_status_and_redacts_secrets(self):
        class Response:
            status = 500

            def read(self):
                return json.dumps({'message': 'port is already allocated; MARIADB_PASSWORD=sekret'}).encode()

        class Connection:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return Response()

            def close(self):
                pass

        payload = {'Env': ['MARIADB_PASSWORD=sekret', 'TZ=Europe/Warsaw']}
        with patch.object(u, 'UnixConnection', Connection):
            with self.assertRaises(RuntimeError) as caught:
                u.create_container('blocky', payload, '1.51')
        message = str(caught.exception)
        self.assertIn('HTTP 500', message)
        self.assertIn('port is already allocated', message)
        self.assertNotIn('sekret', message)

    def test_non_json_answers_are_reported_instead_of_crashing(self):
        class Response:
            def __init__(self, status, body):
                self.status = status
                self.body = body

            def read(self):
                return self.body

        class Connection:
            answer = Response(500, b'docker daemon: no space left on device')

            def __init__(self, *args, **kwargs):
                pass

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return Connection.answer

            def close(self):
                pass

        with patch.object(u, 'UnixConnection', Connection):
            with self.assertRaises(RuntimeError) as caught:
                u.create_container('blocky', {'Env': []}, '1.51')
            self.assertIn('HTTP 500', str(caught.exception))
            self.assertIn('no space left', str(caught.exception))
            Connection.answer = Response(201, b'not json')
            with self.assertRaises(RuntimeError) as caught:
                u.create_container('blocky', {'Env': []}, '1.51')
            self.assertIn('nie jest JSON-em', str(caught.exception))

    def test_security_release_tags_are_accepted_and_ordered(self):
        self.assertEqual(u.version('v11.3.0'), (11, 3, 0))
        self.assertEqual(u.version('v11.3.0+security-01'), (11, 3, 0, 1))
        self.assertEqual(u.version('11.3.0-security-01'), (11, 3, 0, 1))
        self.assertGreater(u.version('v11.3.0+security-01'), u.version('v11.3.0'))
        self.assertLess(u.version('v11.2.9'), u.version('v11.3.0+security-01'))
        with self.assertRaises(ValueError):
            u.version('v1.2.3-rc1')
        c = container('blocky-grafana')
        c['Config']['Image'] = 'grafana/grafana:11.3.0-security-01'
        self.assertEqual(u.current_versions('blocky-grafana', c, {'RepoTags': []}), [(11, 3, 0, 1)])

    def test_security_release_is_pulled_under_a_valid_docker_tag(self):
        calls = self.simulate(allow_major=True,
                              releases={'blocky': 'v1.2.4', 'prometheus': 'v1.2.4', 'grafana': 'v11.3.0+security-01'})
        self.assertIn(('pull', 'grafana/grafana:11.3.0-security-01'), calls)

    def test_dns_regression_rolls_back_blocky(self):
        calls = self.simulate(dns_after=(False, 'SERVFAIL dla example.com'), expect_failure=True)
        renames = [call for call in calls if call[0] == 'rename']
        self.assertEqual(renames[-1][-1], 'blocky')
        self.assertIn(('start', 'blocky'), calls)
        self.assertIn('rozwiązywania nazw', str(self.last_error))
        self.assertIn('nadal nie działa', str(self.last_error))

    def test_dns_broken_before_the_update_does_not_roll_back(self):
        with patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
            calls = self.simulate(dns=(False, 'brak odpowiedzi'), dns_after=(False, 'brak odpowiedzi'))
        renames = [call for call in calls if call[0] == 'rename']
        self.assertEqual(renames[-1][1], 'blocky-grafana')
        self.assertNotIn(('start', 'blocky'), calls)
        self.assertIn('nie wycofuję kontenera', stderr.getvalue())

    def test_working_dns_after_the_update_changes_nothing(self):
        calls = self.simulate()
        self.assertEqual(len([call for call in calls if call[0] == 'rename' and call[1] == 'blocky']), 1)

    def test_pprof_hardening_is_undone_before_rolling_back(self):
        marker = Path('/tmp/config.yml.backup-test')
        self.simulate(ready_failure_for='blocky', pprof_backup=marker)
        self.assertEqual(self.restored, [marker])
        self.restored = []
        self.simulate(create_failure_for='blocky', pprof_backup=marker, expect_failure=True)
        self.assertEqual(self.restored, [marker])
        self.restored = []
        self.simulate(pprof_backup=marker)
        self.assertEqual(self.restored, [])


    def test_harden_pprof_disables_the_profiler_for_the_new_image(self):
        import yaml
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.yml'
            original = 'ports: {dns: 53, http: 4000}\nblocking: {loading: {strategy: failOnError}}\n'
            path.write_text(original)
            calls = []

            def fake_docker(*args, **kwargs):
                calls.append(args)
                return types.SimpleNamespace(stdout='')

            with patch.object(u, 'docker', side_effect=fake_docker):
                backup = u.harden_pprof('ghcr.io/0xerr0r/blocky:v0.38.0', 'sha256:new', config_path=path)
            after = yaml.safe_load(path.read_text())
            self.assertEqual(after['pprof'], {'enable': False})
            self.assertEqual(after['blocking']['loading']['strategy'], 'failOnError')
            self.assertEqual(backup.read_text(), original)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
            self.assertEqual(calls[0][:2], ('run', '--rm'))
            self.assertIn('sha256:new', calls[0])
            # Drugie uruchomienie nic nie zmienia i nie waliduje ponownie.
            with patch.object(u, 'docker', side_effect=fake_docker):
                self.assertIsNone(u.harden_pprof('ghcr.io/0xerr0r/blocky:v0.38.0', 'sha256:new', config_path=path))
            self.assertEqual(len(calls), 1)

    def test_harden_pprof_leaves_old_images_and_missing_files_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.yml'
            original = 'ports: {dns: 53, http: 4000}\n'
            path.write_text(original)
            with patch.object(u, 'docker') as docker:
                self.assertIsNone(u.harden_pprof('ghcr.io/0xerr0r/blocky:v0.35.0', 'sha256:old', config_path=path))
                self.assertIsNone(u.harden_pprof('ghcr.io/0xerr0r/blocky:v0.38.0', 'sha256:new',
                                                 config_path=Path(tmp) / 'nie-ma-mnie.yml'))
            self.assertEqual(path.read_text(), original)
            docker.assert_not_called()

    def test_harden_pprof_restores_the_file_when_validation_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.yml'
            original = 'ports: {dns: 53, http: 4000}\npprof: {enable: true}\n'
            path.write_text(original)
            with patch.object(u, 'docker', side_effect=subprocess.CalledProcessError(1, ['docker'])):
                with self.assertRaises(subprocess.CalledProcessError):
                    u.harden_pprof('ghcr.io/0xerr0r/blocky:v0.38.0', 'sha256:new', config_path=path)
            self.assertEqual(path.read_text(), original)
            self.assertEqual(list(Path(tmp).glob('*.backup-*')), [])

    # --- R6: odtworzona konfiguracja nie może zostawić włączonego profilera Go -------

    def test_recovered_config_is_hardened_when_the_images_do_not_change(self):
        # Odwrócona kopia może mieć włączony profiler Go (`pprof.enable: true`):
        # utwardzenie nie może zależeć od tego, czy obrazy się zmieniły.
        self.simulate(unchanged=True,
                      recovered=Path('/opt/blocky/config.yml.backup-20260101T000000000000Z'))
        self.assertIn('harden', self.events)

    def test_config_is_not_hardened_when_nothing_was_recovered(self):
        self.simulate(unchanged=True)
        self.assertNotIn('harden', self.events)

    def test_hardening_after_recovery_validates_the_running_image(self):
        # Walidujemy na obrazie, który działa teraz: to on wczyta konfigurację.
        containers = {'blocky': container('blocky')}
        with patch.object(u, 'harden_pprof', return_value=None) as harden:
            u.harden_pprof_after_recovery(Path('/kopia'), containers, {'blocky': {'RepoTags': []}},
                                           {'blocky': 'ghcr.io/0xerr0r/blocky:v0.38.0'})
        harden.assert_called_once()
        self.assertEqual(harden.call_args.args[1], containers['blocky']['Image'])

    def test_hardening_after_recovery_skips_an_image_without_pprof(self):
        # Blocky < v0.36 odrzuca nieznany klucz `pprof` przy starcie: dopisanie go
        # do konfiguracji zatrzymałoby kontener, więc nie ruszamy pliku.
        containers = {'blocky': container('blocky')}
        containers['blocky']['Config']['Image'] = 'ghcr.io/0xerr0r/blocky:v0.35.0'
        with patch.object(u, 'harden_pprof') as harden, \
                patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
            result = u.harden_pprof_after_recovery(Path('/kopia'), containers,
                                                   {'blocky': {'RepoTags': []}},
                                                   {'blocky': 'ghcr.io/0xerr0r/blocky:v0.38.0'})
        self.assertIsNone(result)
        harden.assert_not_called()
        self.assertIn('pprof', stderr.getvalue())

    def test_verify_dns_raises_only_on_a_regression(self):
        with patch.object(u, 'dns_status', return_value=(False, 'SERVFAIL dla example.com')):
            with self.assertRaises(RuntimeError) as caught:
                u.verify_dns((True, 'example.com: 1 rekord(ów) w odpowiedzi'))
            self.assertIn('SERVFAIL', str(caught.exception))
            with patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
                u.verify_dns((False, 'brak odpowiedzi'))
            self.assertIn('nie wycofuję kontenera', stderr.getvalue())
        with patch.object(u, 'dns_status', return_value=(True, 'example.com: 1 rekord(ów) w odpowiedzi')):
            u.verify_dns((False, 'brak odpowiedzi'))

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

    def test_copy_reserves_the_space_the_operator_asked_for(self):
        # Druga kontrola miejsca (przed `docker cp`) musi używać tego samego progu
        # co pierwsza: `--min-free-gb` inaczej byłoby ignorowane.
        self.simulate(min_free_gb=10)
        self.assertIn((1024 * 1024 + 10 * 1024 ** 3, ('/opt',)), self.free_bytes)

    def test_copy_reserves_the_default_space_threshold(self):
        self.simulate()
        self.assertIn((1024 * 1024 + u.DEFAULT_MIN_FREE_GB * 1024 ** 3, ('/opt',)), self.free_bytes)

    def simulate(self, backup_failure=False, validate_failure=False, create_failure=False,
                 ready_failure=False, ready_failure_for=None, unchanged=False, allow_major=False,
                 releases=None, expect_failure=False, rename_failure=False, policy_failure=False,
                 rollback_failure=False, return_scope=False,
                 dns=(True, 'example.com: 1 rekord(ów) w odpowiedzi'), dns_after=None, pprof_backup=None,
                 create_failure_for=None, dump_content=None, restore_config_failure=False,
                 cp_failure_for=None, return_markers=False, stop_failure=False,
                 stop_interrupt=False, rename_interrupt=False, stop_keyboard_interrupt=False,
                 await_stopped_result=None, du_failure=False, daemon_error_after_stop=False,
                 min_free_gb=None, recovered=None):
        calls = []
        containers = {name: container(name) for name in u.SERVICES}
        failed = set()
        self.last_error = None
        self.restored = []
        events = []
        self.events = events
        self.violations = []
        self.state_reads = 0
        self.backup_root_mode = None
        self.await_stopped_calls = []
        # Progi wolnego miejsca sprawdzane przed kopią danych (w bajtach).
        self.free_bytes = []
        # Usługi, dla których `docker stop` już się nie powiódł: demon nie potwierdza ich stanu.
        self.stopped_services = set()
        # `docker rename` zmienia nazwę, ale identyfikator zostaje: po ID widać, gdzie
        # kontener jest naprawdę, nawet po przerwaniu w trakcie zmiany nazwy.
        ids = {name: containers[name]['Id'] for name in u.SERVICES}
        service_by_id = {ids[name]: name for name in u.SERVICES}
        current_name = {identifier: name for name, identifier in ids.items()}
        name_to_id = dict(ids)
        # Usługa, którą demon właśnie zatrzymuje: pierwszy odczyt stanu widzi jeszcze "running".
        finishing = {}
        # Pierwsze wywołanie to stan przed wymianą, drugie po niej, kolejne po ewentualnym powrocie.
        dns_results = [dns, dns_after or dns]

        def fake_dns_status():
            return dns_results.pop(0) if len(dns_results) > 1 else dns_results[0]

        def fake_restore_config(backup, *args, **kwargs):
            self.restored.append(backup)
            if restore_config_failure:
                raise OSError('restore failed')

        def fake_create(name, payload, api):
            if create_failure or create_failure_for == name:
                raise RuntimeError('create failed')
            return 'new-id'

        def fake_inspect(kind, name):
            if kind == 'container':
                identifier = name_to_id.get(name)
                if identifier is None and name in current_name:
                    identifier = name
                if identifier is None:
                    raise ValueError(f'Nie znaleziono container: {name}')
                service = service_by_id[identifier]
                # Po nieudanym `docker stop` demon przestaje odpowiadać: stan kontenera
                # jest wtedy nieznany, a nie „kontener nie istnieje”.
                if daemon_error_after_stop and service in self.stopped_services:
                    raise u.DockerError('demon nie potwierdził stanu')
                data = containers[service]
                state = dict(data['State'])
                if service in finishing:
                    self.state_reads += 1
                    if finishing[service] > 0:
                        finishing[service] -= 1
                    else:
                        del finishing[service]
                        state['Running'] = False
                return dict(data, Id=identifier, Name='/' + current_name[identifier], State=state)
            is_old = name.startswith('sha256:old-')
            return {'Id': name if is_old else ('sha256:old-' + next(n for n, (repo, _, _) in u.SERVICES.items() if name.startswith(repo + ':'))) if unchanged else 'sha256:new', 'Config': {}}

        def fake_docker(*args, **kwargs):
            calls.append(args)
            if args[0] == 'rename':
                old, new = args[1], args[2]
                if rename_failure and new.startswith(old + '-before-'):
                    raise subprocess.CalledProcessError(1, args)
                if rollback_failure and old.startswith(new + '-before-'):
                    raise subprocess.CalledProcessError(1, args)
                identifier = name_to_id.pop(old, None)
                if identifier is not None:
                    name_to_id[new] = identifier
                    current_name[identifier] = new
                    if rename_interrupt and new.startswith(old + '-before-'):
                        # Sygnał tuż po zmianie nazwy: nazwa kontenera już się zmieniła.
                        u.signal.getsignal(u.signal.SIGTERM)(u.signal.SIGTERM, None)
            if args[0] == 'rm':
                identifier = name_to_id.pop(args[-1], None)
                if identifier is not None:
                    current_name.pop(identifier, None)
            if args[0] == 'stop':
                self.stopped_services.add(args[-1])
                if stop_failure:
                    raise subprocess.CalledProcessError(1, args)
                if stop_interrupt:
                    # Sygnał w trakcie zatrzymywania: skrypt ma wejść w ścieżkę wycofania.
                    finishing[args[-1]] = 1
                    u.signal.getsignal(u.signal.SIGTERM)(u.signal.SIGTERM, None)
                if stop_keyboard_interrupt:
                    # Ctrl+C w trakcie zatrzymywania: skrypt ma wejść w ścieżkę wycofania.
                    finishing[args[-1]] = 1
                    raise KeyboardInterrupt()
            if args[0] == 'start' and args[1] in finishing:
                # Start w trakcie zatrzymywania: usługa zostałaby zatrzymana.
                self.violations.append(args[1])
            if args[:3] == ('exec', 'blocky-db', 'mariadbd'):
                return types.SimpleNamespace(stdout='mariadbd Ver 11.4.13-MariaDB')
            if args[0] == 'exec' and args[2] == 'du':
                # `du -sk` podaje rozmiar w KiB w pierwszej kolumnie.
                if du_failure:
                    raise subprocess.CalledProcessError(1, args)
                return types.SimpleNamespace(stdout='1024\t' + args[4] + '\n')
            if args[0] == 'run' and validate_failure:
                raise subprocess.CalledProcessError(1, args)
            if args[:3] == ('exec', 'blocky-db', 'sh') and 'test -n' in args[-1]:
                return types.SimpleNamespace(stdout='')
            if args[:3] == ('exec', 'blocky-db', 'sh'):
                if backup_failure:
                    raise subprocess.CalledProcessError(1, args)
                kwargs['stdout'].write(REAL_DUMP if dump_content is None else dump_content)
            if cp_failure_for and args[0] == 'cp' and args[2].startswith(cp_failure_for + ':'):
                raise subprocess.CalledProcessError(1, args)
            if policy_failure and args[:2] == ('update', '--restart=no'):
                raise subprocess.CalledProcessError(1, args)
            return types.SimpleNamespace(stdout='1.51')

        def fake_ready(name, timeout=600):
            calls.append(('ready', name))
            if ready_failure or (ready_failure_for == name and name not in failed):
                failed.add(name)
                raise RuntimeError('not ready')

        # `await_stopped` sprawdza, czy kontener naprawdę się zatrzymał: bez niego start
        # w trakcie zatrzymywania zostawiłby usługę zatrzymaną.
        real_await_stopped = u.await_stopped

        def fake_await_stopped(name, *args, **kwargs):
            self.await_stopped_calls.append(name)
            if await_stopped_result is not None:
                return await_stopped_result
            return real_await_stopped(name, *args, **kwargs)

        tags = releases or {'blocky': 'v1.2.4', 'prometheus': 'v1.2.4', 'grafana': 'v1.2.4'}

        def fake_json(url):
            repo = url.split('/')[-3]
            return {'tag_name': tags[repo], 'prerelease': False, 'draft': False}

        def fake_harden_pprof(*args, **kwargs):
            events.append('harden')
            return pprof_backup

        def fake_require_free_bytes(min_bytes, paths=()):
            self.free_bytes.append((min_bytes, tuple(paths)))

        with tempfile.TemporaryDirectory() as directory:
            # Katalog kopii z poprzedniej instalacji bywa 0755 — aktualizator ma go zamknąć.
            os.chmod(directory, 0o755)
            real_path = Path

            def fake_path(path):
                return real_path(directory) if path == '/opt/blocky-backups' else real_path(path)

            with patch.object(u, 'inspect', side_effect=fake_inspect), patch.object(u, 'docker', side_effect=fake_docker), \
                 patch.object(u, 'database_tag', return_value='11.4.13'), patch.object(u, 'get_json', side_effect=fake_json), \
                 patch.object(u, 'Path', side_effect=fake_path), patch.object(u.shutil, 'copytree', side_effect=lambda *a, **k: events.append('copytree')), \
                 patch.object(u.shutil, 'copy2'), \
                 patch.object(u, 'require_free_space'), patch.object(u, 'prune_history'), \
                 patch.object(u, 'require_free_bytes', side_effect=fake_require_free_bytes), \
                 patch.object(u, 'recover_broken_config', return_value=recovered), \
                 patch.object(u, 'create_container', side_effect=fake_create), \
                 patch.object(u, 'ready', side_effect=fake_ready), \
                 patch.object(u, 'await_stopped', side_effect=fake_await_stopped), \
                 patch.object(u, 'dns_status', side_effect=fake_dns_status), \
                 patch.object(u, 'harden_pprof', side_effect=fake_harden_pprof), \
                 patch.object(u, 'restore_config', side_effect=fake_restore_config), \
                 patch.object(u.time, 'sleep'):
                args = types.SimpleNamespace(check=False, allow_major=allow_major)
                if min_free_gb is not None:
                    args.min_free_gb = min_free_gb
                if (backup_failure or validate_failure or create_failure or create_failure_for
                        or ready_failure or ready_failure_for or expect_failure or rename_failure
                        or policy_failure or rollback_failure or cp_failure_for
                        or restore_config_failure or stop_failure or stop_interrupt
                        or rename_interrupt or stop_keyboard_interrupt or du_failure):
                    with self.assertRaises((subprocess.CalledProcessError, RuntimeError, ValueError,
                                           u.UpdateInterrupted, KeyboardInterrupt)) as caught:
                        u.run_update(args)
                    self.last_error = caught.exception
                else:
                    u.run_update(args)
            # Katalog tymczasowy ginie przy wyjściu z bloku, więc znacznik czytamy od razu.
            markers = {}
            backup_path = next((path for path in Path(directory).iterdir() if path.is_dir()), None)
            if backup_path is not None:
                markers = {item.name: item.read_text().strip() for item in backup_path.glob('*.scope')}
            scope_value = markers.get('mariadb.sql.scope')
            self.backup_root_mode = os.stat(directory).st_mode & 0o777
        if return_markers:
            return calls, markers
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

    def test_owner_dump_message_keeps_the_triggers(self):
        # Zrzut właściciela nie ma procedur ani zdarzeń, ale `mariadb-dump` dołącza
        # wyzwalacze — komunikat nie może twierdzić, że ich nie ma.
        output = io.BytesIO()
        with patch.object(u, 'has_root_password', return_value=False), \
                patch.object(u, 'docker'), patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
            scope = u.dump_database(output)
        self.assertEqual(scope, u.SCOPE_OWNER)
        self.assertIn('wyzwalacze zostają w kopii', stderr.getvalue())
        self.assertNotIn('bez procedur, zdarzeń i wyzwalaczy', stderr.getvalue())

    def test_owner_dump_message_after_a_failed_root_dump(self):
        output = io.BytesIO()
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise subprocess.CalledProcessError(1, args)
            return types.SimpleNamespace(stdout='')

        with patch.object(u, 'has_root_password', return_value=True), \
                patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
            scope = u.dump_database(output)
        self.assertEqual(scope, u.SCOPE_OWNER)
        self.assertIn('wyzwalacze zostają w kopii', stderr.getvalue())
        self.assertNotIn('bez procedur, zdarzeń i wyzwalaczy', stderr.getvalue())

    def test_truncated_dump_is_refused_before_stopping_services(self):
        calls, scope = self.simulate(
            expect_failure=True, return_scope=True,
            dump_content=b'-- MariaDB dump 11.4.13-MariaDB\nUSE `blocky`;\nCREATE TABLE `log_entries` (\n')
        self.assertFalse(any(c[0] in ('stop', 'rename', 'start') for c in calls))
        self.assertEqual(scope, 'incomplete')
        self.assertIsInstance(self.last_error, ValueError)
        self.assertIn('niekompletny', str(self.last_error))

    def test_foreign_file_instead_of_a_dump_is_refused_before_stopping_services(self):
        calls, scope = self.simulate(expect_failure=True, return_scope=True,
                                     dump_content=b'<html>502 Bad Gateway</html>\n')
        self.assertFalse(any(c[0] in ('stop', 'rename', 'start') for c in calls))
        self.assertEqual(scope, 'incomplete')
        self.assertIn('nie wygląda na zrzut', str(self.last_error))

    def test_empty_dump_is_refused_before_stopping_services(self):
        calls, scope = self.simulate(expect_failure=True, return_scope=True, dump_content=b'')
        self.assertFalse(any(c[0] in ('stop', 'rename', 'start') for c in calls))
        self.assertEqual(scope, 'incomplete')
        self.assertIn('Pusta kopia', str(self.last_error))

    def test_verify_dump_checks_header_and_completion_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'mariadb.sql'
            for content in (b'',
                            b'-- MariaDB dump 11.4.13-MariaDB\nUSE `blocky`;\n',
                            b'<html>502 Bad Gateway</html>\n-- Dump completed on 2026-12-10 12:00:00\n'):
                path.write_bytes(content)
                with self.assertRaises(ValueError):
                    u.verify_dump(path)
            path.write_bytes(REAL_DUMP)
            u.verify_dump(path)

    def test_verify_dump_reads_the_end_of_a_large_dump(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'mariadb.sql'
            body = b'-- MariaDB dump 11.4.13-MariaDB\n' + b'INSERT INTO `log_entries` VALUES (1);\n' * 20000
            path.write_bytes(body + b'-- Dump completed on 2026-12-10 12:00:00\n')
            u.verify_dump(path)
            # Ucięty w połowie: znacznik końca zrzutu istnieje tylko w kompletnym pliku.
            path.write_bytes(body)
            with self.assertRaises(ValueError):
                u.verify_dump(path)

    def test_verify_dump_ignores_marker_text_that_is_not_at_a_line_start(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'mariadb.sql'
            header = b'-- MariaDB dump 11.4.13-MariaDB\n'
            footer = b'-- Dump completed on 2026-12-10 12:00:00\n'
            # Ostatni fragment zaczyna się w środku wiersza, a tekst znacznika stoi na końcu tego wiersza.
            path.write_bytes(header + b'x' * (u.DUMP_TAIL_BYTES + 16) + footer)
            with self.assertRaises(ValueError):
                u.verify_dump(path)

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
                patch.object(u, 'report_base_ownership') as report, \
                patch.object(u.sys, 'argv', ['update.py', '--check']):
            u.main()
        clock.assert_called_once_with(read_only=True, ensure_deps=False)
        # Tryb --check zgłasza właściciela katalogu konfiguracji.
        report.assert_called_once()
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
            self.assertEqual(u.dump_database(io.BytesIO()), u.SCOPE_OWNER)
        dump = next(call for call in commands if 'mariadb-dump' in call[-1])
        self.assertIn('-u blocky', dump[-1])
        self.assertNotIn('--databases', dump[-1])

        commands.clear()
        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u, 'has_root_password', return_value=True):
            self.assertEqual(u.dump_database(io.BytesIO()), u.SCOPE_ROOT)
        dump = next(call for call in commands if 'mariadb-dump' in call[-1])
        self.assertIn('--databases blocky', dump[-1])
        self.assertNotIn('--all-databases', dump[-1])

    def test_root_dump_failure_falls_back_to_the_owner_and_rewinds_the_file(self):
        commands = []
        output = io.BytesIO()

        def fake_docker(*args, **kwargs):
            commands.append(args)
            if '-u root' in args[-1]:
                # Zrzut przez root zapisuje część danych i dopiero potem pada (złe hasło w wolumenie).
                kwargs['stdout'].write(b'-- MariaDB dump\npartial\n')
                raise subprocess.CalledProcessError(1, args)
            kwargs['stdout'].write(REAL_DUMP)
            return types.SimpleNamespace(stdout='')

        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u, 'has_root_password', return_value=True), \
                patch.object(u.sys, 'stderr'):
            self.assertEqual(u.dump_database(output), u.SCOPE_OWNER)
        self.assertEqual([('-u root' in call[-1]) for call in commands if 'mariadb-dump' in call[-1]],
                         [True, False])
        # Częściowy zrzut root musi zniknąć: w pliku zostaje wyłącznie zrzut właściciela.
        self.assertEqual(output.getvalue(), REAL_DUMP)

    def test_backup_of_the_configuration_precedes_hardening(self):
        self.simulate(pprof_backup=Path('/opt/blocky/config.yml.backup-1'))
        self.assertLess(self.events.index('copytree'), self.events.index('harden'))

    def test_config_is_restored_when_the_dump_fails_before_any_service_stops(self):
        backup = Path('/opt/blocky/config.yml.backup-1')
        calls = self.simulate(backup_failure=True, pprof_backup=backup)
        self.assertEqual(self.restored, [backup])
        self.assertFalse(any(c[0] in ('stop', 'rename', 'start') for c in calls))

    def test_config_is_restored_when_the_database_fails_before_blocky_is_replaced(self):
        backup = Path('/opt/blocky/config.yml.backup-1')
        self.simulate(ready_failure_for='blocky-db', pprof_backup=backup)
        self.assertEqual(self.restored, [backup])

    def test_config_stays_hardened_when_a_later_service_fails(self):
        # Nowy Blocky już działa na utwardzonej konfiguracji: powrót do starej byłby regresją.
        backup = Path('/opt/blocky/config.yml.backup-1')
        self.simulate(ready_failure_for='blocky-grafana', pprof_backup=backup)
        self.assertEqual(self.restored, [])

    def test_failed_config_restore_does_not_stop_container_recovery(self):
        backup = Path('/opt/blocky/config.yml.backup-1')
        with patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
            calls = self.simulate(create_failure=True, pprof_backup=backup, restore_config_failure=True)
        self.assertEqual(self.restored, [backup])
        self.assertIn(('start', 'blocky-db'), calls)
        renames = [c for c in calls if c[0] == 'rename']
        self.assertEqual(renames[-1][-1], 'blocky-db')
        self.assertIn('Nie udało się przywrócić konfiguracji', stderr.getvalue())

    def test_data_copies_get_a_completeness_marker(self):
        _, markers = self.simulate(return_markers=True)
        self.assertEqual(markers.get('blocky-db-data.scope'), 'complete')
        self.assertEqual(markers.get('blocky-grafana-data.scope'), 'complete')

    def test_interrupted_data_copy_leaves_an_incomplete_marker_and_restarts_the_service(self):
        calls, markers = self.simulate(cp_failure_for='blocky-grafana', return_markers=True)
        self.assertEqual(markers.get('blocky-db-data.scope'), 'complete')
        self.assertEqual(markers.get('blocky-grafana-data.scope'), 'incomplete')
        self.assertIn(('start', 'blocky-grafana'), calls)

    def test_retention_below_one_is_refused(self):
        for flag, value in (('keep_backups', 0), ('keep_containers', -1)):
            with self.assertRaises(ValueError):
                u.validate_retention(types.SimpleNamespace(**{flag: value}))
        u.validate_retention(types.SimpleNamespace())

    def test_main_refuses_zero_retention_before_touching_the_host(self):
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            return types.SimpleNamespace(stdout='')

        with patch.object(u.os, 'geteuid', return_value=0), \
                patch.object(u, 'check_clock') as clock, \
                patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u, 'open', mock_open()), \
                patch.object(u.fcntl, 'flock'), \
                patch.object(u.sys, 'argv', ['update.py', '--keep-backups', '0']):
            with self.assertRaises(ValueError):
                u.main()
        clock.assert_not_called()
        self.assertEqual(calls, [])

    def test_lock_precedes_the_clock_check_and_reports_a_running_update(self):
        order = []

        def fake_docker(*args, **kwargs):
            if args[:2] == ('context', 'show'):
                return types.SimpleNamespace(stdout='default')
            if args[:2] == ('context', 'inspect'):
                return types.SimpleNamespace(stdout='unix:///var/run/docker.sock')
            return types.SimpleNamespace(stdout='')

        umask = os.umask(0)
        try:
            with patch.object(u.os, 'geteuid', return_value=0), \
                    patch.object(u, 'check_clock', side_effect=lambda **kwargs: order.append('clock')), \
                    patch.object(u, 'docker', side_effect=fake_docker), \
                    patch.object(u, 'run_update', side_effect=lambda args: order.append('update')), \
                    patch.object(u, 'open', mock_open()), \
                    patch.object(u.fcntl, 'flock', side_effect=lambda *a, **k: order.append('flock')), \
                    patch.object(u.sys, 'argv', ['update.py', '--check']):
                u.main()
            self.assertEqual(order, ['flock', 'clock', 'update'])

            with patch.object(u.os, 'geteuid', return_value=0), \
                    patch.object(u, 'check_clock') as clock, \
                    patch.object(u, 'docker', side_effect=fake_docker), \
                    patch.object(u, 'run_update') as run, \
                    patch.object(u, 'open', mock_open()), \
                    patch.object(u.fcntl, 'flock', side_effect=BlockingIOError()), \
                    patch.object(u.sys, 'argv', ['update.py']):
                with self.assertRaises(ValueError) as caught:
                    u.main()
            self.assertIn('Inna operacja BlockySetup', str(caught.exception))
            clock.assert_not_called()
            run.assert_not_called()
        finally:
            os.umask(umask)

    def test_monitoring_drift_reports_missing_changed_and_stale_files(self):
        with tempfile.TemporaryDirectory() as directory:
            repo_root = Path(directory) / 'repo'
            repo = repo_root / 'monitoring'
            live = Path(directory) / 'live'
            for root in (repo, live):
                (root / 'grafana/provisioning/datasources').mkdir(parents=True)
                (root / 'grafana/dashboards').mkdir(parents=True)
                (root / 'prometheus.yml').write_text('scrape_configs: []\n')
                (root / 'grafana/provisioning/datasources/blocky.yml').write_text('apiVersion: 1\n')
                (root / 'grafana/dashboards/history.json').write_text('{"title": "history"}\n')
            # Plik generowany na hoście (hasło): nie należy do porównania z repo.
            (live / 'mariadb.env').write_text('MARIADB_PASSWORD=sekret\n')
            self.assertEqual(u.monitoring_drift(repo_root, live), [])

            (live / 'prometheus.yml').write_text('scrape_configs: [stare]\n')
            (live / 'grafana/dashboards/history.json').unlink()
            (live / 'grafana/dashboards/old.json').write_text('{"title": "old"}\n')
            self.assertEqual(u.monitoring_drift(repo_root, live),
                             ['prometheus.yml',
                              'grafana/dashboards/history.json (brak w /opt/blocky/monitoring)',
                              'grafana/dashboards/old.json (nie ma już w repo)'])
            # Brak katalogu na hoście: nie ma czego porównywać.
            self.assertEqual(u.monitoring_drift(repo_root, Path(directory) / 'nie-ma-mnie'), [])

    def test_rendered_prometheus_target_is_not_monitoring_drift(self):
        template = (
            'global:\n  scrape_interval: 15s\n\n'
            'scrape_configs:\n'
            '  - job_name: blocky\n'
            '    static_configs:\n'
            "      - targets: ['127.0.0.1:4000']\n"
            '  - job_name: prometheus\n'
            '    static_configs:\n'
            "      - targets: ['127.0.0.1:9090']\n")
        with tempfile.TemporaryDirectory() as directory:
            repo_root = Path(directory) / 'repo'
            live = Path(directory) / 'live'
            for root in (repo_root / 'monitoring', live):
                root.mkdir(parents=True)
                (root / 'prometheus.yml').write_text(template)
            # Instalator wyrenderował cel z ports.http: to nie jest dryf plików monitoringu.
            (live / 'prometheus.yml').write_text(template.replace('127.0.0.1:4000', '192.168.1.5:4000'))
            self.assertEqual(u.monitoring_drift(repo_root, live), [])
            # Inna zmiana w tym samym pliku nadal jest dryfem.
            (live / 'prometheus.yml').write_text(
                template.replace('127.0.0.1:4000', '192.168.1.5:4000').replace('15s', '30s'))
            self.assertEqual(u.monitoring_drift(repo_root, live), ['prometheus.yml'])

    def test_stale_prometheus_target_is_reported(self):
        template = ("scrape_configs:\n  - job_name: blocky\n    static_configs:\n"
                    "      - targets: ['127.0.0.1:4000']\n")
        with tempfile.TemporaryDirectory() as directory:
            live = Path(directory) / 'live'
            live.mkdir()
            (live / 'prometheus.yml').write_text(template)
            config = Path(directory) / 'config.yml'
            config.write_text('ports:\n  dns: 53\n  http: 192.168.1.5:4000\n')
            with patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
                u.warn_prometheus_target(target=live, config_path=config)
            self.assertIn('192.168.1.5:4000', stderr.getvalue())
            self.assertIn('install.sh --monitoring-only', stderr.getvalue())
            (live / 'prometheus.yml').write_text(template.replace('127.0.0.1:4000', '192.168.1.5:4000'))
            with patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
                u.warn_prometheus_target(target=live, config_path=config)
            self.assertEqual(stderr.getvalue(), '')

    def test_restore_config_keeps_the_inode_and_the_content(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.yml'
            path.write_text('pprof:\n  enable: false\n')
            backup = Path(directory) / 'config.yml.backup-1'
            backup.write_text('oryginalna: true\n')
            inode = path.stat().st_ino
            with patch.object(u.sys, 'stderr', io.StringIO()):
                u.restore_config(backup, config_path=path)
            self.assertEqual(path.read_text(), 'oryginalna: true\n')
            # Kontener montuje config.yml po inode: podmiana pliku zerwałaby montowanie.
            self.assertEqual(path.stat().st_ino, inode)

    def test_prune_history_limits_config_backups_and_safety_directories(self):
        calls = []

        def record(entry):
            def inner(*args):
                calls.append((entry,) + args)
                return []
            return inner

        fake = types.SimpleNamespace(
            CONFIG_BACKUP='config-pattern', SAFETY_DIR='safety-pattern',
            CONFIG_RESTORE_COPY='restore-copy-pattern', MONITORING_BACKUP='monitoring-pattern',
            prune_directories=record('dirs'), prune_containers=record('containers'),
            prune_named=record('named'))
        with patch.dict(sys.modules, {'retention': fake}), \
                patch.object(u.sys, 'stdout', io.StringIO()):
            u.prune_history(types.SimpleNamespace())
        self.assertEqual(calls, [
            ('dirs', '/opt/blocky-backups', 5), ('containers', 3),
            ('named', Path('/opt/blocky'),
             ('config-pattern', 'restore-copy-pattern', 'monitoring-pattern'), 5),
            ('named', Path('/opt/blocky/monitoring'), 'restore-copy-pattern', 5),
            ('named', '/opt/blocky-backups', ('safety-pattern',), 3)])

    def test_prune_history_removes_restore_copies_and_the_monitoring_backup(self):
        sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
        import retention

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'blocky'
            (base / 'monitoring').mkdir(parents=True)
            backups = Path(tmp) / 'backups'
            backups.mkdir()
            # Jeden znacznik na rodzaj kopii: kolejność między wzorcami jest wtedy jednoznaczna.
            (base / 'config.yml.backup-20260101T000000Z').write_text('x')
            (base / 'config.yml.pre-restore-20260102T000000Z').write_text('x')
            (base / 'monitoring.pre-install-20260103T000000Z').mkdir()
            (base / 'monitoring' / 'mariadb.env.pre-restore-20260104T000000Z').write_text('x')
            (backups / 'pre-restore-20260101T000000Z').mkdir()
            (backups / 'pre-restore-20260102T000000Z').mkdir()
            with patch.object(u, 'CONFIG_PATH', base / 'config.yml'), \
                    patch.object(u, 'BACKUP_ROOT', str(backups)), \
                    patch.object(u, 'KEEP_CONFIG_BACKUPS', 1), \
                    patch.object(u, 'KEEP_SAFETY_DIRS', 1), \
                    patch.object(retention, 'prune_directories', lambda *a, **k: []), \
                    patch.object(retention, 'prune_containers', lambda *a, **k: []), \
                    patch.object(u.sys, 'stdout', io.StringIO()):
                u.prune_history(types.SimpleNamespace(keep_backups=5, keep_containers=3))
            # Zostaje najnowsza kopia każdej reguły; starsze kopie z hasłami znikają.
            self.assertFalse((base / 'config.yml.backup-20260101T000000Z').exists())
            self.assertFalse((base / 'config.yml.pre-restore-20260102T000000Z').exists())
            self.assertTrue((base / 'monitoring.pre-install-20260103T000000Z').is_dir())
            self.assertTrue((base / 'monitoring' /
                             'mariadb.env.pre-restore-20260104T000000Z').exists())
            self.assertFalse((backups / 'pre-restore-20260101T000000Z').exists())
            self.assertTrue((backups / 'pre-restore-20260102T000000Z').is_dir())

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


    def test_failed_stop_restarts_the_container_and_restores_the_config(self):
        # Zatrzymanie jest w tej samej osłonie co kopiowanie danych: błąd demona nie może
        # zostawić usługi zatrzymanej ani utwardzonej konfiguracji na dysku.
        marker = Path('/tmp/config.yml.backup-test')
        # Kontener naprawdę się zatrzymał, więc wolno go uruchomić ponownie.
        calls = self.simulate(stop_failure=True, pprof_backup=marker, await_stopped_result=True)
        self.assertEqual(self.restored, [marker])
        self.assertIn(('start', 'blocky-db'), calls)

    def test_failed_stop_waits_until_the_container_really_stops(self):
        # Błąd demona przy zatrzymywaniu też może zostawić kontener zatrzymywający się:
        # skrypt musi poczekać na zatrzymanie, zanim odważy się go uruchomić ponownie.
        marker = Path('/tmp/config.yml.backup-test')
        calls = self.simulate(stop_failure=True, pprof_backup=marker, await_stopped_result=True)
        self.assertEqual(self.restored, [marker])
        self.assertIn('blocky-db', self.await_stopped_calls)
        self.assertIn(('start', 'blocky-db'), calls)

    def test_container_that_does_not_stop_is_not_started_again(self):
        # Kontener, który nie zatrzymał się w wyznaczonym czasie, nie może zostać
        # uruchomiony ponownie: start w trakcie zatrzymywania zostawiłby usługę zatrzymaną.
        marker = Path('/tmp/config.yml.backup-test')
        with patch.object(u.sys, 'stderr', io.StringIO()) as errors:
            calls = self.simulate(stop_failure=True, pprof_backup=marker, await_stopped_result=False)
        self.assertNotIn(('start', 'blocky-db'), calls)
        self.assertIn('nie uruchamiam go ponownie', errors.getvalue())

    def test_keyboard_interrupt_during_stop_waits_until_the_container_really_stops(self):
        # Ctrl+C w trakcie `docker stop` musi wejść w tę samą ścieżkę co sygnał:
        # kontener musi naprawdę się zatrzymać, zanim zostanie uruchomiony ponownie.
        marker = Path('/tmp/config.yml.backup-test')
        calls = self.simulate(stop_keyboard_interrupt=True, pprof_backup=marker)
        self.assertEqual(self.restored, [marker])
        self.assertIn('blocky-db', self.await_stopped_calls)
        self.assertIn(('start', 'blocky-db'), calls)
        self.assertIsInstance(self.last_error, KeyboardInterrupt)
        # Start w trakcie zatrzymywania zostawiłby usługę zatrzymaną.
        self.assertEqual(self.violations, [])
        self.assertGreater(self.state_reads, 0)

    def test_sigterm_during_stop_restarts_the_container_and_restores_the_config(self):
        marker = Path('/tmp/config.yml.backup-test')
        previous = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP))
        self.addCleanup(signal.signal, signal.SIGTERM, previous[0])
        self.addCleanup(signal.signal, signal.SIGHUP, previous[1])
        u.install_signal_handlers()
        calls = self.simulate(stop_interrupt=True, pprof_backup=marker)
        self.assertEqual(self.restored, [marker])
        self.assertIn(('start', 'blocky-db'), calls)
        self.assertIsInstance(self.last_error, u.UpdateInterrupted)

    def test_signal_handlers_turn_sigterm_and_sighup_into_an_exception(self):
        previous = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP))
        self.addCleanup(signal.signal, signal.SIGTERM, previous[0])
        self.addCleanup(signal.signal, signal.SIGHUP, previous[1])
        u.install_signal_handlers()
        self.assertIs(signal.getsignal(signal.SIGTERM), u._interrupt)
        self.assertIs(signal.getsignal(signal.SIGHUP), u._interrupt)
        # Wyjątek musi wejść w ścieżki `except BaseException`, a nie `except Exception`.
        self.assertTrue(issubclass(u.UpdateInterrupted, BaseException))
        self.assertFalse(issubclass(u.UpdateInterrupted, Exception))
        with self.assertRaises(u.UpdateInterrupted):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    def test_config_mode_is_normalized_even_when_pprof_is_already_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.yml'
            path.write_text('ports: {dns: 53, http: 4000}\npprof: {enable: false}\n')
            path.chmod(0o600)
            with patch.object(u, 'docker') as docker:
                backup = u.harden_pprof('ghcr.io/0xerr0r/blocky:v0.38.0', 'sha256:new',
                                         config_path=path)
            # Treść się nie zmienia (pprof już wyłączony), ale tryby muszą być znormalizowane:
            # UID 100 w kontenerze musi odczytać plik, a katalog ma zamknąć hasło z DSN.
            self.assertIsNone(backup)
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            self.assertEqual(Path(tmp).stat().st_mode & 0o777, 0o700)
            docker.assert_not_called()

    def test_read_only_cache_mount_is_refused(self):
        c = container('blocky')
        c['Mounts'][0]['RW'] = False
        with self.assertRaises(ValueError) as caught:
            u.validate_container('blocky', c)
        self.assertIn('tylko do odczytu', str(caught.exception))

    def test_unchanged_images_still_harden_the_base_directory(self):
        # Wczesny powrót (wszystkie obrazy aktualne) nie może zostawić starego katalogu
        # 0755, w którym każdy lokalny użytkownik przeczyta hasło z DSN.
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / 'blocky'
            base.mkdir()
            (base / 'config.yml').write_text('ports: {dns: 53, http: 4000}\n')
            (base / 'config.yml').chmod(0o600)
            base.chmod(0o755)
            with patch.object(u, 'CONFIG_PATH', base / 'config.yml'), \
                    patch.object(u, 'EXPECTED_OWNER_UID', os.geteuid()):
                calls = self.simulate(unchanged=True)
            self.assertFalse(any(c[0] in ('stop', 'rename', 'start') for c in calls))
            self.assertEqual(base.stat().st_mode & 0o777, 0o700)
            self.assertEqual((base / 'config.yml').stat().st_mode & 0o777, 0o644)

    def test_base_directory_of_another_user_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / 'blocky'
            base.mkdir()
            (base / 'config.yml').write_text('ports: {dns: 53, http: 4000}\n')
            with self.assertRaises(ValueError) as caught:
                u.enforce_base_permissions(base=base, config_path=base / 'config.yml',
                                          expected_uid=os.geteuid() + 1)
            self.assertIn('root', str(caught.exception))


    def test_interrupted_rename_is_recovered_by_container_id(self):
        previous_handlers = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP))
        self.addCleanup(signal.signal, signal.SIGTERM, previous_handlers[0])
        self.addCleanup(signal.signal, signal.SIGHUP, previous_handlers[1])
        u.install_signal_handlers()
        calls = self.simulate(rename_interrupt=True)
        renames = [call for call in calls if call[0] == 'rename']
        # Sygnał wpadł tuż po `docker rename`: powrót musi odnaleźć kontener po ID,
        # bo nazwa archiwalna to jedyne, co o nim wtedy wiemy.
        self.assertTrue(any(call[1].startswith('blocky-db-before-') and call[2] == 'blocky-db'
                            for call in renames))
        self.assertIn(('start', 'blocky-db'), calls)

    def test_interrupted_stop_waits_until_the_container_really_stops(self):
        marker = Path('/tmp/config.yml.backup-test')
        previous_handlers = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP))
        self.addCleanup(signal.signal, signal.SIGTERM, previous_handlers[0])
        self.addCleanup(signal.signal, signal.SIGHUP, previous_handlers[1])
        u.install_signal_handlers()
        calls = self.simulate(stop_interrupt=True, pprof_backup=marker)
        self.assertEqual(self.restored, [marker])
        self.assertIn(('start', 'blocky-db'), calls)
        # Start w trakcie zatrzymywania zostawiłby usługę zatrzymaną.
        self.assertEqual(self.violations, [])
        self.assertGreater(self.state_reads, 0)

    def test_owner_mismatch_is_reported_in_check_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / 'blocky'
            base.mkdir()
            (base / 'config.yml').write_text('ports: {dns: 53, http: 4000}\n')
            with patch.object(u, 'CONFIG_PATH', base / 'config.yml'), \
                    patch.object(u, 'EXPECTED_OWNER_UID', os.geteuid() + 1), \
                    patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
                problems = u.report_base_ownership()
            self.assertEqual(len(problems), 2)
            self.assertIn('musi należeć do roota', stderr.getvalue())
            self.assertIn('odmówiona', stderr.getvalue())

    def test_owner_mismatch_does_not_claim_that_nothing_changed(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / 'blocky'
            base.mkdir()
            (base / 'config.yml').write_text('ports: {dns: 53, http: 4000}\n')
            with self.assertRaises(ValueError) as caught:
                u.enforce_base_permissions(base=base, config_path=base / 'config.yml',
                                          expected_uid=os.geteuid() + 1)
        # `check_clock --ensure-deps` mógł zainstalować pakiety: komunikat nie może
        # twierdzić, że hosta nie ruszyliśmy.
        self.assertNotIn('nic nie zmieniono', str(caught.exception))
        self.assertIn('wstrzymana', str(caught.exception))

    def test_remote_docker_context_is_refused_before_packages_are_installed(self):
        def fake_docker(*args, **kwargs):
            if args[:2] == ('context', 'show'):
                return types.SimpleNamespace(stdout='default')
            if args[:2] == ('context', 'inspect'):
                return types.SimpleNamespace(stdout='tcp://192.168.1.5:2375')
            return types.SimpleNamespace(stdout='')

        with patch.object(u.os, 'geteuid', return_value=0), \
                patch.object(u, 'check_clock') as clock, \
                patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u, 'open', mock_open()), \
                patch.object(u.fcntl, 'flock'), \
                patch.object(u.sys, 'argv', ['update.py']):
            with self.assertRaises(ValueError) as caught:
                u.main()
        self.assertIn('lokalnego /var/run/docker.sock', str(caught.exception))
        clock.assert_not_called()

    def test_owner_is_checked_before_the_clock_installs_packages(self):
        order = []

        def fake_docker(*args, **kwargs):
            if args[:2] == ('context', 'show'):
                return types.SimpleNamespace(stdout='default')
            if args[:2] == ('context', 'inspect'):
                return types.SimpleNamespace(stdout='unix:///var/run/docker.sock')
            return types.SimpleNamespace(stdout='')

        with patch.object(u.os, 'geteuid', return_value=0), \
                patch.object(u, 'check_clock', side_effect=lambda **kwargs: order.append('clock')), \
                patch.object(u, 'check_base_ownership', side_effect=lambda **kwargs: order.append('owner')), \
                patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u, 'run_update', side_effect=lambda args: order.append('update')), \
                patch.object(u, 'open', mock_open()), \
                patch.object(u.fcntl, 'flock'), \
                patch.object(u.sys, 'argv', ['update.py']):
            u.main()
        # Właściciela katalogu pilnujemy przed `--ensure-deps`: instalacja pakietów zegara
        # zmienia hosta, a przy obcym właścicielu aktualizacji nie będzie.
        self.assertEqual(order, ['owner', 'clock', 'update'])

    def test_failed_clock_check_leaves_only_the_local_context_reads(self):
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            if args[:2] == ('context', 'show'):
                return types.SimpleNamespace(stdout='default')
            if args[:2] == ('context', 'inspect'):
                return types.SimpleNamespace(stdout='unix:///var/run/docker.sock')
            return types.SimpleNamespace(stdout='')

        with patch.object(u.os, 'geteuid', return_value=0), \
                patch.object(u, 'check_clock', side_effect=ValueError('zegar niezsynchronizowany')), \
                patch.object(u, 'check_base_ownership'), \
                patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u, 'run_update') as run, \
                patch.object(u, 'open', mock_open()), \
                patch.object(u.fcntl, 'flock'), \
                patch.object(u.sys, 'argv', ['update.py']):
            with self.assertRaises(ValueError):
                u.main()
        # Niezsynchronizowany zegar przerywa przed pierwszą operacją na kontenerach: jedyne
        # wywołania Dockera to lokalne odczyty kontekstu, które niczego nie zmieniają.
        self.assertEqual([call[:2] for call in calls], [('context', 'show'), ('context', 'inspect')])
        run.assert_not_called()

    def test_backup_root_is_closed_to_other_users(self):
        self.simulate()
        self.assertEqual(self.backup_root_mode, 0o700)

    def test_prometheus_warning_compares_the_whole_target_list(self):
        template = ("scrape_configs:\n  - job_name: blocky\n    static_configs:\n"
                    "      - targets: ['127.0.0.1:4000', '192.168.1.5:4000']\n")
        with tempfile.TemporaryDirectory() as directory:
            live = Path(directory) / 'prometheus.yml'
            live.write_text(template)
            config = Path(directory) / 'config.yml'
            config.write_text('ports:\n  dns: 53\n  http: 192.168.1.5:4000\n')
            # Endpoint jest drugim celem na liście: sama pierwsza pozycja nie może
            # powodować ostrzeżenia.
            with patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
                u.warn_prometheus_target(target=Path(directory), config_path=config)
            self.assertEqual(stderr.getvalue(), '')
            # Endpoint zniknął z listy: ostrzeżenie wymienia wszystkie wdrożone cele.
            live.write_text(template.replace(", '192.168.1.5:4000'", ''))
            with patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
                u.warn_prometheus_target(target=Path(directory), config_path=config)
            self.assertIn('127.0.0.1:4000', stderr.getvalue())
            self.assertIn('192.168.1.5:4000', stderr.getvalue())

    def test_rollback_frees_the_name_before_returning_to_the_previous_container(self):
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            return types.SimpleNamespace(stdout='')

        previous = 'blocky-before-20260101T000000Z'
        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u, 'container_name', return_value=previous), \
                patch.object(u, 'ready'):
            u.rollback_blocky(previous, 'new-id', 'blocky', 'unless-stopped', 'a' * 64)
        removals = [index for index, call in enumerate(calls) if call[0] == 'rm']
        renames = [index for index, call in enumerate(calls) if call[0] == 'rename']
        self.assertTrue(removals and renames)
        # Nazwa `blocky` musi być wolna, zanim poprzedni kontener ją przejmie.
        self.assertLess(removals[-1], renames[-1])
        self.assertEqual(calls[renames[-1]], ('rename', previous, 'blocky'))

    def test_rollback_does_not_rename_the_container_onto_itself(self):
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            return types.SimpleNamespace(stdout='')

        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u, 'container_name', return_value='blocky'), \
                patch.object(u, 'ready'):
            u.rollback_blocky('blocky-before-20260101T000000Z', 'new-id', 'blocky',
                              'unless-stopped', 'a' * 64)
        self.assertFalse(any(call[0] == 'rename' for call in calls))
        self.assertIn(('start', 'blocky'), calls)

    # --- R5-09: błąd demona to nie „kontener nie istnieje” ------------------------

    def test_daemon_error_is_not_reported_as_a_missing_container(self):
        # Brak kontenera to znany stan (można o nim mówić), błąd demona to stan nieznany.
        # Mylenie jednego z drugim pozwalało `docker start` na kontenerze, którego
        # stanu nikt nie potwierdził.
        def fake_docker(*args, **kwargs):
            if args[1] == 'inspect':
                raise subprocess.CalledProcessError(
                    1, args, stderr='Cannot connect to the Docker daemon at '
                                    'unix:///var/run/docker.sock.')
            return types.SimpleNamespace(stdout='')

        with patch.object(u, 'docker', side_effect=fake_docker):
            with self.assertRaises(u.DockerError) as caught:
                u.inspect('container', 'blocky-db')
        self.assertIn('nieznany', str(caught.exception))

    def test_missing_container_is_still_reported_as_missing(self):
        def fake_docker(*args, **kwargs):
            raise subprocess.CalledProcessError(
                1, args, stderr='Error response from daemon: No such container: blocky-db')

        with patch.object(u, 'docker', side_effect=fake_docker):
            with self.assertRaises(ValueError) as caught:
                u.inspect('container', 'blocky-db')
        self.assertNotIsInstance(caught.exception, u.DockerError)
        self.assertIn('Nie znaleziono', str(caught.exception))

    def test_await_stopped_does_not_confirm_the_stop_when_the_daemon_fails(self):
        # Nieznany stan nie może zostać potwierdzony jako „kontener zatrzymany”:
        # wtedy `docker start` wzniósłby usługę na ślepo.
        calls = []

        def failing_inspect(kind, name):
            calls.append(name)
            raise u.DockerError('demon nie odpowiada')

        with patch.object(u, 'inspect', side_effect=failing_inspect), \
                patch.object(u.time, 'sleep'):
            with self.assertRaises(RuntimeError) as caught:
                u.await_stopped('blocky-db', attempts=3)
        self.assertIn('nie uruchamiam go ponownie', str(caught.exception))
        # Budżet ponawiania: po jego wyczerpaniu przerywamy, zamiast czytać w nieskończoność.
        self.assertEqual(len(calls), 3)

    def test_await_stopped_gives_up_when_the_daemon_stays_silent(self):
        with patch.object(u, 'inspect', side_effect=u.DockerError('demon nie odpowiada')), \
                patch.object(u.time, 'sleep'):
            with self.assertRaises(RuntimeError):
                u.await_stopped('blocky-db', attempts=2)

    def test_unknown_daemon_state_does_not_start_the_container_again(self):
        # `docker stop` zawiódł i demon nie potwierdza stanu: kontenera o nieznanym stanie
        # nie wolno podnosić, bo `docker start` zostawiłby usługę w nieznanej konfiguracji.
        marker = Path('/tmp/config.yml.backup-test')
        calls = self.simulate(stop_failure=True, pprof_backup=marker,
                              daemon_error_after_stop=True)
        self.assertIn('blocky-db', self.await_stopped_calls)
        self.assertNotIn(('start', 'blocky-db'), calls)
        self.assertIsInstance(self.last_error, RuntimeError)
        self.assertIn('nie uruchamiam go ponownie', str(self.last_error))

    # --- B5: pliki env z hasłami też muszą należeć do roota ------------------------

    def test_env_files_of_another_user_block_the_update(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / 'blocky'
            (base / 'monitoring').mkdir(parents=True)
            (base / 'config.yml').write_text('ports: {dns: 53, http: 4000}\n')
            (base / 'monitoring' / 'mariadb.env').write_text('MARIADB_PASSWORD=x\n')
            (base / 'monitoring' / 'grafana.env').write_text('GF_SECURITY_ADMIN_PASSWORD=x\n')
            problems = u.base_permission_problems(base=base, config_path=base / 'config.yml',
                                                   expected_uid=os.geteuid() + 1)
            # Instalator i migracja pilnują właściciela tych plików — aktualizacja nie może
            # być mniej restrykcyjna.
            self.assertTrue(any('mariadb.env' in problem for problem in problems))
            self.assertTrue(any('grafana.env' in problem for problem in problems))

    def test_env_file_modes_are_private_after_the_update(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / 'blocky'
            (base / 'monitoring').mkdir(parents=True)
            (base / 'config.yml').write_text('ports: {dns: 53, http: 4000}\n')
            for name in ('mariadb.env', 'grafana.env'):
                path = base / 'monitoring' / name
                path.write_text('SECRET=x\n')
                path.chmod(0o644)
            u.normalize_config_modes(base / 'config.yml', base)
            self.assertEqual((base / 'monitoring' / 'mariadb.env').stat().st_mode & 0o777, 0o600)
            self.assertEqual((base / 'monitoring' / 'grafana.env').stat().st_mode & 0o777, 0o600)

    # --- #12: nieudany pomiar rozmiaru nie może wyłączyć ochrony przed dyskiem -----

    def test_failed_size_measurement_stops_the_update_before_any_service_stops(self):
        calls = self.simulate(du_failure=True)
        self.assertFalse(any(call[0] in ('stop', 'rename', 'start') for call in calls))
        self.assertIsInstance(self.last_error, RuntimeError)
        self.assertIn('zmierzyć rozmiaru', str(self.last_error))

    def test_size_measurement_refuses_to_guess_a_size(self):
        def failing_docker(*args, **kwargs):
            raise subprocess.CalledProcessError(1, args)

        with patch.object(u, 'docker', side_effect=failing_docker):
            with self.assertRaises(RuntimeError):
                u.data_size('blocky-db')

    def test_incomplete_scan_is_not_read_as_a_size(self):
        # `du` kończy się kodem 1, gdy nie przejrzał całego katalogu: liczba w stdout
        # jest wtedy zaniżona, a zaufanie do niej wyłączyłoby ochronę przed pełnym dyskiem.
        def failing_docker(*args, **kwargs):
            raise subprocess.CalledProcessError(1, args, output='4096\t/var/lib/mysql\n')

        with patch.object(u, 'docker', side_effect=failing_docker):
            with self.assertRaises(RuntimeError) as caught:
                u.data_size('blocky-db')
        self.assertIn('zmierzyć rozmiaru', str(caught.exception))

    # --- #13: przerwany zapis config.yml nie może zostawić pliku pustego ------------

    def test_broken_config_is_restored_from_the_newest_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / 'blocky'
            base.mkdir()
            config = base / 'config.yml'
            config.write_text('')
            (base / 'config.yml.backup-20260101T000000000000Z').write_text(
                'ports: {dns: 53, http: 4000}\n')
            (base / 'config.yml.backup-20260102T000000000000Z').write_text(
                'ports: {dns: 53, http: 4000}\nblocking: {loading: {strategy: fast}}\n')
            with patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
                restored = u.recover_broken_config(config_path=config)
            self.assertEqual(restored, base / 'config.yml.backup-20260102T000000000000Z')
            self.assertIn('blocking', config.read_text())
            self.assertIn('przywrócono', stderr.getvalue())

    def test_broken_config_without_a_backup_stops_the_update(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / 'blocky'
            base.mkdir()
            config = base / 'config.yml'
            config.write_text('ports: {dns: 53, http: 4000\n')
            with patch.object(u.sys, 'stderr', io.StringIO()):
                with self.assertRaises(ValueError) as caught:
                    u.recover_broken_config(config_path=config)
            self.assertIn('brak kopii', str(caught.exception))

    def test_check_mode_reports_a_broken_config_without_restoring_it(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / 'blocky'
            base.mkdir()
            config = base / 'config.yml'
            config.write_text('')
            (base / 'config.yml.backup-20260101T000000000000Z').write_text(
                'ports: {dns: 53, http: 4000}\nblocking: {loading: {strategy: fast}}\n')
            with patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
                restored = u.recover_broken_config(read_only=True, config_path=config)
            # Tryb tylko do odczytu niczego nie przywraca — tylko zgłasza.
            self.assertIsNone(restored)
            self.assertEqual(config.read_text(), '')
            self.assertIn('pusty', stderr.getvalue())

    # --- R5-12: rekurencyjny alias YAML nie może zatrzymać aktualizacji -------------

    def test_masking_failure_does_not_break_the_monitoring_comparison(self):
        # Błąd parsera albo maskowania nie może przerwać aktualizacji (ani `--check`):
        # operator dostaje czytelny komunikat, a porównanie plików leci dalej.
        self.assertIsNotNone(u.prometheus_target)
        template = ("scrape_configs:\n  - job_name: blocky\n    static_configs:\n"
                    "      - targets: ['127.0.0.1:4000']\n")
        with tempfile.TemporaryDirectory() as directory:
            repo_root = Path(directory) / 'repo'
            live = Path(directory) / 'live'
            for root in (repo_root / 'monitoring', live):
                root.mkdir(parents=True)
                (root / 'prometheus.yml').write_text(template)
            # Bez maskowania pliki różnią się dosłownie, więc dryf jest zgłoszony.
            (live / 'prometheus.yml').write_text(template.replace('127.0.0.1:4000', '192.168.1.5:4000'))

            def failing_mask(text):
                raise RecursionError('maximum recursion depth exceeded')

            with patch.object(u.prometheus_target, 'mask_blocky_target',
                              side_effect=failing_mask), \
                    patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
                drift = u.monitoring_drift(repo_root, live)
            self.assertEqual(drift, ['prometheus.yml'])
            self.assertIn('rekurencyjny alias YAML', stderr.getvalue())

    def test_recursive_yaml_alias_does_not_break_the_monitoring_comparison(self):
        # Rekurencyjny alias YAML (`x: &x [*x]`) wywołuje w parserze nieskończoną
        # rekurencję — porównanie plików monitoringu nie może się na tym wyłożyć.
        self.assertIsNotNone(u.prometheus_target)
        template = ("scrape_configs:\n  - job_name: blocky\n    static_configs:\n"
                    "      - targets: ['127.0.0.1:4000']\n")
        with tempfile.TemporaryDirectory() as directory:
            repo_root = Path(directory) / 'repo'
            live = Path(directory) / 'live'
            for root in (repo_root / 'monitoring', live):
                root.mkdir(parents=True)
                (root / 'prometheus.yml').write_text(template)
            (live / 'prometheus.yml').write_text('x: &x [*x]\n')
            with patch.object(u.sys, 'stderr', io.StringIO()):
                drift = u.monitoring_drift(repo_root, live)
            self.assertEqual(drift, ['prometheus.yml'])

    def test_masking_failure_does_not_break_the_prometheus_warning(self):
        self.assertIsNotNone(u.prometheus_target)
        with tempfile.TemporaryDirectory() as directory:
            live = Path(directory) / 'prometheus.yml'
            live.write_text("scrape_configs:\n  - job_name: blocky\n    static_configs:\n"
                            "      - targets: ['127.0.0.1:4000']\n")
            config = Path(directory) / 'config.yml'
            config.write_text('ports:\n  dns: 53\n  http: 192.168.1.5:4000\n')
            with patch.object(u.prometheus_target, 'blocky_targets',
                              side_effect=RecursionError('maximum recursion depth exceeded')), \
                    patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
                u.warn_prometheus_target(target=Path(directory), config_path=config)
            self.assertIn('Nie porównano', stderr.getvalue())

    def test_scalar_scrape_configs_does_not_break_the_monitoring_comparison(self):
        # Skalarny `scrape_configs` nie może przerywać aktualizacji wyjątkiem TypeError:
        # porównanie plików leci dalej, a operator dostaje czytelne ostrzeżenie.
        self.assertIsNotNone(u.prometheus_target)
        template = ("scrape_configs:\n  - job_name: blocky\n    static_configs:\n"
                    "      - targets: ['127.0.0.1:4000']\n")
        with tempfile.TemporaryDirectory() as directory:
            repo_root = Path(directory) / 'repo'
            live = Path(directory) / 'live'
            for root in (repo_root / 'monitoring', live):
                root.mkdir(parents=True)
                (root / 'prometheus.yml').write_text(template)
            (live / 'prometheus.yml').write_text(
                "scrape_configs: 5\njobs:\n  - job_name: blocky\n    static_configs:\n"
                "      - targets: ['192.168.1.5:4000']\n")
            with patch.object(u.sys, 'stderr', io.StringIO()) as stderr:
                drift = u.monitoring_drift(repo_root, live)
            self.assertEqual(drift, ['prometheus.yml'])
            self.assertIn('scrape_configs', stderr.getvalue())

    # --- AI3-N07: sonda gotowości nie może zależeć wyłącznie od `docker inspect` ---

    def test_the_readiness_probe_runs_when_inspect_fails_but_the_list_confirms_running(self):
        # `ready()` zaczynało od `inspect()`: po awarii inspekcji niezależna sonda (HTTP albo
        # `docker exec`) nigdy nie dochodziła do skutku, a operator dostawał surowy błąd.
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            if args[:2] == ('container', 'inspect'):
                raise subprocess.CalledProcessError(
                    1, ['docker', *args], stderr='Error response from daemon: connection refused')
            if args[:2] == ('container', 'ls'):
                return types.SimpleNamespace(stdout='blocky-prometheus running\n')
            raise AssertionError(f'nieoczekiwane wywołanie dockera: {args}')

        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u.urllib.request, 'urlopen', return_value=ReadyResponse()) as urlopen:
            u.ready('blocky-prometheus')
        self.assertIn(('container', 'ls'), [call[:2] for call in calls])
        urlopen.assert_called_once()

    def test_an_unknown_state_is_not_reported_as_ready(self):
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            raise subprocess.CalledProcessError(
                1, ['docker', *args], stderr='Error response from daemon: connection refused')

        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u.urllib.request, 'urlopen') as urlopen:
            with self.assertRaises(u.DockerError) as caught:
                u.ready('blocky-prometheus')
        # Drugie źródło stanu też zawiodło: gotowości nie wolno ogłosić, a komunikat ma mówić,
        # że stanu nie znamy.
        self.assertIn(('container', 'ls'), [call[:2] for call in calls])
        self.assertIn('stan jest nieznany', str(caught.exception))
        urlopen.assert_not_called()

    def test_a_stopped_container_confirmed_by_the_list_is_reported_as_stopped(self):
        def fake_docker(*args, **kwargs):
            if args[:2] == ('container', 'inspect'):
                raise subprocess.CalledProcessError(
                    1, ['docker', *args], stderr='Error response from daemon: connection refused')
            if args[:2] == ('container', 'ls'):
                return types.SimpleNamespace(stdout='blocky-db exited\n')
            raise AssertionError(f'nieoczekiwane wywołanie dockera: {args}')

        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u.subprocess, 'run') as run:
            with self.assertRaises(RuntimeError) as caught:
                u.ready('blocky-db')
        self.assertIn('zatrzymał się', str(caught.exception))
        # Do sondy `docker exec` nie dochodzimy: kontener stoi.
        run.assert_not_called()

    def test_a_similar_name_is_not_taken_for_the_container_state(self):
        # Filtr `name` jest wyrażeniem regularnym, więc wynik dopasowujemy po dokładnej
        # nazwie; szerszy wynik demona nie może uchodzić za stan naszego kontenera.
        def fake_docker(*args, **kwargs):
            if args[:2] == ('container', 'inspect'):
                raise subprocess.CalledProcessError(
                    1, ['docker', *args], stderr='Error response from daemon: connection refused')
            if args[:2] == ('container', 'ls'):
                return types.SimpleNamespace(
                    stdout='blocky-prometheus-old running\nblocky-prometheus-backup running\n')
            raise AssertionError(f'nieoczekiwane wywołanie dockera: {args}')

        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u.urllib.request, 'urlopen') as urlopen:
            with self.assertRaises(u.DockerError) as caught:
                u.ready('blocky-prometheus')
        self.assertIn('stan jest nieznany', str(caught.exception))
        urlopen.assert_not_called()

    def test_an_unrecognized_state_from_the_list_is_not_treated_as_running(self):
        def fake_docker(*args, **kwargs):
            if args[:2] == ('container', 'inspect'):
                raise subprocess.CalledProcessError(
                    1, ['docker', *args], stderr='Error response from daemon: connection refused')
            if args[:2] == ('container', 'ls'):
                return types.SimpleNamespace(stdout='blocky-prometheus removing\n')
            raise AssertionError(f'nieoczekiwane wywołanie dockera: {args}')

        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u.urllib.request, 'urlopen') as urlopen:
            with self.assertRaises(u.DockerError) as caught:
                u.ready('blocky-prometheus')
        self.assertIn('stan jest nieznany', str(caught.exception))
        urlopen.assert_not_called()

    def test_a_state_without_the_running_field_falls_back_to_the_list(self):
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            if args[:2] == ('container', 'inspect'):
                return types.SimpleNamespace(stdout=json.dumps([{'State': {}}]))
            if args[:2] == ('container', 'ls'):
                return types.SimpleNamespace(stdout='blocky-prometheus running\n')
            raise AssertionError(f'nieoczekiwane wywołanie dockera: {args}')

        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u.urllib.request, 'urlopen', return_value=ReadyResponse()) as urlopen:
            u.ready('blocky-prometheus')
        self.assertIn(('container', 'ls'), [call[:2] for call in calls])
        urlopen.assert_called_once()

    def test_the_list_is_not_consulted_when_inspect_answers(self):
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            if args[:2] == ('container', 'inspect'):
                return types.SimpleNamespace(stdout=json.dumps([{'State': {'Running': True}}]))
            raise AssertionError(f'nieoczekiwane wywołanie dockera: {args}')

        with patch.object(u, 'docker', side_effect=fake_docker), \
                patch.object(u.urllib.request, 'urlopen', return_value=ReadyResponse()):
            u.ready('blocky-prometheus')
        self.assertEqual([call[:2] for call in calls], [('container', 'inspect')])


if __name__ == '__main__':
    unittest.main()
