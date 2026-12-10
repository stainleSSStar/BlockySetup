import importlib.util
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


if __name__ == '__main__':
    unittest.main()
