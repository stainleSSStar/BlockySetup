import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('migrate', Path(__file__).parents[1] / 'scripts/migrate.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
configure = m.load('configure')
retention = m.load('retention')


REAL_DUMP = (b'-- MariaDB dump 11.4.13-MariaDB\n'
             b'CREATE DATABASE IF NOT EXISTS `blocky`;\n'
             b'USE `blocky`;\n'
             b'-- Dump completed on 2026-12-10 12:00:00\n')


def container(name, image=None, running=True, network='host', volume=None,
             config_source='/opt/blocky/config.yml', env=None, mounts=None, labels=None,
             restart=None, db_port='3307'):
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
    host_config = {'NetworkMode': network}
    if restart is not None:
        host_config['RestartPolicy'] = restart
    if name == 'blocky-db' and db_port is not None:
        # Instalator publikuje bazę jako 127.0.0.1:3307 -> 3306, a DSN w config.yml
        # wskazuje tcp(127.0.0.1:3307).
        host_config['PortBindings'] = {'3306/tcp': [{'HostIp': '127.0.0.1',
                                                    'HostPort': db_port}]}
    return {'Config': config, 'HostConfig': host_config,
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
        # Tryb pliku nie może zależeć od umask procesu testów: plan reaguje na 0600.
        (self.base / 'config.yml').chmod(0o644)
        (self.monitoring / 'mariadb.env').write_text(
            'MARIADB_PASSWORD=secret\nMARIADB_USER=blocky\nMARIADB_DATABASE=blocky\n')
        (self.monitoring / 'mariadb.env').chmod(0o600)
        self.config_source = str(self.base / 'config.yml')

    @contextlib.contextmanager
    def env(self, containers, volumes=(), retired=(), labels=None, id_types=(), alter=0,
            image_refs=None, dump_failure=False, password_ok=True, ready_failure=False):
        labels = labels or {}
        image_refs = image_refs or {}
        reads = list(id_types)
        self.db_calls = []
        self.dumps = []
        self.dumps_at_alter = []
        self.ready_calls = []
        self.password_checks = []

        def fake_dump_database(output):
            if dump_failure:
                raise subprocess.CalledProcessError(1, ['docker', 'exec'])
            output.write(REAL_DUMP)
            return 'blocky-only'

        def fake_ready(name):
            self.ready_calls.append(name)
            if ready_failure:
                raise RuntimeError('kontener nie osiągnął gotowości')

        stub_update = types.SimpleNamespace(
            dump_database=fake_dump_database,
            verify_dump=lambda path: self.dumps.append(path),
            ready=fake_ready)
        modules = {'configure': configure, 'retention': retention, 'update': stub_update}

        def fake_password_works(password):
            self.password_checks.append(password)
            return password_ok

        def fake_container_state(name):
            # Wyjątek w atrapach oznacza stan nieznany (błąd demona przy `docker inspect`),
            # taki kontener trafia na listę `unknown`.
            value = containers.get(name)
            if isinstance(value, BaseException):
                raise value
            return value

        def fake_run(*args):
            if args[:2] == ('volume', 'inspect'):
                return (0 if args[2] in volumes else 1, '')
            if args[:2] == ('ps', '-a'):
                return (0, '\n'.join(retired))
            if args[:2] == ('inspect', '--format'):
                return labels.get(args[-1], (1, ''))
            if args[:2] == ('image', 'inspect'):
                references = image_refs.get(args[2])
                if references is None:
                    return (1, '')
                return (0, json.dumps([{'RepoTags': references, 'RepoDigests': []}]))
            if args[:2] == ('exec', 'blocky-db'):
                self.db_calls.append(args[-1])
                if 'ALTER' in args[-1]:
                    self.dumps_at_alter = list(self.dumps)
                if 'information_schema' in args[-1]:
                    # Kolejne odczyty typu kolumny: detect(), potem weryfikacja w kroku.
                    return (0, reads.pop(0)) if reads else (1, '')
                return (alter, '')
            return (1, '')

        with patch.object(m, 'BASE', self.base), patch.object(m, 'MONITORING', self.monitoring), \
                patch.object(m, 'BACKUP_ROOT', self.base / 'backups'), \
                patch.object(m, 'container_state', side_effect=fake_container_state), \
                patch.object(m, 'run', side_effect=fake_run), \
                patch.object(m, 'load', side_effect=lambda name: modules[name]), \
                patch.object(m, 'db_password_works', side_effect=fake_password_works):
            yield m.detect()

    def retired_db(self, name, password='secret', volume='blocky_db_data', running=False,
                   user='blocky', database='blocky'):
        # Zachowany kontener jest zatrzymany: update.py zmienia mu nazwę po `docker stop`
        # i ustawia --restart=no, więc archiwum samo z siebie nie działa. Archiwum
        # działające na wolumenie bazy to osobny stan, który migracja blokuje.
        # Tożsamość bazy (MARIADB_USER/MARIADB_DATABASE) musi zgadzać się z mariadb.env —
        # wolumen zainicjalizowany inną tożsamością nie pasuje do hasła z pliku.
        return container('blocky-db', volume=volume,
                         env=[f'MARIADB_PASSWORD={password}', f'MARIADB_USER={user}',
                              f'MARIADB_DATABASE={database}'],
                         running=running)

    def hardened(self):
        """Konfiguracja już utwardzona, żeby w planie zostało wyłącznie poszerzenie kolumny."""
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 127.0.0.1:4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'pprof: {enable: false}\n'
            'queryLog: {type: mysql}\n')

    def with_database(self):
        return ({'blocky': container('blocky', config_source=self.config_source),
                 'blocky-db': container('blocky-db', volume='blocky_db_data')},
                ('blocky_cache', 'blocky_db_data'))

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

    def test_world_readable_base_directory_is_closed(self):
        # config.yml niesie hasło bazy: katalog czytelny dla wszystkich lokalnych użytkowników
        # wystarczy, żeby je przeczytali. Kontenery montują pliki po inode, więc im to nie szkodzi.
        self.base.chmod(0o755)
        with self.env({'blocky': container('blocky', config_source=self.config_source)},
                      volumes=('blocky_cache',)) as state:
            self.assertEqual(m.blocking_issues(state), [])
            steps = m.plan(state)
            self.assertEqual(steps[0][0], 'harden-permissions')
            steps[0][2]()
        self.assertEqual(self.base.stat().st_mode & 0o777, 0o700)

    def test_retired_container_is_planned_for_recovery(self):
        name = 'blocky-db-before-20260101T000000000000Z'
        with self.env({name: self.retired_db(name)}, volumes=('blocky_db_data',), retired=(name,)) as state:
            self.assertEqual(m.blocking_issues(state, recover_data=True), [])
            self.assertIn('recover-blocky-db',
                          [step[0] for step in m.plan(state, recover_data=True)])

    def test_data_recovery_requires_an_explicit_flag(self):
        # Start starszego obrazu bazy albo Grafany na wolumenie, który zapisał już nowszy obraz,
        # bywa nieodwracalny — bez --recover-data migracja odmawia, zamiast zgadywać.
        name = 'blocky-db-before-20260101T000000000000Z'
        with self.env({name: self.retired_db(name)}, volumes=('blocky_db_data',), retired=(name,)) as state:
            self.assertTrue(any('--recover-data' in issue for issue in m.blocking_issues(state)))
            self.assertNotIn('recover-blocky-db', [step[0] for step in m.plan(state)])

    def test_grafana_recovery_requires_an_explicit_flag(self):
        name = 'blocky-grafana-before-20260101T000000000000Z'
        grafana = container('blocky-grafana', mounts=[{'Name': 'blocky_grafana_data',
                                                       'Destination': '/var/lib/grafana'}])
        with self.env({name: grafana}, retired=(name,)) as state:
            self.assertTrue(any('--recover-data' in issue for issue in m.blocking_issues(state)))
            self.assertEqual(m.blocking_issues(state, recover_data=True), [])
            self.assertIn('recover-blocky-grafana',
                          [step[0] for step in m.plan(state, recover_data=True)])

    def test_blocky_recovery_stays_automatic(self):
        # Blocky trzyma wyłącznie cache list: przywrócenie poprzedniego kontenera jest bezpieczne.
        name = 'blocky-before-20260101T000000000000Z'
        blocky = container('blocky', mounts=[{'Source': self.config_source, 'Destination': '/app/config.yml'},
                                             {'Name': 'blocky_cache', 'Destination': '/app/cache'}])
        with self.env({name: blocky}, retired=(name,)) as state:
            self.assertFalse(any('--recover-data' in issue for issue in m.blocking_issues(state)))
            self.assertIn('recover-blocky', [step[0] for step in m.plan(state)])

    def test_running_archive_database_blocks_the_start_of_the_canonical_container(self):
        # Stan „kanoniczny zatrzymany + archiwum działa” wytwarza sam instalator:
        # krok `start-blocky-db` podniósłby drugą MariaDB na tym samym wolumenie.
        name = 'blocky-db-before-20260101T000000000000Z'
        archive = self.retired_db(name, running=True)
        stopped = container('blocky-db', running=False, volume='blocky_db_data')
        with self.env({'blocky-db': stopped, name: archive},
                      volumes=('blocky_cache', 'blocky_db_data'), retired=(name,)) as state:
            issues = m.blocking_issues(state, recover_data=True)
            self.assertTrue(any('blocky_db_data' in issue for issue in issues))
            self.assertNotIn('start-blocky-db',
                             [step[0] for step in m.plan(state, recover_data=True)])

    def test_running_archive_database_blocks_the_recovery_of_the_archive(self):
        # Druga ścieżka do tego samego wolumenu: odzysk archiwum podniósłby MariaDB
        # na wolumenie, na którym pracuje już inne archiwum.
        name = 'blocky-db-before-20260101T000000000000Z'
        archive = self.retired_db(name, running=True)
        with self.env({name: archive}, volumes=('blocky_db_data',), retired=(name,)) as state:
            issues = m.blocking_issues(state, recover_data=True)
            self.assertTrue(any('blocky_db_data' in issue for issue in issues))
            self.assertNotIn('recover-blocky-db',
                             [step[0] for step in m.plan(state, recover_data=True)])

    def test_unknown_archive_state_blocks_the_start_of_the_canonical_container(self):
        # Stan archiwum jest nieznany (błąd `docker inspect` przy działającym demonie):
        # archiwum może działać na wolumenie bazy, więc migracja nie może podnieść
        # drugiej MariaDB. Nieznany stan to nie „brak kontenera”.
        name = 'blocky-db-before-20260101T000000000000Z'
        archive = m.DockerError(f'demon Dockera nie potwierdził stanu kontenera {name}; '
                                 'stan jest nieznany')
        stopped = container('blocky-db', running=False, volume='blocky_db_data')
        with self.env({'blocky-db': stopped, name: archive},
                      volumes=('blocky_cache', 'blocky_db_data'), retired=(name,)) as state:
            issues = m.blocking_issues(state, recover_data=True)
            self.assertTrue(any(name in issue for issue in issues))
            steps = [step[0] for step in m.plan(state, recover_data=True)]
            self.assertNotIn('start-blocky-db', steps)
            self.assertNotIn('recover-blocky-db', steps)

    def test_stopped_archive_database_does_not_block_the_recovery(self):
        # Archiwum zatrzymane nie psuje bazy: odzysk jest bezpieczny.
        name = 'blocky-db-before-20260101T000000000000Z'
        with self.env({name: self.retired_db(name)},
                      volumes=('blocky_db_data',), retired=(name,)) as state:
            self.assertEqual(m.blocking_issues(state, recover_data=True), [])
            self.assertIn('recover-blocky-db',
                          [step[0] for step in m.plan(state, recover_data=True)])

    def test_running_archive_without_the_data_volume_does_not_block(self):
        # Inny wolumen to inny katalog danych: druga MariaDB nie pisze tam, gdzie żyje baza.
        name = 'blocky-db-before-20260101T000000000000Z'
        archive = self.retired_db(name, running=True, volume='blocky_db_inne')
        with self.env({name: archive}, volumes=('blocky_db_data',), retired=(name,)) as state:
            self.assertFalse(any('blocky_db_data' in issue
                                 for issue in m.blocking_issues(state, recover_data=True)))

    def test_recovery_prefers_newest_retired_container(self):
        # Różna szerokość stempla: sortowanie po napisie wybrałoby krótszy (starszy) kontener.
        older = 'blocky-db-before-20260101T000000Z'
        newer = 'blocky-db-before-20260101T000000123456Z'
        states = {older: self.retired_db(older), newer: self.retired_db(newer)}
        with self.env(states, volumes=('blocky_db_data',), retired=(older, newer)) as state:
            self.assertEqual(m.blocking_issues(state, recover_data=True), [])
            steps = m.plan(state, recover_data=True)
            self.assertEqual(steps[0][0], 'recover-blocky-db')
            self.assertIn(newer, steps[0][1])
            with patch.object(m.subprocess, 'run') as run:
                steps[0][2]()
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(['docker', 'rename', newer, 'blocky-db'], commands)
        self.assertIn(['docker', 'update', '--restart=unless-stopped', 'blocky-db'], commands)
        self.assertIn(['docker', 'start', 'blocky-db'], commands)

    def test_remote_docker_is_refused(self):
        with patch.dict('os.environ', {'DOCKER_HOST': 'tcp://10.0.0.5:2375'}):
            with self.assertRaises(ValueError) as caught:
                self.run_main(('migrate.py',))
        self.assertIn('lokalny Docker', str(caught.exception))

        with patch.dict('os.environ', {'DOCKER_CONTEXT': 'remote'}):
            with self.assertRaises(ValueError):
                self.run_main(('migrate.py', '--apply'),
                              lock=types.SimpleNamespace(close=lambda: None))

        # Aktywny kontekst wskazuje zdalny demon: plan dotyczyłby innej maszyny.
        with self.assertRaises(ValueError) as caught:
            self.run_main(('migrate.py', '--apply'),
                          lock=types.SimpleNamespace(close=lambda: None),
                          endpoint='tcp://10.0.0.5:2375')
        self.assertIn('/var/run/docker.sock', str(caught.exception))

    def test_managed_label_with_a_foreign_image_is_refused(self):
        # Sama etykieta `io.blockysetup.managed` nie wystarcza: obraz z obcego repozytorium
        # z tą etykietą byłby potem używany do walidacji konfiguracji.
        blocky = container('blocky', image='sha256:04a5467be7b9', config_source=self.config_source,
                           labels={'io.blockysetup.managed': 'true'})
        with self.env({'blocky': blocky}, volumes=('blocky_cache',),
                      image_refs={'sha256:image-blocky': ['evil.example/blocky:v0.38.0']}) as state:
            self.assertTrue(any('nieoczekiwany obraz' in issue for issue in m.blocking_issues(state)))

    def test_managed_label_with_a_digest_from_a_known_repository_is_accepted(self):
        blocky = container('blocky', image='sha256:04a5467be7b9', config_source=self.config_source,
                           labels={'io.blockysetup.managed': 'true'})
        references = ['ghcr.io/0xerr0r/blocky@sha256:' + 'a' * 64]
        with self.env({'blocky': blocky}, volumes=('blocky_cache',),
                      image_refs={'sha256:image-blocky': references}) as state:
            self.assertEqual(m.blocking_issues(state), [])

    def test_database_mount_point_is_checked(self):
        db = container('blocky-db', mounts=[{'Name': 'blocky_db_data',
                                             'Destination': '/var/lib/mysql-old'}])
        with self.env({'blocky': container('blocky', config_source=self.config_source), 'blocky-db': db},
                      volumes=('blocky_cache', 'blocky_db_data')) as state:
            self.assertTrue(any('nieoczekiwany wolumen' in issue for issue in m.blocking_issues(state)))
        action = m._recover('blocky-db-before-20260101T000000000000Z', 'blocky-db')
        with patch.object(m, 'container_state', return_value=db):
            with self.assertRaises(ValueError):
                action()

    def test_recovery_restores_restart_no_before_renaming_back(self):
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
            # Z `unless-stopped` archiwalny kontener wstałby sam po restarcie hosta.
            self.assertLess(calls.index(['docker', 'update', '--restart=no', 'blocky-db']),
                            calls.index(['docker', 'rename', 'blocky-db', name]))
            self.assertEqual(self.ready_calls, [])

    def test_recovery_waits_for_readiness_after_a_successful_start(self):
        name = 'blocky-db-before-20260101T000000000000Z'
        with self.env({name: self.retired_db(name)}, volumes=('blocky_db_data',), retired=(name,)):
            with patch.object(m.subprocess, 'run',
                              side_effect=lambda command, **kwargs: types.SimpleNamespace(returncode=0)):
                m._recover(name, 'blocky-db')()
        self.assertEqual(self.ready_calls, ['blocky-db'])

    def test_safety_dump_precedes_the_alter(self):
        self.hardened()
        containers, volumes = self.with_database()
        with self.env(containers, volumes=volumes, id_types=('int', 'int', 'bigint')) as state:
            m.plan(state)[0][2]()
        self.assertEqual(len(self.dumps), 1)
        # Zrzut istniał już w chwili wydania ALTER: bez kopii nie ma jak wrócić.
        self.assertEqual(len(self.dumps_at_alter), 1)
        dump = self.dumps[0]
        self.assertEqual(dump.read_bytes(), REAL_DUMP)
        self.assertEqual((dump.parent / 'mariadb.sql.scope').read_text(), 'blocky-only\n')
        self.assertEqual(dump.parent.parent, self.base / 'backups')
        self.assertTrue(dump.parent.name.startswith('pre-migrate-'))

    def test_failed_safety_dump_stops_before_the_alter(self):
        self.hardened()
        containers, volumes = self.with_database()
        with self.env(containers, volumes=volumes, id_types=('int', 'int'), dump_failure=True) as state:
            with self.assertRaises(subprocess.CalledProcessError):
                m.plan(state)[0][2]()
        self.assertFalse(any('ALTER' in call for call in self.db_calls))
        # Przerwany zrzut zostawia znacznik `incomplete`, którego restore.sh nie przyjmie.
        scope = next((self.base / 'backups').glob('pre-migrate-*/mariadb.sql.scope'))
        self.assertEqual(scope.read_text(), 'incomplete\n')

    def test_harden_refuses_when_the_password_from_mariadb_env_is_rejected(self):
        original = (self.base / 'config.yml').read_text()
        stub_update = types.SimpleNamespace(ready=lambda name: None)
        blocky = container('blocky', image='ghcr.io/0xerr0r/blocky:v0.38.0',
                           config_source=self.config_source)
        containers = {'blocky': blocky, 'blocky-db': container('blocky-db', volume='blocky_db_data')}
        with self.env(containers, volumes=('blocky_cache', 'blocky_db_data'), password_ok=False) as state:
            action = next(step[2] for step in m.plan(state) if step[0] == 'harden-config')
            with patch.object(m, 'load',
                              side_effect=lambda name: configure if name == 'configure' else stub_update):
                with self.assertRaises(ValueError) as caught:
                    action()
        self.assertIn('mariadb.env', str(caught.exception))
        self.assertEqual(self.password_checks, ['secret'])
        self.assertEqual((self.base / 'config.yml').read_text(), original)
        self.assertEqual(list(self.base.glob('config.yml.backup-*')), [])

    def test_harden_restores_config_on_keyboard_interrupt(self):
        original = (self.base / 'config.yml').read_text()
        stub_update = types.SimpleNamespace(ready=lambda name: None)

        def fake_run(command, **kwargs):
            if 'validate' in command:
                raise KeyboardInterrupt
            return types.SimpleNamespace(returncode=0)

        blocky = container('blocky', image='ghcr.io/0xerr0r/blocky:v0.38.0',
                           config_source=self.config_source)
        with self.env({'blocky': blocky}, volumes=('blocky_cache',)) as state:
            action = next(step[2] for step in m.plan(state) if step[0] == 'harden-config')
            with patch.object(m, 'load',
                              side_effect=lambda name: configure if name == 'configure' else stub_update), \
                    patch.object(m.subprocess, 'run', side_effect=fake_run), \
                    patch.object(m.sys, 'stderr', io.StringIO()):
                with self.assertRaises(KeyboardInterrupt):
                    action()
        # Przerwanie w trakcie walidacji nie może zostawić utwardzonej konfiguracji.
        self.assertEqual((self.base / 'config.yml').read_text(), original)
        self.assertEqual(list(self.base.glob('config.yml.backup-*')), [])

    def test_password_with_a_trailing_space_is_passed_verbatim(self):
        # `read -r` z domyślnym IFS ucina skrajne białe znaki hasła, więc baza dostałaby
        # inne hasło niż w mariadb.env. `IFS= read -r` czyta hasło dosłownie.
        captured = {}

        def fake_run(command, **kwargs):
            captured['command'] = command
            captured['input'] = kwargs.get('input')
            return types.SimpleNamespace(returncode=0)

        with patch.object(m.subprocess, 'run', side_effect=fake_run):
            m.db_password_works('hasło ze spacją ')
        script = captured['command'][-1]
        self.assertIn('IFS= read -r MYSQL_PWD', script)
        self.assertEqual(captured['input'], 'hasło ze spacją \n')
        # Hasło musi dotrzeć do powłoki dosłownie: sprawdzamy to samym skryptem.
        probe = script.split('exec mariadb')[0] + 'printf %s "$MYSQL_PWD"'
        result = subprocess.run(['sh', '-c', probe], input='hasło ze spacją \n',
                                capture_output=True, text=True)
        self.assertEqual(result.stdout, 'hasło ze spacją ')

    def test_config_mode_is_normalized(self):
        (self.base / 'config.yml').chmod(0o600)
        with self.env({'blocky': container('blocky', config_source=self.config_source)},
                      volumes=('blocky_cache',)) as state:
            steps = m.plan(state)
            self.assertEqual([step[0] for step in steps], ['normalize-config-mode', 'harden-config'])
            steps[0][2]()
        # UID 100 w kontenerze musi odczytać config.yml, inaczej Blocky nie wstaje.
        self.assertEqual((self.base / 'config.yml').stat().st_mode & 0o777, 0o644)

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

    def test_recovery_refuses_an_archive_with_a_foreign_image(self):
        # Archiwum odzyskujemy jako usługę: obcy obraz nie może zostać podniesiony pod
        # nazwą kanoniczną (kontener zostanie, ale usługa będzie obca).
        name = 'blocky-before-20260101T000000000000Z'
        archive = container('blocky', image='unrelated:1.0', config_source=self.config_source)
        with self.env({name: archive}, retired=(name,)) as state:
            with self.assertRaises(ValueError) as caught:
                m._recover(name, 'blocky')()
        self.assertIn('nieoczekiwany obraz', str(caught.exception))

    def test_recovery_refuses_an_archive_without_the_configuration_mount(self):
        # Archiwum bez konfiguracji z /opt/blocky/config.yml wstałoby bez własnej konfiguracji.
        name = 'blocky-before-20260101T000000000000Z'
        archive = container('blocky', config_source=self.config_source,
                            mounts=[{'Name': 'blocky_cache', 'Destination': '/app/cache'}])
        with self.env({name: archive}, retired=(name,)) as state:
            with self.assertRaises(ValueError) as caught:
                m._recover(name, 'blocky')()
        self.assertIn('config.yml', str(caught.exception))

    def test_recovery_refuses_an_archive_with_a_foreign_identity(self):
        # Wolumen zainicjalizowany inną tożsamością niż mariadb.env nie pasuje do hasła
        # z pliku — to samo sprawdzenie robi check-containers.py.
        name = 'blocky-db-before-20260101T000000000000Z'
        archive = self.retired_db(name, user='other')
        with self.env({name: archive}, volumes=('blocky_db_data',), retired=(name,)) as state:
            with self.assertRaises(ValueError) as caught:
                m._recover(name, 'blocky-db')()
        self.assertIn('MARIADB_USER', str(caught.exception))

    def test_recovery_accepts_an_archive_that_matches_the_standard(self):
        # Kontrola: własne archiwum zgodne z mariadb.env odzyskuje się bez odmowy.
        name = 'blocky-db-before-20260101T000000000000Z'
        with self.env({name: self.retired_db(name)}, volumes=('blocky_db_data',),
                      retired=(name,)) as state:
            with patch.object(m.subprocess, 'run',
                              side_effect=lambda command, **kwargs: types.SimpleNamespace(returncode=0)):
                m._recover(name, 'blocky-db')()
        self.assertEqual(self.ready_calls, ['blocky-db'])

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

    def test_interrupted_rename_returns_the_container_to_its_previous_name(self):
        # Sygnal wypada dokladnie po `docker rename`, zanim ustawiono flage `renamed`:
        # nazwa kanoniczna musi wrocic do poprzedniej, bo kontener zostalby odzyskany
        # na stale pod nazwa uslugi (i z --restart=unless-stopped).
        name = 'blocky-db-before-20260101T000000000000Z'
        identifier = 'a' * 64
        retired = self.retired_db(name)
        retired['Id'] = identifier
        calls = []

        def fake_run(command, **kwargs):
            calls.append(tuple(command))
            if command[:2] == ['docker', 'rename']:
                # Sygnal tuz po zmianie nazwy, zanim flaga `renamed` zostala ustawiona.
                raise m.MigrationInterrupted('Przerwano sygnałem SIGTERM')
            return types.SimpleNamespace(returncode=0)

        with self.env({name: retired}, volumes=('blocky_db_data',), retired=(name,),
                      labels={identifier: (0, '/blocky-db')}) as state:
            with patch.object(m.subprocess, 'run', side_effect=fake_run):
                with self.assertRaises(m.MigrationInterrupted):
                    m._recover(name, 'blocky-db')()
        # Nazwa kanoniczna wraca do poprzedniej, a kontener zostaje zatrzymany.
        self.assertIn(('docker', 'rename', 'blocky-db', name), calls)
        self.assertIn(('docker', 'stop', 'blocky-db'), calls)
        # Polityka restartu wraca do wlasnej: archiwalny kontener nie wstanie sam.
        self.assertIn(('docker', 'update', '--restart=no', 'blocky-db'), calls)

    def test_failed_rename_does_not_touch_the_canonical_name(self):
        # Zmiana nazwy sie nie udala: kontener zostaje pod swoja nazwa, a nazwy kanonicznej
        # nie wolno ruszac — moglaaby naleziec do innego kontenera.
        name = 'blocky-db-before-20260101T000000000000Z'
        identifier = 'a' * 64
        retired = self.retired_db(name)
        retired['Id'] = identifier
        calls = []

        def fake_run(command, **kwargs):
            calls.append(tuple(command))
            if command[:2] == ['docker', 'rename']:
                raise subprocess.CalledProcessError(1, command)
            return types.SimpleNamespace(returncode=0)

        with self.env({name: retired}, volumes=('blocky_db_data',), retired=(name,),
                      labels={identifier: (0, '/' + name)}) as state:
            with patch.object(m.subprocess, 'run', side_effect=fake_run):
                with self.assertRaises(subprocess.CalledProcessError):
                    m._recover(name, 'blocky-db')()
        self.assertNotIn(('docker', 'rename', 'blocky-db', name), calls)
        self.assertNotIn(('docker', 'stop', 'blocky-db'), calls)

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
        with self.env({'blocky': blocky}, volumes=('blocky_cache',),
                      image_refs={'sha256:image-blocky': ['ghcr.io/0xerr0r/blocky:v0.38.0']}) as state:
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

    def test_database_without_the_published_port_is_refused(self):
        # DSN w config.yml wskazuje tcp(127.0.0.1:3307): baza bez opublikowanego portu
        # nie odpowiada na zapytania Blocky, a historia DNS przestaje działać po cichu.
        db = container('blocky-db', volume='blocky_db_data', db_port=None)
        with self.env({'blocky': container('blocky', config_source=self.config_source),
                       'blocky-db': db},
                      volumes=('blocky_cache', 'blocky_db_data')) as state:
            issues = m.blocking_issues(state)
            self.assertTrue(any('3307' in issue for issue in issues))

    def test_database_with_the_published_port_passes(self):
        # Instalator publikuje bazę jako 127.0.0.1:3307 -> 3306 — taka konfiguracja jest
        # zgodna z DSN-em w config.yml.
        db = container('blocky-db', volume='blocky_db_data')
        with self.env({'blocky': container('blocky', config_source=self.config_source),
                       'blocky-db': db},
                      volumes=('blocky_cache', 'blocky_db_data')) as state:
            self.assertFalse(any('3307' in issue for issue in m.blocking_issues(state)))

    def test_loose_credentials_block_migration(self):
        (self.monitoring / 'mariadb.env').chmod(0o644)
        with self.env({'blocky': container('blocky', config_source=self.config_source)}) as state:
            self.assertTrue(any('mariadb.env' in issue for issue in m.blocking_issues(state)))

    def test_single_password_key_in_mariadb_env_is_accepted(self):
        # Jeden wpis klucza hasła to jedno hasło: migracja nie ma powodu odmawiać.
        with self.env({'blocky': container('blocky', config_source=self.config_source)},
                      volumes=('blocky_cache',)) as state:
            self.assertEqual(m.blocking_issues(state), [])
            m.check_password_keys()

    def test_duplicate_password_key_in_mariadb_env_is_refused(self):
        # Dwa wpisy tej samej zmiennej dają dwa różne hasła zależnie od czytnika
        # („ostatni wygrywa” albo „pierwszy wygrywa”), więc migracja odmawia, zamiast
        # zgadywać, które hasło jest obowiązujące.
        (self.monitoring / 'mariadb.env').write_text(
            'MARIADB_PASSWORD=secret\nMARIADB_USER=blocky\nMARIADB_DATABASE=blocky\n'
            'MARIADB_PASSWORD=inne\n')
        with self.env({'blocky': container('blocky', config_source=self.config_source)},
                      volumes=('blocky_cache',)) as state:
            issues = m.blocking_issues(state)
            self.assertTrue(any('powtarza klucz hasła' in issue for issue in issues))
            with self.assertRaises(ValueError) as caught:
                m.check_password_keys()
            self.assertIn('MARIADB_PASSWORD', str(caught.exception))
            # Utwardzenie konfiguracji też odmawia: DSN musi dostać to samo hasło,
            # które baza przyjmuje.
            action = next(step[2] for step in m.plan(state) if step[0] == 'harden-config')
            with self.assertRaises(ValueError) as caught:
                action()
            self.assertIn('powtarza klucz hasła', str(caught.exception))

    def test_duplicate_root_password_key_in_mariadb_env_is_refused(self):
        (self.monitoring / 'mariadb.env').write_text(
            'MARIADB_PASSWORD=secret\nMARIADB_USER=blocky\nMARIADB_DATABASE=blocky\n'
            'MARIADB_ROOT_PASSWORD=jedno\nMARIADB_ROOT_PASSWORD=drugie\n')
        with self.env({'blocky': container('blocky', config_source=self.config_source)},
                      volumes=('blocky_cache',)) as state:
            issues = m.blocking_issues(state)
            self.assertTrue(any('MARIADB_ROOT_PASSWORD' in issue for issue in issues))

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

    def test_missing_optional_sections_warn_instead_of_blocking(self):
        # Schemat Blocky nie wymaga `ports` ani `blocking.loading` (wartości domyślne), więc ich
        # brak nie jest uszkodzeniem: migracja nie może blokować, ale operator ma dostać ostrzeżenie.
        (self.base / 'config.yml').write_text('upstreams:\n  init:\n    strategy: parallel\n')
        with self.env({'blocky': container('blocky', config_source=self.config_source)}) as state:
            self.assertEqual(state.get('config_error'), None)
            self.assertEqual(state['config_missing_sections'], ['ports', 'blocking.loading'])
            self.assertFalse(any('config.yml' in issue for issue in m.blocking_issues(state)))
            buffer = io.StringIO()
            with patch.object(m.sys, 'stdout', buffer):
                m.report(state, [], [])
            self.assertIn('nie ma sekcji ports, blocking.loading', buffer.getvalue())
        # Kompletna konfiguracja nie ostrzega.
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 4000}\n'
            'blocking: {loading: {strategy: fast}}\n')
        with self.env({'blocky': container('blocky', config_source=self.config_source)}) as state:
            self.assertEqual(state['config_missing_sections'], [])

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

    def test_existing_enabled_pprof_is_hardened(self):
        # Sam brak pola to nie jedyne wejście w domyślnie włączony profiler: `enable: true`
        # zostawione przez operatora też wymaga utwardzenia.
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'pprof: {enable: true}\n'
            'queryLog: {type: mysql}\n')
        with self.env({'blocky': container('blocky', image='ghcr.io/0xerr0r/blocky:v0.38.0',
                                           config_source=self.config_source)}) as state:
            self.assertEqual([step[0] for step in m.plan(state)], ['harden-config'])

    def test_pprof_must_be_a_mapping(self):
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'pprof: true\n'
            'queryLog: {type: mysql}\n')
        with self.env({'blocky': container('blocky', image='ghcr.io/0xerr0r/blocky:v0.38.0',
                                           config_source=self.config_source)}) as state:
            self.assertTrue(any('pprof' in issue for issue in m.blocking_issues(state)))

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

    def test_later_day_without_fraction_sorts_after_earlier_day_with_one(self):
        # Porównanie wszystkich cyfr jako jednej liczby uznałoby dłuższy znacznik za nowszy
        # niezależnie od daty i odzysk wskazałby kontener sprzed miesiąca.
        self.assertLess(m.retired_stamp('blocky-before-20260101T000000000000Z'),
                        m.retired_stamp('blocky-before-20260102T000000Z'))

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

    def test_int_id_column_is_widened_to_bigint(self):
        # Blocky tworzy log_entries.id jako INT AUTO_INCREMENT i nigdy go nie poszerza, a retencja
        # kasuje wiersze bez resetowania licznika: po wyczerpaniu 2^31 zapisy zaczną padać.
        self.hardened()
        containers, volumes = self.with_database()
        with self.env(containers, volumes=volumes, id_types=('int', 'int', 'bigint')) as state:
            self.assertEqual(m.blocking_issues(state), [])
            steps = m.plan(state)
            self.assertEqual([step[0] for step in steps], ['widen-log-entries-id'])
            steps[0][2]()
        self.assertEqual(sum('information_schema' in call for call in self.db_calls), 3)
        self.assertIn('ALTER TABLE log_entries MODIFY id BIGINT NOT NULL AUTO_INCREMENT', self.db_calls[2])

    def test_bigint_id_column_is_not_planned(self):
        self.hardened()
        containers, volumes = self.with_database()
        with self.env(containers, volumes=volumes, id_types=('bigint',)) as state:
            self.assertEqual(m.plan(state), [])

    def test_missing_table_is_not_planned(self):
        # Blocky tworzy log_entries w tle po pierwszym starcie: pusta odpowiedź to nie błąd,
        # a poszerzanie nieistniejącej kolumny byłoby zgadywaniem.
        self.hardened()
        containers, volumes = self.with_database()
        with self.env(containers, volumes=volumes, id_types=('',)) as state:
            self.assertIsNone(state['log_entries_id_type'])
            self.assertEqual(m.plan(state), [])

    def test_unreadable_type_is_not_planned(self):
        # `docker exec` kończy się błędem i krok jest pomijany, nie wykonywany.
        self.hardened()
        containers, volumes = self.with_database()
        with self.env(containers, volumes=volumes) as state:
            self.assertIsNone(state['log_entries_id_type'])
            self.assertEqual(m.plan(state), [])

    def test_stopped_database_is_started_but_not_widened(self):
        # Zatrzymana baza: typu kolumny nie da się odczytać przed startem, więc plan zawiera
        # `start-blocky-db`, ale nie poszerzenie. Po uruchomieniu bazy trzeba powtórzyć migrację.
        self.hardened()
        containers, volumes = self.with_database()
        containers['blocky-db'] = container('blocky-db', running=False, volume='blocky_db_data')
        with self.env(containers, volumes=volumes) as state:
            self.assertIsNone(state['log_entries_id_type'])
            self.assertEqual([step[0] for step in m.plan(state)], ['start-blocky-db'])

    def test_failed_alter_stops_the_migration(self):
        self.hardened()
        containers, volumes = self.with_database()
        with self.env(containers, volumes=volumes, id_types=('int', 'int'), alter=1) as state:
            action = m.plan(state)[0][2]
            with self.assertRaises(ValueError) as caught:
                action()
        self.assertIn('ALTER TABLE', str(caught.exception))

    def test_alter_without_effect_is_reported(self):
        self.hardened()
        containers, volumes = self.with_database()
        with self.env(containers, volumes=volumes, id_types=('int', 'int', 'int')) as state:
            action = m.plan(state)[0][2]
            with self.assertRaises(ValueError) as caught:
                action()
        self.assertIn('BIGINT', str(caught.exception))

    def test_unexpected_column_type_is_refused(self):
        self.hardened()
        containers, volumes = self.with_database()
        with self.env(containers, volumes=volumes, id_types=('int', 'mediumint')) as state:
            action = m.plan(state)[0][2]
            with self.assertRaises(ValueError) as caught:
                action()
        self.assertIn('mediumint', str(caught.exception))

    def test_action_is_idempotent_when_the_column_widened_meanwhile(self):
        # Plan powstał z odczytu w detect(), ale między planem a wykonaniem ktoś poszerzył kolumnę.
        self.hardened()
        containers, volumes = self.with_database()
        with self.env(containers, volumes=volumes, id_types=('int', 'bigint')) as state:
            m.plan(state)[0][2]()
        self.assertFalse(any('ALTER TABLE' in call for call in self.db_calls))

    def test_widening_is_planned_after_the_configuration_hardening(self):
        # Najpierw Blocky musi być uruchomiony i zdrowy: przebudowa tabeli blokuje zapisy.
        containers, volumes = self.with_database()
        with self.env(containers, volumes=volumes, id_types=('int',)) as state:
            self.assertEqual([step[0] for step in m.plan(state)],
                             ['harden-config', 'widen-log-entries-id'])

    def run_main(self, argv, lock=None, containers=None, endpoint='unix:///var/run/docker.sock',
                 root=True, docker_ok=True):
        recorded = []
        stub_update = types.SimpleNamespace(
            check_clock=lambda read_only, ensure_deps=False: recorded.append(
                ('clock', read_only, ensure_deps)),
            ready=lambda name: recorded.append(('ready', name)))
        stub_retention = types.SimpleNamespace(
            acquire_lock=lambda: (recorded.append(('lock', 'acquired')) or lock),
            stamp_key=retention.stamp_key)
        modules = {'configure': configure, 'update': stub_update, 'retention': stub_retention}
        containers = containers or {'blocky': container('blocky', config_source=self.config_source)}

        def fake_run(*args):
            if args[:2] == ('volume', 'inspect'):
                return (0 if args[2] in ('blocky_cache',) else 1, '')
            if args[:2] == ('ps', '-a'):
                if not docker_ok:
                    # Demon nie odpowiada: to nie jest „brak kontenerów”.
                    return (1, '')
                # Odzyskany kontener znika z listy zachowanych kontenerów.
                return (0, '\n'.join(name for name in containers if '-before-' in name))
            if args[:2] == ('context', 'show'):
                return (0, 'default\n')
            if args[:2] == ('context', 'inspect'):
                return (0, endpoint + '\n')
            return (1, '')

        self.recorded = recorded
        # `migrate --apply` rejestruje obsluge sygnalow: stan globalny Pythona nie moze
        # wyciec do nastepnych testow.
        handlers = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP),
                    signal.getsignal(signal.SIGINT))
        try:
            with patch.object(m, 'BASE', self.base), patch.object(m, 'MONITORING', self.monitoring), \
                    patch.object(m, 'container_state', side_effect=lambda name: containers.get(name)), \
                    patch.object(m, 'run', side_effect=fake_run), \
                    patch.object(m, 'load', side_effect=lambda name: modules[name]), \
                    patch.object(m.os, 'geteuid', return_value=0 if root else 501), \
                    patch.object(m.sys, 'argv', list(argv)):
                result = m.main()
        finally:
            signal.signal(signal.SIGTERM, handlers[0])
            signal.signal(signal.SIGHUP, handlers[1])
            signal.signal(signal.SIGINT, handlers[2])
        return result, recorded

    def test_preview_reports_the_plan_without_touching_the_host(self):
        result, recorded = self.run_main(('migrate.py',))
        self.assertEqual(result, 0)
        # Tryb podglądu nie może włączać usług NTP ani instalować pakietów.
        self.assertEqual(recorded, [('clock', True, False)])

    def test_apply_takes_the_lock_before_reading_the_state(self):
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'queryLog: {type: mysql}\n')
        lock = types.SimpleNamespace(close=lambda: None)
        result, recorded = self.run_main(('migrate.py', '--apply'), lock=lock)
        self.assertEqual(result, 0)
        # Blokada przed kontrolą zegara i odczytem stanu: inny proces nie może wymienić
        # kontenerów między detect() a wykonaniem planu. `--apply` doinstalowuje pakiety zegara
        # (dbus, systemd-timesyncd) — już pod blokadą.
        self.assertEqual(recorded[0], ('lock', 'acquired'))
        self.assertEqual(recorded[1], ('clock', False, True))

    def test_apply_refuses_when_another_update_holds_the_lock(self):
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'queryLog: {type: mysql}\n')
        with self.assertRaises(ValueError) as caught:
            self.run_main(('migrate.py', '--apply'), lock=None)
        self.assertIn('Inna aktualizacja', str(caught.exception))

    def test_dead_docker_daemon_is_reported_in_the_preview(self):
        # Demon nie odpowiada: to nie jest „brak kontenerów i wolumenów”, lecz stan
        # nieznany. Podgląd musi pokazać blokadę i zakończyć się kodem 1.
        buffer = io.StringIO()
        with patch.object(m.sys, 'stdout', buffer):
            result, recorded = self.run_main(('migrate.py',), docker_ok=False)
        self.assertEqual(result, 1)
        printed = buffer.getvalue()
        self.assertIn('Blokady', printed)
        self.assertIn('demona Dockera', printed)

    def test_dead_docker_daemon_refuses_the_migration(self):
        # Bez działającego demona nie da się odczytać stanu kontenerów: migracja odmawia.
        with self.assertRaises(ValueError) as caught:
            self.run_main(('migrate.py', '--apply'),
                          lock=types.SimpleNamespace(close=lambda: None), docker_ok=False)
        self.assertIn('nieznany stan', str(caught.exception))

    def test_readiness_failure_after_recovery_rolls_back_name_and_restart_policy(self):
        # Kontener, który wstał, ale nie osiągnął gotowości, wraca do stanu sprzed kroku:
        # inaczej zostałby pod nazwą kanoniczną z --restart=unless-stopped i bez powrotu.
        name = 'blocky-db-before-20260101T000000000000Z'
        with self.env({name: self.retired_db(name)}, volumes=('blocky_db_data',), retired=(name,),
                      ready_failure=True):
            calls = []

            def fake_run(command, **kwargs):
                calls.append(command)
                return types.SimpleNamespace(returncode=0)

            with patch.object(m.subprocess, 'run', side_effect=fake_run):
                with self.assertRaises(RuntimeError):
                    m._recover(name, 'blocky-db')()
            self.assertIn(['docker', 'update', '--restart=no', 'blocky-db'], calls)
            self.assertIn(['docker', 'rename', 'blocky-db', name], calls)
            # Kontener zostaje zatrzymany: następny odzysk musi móc go uruchomić od nowa.
            self.assertIn(['docker', 'stop', 'blocky-db'], calls)

    def test_start_step_returns_an_unready_container_to_the_stopped_state(self):
        with self.env({'blocky': container('blocky', config_source=self.config_source)},
                      ready_failure=True):
            calls = []

            def fake_run(command, **kwargs):
                calls.append(command)
                return types.SimpleNamespace(returncode=0)

            with patch.object(m.subprocess, 'run', side_effect=fake_run):
                with self.assertRaises(RuntimeError):
                    m._start('blocky-db')()
            self.assertIn(['docker', 'update', '--restart=no', 'blocky-db'], calls)
            self.assertIn(['docker', 'stop', 'blocky-db'], calls)

    def test_apply_as_non_root_is_refused_before_the_lock(self):
        with self.assertRaises(ValueError) as caught:
            self.run_main(('migrate.py', '--apply'), lock=None, root=False)
        self.assertIn('Uruchom jako root', str(caught.exception))
        # Blokady nie bierzemy: komunikat o braku uprawnień musi być czytelny,
        # a nie mylić operatora inną aktualizacją.
        self.assertEqual(self.recorded, [])

    def test_recovered_blocky_version_drives_the_pprof_step(self):
        # Wersja odzyskanego Blocky jest w pierwszym planie nieznana: dopiero po odzysku
        # planujemy utwardzenie pprof dla obrazu, który naprawdę pracuje.
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 127.0.0.1:4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'queryLog: {type: mysql}\n')
        retired = 'blocky-before-20260101T000000000000Z'
        recovered = container('blocky', image='ghcr.io/0xerr0r/blocky:v0.38.0',
                             config_source=self.config_source)
        containers = {retired: recovered}

        def fake_run(command, **kwargs):
            if command[:2] == ['docker', 'rename']:
                # Odzyskany kontener nosi już nazwę kanoniczną.
                containers[command[3]] = containers.pop(command[2])
            return types.SimpleNamespace(returncode=0)

        with patch.object(m.subprocess, 'run', side_effect=fake_run), \
                patch.object(m, 'db_password_works', return_value=True), \
                patch.object(m.sys, 'stdout', io.StringIO()) as output:
            self.run_main(('migrate.py', '--apply'),
                          lock=types.SimpleNamespace(close=lambda: None), containers=containers)
        printed = output.getvalue()
        self.assertIn('== recover-blocky:', printed)
        self.assertIn('== harden-config:', printed)
        # Utwardzenie pprof planujemy dopiero po odzysku: wcześniej wersja była nieznana.
        self.assertLess(printed.index('== recover-blocky:'), printed.index('== harden-config:'))

    def test_read_only_cache_mount_blocks_migration(self):
        blocky = container('blocky', config_source=self.config_source,
                           mounts=[{'Source': self.config_source, 'Destination': '/app/config.yml'},
                                   {'Name': 'blocky_cache', 'Destination': '/app/cache',
                                    'RW': False}])
        with self.env({'blocky': blocky}, volumes=('blocky_cache',)) as state:
            self.assertTrue(any('tylko do odczytu' in issue for issue in m.blocking_issues(state)))

    def test_prefix_only_image_repository_is_refused(self):
        # Wspólny prefiks repozytorium to nie to samo co znane repozytorium.
        blocky = container('blocky', image='ghcr.io/0xerr0r/blocky-malicious:v1.0.0',
                           config_source=self.config_source)
        with self.env({'blocky': blocky}, volumes=('blocky_cache',)) as state:
            self.assertTrue(any('nieoczekiwany obraz' in issue for issue in m.blocking_issues(state)))



    # --- T16: naprawa uprawnien przed startem kontenerow -----------------------------

    def test_prepare_steps_are_separated_from_the_recovery_steps(self):
        steps = [('harden-permissions', 'zamknij katalog', None),
                 ('normalize-config-mode', 'ustaw tryb', None),
                 ('harden-owner', 'przekaz wlasnosc', None),
                 ('start-blocky-db', 'uruchom', None),
                 ('recover-blocky', 'odzyskaj', None),
                 ('harden-config', 'utwardz', None)]
        prepared = [step[0] for step in m.prepare_steps(steps)]
        recovery = [step[0] for step in m.recovery_steps(steps)]
        self.assertEqual(prepared, ['harden-permissions', 'normalize-config-mode', 'harden-owner'])
        self.assertEqual(recovery, ['start-blocky-db', 'recover-blocky'])
        # Zbiory musza byc rozlacne: przygotowanie i odzysk wykluczaja sie,
        # bo naprawa uprawnien ma wybiec przed startem kontenerow.
        self.assertEqual(set(prepared) & set(recovery), set())

    def test_permission_fix_runs_before_the_recovery(self):
        # UID 100 w kontenerze nie odczyta config.yml o trybie 0600: kontener wstanie,
        # ale nie osiagnie gotowosci, a naprawa uprawnien zaplanowana dopiero po odzysku
        # nigdy by nie doszla do skutku.
        (self.base / 'config.yml').chmod(0o600)
        retired = 'blocky-before-20260101T000000000000Z'
        recovered = container('blocky', image='ghcr.io/0xerr0r/blocky:v0.38.0',
                             config_source=self.config_source)
        containers = {retired: recovered}

        def fake_run(command, **kwargs):
            if command[:2] == ['docker', 'rename']:
                containers[command[3]] = containers.pop(command[2])
            return types.SimpleNamespace(returncode=0)

        with patch.object(m.subprocess, 'run', side_effect=fake_run), \
                patch.object(m, 'db_password_works', return_value=True), \
                patch.object(m.os, 'chown'), \
                patch.object(m.sys, 'stdout', io.StringIO()) as output, \
                patch.object(m.sys, 'stderr', io.StringIO()):
            self.run_main(('migrate.py', '--apply'),
                          lock=types.SimpleNamespace(close=lambda: None), containers=containers)
        printed = output.getvalue()
        self.assertIn('== normalize-config-mode:', printed)
        self.assertIn('== recover-blocky:', printed)
        self.assertLess(printed.index('== normalize-config-mode:'),
                        printed.index('== recover-blocky:'))

    # --- T17: polityka restartu kontenera nie moze zginac -----------------------------

    def test_restart_policy_is_read_from_the_container(self):
        self.assertEqual(m.restart_policy({'HostConfig': {'RestartPolicy': {'Name': 'always'}}}),
                         'always')
        self.assertEqual(m.restart_policy({'HostConfig': {'RestartPolicy': {
            'Name': 'on-failure', 'MaximumRetryCount': 3}}}), 'on-failure:3')
        # Kontener bez zapisanej polityki (albo archiwalny z --restart=no) to `no`.
        self.assertEqual(m.restart_policy({'HostConfig': {'NetworkMode': 'host'}}), 'no')
        self.assertEqual(m.restart_policy({}), 'no')

    def test_start_step_keeps_the_operator_restart_policy(self):
        recorded = []

        def fake_run(command, **kwargs):
            recorded.append(tuple(command))
            return types.SimpleNamespace(returncode=0)

        with self.env({'blocky': container('blocky', config_source=self.config_source)}):
            with patch.object(m.subprocess, 'run', side_effect=fake_run):
                m._start('blocky-db', 'always')()
        self.assertIn(('docker', 'update', '--restart=always', 'blocky-db'), recorded)
        # Krok podnosi tylko `no` do `unless-stopped`; polityka operatora zostaje.
        self.assertFalse(any('--restart=unless-stopped' in ' '.join(call) for call in recorded))

    def test_start_step_restores_the_operator_policy_after_a_failure(self):
        recorded = []

        def fake_run(command, **kwargs):
            recorded.append(tuple(command))
            return types.SimpleNamespace(returncode=0)

        with self.env({'blocky': container('blocky', config_source=self.config_source)},
                      ready_failure=True):
            with patch.object(m.subprocess, 'run', side_effect=fake_run):
                with self.assertRaises(RuntimeError):
                    m._start('blocky-db', 'always')()
        # Kontener, ktory nie osiagnal gotowosci, wraca ze swoja polityka restartu.
        self.assertIn(('docker', 'update', '--restart=always', 'blocky-db'), recorded)
        self.assertNotIn(('docker', 'update', '--restart=no', 'blocky-db'), recorded)
        self.assertIn(('docker', 'stop', 'blocky-db'), recorded)

    def test_plan_keeps_the_restart_policy_of_a_stopped_container(self):
        stopped = container('blocky-db', running=False, volume='blocky_db_data',
                            restart={'Name': 'on-failure', 'MaximumRetryCount': 3})
        recorded = []

        def fake_run(command, **kwargs):
            recorded.append(tuple(command))
            return types.SimpleNamespace(returncode=0)

        with self.env({'blocky': container('blocky', config_source=self.config_source),
                       'blocky-db': stopped}, volumes=('blocky_cache', 'blocky_db_data')) as state:
            action = next(step[2] for step in m.plan(state) if step[0] == 'start-blocky-db')
            with patch.object(m.subprocess, 'run', side_effect=fake_run):
                action()
        self.assertIn(('docker', 'update', '--restart=on-failure:3', 'blocky-db'), recorded)

    def test_recovery_keeps_the_operator_restart_policy(self):
        name = 'blocky-db-before-20260101T000000000000Z'
        retired = self.retired_db(name)
        retired['HostConfig']['RestartPolicy'] = {'Name': 'always'}
        recorded = []

        def fake_run(command, **kwargs):
            recorded.append(tuple(command))
            return types.SimpleNamespace(returncode=0)

        with self.env({name: retired}, volumes=('blocky_db_data',), retired=(name,)):
            with patch.object(m.subprocess, 'run', side_effect=fake_run):
                m._recover(name, 'blocky-db')()
        self.assertIn(('docker', 'update', '--restart=always', 'blocky-db'), recorded)
        self.assertFalse(any('--restart=unless-stopped' in ' '.join(call) for call in recorded))

    def test_recovery_restores_the_operator_policy_after_a_failure(self):
        name = 'blocky-db-before-20260101T000000000000Z'
        retired = self.retired_db(name)
        retired['HostConfig']['RestartPolicy'] = {'Name': 'always'}
        recorded = []

        def fake_run(command, **kwargs):
            recorded.append(tuple(command))
            if command[:2] == ['docker', 'start']:
                raise subprocess.CalledProcessError(1, command)
            return types.SimpleNamespace(returncode=0)

        with self.env({name: retired}, volumes=('blocky_db_data',), retired=(name,)):
            with patch.object(m.subprocess, 'run', side_effect=fake_run):
                with self.assertRaises(subprocess.CalledProcessError):
                    m._recover(name, 'blocky-db')()
        # Polityka restartu wraca wlasna: archiwalny kontener z `unless-stopped`
        # wstalby sam po restarcie hosta.
        self.assertIn(('docker', 'update', '--restart=always', 'blocky-db'), recorded)
        self.assertNotIn(('docker', 'update', '--restart=no', 'blocky-db'), recorded)
        self.assertIn(('docker', 'rename', 'blocky-db', name), recorded)

    # --- T18: przerwanie sygnalem nie zostawia kontenera bez powrotu ------------------

    def test_signal_handlers_turn_sigterm_and_sighup_into_an_exception(self):
        previous = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP),
                    signal.getsignal(signal.SIGINT))
        self.addCleanup(signal.signal, signal.SIGTERM, previous[0])
        self.addCleanup(signal.signal, signal.SIGHUP, previous[1])
        self.addCleanup(signal.signal, signal.SIGINT, previous[2])
        m.install_signal_handlers()
        self.assertIs(signal.getsignal(signal.SIGTERM), m._interrupt)
        self.assertIs(signal.getsignal(signal.SIGHUP), m._interrupt)
        # Wyjatek musi wejsc w sciezki `except BaseException`, a nie `except Exception`.
        self.assertTrue(issubclass(m.MigrationInterrupted, BaseException))
        self.assertFalse(issubclass(m.MigrationInterrupted, Exception))
        with self.assertRaises(m.MigrationInterrupted):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    def test_sigint_is_handled_like_the_other_signals(self):
        # Ctrl+C musi wejsc w te sama droge wycofania co SIGTERM i SIGHUP: inaczej
        # przerwanie koncilo sie tracebackiem, a stan zostawal w polowce.
        previous = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP),
                    signal.getsignal(signal.SIGINT))
        self.addCleanup(signal.signal, signal.SIGTERM, previous[0])
        self.addCleanup(signal.signal, signal.SIGHUP, previous[1])
        self.addCleanup(signal.signal, signal.SIGINT, previous[2])
        m.install_signal_handlers()
        self.assertIs(signal.getsignal(signal.SIGINT), m._interrupt)
        with self.assertRaises(m.MigrationInterrupted):
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)

    def test_ctrl_c_during_a_step_rolls_the_state_back(self):
        # Przerwanie klawiszem w trakcie startu odzyskiwanego kontenera cofa krok:
        # kontener wraca pod poprzednia nazwa i zostaje zatrzymany.
        name = 'blocky-db-before-20260101T000000000000Z'
        calls = []

        def fake_run(command, **kwargs):
            calls.append(tuple(command))
            if command[:2] == ['docker', 'start']:
                raise KeyboardInterrupt()
            return types.SimpleNamespace(returncode=0)

        with self.env({name: self.retired_db(name)}, volumes=('blocky_db_data',), retired=(name,)):
            with patch.object(m.subprocess, 'run', side_effect=fake_run):
                with self.assertRaises(KeyboardInterrupt):
                    m._recover(name, 'blocky-db')()
        self.assertIn(('docker', 'stop', 'blocky-db'), calls)
        self.assertIn(('docker', 'rename', 'blocky-db', name), calls)

    def test_ctrl_c_is_reported_without_a_traceback(self):
        # Przerwanie klawiszem konczy sie czystym komunikatem i kodem wyjscia, nie tracebackiem.
        with patch.object(m, 'main', side_effect=KeyboardInterrupt), \
                patch.object(m.sys, 'stderr', io.StringIO()) as errors:
            self.assertEqual(m.cli(), 1)
        printed = errors.getvalue()
        self.assertIn('Migracja przerwana', printed)
        self.assertNotIn('Traceback', printed)

    def test_interrupted_recovery_leaves_no_container_under_the_canonical_name(self):
        # Sygnal w trakcie startu odzyskiwanego kontenera nie moze zostawic go pod
        # nazwa kanoniczna z --restart=unless-stopped: taki kontener wstalby sam po
        # restarcie hosta, zanim operator rozstrzygnie, co zrobic z odzyskiem.
        previous = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP),
                    signal.getsignal(signal.SIGINT))
        self.addCleanup(signal.signal, signal.SIGTERM, previous[0])
        self.addCleanup(signal.signal, signal.SIGHUP, previous[1])
        self.addCleanup(signal.signal, signal.SIGINT, previous[2])
        m.install_signal_handlers()
        name = 'blocky-db-before-20260101T000000000000Z'
        recorded = []

        def fake_run(command, **kwargs):
            recorded.append(tuple(command))
            if command[:2] == ['docker', 'start']:
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            return types.SimpleNamespace(returncode=0)

        with self.env({name: self.retired_db(name)}, volumes=('blocky_db_data',), retired=(name,)):
            with patch.object(m.subprocess, 'run', side_effect=fake_run):
                with self.assertRaises(m.MigrationInterrupted):
                    m._recover(name, 'blocky-db')()
        # Powrot nazwy i zatrzymanie kontenera musza nastapic po przerwaniu.
        self.assertIn(('docker', 'stop', 'blocky-db'), recorded)
        self.assertLess(recorded.index(('docker', 'start', 'blocky-db')),
                        recorded.index(('docker', 'rename', 'blocky-db', name)))
        # Polityka wraca do wlasnej, wiec kontener nie zostaje z `unless-stopped`.
        updates = [call for call in recorded if call[:2] == ('docker', 'update')]
        self.assertEqual(updates[-1], ('docker', 'update', '--restart=no', 'blocky-db'))

    def test_apply_installs_the_signal_handlers(self):
        (self.base / 'config.yml').write_text(
            'ports: {dns: 53, http: 4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'queryLog: {type: mysql}\n')
        installed = []
        original = m.install_signal_handlers

        def recording_install():
            original()
            installed.append((signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)))

        with patch.object(m, 'install_signal_handlers', side_effect=recording_install), \
                patch.object(m.os, 'chown'), \
                patch.object(m.sys, 'stdout', io.StringIO()), \
                patch.object(m.sys, 'stderr', io.StringIO()):
            self.run_main(('migrate.py', '--apply'), lock=types.SimpleNamespace(close=lambda: None))
        # SIGTERM i SIGHUP musza przerywac migracje i uruchamiac wycofanie.
        self.assertEqual(installed, [(m._interrupt, m._interrupt)])

    def test_preview_does_not_install_the_signal_handlers(self):
        installed = []

        def recording_install():
            installed.append(True)

        with patch.object(m, 'install_signal_handlers', side_effect=recording_install), \
                patch.object(m.os, 'chown'), \
                patch.object(m.sys, 'stdout', io.StringIO()), \
                patch.object(m.sys, 'stderr', io.StringIO()):
            self.run_main(('migrate.py',))
        # Podglad niczego nie zmienia, wiec nie przechwytuje sygnalow.
        self.assertEqual(installed, [])

    # --- T19: zapis konfiguracji pod oslona wycofania -------------------------------

    def test_harden_keeps_the_previous_configuration_when_the_mode_change_fails(self):
        # Bledny tryb pliku musi cofnac tresc do poprzedniej: inaczej zostawialby nowa
        # konfiguracje bez mozliwosci powrotu.
        original = (self.base / 'config.yml').read_text()
        blocky = container('blocky', image='ghcr.io/0xerr0r/blocky:v0.38.0',
                           config_source=self.config_source)
        real_chmod = configure.os.chmod

        def failing_chmod(target, mode):
            if Path(target) == self.base / 'config.yml':
                raise PermissionError('brak uprawnien')
            return real_chmod(target, mode)

        with self.env({'blocky': blocky}, volumes=('blocky_cache',)) as state:
            action = next(step[2] for step in m.plan(state) if step[0] == 'harden-config')
            with patch.object(configure.os, 'chmod', side_effect=failing_chmod), \
                    patch.object(m.sys, 'stderr', io.StringIO()):
                with self.assertRaises(PermissionError):
                    action()
        self.assertEqual((self.base / 'config.yml').read_text(), original)
        self.assertEqual(list(self.base.glob('config.yml.backup-*')), [])

    # --- T30: wlasciciel plikow z haslem bazy musi byc rootem ------------------------

    def test_owner_mismatch_is_reported_in_the_preview(self):
        with patch.object(m, 'owner_of', return_value=(1234, 1234)):
            with self.env({'blocky': container('blocky', config_source=self.config_source)},
                          volumes=('blocky_cache',)) as state:
                with patch.object(m.sys, 'stdout', io.StringIO()) as output:
                    m.report(state, m.plan(state), m.blocking_issues(state))
        printed = output.getvalue()
        self.assertIn('uid 1234', printed)
        self.assertIn('powinno do roota', printed)

    def test_foreign_owner_is_handover_to_root(self):
        with patch.object(m, 'owner_of', return_value=(1234, 1234)), \
                patch.object(m.os, 'geteuid', return_value=0):
            with self.env({'blocky': container('blocky', config_source=self.config_source)},
                          volumes=('blocky_cache',)) as state:
                steps = m.plan(state)
                self.assertIn('harden-owner', [step[0] for step in steps])
                chowns = []

                def fake_chown(path, uid, gid):
                    chowns.append((Path(path), uid, gid))

                with patch.object(m.os, 'chown', side_effect=fake_chown):
                    next(step[2] for step in steps if step[0] == 'harden-owner')()
        # Plik env z haslem bazy tez niesie sekret: jego wlasciciel musi byc root.
        self.assertEqual(chowns, [(self.base, 0, 0), (self.base / 'config.yml', 0, 0),
                                  (self.monitoring / 'mariadb.env', 0, 0)])

    def test_foreign_owner_of_the_password_file_is_handover_to_root(self):
        # Plik env z haslem bazy musi miec wlasciciela roota: inny uzytkownik hosta
        # podmienilby plik albo odczytal sekret. Sama kontrola katalogu i config.yml
        # tego sekretu nie pilnowala.
        owners = {str(self.base): (0, 0), str(self.base / 'config.yml'): (0, 0),
                  str(self.monitoring / 'mariadb.env'): (1234, 1234)}

        def fake_owner_of(path):
            return owners.get(str(path))

        with patch.object(m, 'owner_of', side_effect=fake_owner_of), \
                patch.object(m.os, 'geteuid', return_value=0):
            with self.env({'blocky': container('blocky', config_source=self.config_source)},
                          volumes=('blocky_cache',)) as state:
                steps = m.plan(state)
                self.assertIn('harden-owner', [step[0] for step in steps])
                chowns = []

                def fake_chown(path, uid, gid):
                    chowns.append((Path(path), uid, gid))

                with patch.object(m.os, 'chown', side_effect=fake_chown):
                    next(step[2] for step in steps if step[0] == 'harden-owner')()
        self.assertEqual(chowns, [(self.monitoring / 'mariadb.env', 0, 0)])

    def test_missing_password_file_is_not_handover_to_root(self):
        # Pliku, ktorego nie ma, nie ma czego przekazywac: krok nie moze dotyczyc
        # pliku env, ktorego nie ma na dysku.
        with patch.object(m, 'owner_of', return_value=(1234, 1234)), \
                patch.object(m.os, 'geteuid', return_value=0):
            with self.env({'blocky': container('blocky', config_source=self.config_source)},
                          volumes=('blocky_cache',)) as state:
                steps = m.plan(state)
                chowns = []

                def fake_chown(path, uid, gid):
                    chowns.append((Path(path), uid, gid))

                with patch.object(m.os, 'chown', side_effect=fake_chown):
                    next(step[2] for step in steps if step[0] == 'harden-owner')()
        self.assertFalse((self.monitoring / 'grafana.env').exists())
        self.assertNotIn(self.monitoring / 'grafana.env', chowns)

    def test_owner_handover_needs_root(self):
        with self.env({'blocky': container('blocky', config_source=self.config_source)},
                      volumes=('blocky_cache',)) as state:
            with patch.object(m.os, 'geteuid', return_value=501):
                self.assertNotIn('harden-owner', [step[0] for step in m.plan(state)])

    def test_owner_handover_reports_a_failure_without_aborting(self):
        with patch.object(m, 'owner_of', return_value=(1234, 1234)), \
                patch.object(m.os, 'geteuid', return_value=0):
            with self.env({'blocky': container('blocky', config_source=self.config_source)},
                          volumes=('blocky_cache',)) as state:
                action = next(step[2] for step in m.plan(state) if step[0] == 'harden-owner')
                with patch.object(m.os, 'chown', side_effect=PermissionError('brak uprawnien')), \
                        patch.object(m.sys, 'stderr', io.StringIO()) as errors:
                    action()
        # Brak mozliwosci przekazania wlasnosci nie moze przerwac migracji.
        self.assertIn('nie udalo sie przekazac wlasnosci', errors.getvalue())

    # --- T38: katalog ze zrzutem bazy zamkniety dla innych uzytkownikow --------------

    def test_backup_root_is_closed_even_when_it_already_exists(self):
        self.hardened()
        containers, volumes = self.with_database()
        backups = self.base / 'backups'
        backups.mkdir(mode=0o755)
        backups.chmod(0o755)
        with self.env(containers, volumes=volumes, id_types=('int', 'int', 'bigint')) as state:
            m.plan(state)[0][2]()
        self.assertEqual(backups.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.dumps[0].parent.stat().st_mode & 0o777, 0o700)

    def test_dump_directory_is_closed_even_under_a_restrictive_umask(self):
        # `mkdir(mode=0o700)` podlega umaskowi procesu: przy umask 0400 katalog powstalby
        # bez prawa odczytu dla wlasciciela. Tryb ustawiamy wiec jawnie.
        self.hardened()
        containers, volumes = self.with_database()
        previous = os.umask(0o400)
        self.addCleanup(os.umask, previous)
        with self.env(containers, volumes=volumes, id_types=('int', 'int', 'bigint')) as state:
            m.plan(state)[0][2]()
        self.assertEqual((self.base / 'backups').stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.dumps[0].parent.stat().st_mode & 0o777, 0o700)

    # --- #13: przerwany zapis config.yml nie moze zostawic pliku pustego -------------

    def test_broken_config_is_restored_before_the_plan(self):
        # Zapis config.yml idzie w miejscu (kontener montuje plik po inode): smierc
        # procesu w trakcie zapisu zostawia plik pusty albo uciety, a Blocky wtedy
        # nie wstaje. Najnowsza kopia `config.yml.backup-*` to ostatnia znana dobra tresc.
        (self.base / 'config.yml').write_text('')
        (self.base / 'config.yml.backup-20260101T000000000000Z').write_text(
            'ports: {dns: 53, http: 127.0.0.1:4000}\n'
            'blocking: {loading: {strategy: fast}}\n'
            'pprof: {enable: false}\n'
            'queryLog: {type: mysql}\n')
        lock = types.SimpleNamespace(close=lambda: None)
        with patch.object(m.sys, 'stderr', io.StringIO()) as errors:
            result, _ = self.run_main(('migrate.py', '--apply'), lock=lock)
        self.assertEqual(result, 0)
        self.assertIn('strategy: fast', (self.base / 'config.yml').read_text())
        self.assertIn('przywrócono', errors.getvalue())

    def test_preview_reports_a_broken_config_without_restoring_it(self):
        # Podglad nie zmienia hosta: raportuje problem, ale nie przywraca pliku.
        (self.base / 'config.yml').write_text('')
        (self.base / 'config.yml.backup-20260101T000000000000Z').write_text(
            'ports: {dns: 53, http: 4000}\n')
        with patch.object(m.sys, 'stderr', io.StringIO()) as errors:
            result, _ = self.run_main(('migrate.py',))
        self.assertEqual(result, 1)
        self.assertEqual((self.base / 'config.yml').read_text(), '')
        self.assertIn('pusty', errors.getvalue())

    def test_apply_refuses_a_broken_config_without_a_backup(self):
        # Bez kopii nie ma skad wrócić: migracja odmawia, zamiast pisać po pustym pliku.
        (self.base / 'config.yml').write_text('ports: {dns: 53, http: 4000\n')
        lock = types.SimpleNamespace(close=lambda: None)
        with self.assertRaises(ValueError) as caught:
            self.run_main(('migrate.py', '--apply'), lock=lock)
        self.assertIn('brak kopii', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
