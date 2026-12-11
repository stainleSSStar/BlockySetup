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

# Lista inline z dwoma celami — drugi cel to druga instancja Blocky.
MULTI_TEMPLATE = """scrape_configs:
  - job_name: blocky
    static_configs:
      - targets: ['127.0.0.1:4000', '10.0.0.7:4000']
  - job_name: prometheus
    static_configs:
      - targets: ['127.0.0.1:9090']
"""

# Komentarz po nazwie zadania: nie wolno zepsuć renderowania ani maski.
COMMENTED_TEMPLATE = """scrape_configs:
  - job_name: blocky  # glowna instancja
    static_configs:
      - targets: ['127.0.0.1:4000']
  - job_name: prometheus
    static_configs:
      - targets: ['127.0.0.1:9090']
"""

# Komentarz wewnątrz listy blokowej: maska nie może zostawić za sobą surowego YAML-a.
BLOCK_COMMENT_TEMPLATE = """scrape_configs:
  - job_name: blocky
    static_configs:
      - targets:
        # pierwszy cel
        - '127.0.0.1:4000'
        - '10.0.0.7:4000'
"""

# Komentarz z nawiasem kwadratowym: stary parser zachłannie brał go za część listy.
BRACKET_COMMENT_TEMPLATE = """scrape_configs:
  - job_name: blocky
    static_configs:
      - targets: ['127.0.0.1:4000']  # patrz [uwaga]
"""

# Dwa zadania o tej samej nazwie: bierzemy pierwsze, drugie zostaje nietkniete.
TWO_JOBS_TEMPLATE = """scrape_configs:
  - job_name: blocky
    static_configs:
      - targets: ['127.0.0.1:4000']
  - job_name: blocky
    static_configs:
      - targets: ['10.0.0.7:4000']
"""


def yaml_parses(text):
    """Czy tekst jest poprawnym YAML-em (albo brak PyYAML — wtedy nie oceniamy)."""
    try:
        import yaml
    except ImportError:
        return True
    try:
        yaml.safe_load(text)
    except (yaml.YAMLError, ValueError):
        # ValueError łapie np. znacznik czasu, którego nie da się odczytać —
        # dla `safe_load` taki plik też jest niepoprawnym YAML-em.
        return False
    return True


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

    def test_duplicate_key_outside_the_target_list_is_not_hidden_by_the_mask(self):
        # Powtórzony klucz ginie przy `safe_load`: bez kontroli duplikatów maska zatarłałaby
        # ślad po nim, a porównanie pliku wdrożonego z plikiem repozytorium zgłosiłoby
        # fałszywy brak dryfu.
        live = ("scrape_configs:\n  - job_name: blocky\n    job_name: blocky\n"
                "    static_configs:\n      - targets: ['192.168.1.5:4000']\n")
        repo = ("scrape_configs:\n  - job_name: blocky\n"
                "    static_configs:\n      - targets: ['127.0.0.1:4000']\n")
        masked_live = prometheus_target.mask_blocky_target(live)
        masked_repo = prometheus_target.mask_blocky_target(repo)
        self.assertNotEqual(masked_live, masked_repo)
        # Plik z duplikatem zostaje nietknięty — ślad po nim musi być widoczny.
        self.assertEqual(masked_live, live)
        self.assertEqual(masked_live.count('job_name'), 2)

    def test_a_file_without_duplicate_keys_is_still_masked(self):
        masked = prometheus_target.mask_blocky_target(TEMPLATE)
        self.assertNotEqual(masked, TEMPLATE)
        self.assertEqual(prometheus_target.blocky_targets(masked), [])

    def test_duplicate_keys_equal_after_the_resolver_are_detected(self):
        # `true:` i `yes:` to dla `safe_load` jeden klucz — maska zatarłaby ślad
        # po takiej parze, bo druga nadpisuje pierwszą.
        text = ("scrape_configs:\n  - job_name: blocky\n    true: 1\n    yes: 2\n"
                "    static_configs:\n      - targets: ['192.168.1.5:4000']\n")
        masked = prometheus_target.mask_blocky_target(text)
        self.assertEqual(masked, text)
        self.assertIn('true: 1', masked)
        self.assertIn('yes: 2', masked)

    def test_duplicate_keys_of_the_same_resolved_value_are_detected(self):
        # Same pary co wyżej, ale w skali całego pliku: `true:`/`yes:`,
        # `1:`/`01:`, `1.0:`/`1.00:` i `null:`/`~:`.
        for first, second in (('true', 'yes'), ('1', '01'), ('1.0', '1.00'), ('null', '~')):
            text = f'scrape_configs:\n  - job_name: blocky\n    {first}: 1\n    {second}: 2\n'
            masked = prometheus_target.mask_blocky_target(text)
            self.assertEqual(masked, text, f'{first}:/{second}: nie wykryto duplikatu')

    def test_different_resolved_values_are_not_duplicates(self):
        # `yes` w cudzysłowach to napis, a `yes` bez cudzysłowów to prawda —
        # `safe_load` traktuje je jako dwa różne klucze.
        text = "scrape_configs:\n  - job_name: blocky\n    'yes': 1\n    yes: 2\n"
        masked = prometheus_target.mask_blocky_target(text)
        self.assertNotEqual(masked, text)

    def test_recursive_alias_does_not_break_the_mask(self):
        # Alias wskazujący sam siebie tworzy cykl w drzewie dokumentu — bez
        # zbioru odwiedzonych węzłów parser zapętlałby się w nieskończoność.
        text = 'x: &x [*x]\n'
        masked = prometheus_target.mask_blocky_target(text)
        self.assertTrue(yaml_parses(masked), masked)
        self.assertEqual(masked, text)

    def test_recursive_alias_with_a_duplicate_key_is_still_detected(self):
        # Cykl w drzewie nie może przesłonić duplikatu klucza.
        text = 'x: &x [*x]\njob_name: a\njob_name: b\n'
        masked = prometheus_target.mask_blocky_target(text)
        self.assertEqual(masked, text)

    def test_a_key_that_cannot_be_resolved_does_not_break_the_mask(self):
        # Znacznik czasu, którego nie da się odczytać, oraz tag, którego nie zna
        # bezpieczny loader — maska musi działać, a nie wywracać się wyjątkiem.
        # Oba pliki są dla `safe_load` niepoprawne, więc maska zostawia je w spokoju.
        for text in ('2024-13-45: 1\n', '!!python/object/apply:os.system ["id"]: 1\n'):
            masked = prometheus_target.mask_blocky_target(text)
            self.assertEqual(masked, text)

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

    def test_whole_target_list_is_replaced(self):
        # Zadanie ma scrapeować jeden adres z ports.http: pozostałe cele na starym
        # adresie zostałyby w pliku i nigdy nie zniknęłyby.
        rendered = prometheus_target.render(MULTI_TEMPLATE, '192.168.1.5:4000')
        self.assertIn("- targets: ['192.168.1.5:4000']", rendered)
        self.assertNotIn('10.0.0.7:4000', rendered)
        self.assertEqual(prometheus_target.blocky_targets(rendered), ['192.168.1.5:4000'])

    def test_whole_block_style_list_is_replaced(self):
        rendered = prometheus_target.render(BLOCK_TEMPLATE, '192.168.1.5:4000')
        self.assertEqual(prometheus_target.blocky_targets(rendered), ['192.168.1.5:4000'])
        self.assertNotIn('10.0.0.7:4000', rendered)

    def test_comment_after_job_name_does_not_break_render(self):
        # Komentarz za `job_name` nie może ukryć zadania — inaczej instalator przerywa
        # wdrożenie, bo nie ma czego podmienić.
        rendered = prometheus_target.render(COMMENTED_TEMPLATE, '192.168.1.5:4000')
        self.assertIn("- targets: ['192.168.1.5:4000']", rendered)
        self.assertIn('# glowna instancja', rendered)
        self.assertEqual(prometheus_target.blocky_targets(rendered), ['192.168.1.5:4000'])

    def test_comment_after_job_name_does_not_break_the_mask(self):
        masked = prometheus_target.mask_blocky_target(COMMENTED_TEMPLATE)
        self.assertTrue(yaml_parses(masked), masked)
        self.assertEqual(prometheus_target.blocky_targets(masked), [])

    def test_mask_of_a_list_with_a_comment_is_valid_yaml(self):
        masked = prometheus_target.mask_blocky_target(BLOCK_COMMENT_TEMPLATE)
        self.assertTrue(yaml_parses(masked), masked)
        self.assertEqual(prometheus_target.blocky_targets(masked), [])

    def test_mask_covers_every_target_list_of_the_job(self):
        # Dwa zestawy `static_configs` w zadaniu blocky: maska musi wyczyścić oba,
        # inaczej adres z ports.http wypłynąłby jako dryf plików monitoringu.
        text = ("scrape_configs:\n  - job_name: blocky\n    static_configs:\n"
                "      - targets: ['127.0.0.1:4000']\n"
                "      - targets: ['10.0.0.7:4000']\n")
        masked = prometheus_target.mask_blocky_target(text)
        self.assertTrue(yaml_parses(masked), masked)
        self.assertEqual(prometheus_target.blocky_targets(masked), [])

    def test_only_the_first_job_of_that_name_is_touched(self):
        rendered = prometheus_target.render(TWO_JOBS_TEMPLATE, '192.168.1.5:4000')
        self.assertIn("- targets: ['192.168.1.5:4000']", rendered)
        self.assertIn("- targets: ['10.0.0.7:4000']", rendered)

    def test_inline_targets_ignore_a_comment_with_a_bracket(self):
        # Stary parser brał zachłannie do ostatniego `]`, więc komentarz z nawiasem
        # zamieniał cel w śmieci i zgłaszał fałszywy rozjazd.
        self.assertEqual(
            prometheus_target._inline_targets("- targets: ['127.0.0.1:4000']  # patrz [uwaga]"),
            ['127.0.0.1:4000'])
        self.assertEqual(
            prometheus_target.blocky_targets(BRACKET_COMMENT_TEMPLATE), ['127.0.0.1:4000'])

    def test_inline_targets_keep_an_ipv6_address(self):
        self.assertEqual(prometheus_target._inline_targets("- targets: ['[::1]:4000']"),
                         ['[::1]:4000'])

    def test_scalar_scrape_configs_is_reported_with_a_readable_error(self):
        # Skalarny `scrape_configs` to nie lista zadań: iterowanie po nim wywracało się
        # wyjątkiem TypeError, który przerywał aktualizację bez żadnego komunikatu.
        text = ("scrape_configs: 5\njobs:\n  - job_name: blocky\n    static_configs:\n"
                "      - targets: ['127.0.0.1:4000']\n")
        with self.assertRaises(ValueError) as caught:
            prometheus_target.mask_blocky_target(text)
        self.assertIn('scrape_configs musi być listą', str(caught.exception))

    def test_scalar_scrape_configs_without_a_job_is_also_reported(self):
        with self.assertRaises(ValueError) as caught:
            prometheus_target.mask_blocky_target('scrape_configs: 5\n')
        self.assertIn('scrape_configs musi być listą', str(caught.exception))

    def test_a_list_of_scrape_configs_is_still_masked(self):
        masked = prometheus_target.mask_blocky_target(TEMPLATE)
        self.assertNotEqual(masked, TEMPLATE)
        self.assertEqual(prometheus_target.blocky_targets(masked), [])


class ComparisonTests(unittest.TestCase):
    def test_the_whole_list_is_compared(self):
        # Adres z ports.http bywa drugim celem na liście: sama pierwsza pozycja
        # nie może zgłaszać rozjazdu.
        text = ("scrape_configs:\n  - job_name: blocky\n    static_configs:\n"
                "      - targets: ['10.0.0.7:4000', '192.168.1.5:4000']\n")
        self.assertTrue(prometheus_target.targets_match(text, '192.168.1.5:4000'))
        self.assertFalse(prometheus_target.targets_match(text, '127.0.0.1:4000'))

    def test_a_missing_target_is_a_drift(self):
        text = ("scrape_configs:\n  - job_name: blocky\n    static_configs:\n"
                "      - targets: ['10.0.0.7:4000']\n")
        self.assertFalse(prometheus_target.targets_match(text, '192.168.1.5:4000'))

    def test_no_targets_at_all_is_a_drift(self):
        self.assertFalse(prometheus_target.targets_match('scrape_configs: []\n', '127.0.0.1:4000'))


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

    def test_check_compares_the_whole_target_list(self):
        # Endpoint jest drugim celem na liście: check nie może zgłaszać rozjazdu.
        self.output.write_text(TEMPLATE.replace("['127.0.0.1:4000']",
                                                "['10.0.0.7:4000', '192.168.1.5:4000']"))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = prometheus_target.main(['--config', str(self.config), '--output', str(self.output),
                                           '--check'])
        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), '')

    def test_check_lists_every_deployed_target(self):
        self.output.write_text(TEMPLATE.replace("['127.0.0.1:4000']",
                                                "['10.0.0.7:4000', '192.168.2.2:4000']"))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = prometheus_target.main(['--config', str(self.config), '--output', str(self.output),
                                           '--check'])
        self.assertEqual(code, 1)
        self.assertIn('10.0.0.7:4000', stderr.getvalue())
        self.assertIn('192.168.2.2:4000', stderr.getvalue())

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
