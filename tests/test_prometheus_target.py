import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    'prometheus_target', Path(__file__).resolve().parents[1] / 'scripts' / 'prometheus_target.py')
prometheus_target = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prometheus_target)

TEMPLATE = """global:
  scrape_interval: 15s
  evaluation_interval: 15s

# Komentarz musi przetrwać renderowanie.
scrape_configs:
  - job_name: blocky
    static_configs:
      - targets: ['127.0.0.1:4000']
  - job_name: prometheus
    static_configs:
      - targets: ['127.0.0.1:9090']
"""

# Poprawna lista blokowa: `- targets:` bez wartości, elementy w kolejnych wierszach.
BLOCK_TEMPLATE = """scrape_configs:
  - job_name: blocky
    static_configs:
      - targets:
        - '127.0.0.1:4000'
        - '10.0.0.7:4000'
  - job_name: prometheus
    static_configs:
      - targets: ['127.0.0.1:9090']
"""

# Lista inline z dwoma celami — drugiego nie wolno zgubić przy renderowaniu.
MULTI_TEMPLATE = """scrape_configs:
  - job_name: blocky
    static_configs:
      - targets: ['127.0.0.1:4000', '10.0.0.7:4000']
  - job_name: prometheus
    static_configs:
      - targets: ['127.0.0.1:9090']
"""


class RenderTests(unittest.TestCase):
    def test_only_the_blocky_target_changes(self):
        rendered = prometheus_target.render(TEMPLATE, '192.168.1.5:4000')
        self.assertIn("- targets: ['192.168.1.5:4000']", rendered)
        self.assertIn("- targets: ['127.0.0.1:9090']", rendered)
        self.assertIn('# Komentarz musi przetrwać renderowanie.', rendered)
        self.assertEqual(rendered.count('targets:'), 2)

    def test_missing_blocky_job_is_an_error(self):
        with self.assertRaises(ValueError):
            prometheus_target.render('scrape_configs: []\n', '127.0.0.1:4000')

    def test_mask_hides_the_rendered_target(self):
        rendered = prometheus_target.render(TEMPLATE, '192.168.1.5:4000')
        self.assertNotEqual(rendered, TEMPLATE)
        self.assertEqual(prometheus_target.mask_blocky_target(rendered),
                         prometheus_target.mask_blocky_target(TEMPLATE))

    def test_mask_without_blocky_job_keeps_the_file(self):
        text = 'scrape_configs: []\n'
        self.assertEqual(prometheus_target.mask_blocky_target(text), text)

    def test_blocky_target_is_read_from_the_deployed_file(self):
        self.assertEqual(prometheus_target.blocky_target(TEMPLATE), '127.0.0.1:4000')
        self.assertEqual(
            prometheus_target.blocky_target(prometheus_target.render(TEMPLATE, '10.0.0.7:4000')),
            '10.0.0.7:4000')
        self.assertIsNone(prometheus_target.blocky_target('scrape_configs: []\n'))

    def test_block_style_target_list_is_read(self):
        # Poprawna lista blokowa nie jest „brakiem celu": elementy leżą w kolejnych wierszach.
        self.assertEqual(prometheus_target.blocky_target(BLOCK_TEMPLATE), '127.0.0.1:4000')
        self.assertEqual(prometheus_target.blocky_targets(BLOCK_TEMPLATE),
                         ['127.0.0.1:4000', '10.0.0.7:4000'])

    def test_block_style_list_is_rendered_in_place(self):
        rendered = prometheus_target.render(BLOCK_TEMPLATE, '192.168.1.5:4000')
        self.assertIn("- '192.168.1.5:4000'", rendered)
        self.assertNotIn('127.0.0.1:4000', rendered)
        self.assertIn("- targets: ['127.0.0.1:9090']", rendered)

    def test_additional_targets_are_not_dropped(self):
        rendered = prometheus_target.render(MULTI_TEMPLATE, '192.168.1.5:4000')
        self.assertIn("- targets: ['192.168.1.5:4000', '10.0.0.7:4000']", rendered)
        self.assertEqual(prometheus_target.blocky_target(rendered), '192.168.1.5:4000')
        self.assertEqual(prometheus_target.blocky_targets(rendered),
                         ['192.168.1.5:4000', '10.0.0.7:4000'])


class EndpointTests(unittest.TestCase):
    def config(self, text):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'config.yml'
        path.write_text(text)
        return path

    def test_lan_address(self):
        path = self.config('ports:\n  dns: 53\n  http: 192.168.1.5:4000\n')
        self.assertEqual(prometheus_target.endpoint_from_config(path), '192.168.1.5:4000')

    def test_all_interfaces_and_loopback_use_loopback(self):
        for value in ('0.0.0.0:4000', '127.0.0.1:4000', '4000'):
            path = self.config(f'ports:\n  http: {value}\n')
            self.assertEqual(prometheus_target.endpoint_from_config(path), '127.0.0.1:4000')

    def test_list_of_listeners_prefers_loopback(self):
        path = self.config('ports:\n  http:\n    - 192.168.1.5:4000\n    - 127.0.0.1:4000\n')
        self.assertEqual(prometheus_target.endpoint_from_config(path), '127.0.0.1:4000')

    def test_missing_configuration_falls_back_to_the_default(self):
        self.assertEqual(prometheus_target.endpoint_from_config(Path('/nie-ma-mnie.yml')),
                         '127.0.0.1:4000')

    def test_ipv6_listener_is_bracketed(self):
        # Prometeus nie przyjmuje `::1:4000` — adres IPv6 musi być w nawiasach.
        path = self.config('ports:\n  http: "[::1]:4000"\n')
        self.assertEqual(prometheus_target.endpoint_from_config(path), '[::1]:4000')

    def test_ipv6_address_is_bracketed(self):
        path = self.config('ports:\n  http: "[fd00::5]:4000"\n')
        self.assertEqual(prometheus_target.endpoint_from_config(path), '[fd00::5]:4000')

    def test_ipv4_listener_is_not_bracketed(self):
        path = self.config('ports:\n  http: 192.168.1.5:4000\n')
        self.assertEqual(prometheus_target.endpoint_from_config(path), '192.168.1.5:4000')


class CommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.template = self.folder / 'prometheus.yml'
        self.template.write_text(TEMPLATE)
        self.output = self.folder / 'deployed.yml'
        self.output.write_text(TEMPLATE)
        self.config = self.folder / 'config.yml'
        self.config.write_text('ports:\n  dns: 53\n  http: 192.168.1.5:4000\n')

    def test_check_reports_a_stale_target(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = prometheus_target.main(['--config', str(self.config), '--output', str(self.output),
                                           '--check'])
        self.assertEqual(code, 1)
        self.assertIn('127.0.0.1:4000', stderr.getvalue())
        self.assertIn('192.168.1.5:4000', stderr.getvalue())

    def test_check_passes_after_rendering(self):
        args = ['--config', str(self.config), '--template', str(self.template),
                '--output', str(self.output)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(prometheus_target.main(args), 0)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(prometheus_target.main(args + ['--check']), 0)
        self.assertEqual(stderr.getvalue(), '')

    def test_render_writes_in_place_with_mode_0644(self):
        inode = self.output.stat().st_ino
        self.output.chmod(0o600)
        args = ['--config', str(self.config), '--template', str(self.template),
                '--output', str(self.output)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(prometheus_target.main(args), 0)
        # Kontener Prometheusa montuje plik po inode.
        self.assertEqual(self.output.stat().st_ino, inode)
        self.assertEqual(oct(self.output.stat().st_mode & 0o777), '0o644')
        self.assertEqual(prometheus_target.blocky_target(self.output.read_text()), '192.168.1.5:4000')


if __name__ == '__main__':
    unittest.main()
