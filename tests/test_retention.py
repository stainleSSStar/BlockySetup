import contextlib
import fcntl
import importlib.util
import io
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('retention', Path(__file__).parents[1] / 'scripts/retention.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


class RetentionTests(unittest.TestCase):
    def test_keeps_only_newest_timestamped_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for stamp in ('20260101T000000000000Z', '20260102T000000000000Z', '20260103T000000000000Z'):
                (root / stamp).mkdir()
            (root / 'not-a-backup').mkdir()
            removed = r.prune_directories(root, 2)
            self.assertEqual(removed, [str(root / '20260101T000000000000Z')])
            self.assertTrue((root / '20260103T000000000000Z').exists())
            self.assertTrue((root / '20260102T000000000000Z').exists())
            self.assertTrue((root / 'not-a-backup').exists())

    def test_dry_run_reports_without_deleting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '20260101T000000000000Z').mkdir()
            (root / '20260102T000000000000Z').mkdir()
            removed = r.prune_directories(root, 1, dry_run=True)
            self.assertEqual(len(removed), 1)
            self.assertTrue((root / '20260101T000000000000Z').exists())

    def test_mixed_stamp_widths_sort_chronologically(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for stamp in ('20260101T000000Z', '20260101T000000123456Z', '20260102T000000000000Z'):
                (root / stamp).mkdir()
            removed = r.prune_directories(root, 1)
            self.assertEqual(removed, [str(root / '20260101T000000123456Z'),
                                       str(root / '20260101T000000Z')])
            self.assertTrue((root / '20260102T000000000000Z').exists())

    def test_later_day_without_fraction_beats_earlier_day_with_one(self):
        # Porównanie wszystkich cyfr jako jednej liczby uznałoby dłuższy znacznik za nowszy
        # niezależnie od daty: sprzątanie skasowałoby kopię z 2 stycznia, zostawiając 1 stycznia.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for stamp in ('20260101T000000000000Z', '20260102T000000Z'):
                (root / stamp).mkdir()
            removed = r.prune_directories(root, 1)
            self.assertEqual(removed, [str(root / '20260101T000000000000Z')])
            self.assertTrue((root / '20260102T000000Z').exists())

    def test_stamp_key_orders_mixed_widths_by_instant(self):
        self.assertLess(r.stamp_key('20260101T000000000000Z'), r.stamp_key('20260102T000000Z'))
        self.assertLess(r.stamp_key('20260101T000000Z'), r.stamp_key('20260101T000000123456Z'))
        self.assertEqual(r.stamp_key('20260101T000000Z'), r.stamp_key('20260101T000000000000Z'))
        self.assertEqual(r.stamp_key('20260101T000000123456'), r.stamp_key('20260101T000000123456Z'))

    def test_cleanup_lock_is_shared_with_the_updater(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'lock'
            holder = open(path, 'w')
            fcntl.flock(holder, fcntl.LOCK_EX)
            self.assertIsNone(r.acquire_lock(str(path)))
            holder.close()
            handle = r.acquire_lock(str(path))
            self.assertIsNotNone(handle)
            handle.close()

    def test_lock_is_held_for_the_whole_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'lock')
            original = r.acquire_lock
            held = []

            def fake_prune(root, keep, dry_run=False):
                # Druga sesja nie może zdobyć blokady w trakcie sprzątania.
                probe = open(path, 'w')
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except OSError:
                    held.append(True)
                finally:
                    probe.close()
                return []

            argv = ['retention.py', '--backups', tmp, '--keep-backups', '1']
            with patch.object(r, 'acquire_lock', lambda: original(path)), \
                    patch.object(r, 'prune_directories', fake_prune), \
                    patch.object(r.sys, 'argv', argv), \
                    contextlib.redirect_stdout(io.StringIO()):
                r.main()
            self.assertEqual(held, [True])
            handle = original(path)
            self.assertIsNotNone(handle)
            handle.close()

    def test_cleanup_is_skipped_while_the_updater_holds_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'lock')
            original = r.acquire_lock
            holder = open(path, 'w')
            fcntl.flock(holder, fcntl.LOCK_EX)
            calls = []

            def fake_prune(*args, **kwargs):
                calls.append(args)
                return []

            argv = ['retention.py', '--backups', tmp]
            with patch.object(r, 'acquire_lock', lambda: original(path)), \
                    patch.object(r, 'prune_directories', fake_prune), \
                    patch.object(r.sys, 'argv', argv), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(r.main(), 1)
            holder.close()
            self.assertEqual(calls, [])

    def test_missing_directory_is_not_an_error(self):
        self.assertEqual(r.prune_directories('/nonexistent/blocky-backups', 5), [])

    def test_containers_pruned_per_service_and_never_running_ones(self):
        listing = '\n'.join([
            'blocky-before-20260101T000000000000Z\texited',
            'blocky-before-20260102T000000000000Z\texited',
            'blocky-before-20260103T000000000000Z\trunning',
            'blocky-db-before-20260101T000000000000Z\texited',
            'unrelated\texited',
        ])
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if args[:2] == ['docker', 'ps']:
                return types.SimpleNamespace(stdout=listing)
            return types.SimpleNamespace(stdout='')

        with patch.object(r.subprocess, 'run', side_effect=fake_run):
            removed = r.prune_containers(1)
        self.assertEqual(removed, ['blocky-before-20260101T000000000000Z'])
        self.assertIn(['docker', 'rm', 'blocky-before-20260101T000000000000Z'], calls)

    def test_containers_keep_the_later_date_over_the_longer_stamp(self):
        listing = '\n'.join([
            'blocky-before-20260101T000000000000Z\texited',
            'blocky-before-20260102T000000Z\texited',
        ])

        def fake_run(args, **kwargs):
            if args[:2] == ['docker', 'ps']:
                return types.SimpleNamespace(stdout=listing)
            return types.SimpleNamespace(stdout='')

        with patch.object(r.subprocess, 'run', side_effect=fake_run):
            removed = r.prune_containers(1)
        self.assertEqual(removed, ['blocky-before-20260101T000000000000Z'])


    def test_prune_named_keeps_newest_config_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for stamp in ('20260101T000000Z', '20260102T000000Z', '20260103T000000Z'):
                (root / f'config.yml.backup-{stamp}').write_text('x')
            (root / 'config.yml').write_text('keep me')
            (root / 'config.yml.pre-restore-20260101T000000Z').write_text('keep me too')
            removed = r.prune_named(root, r.CONFIG_BACKUP, 2)
            self.assertEqual(removed, [str(root / 'config.yml.backup-20260101T000000Z')])
            self.assertTrue((root / 'config.yml.backup-20260103T000000Z').exists())
            self.assertTrue((root / 'config.yml').exists())
            self.assertTrue((root / 'config.yml.pre-restore-20260101T000000Z').exists())

    def test_safety_dirs_cover_pre_restore_and_pre_migrate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('pre-restore-20260101T000000Z', 'pre-migrate-20260102T000000Z',
                         'pre-restore-20260103T000000Z', 'pre-migrate-20260104T000000Z'):
                (root / name).mkdir()
            # Katalog ze znacznikiem czasu ma własną regułę, a obca nazwa nie pasuje do żadnej.
            (root / '20260105T000000Z').mkdir()
            (root / 'pre-upgrade-20260106T000000Z').mkdir()
            removed = r.prune_named(root, r.SAFETY_DIR, 2)
            self.assertEqual(removed, [str(root / 'pre-migrate-20260102T000000Z'),
                                       str(root / 'pre-restore-20260101T000000Z')])
            self.assertTrue((root / '20260105T000000Z').exists())
            self.assertTrue((root / 'pre-upgrade-20260106T000000Z').exists())

    def test_restore_copies_with_passwords_are_pruned(self):
        # restore.sh zostawia obok konfiguracji jej kopię i kopię mariadb.env — obie
        # zawierają hasło bazy, więc muszą podlegać retencji, a nie rosnąć bez limitu.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for stamp in ('20260101T000000Z', '20260102T000000Z', '20260103T000000Z'):
                (root / f'config.yml.pre-restore-{stamp}').write_text('x')
                (root / f'mariadb.env.pre-restore-{stamp}').write_text('x')
            removed = r.prune_named(root, (r.CONFIG_RESTORE_COPY,), 2)
            self.assertEqual(len(removed), 4)
            self.assertTrue((root / 'config.yml.pre-restore-20260103T000000Z').exists())
            self.assertTrue((root / 'mariadb.env.pre-restore-20260103T000000Z').exists())
            self.assertFalse((root / 'config.yml.pre-restore-20260101T000000Z').exists())
            self.assertFalse((root / 'mariadb.env.pre-restore-20260101T000000Z').exists())

    def test_pre_recover_copies_with_passwords_are_pruned(self):
        # `configure.recover_config` zachowuje zastępowaną treść jako `config.yml.pre-recover-*`.
        # Kopia niesie DSN z hasłem bazy, więc musi podlegać retencji razem z innymi kopiami
        # konfiguracji — inaczej rosłaby bez limitu i nikt by jej nie sprzątał.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for stamp in ('20260101T000000Z', '20260102T000000Z', '20260103T000000Z'):
                (root / f'config.yml.pre-recover-{stamp}').write_text('x')
            (root / 'config.yml.pre-recover-bez-znacznika').write_text('x')
            removed = r.prune_named(root, (r.CONFIG_RECOVER_COPY,), 2)
            self.assertEqual(len(removed), 1)
            self.assertFalse((root / 'config.yml.pre-recover-20260101T000000Z').exists())
            self.assertTrue((root / 'config.yml.pre-recover-20260102T000000Z').exists())
            self.assertTrue((root / 'config.yml.pre-recover-20260103T000000Z').exists())
            # Nazwa bez znacznika czasu nie pasuje do wzorca — nie wolno jej usunąć.
            self.assertTrue((root / 'config.yml.pre-recover-bez-znacznika').exists())

    def test_pre_recover_copies_share_the_config_backup_limit(self):
        # Reguła `--config-backups` obejmuje kopie `pre-recover-*` tym samym limitem co
        # `config.yml.backup-*` i `*.pre-restore-*`: jeden limit dla całego katalogu.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'config.yml.backup-20260101T000000Z').write_text('x')
            (root / 'config.yml.pre-recover-20260102T000000Z').write_text('x')
            (root / 'config.yml.pre-restore-20260103T000000Z').write_text('x')
            removed = r.prune_named(
                root, (r.CONFIG_BACKUP, r.CONFIG_RESTORE_COPY, r.CONFIG_RECOVER_COPY,
                       r.MONITORING_BACKUP), 2)
            self.assertEqual(len(removed), 1)
            self.assertFalse((root / 'config.yml.backup-20260101T000000Z').exists())
            self.assertTrue((root / 'config.yml.pre-recover-20260102T000000Z').exists())
            self.assertTrue((root / 'config.yml.pre-restore-20260103T000000Z').exists())

    def test_safety_dirs_leave_the_monitoring_backup_to_the_config_rule(self):
        # Katalog z kopią monitoringu z instalacji (`monitoring.pre-install-*`) leży w katalogu
        # instalacji, a nie w katalogu kopii bezpieczeństwa — reguła `--safety-dirs` nie może go
        # ruszać, bo nigdy by go tam nie znalazła.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'monitoring.pre-install-20260101T000000Z').mkdir()
            (root / 'pre-restore-20260102T000000Z').mkdir()
            removed = r.prune_named(root, r.SAFETY_DIR, 1)
            self.assertEqual(removed, [])
            self.assertTrue((root / 'monitoring.pre-install-20260101T000000Z').exists())
            self.assertTrue((root / 'pre-restore-20260102T000000Z').exists())

    def test_cli_safety_dirs_ignore_the_monitoring_backup(self):
        # Ta sama kopia monitoringu w katalogu instalacji podlega retencji (sprzątana przez
        # regułę kopii konfiguracji), a ta sama nazwa w katalogu kopii bezpieczeństwa
        # zostaje nietknięta — reguła `--safety-dirs` jej nie szuka.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = str(root / 'lock')
            install = root / 'install'
            install.mkdir()
            (install / 'config.yml.backup-20260101T000000Z').write_text('x')
            (install / 'monitoring.pre-install-20260102T000000Z').mkdir()
            safety = root / 'safety'
            safety.mkdir()
            (safety / 'monitoring.pre-install-20260101T000000Z').mkdir()
            (safety / 'pre-restore-20260103T000000Z').mkdir()
            argv = ['retention.py',
                    '--config-backups', str(install), '--keep-config-backups', '1',
                    '--safety-dirs', str(safety), '--keep-safety', '1']
            original = r.acquire_lock
            with patch.object(r, 'acquire_lock', lambda: original(lock)), \
                    patch.object(r.sys, 'argv', argv), \
                    contextlib.redirect_stdout(io.StringIO()):
                r.main()
            # Reguła kopii konfiguracji sprząta oba wzorce w katalogu instalacji, zostawiając nowszy.
            self.assertFalse((install / 'config.yml.backup-20260101T000000Z').exists())
            self.assertTrue((install / 'monitoring.pre-install-20260102T000000Z').exists())
            # Reguła katalogów bezpieczeństwa nie rusza kopii monitoringu.
            self.assertTrue((safety / 'monitoring.pre-install-20260101T000000Z').exists())
            self.assertTrue((safety / 'pre-restore-20260103T000000Z').exists())

    def test_cli_prunes_the_new_patterns_and_keeps_the_newest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = str(root / 'lock')
            (root / 'config.yml.backup-20260101T000000Z').write_text('x')
            (root / 'config.yml.pre-restore-20260102T000000Z').write_text('x')
            (root / 'monitoring.pre-install-20260103T000000Z').mkdir()
            monitoring = root / 'monitoring'
            monitoring.mkdir()
            (monitoring / 'mariadb.env.pre-restore-20260101T000000Z').write_text('x')
            (monitoring / 'mariadb.env.pre-restore-20260102T000000Z').write_text('x')
            original = r.acquire_lock
            argv = ['retention.py', '--config-backups', str(root), '--keep-config-backups', '1']
            with patch.object(r, 'acquire_lock', lambda: original(lock)), \
                    patch.object(r.sys, 'argv', argv), \
                    contextlib.redirect_stdout(io.StringIO()):
                r.main()
            # Reguła kopii konfiguracji sprząta wszystkie trzy wzorce, zostawiając nowsze.
            self.assertFalse((root / 'config.yml.backup-20260101T000000Z').exists())
            self.assertFalse((root / 'config.yml.pre-restore-20260102T000000Z').exists())
            self.assertTrue((root / 'monitoring.pre-install-20260103T000000Z').exists())
            # `mariadb.env` leży w podkatalogu `monitoring` obok pliku z hasłem.
            self.assertFalse((monitoring / 'mariadb.env.pre-restore-20260101T000000Z').exists())
            self.assertTrue((monitoring / 'mariadb.env.pre-restore-20260102T000000Z').exists())


if __name__ == '__main__':
    unittest.main()
