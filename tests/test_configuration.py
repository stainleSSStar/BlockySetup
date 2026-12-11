import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("configure", ROOT / "scripts/configure.py")
configure = importlib.util.module_from_spec(spec)
spec.loader.exec_module(configure)


class ConfigurationTests(unittest.TestCase):
    def test_preserves_dns_settings_and_file_inode_and_is_idempotent(self):
        original = (ROOT / "config.yml").read_text()
        before = yaml.safe_load(original)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text(original)
            inode = path.stat().st_ino
            backup = configure.configure(path, "abc123")
            self.assertEqual(backup.read_text(), original)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.stat().st_ino, inode)
            after = yaml.safe_load(path.read_text())
            self.assertEqual(after["upstreams"], before["upstreams"])
            self.assertEqual(after["blocking"]["denylists"], before["blocking"]["denylists"])
            self.assertEqual(after["blocking"]["clientGroupsBlock"], before["blocking"]["clientGroupsBlock"])
            self.assertEqual(after["dnssec"], before["dnssec"])
            self.assertIn("loc=UTC", after["queryLog"]["target"])
            self.assertIsNone(configure.configure(path, "abc123"))
            self.assertEqual(len(list(Path(tmp).glob("*.backup-*"))), 1)

    def test_replaces_existing_querylog_instead_of_adding_duplicate(self):
        # Szablon ma już własną sekcję queryLog, więc dopisanie drugiej byłoby duplikatem klucza:
        # sprawdzamy konfigurację z dokładnie jedną sekcją, ale z obcym `type`.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("ports: {dns: 53, http: 4000}\nqueryLog:\n  type: console\n")
            configure.configure(path, "abc123")
            self.assertEqual(path.read_text().count("\nqueryLog:"), 1)
            self.assertEqual(yaml.safe_load(path.read_text())["queryLog"]["type"], "mysql")

    def test_template_ships_rate_limit_privacy_and_sudn_filter(self):
        template = yaml.safe_load((ROOT / "config.yml").read_text())
        limit = template["rateLimit"]
        self.assertIs(limit["enable"], True)
        self.assertEqual(limit["rate"], 100)
        self.assertEqual(limit["burst"], 200)
        self.assertGreaterEqual(limit["burst"], limit["rate"])
        # Healthcheck, sonda DNS w update.py i /api/query pytają z loopbacku.
        self.assertIn("127.0.0.1/32", limit["allowlist"])
        self.assertIs(template["log"]["privacy"], True)
        self.assertIs(template["queryLog"]["ignore"]["sudn"], True)

    def test_configure_keeps_the_template_hardening(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text((ROOT / "config.yml").read_text())
            configure.configure(path, "abc123", "v0.38.0")
            after = yaml.safe_load(path.read_text())
            self.assertEqual(after["rateLimit"]["rate"], 100)
            self.assertEqual(after["rateLimit"]["burst"], 200)
            self.assertIs(after["log"]["privacy"], True)
            self.assertIs(after["queryLog"]["ignore"]["sudn"], True)
            self.assertEqual(after["queryLog"]["type"], "mysql")

    def test_duplicate_yaml_rejected_before_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            original = "ports: {dns: 53, http: 4000}\nqueryLog: {}\nqueryLog: {}\n"
            path.write_text(original)
            with self.assertRaises(ValueError):
                configure.configure(path, "abc123")
            self.assertEqual(path.read_text(), original)

    def test_existing_credentials_and_grafana_password_survive_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            password = configure.credentials(folder)
            first_grafana = configure.read_env(folder / "grafana.env")
            self.assertEqual(configure.credentials(folder), password)
            self.assertEqual(configure.read_env(folder / "grafana.env"), first_grafana)
            self.assertEqual((folder / "mariadb.env").stat().st_mode & 0o777, 0o600)

    def test_adopts_credentials_from_previous_manual_instructions(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "mariadb.env").write_text("MARIADB_DATABASE=blocky\nMARIADB_USER=blocky\nMARIADB_PASSWORD=old-secret\nMARIADB_RANDOM_ROOT_PASSWORD=1\n")
            self.assertEqual(configure.credentials(folder), "old-secret")
            self.assertIn("MARIADB_RANDOM_ROOT_PASSWORD=1", (folder / "mariadb.env").read_text())

    def test_dashboard_datasources_are_provisioned(self):
        provision = yaml.safe_load((ROOT / "monitoring/grafana/provisioning/datasources/blocky.yml").read_text())
        uids = {source["uid"] for source in provision["datasources"]}
        for path in (ROOT / "monitoring/grafana/dashboards").glob("*.json"):
            dashboard = json.loads(path.read_text())
            self.assertTrue(dashboard["panels"])
            for panel in dashboard["panels"]:
                self.assertIn(panel["datasource"]["uid"], uids)
                if panel["datasource"]["type"] == "mysql":
                    query = panel["targets"][0]["rawSql"]
                    self.assertIn("log_entries", query)
                    self.assertIn("$__timeFilter(request_ts)", query)

    def test_hardening_sets_fast_strategy_and_disables_pprof(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("ports: {dns: 53, http: 4000}\nblocking: {loading: {strategy: failOnError}}\n")
            configure.configure(path, "abc123", "v0.38.0")
            after = yaml.safe_load(path.read_text())
            self.assertEqual(after["blocking"]["loading"]["strategy"], "fast")
            self.assertEqual(after["pprof"], {"enable": False})
            self.assertIsNone(configure.configure(path, "abc123", "v0.38.0"))

    def test_api_listener_is_preserved_unless_requested(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("ports: {dns: 53, http: 4000}\n")
            configure.configure(path, "abc123", "v0.38.0")
            self.assertEqual(yaml.safe_load(path.read_text())["ports"]["http"], 4000)

    def test_bind_api_local_moves_listener_to_loopback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("ports: {dns: 53, http: 4000}\n")
            configure.configure(path, "abc123", "v0.38.0", bind_api_local=True)
            after = yaml.safe_load(path.read_text())
            self.assertEqual(after["ports"]["http"], "127.0.0.1:4000")
            self.assertEqual(after["blocking"]["loading"]["strategy"], "fast")
            self.assertIsNone(configure.configure(path, "abc123", "v0.38.0", bind_api_local=True))

    def test_pprof_only_added_for_blocky_with_pprof_support(self):
        for version, expected in (("v0.35.0", None), ("v0.36.0", {"enable": False}), (None, None)):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "config.yml"
                path.write_text("ports: {dns: 53, http: 4000}\n")
                configure.configure(path, "abc123", version)
                self.assertEqual(yaml.safe_load(path.read_text()).get("pprof"), expected)

    def test_listener_forms_with_port_4000_are_accepted(self):
        self.assertEqual(configure.port_of(4000), 4000)
        self.assertEqual(configure.port_of("4000"), 4000)
        self.assertEqual(configure.port_of(":4000"), 4000)
        self.assertEqual(configure.port_of("127.0.0.1:4000"), 4000)
        self.assertEqual(configure.port_of("[::1]:4000"), 4000)
        self.assertEqual(configure.port_of("127.0.0.1:53"), 53)
        self.assertIsNone(configure.port_of(None))
        self.assertIsNone(configure.port_of("nie-port"))

    def test_unknown_port_layout_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("ports: {dns: 53, http: 5353}\n")
            with self.assertRaises(ValueError):
                configure.configure(path, "abc123")

    def test_parse_version(self):
        self.assertEqual(configure.parse_version("v0.38.0"), (0, 38, 0))
        self.assertEqual(configure.parse_version("0.36.1"), (0, 36, 1))
        self.assertIsNone(configure.parse_version("sha256:abc"))
        self.assertIsNone(configure.parse_version(None))

    def test_merge_keys_are_resolved_and_explicit_keys_win(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text(
                "defaults: &common\n  strategy: parallel_best\n  timeout: 5s\n"
                "upstreams:\n  <<: *common\n  timeout: 2s\n"
                "ports: {dns: 53, http: 4000}\n"
            )
            configure.configure(path, "abc123")
            after = yaml.safe_load(path.read_text())
            self.assertEqual(after["upstreams"], {"strategy": "parallel_best", "timeout": "2s"})

    def test_explicit_duplicate_still_wins_over_merge_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            original = "ports: {dns: 53, http: 4000}\nqueryLog: {}\nqueryLog: {}\n"
            path.write_text(original)
            with self.assertRaises(ValueError):
                configure.configure(path, "abc123")
            self.assertEqual(path.read_text(), original)

    def test_empty_sections_are_treated_as_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("ports:\n  dns: 53\n  http: 4000\nprometheus:\nblocking:\n  loading:\n")
            configure.configure(path, "abc123", "v0.38.0")
            after = yaml.safe_load(path.read_text())
            self.assertEqual(after["prometheus"], {"enable": True, "path": "/metrics"})
            self.assertEqual(after["blocking"]["loading"]["strategy"], "fast")
            self.assertEqual(after["blocking"]["loading"]["downloads"]["cachePath"], "/app/cache/lists")
            self.assertEqual(after["pprof"], {"enable": False})

    def test_section_that_is_not_a_mapping_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("ports: {dns: 53, http: 4000}\nblocking: true\n")
            with self.assertRaises(ValueError) as caught:
                configure.configure(path, "abc123")
            self.assertIn("blocking musi być mapą YAML", str(caught.exception))

    def test_missing_config_argument_is_a_usage_error(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/configure.py"), "config", "--directory", "/tmp"],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--config", result.stderr)

    def test_junk_line_in_env_names_the_file_and_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mariadb.env"
            path.write_text("MARIADB_DATABASE=blocky\n# komentarz\n\nto nie jest wpis\n")
            with self.assertRaises(ValueError) as caught:
                configure.read_env(path)
            self.assertIn("mariadb.env", str(caught.exception))
            self.assertIn("linia 4", str(caught.exception))

    def test_empty_grafana_admin_password_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            configure.credentials(folder)
            (folder / "grafana.env").write_text("GF_SECURITY_ADMIN_PASSWORD=\n")
            with self.assertRaises(ValueError) as caught:
                configure.credentials(folder)
            self.assertIn("GF_SECURITY_ADMIN_PASSWORD", str(caught.exception))

    def test_root_option_is_required_only_for_a_new_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "mariadb.env").write_text(
                "MARIADB_DATABASE=blocky\nMARIADB_USER=blocky\nMARIADB_PASSWORD=old-secret\n")
            self.assertEqual(configure.credentials(folder), "old-secret")
            with self.assertRaises(ValueError) as caught:
                configure.credentials(folder, require_root=True)
            self.assertIn("hasła root", str(caught.exception))
            (folder / "mariadb.env").write_text(
                "MARIADB_DATABASE=blocky\nMARIADB_USER=blocky\nMARIADB_PASSWORD=old-secret\n"
                "MARIADB_RANDOM_ROOT_PASSWORD=1\n")
            self.assertEqual(configure.credentials(folder, require_root=True), "old-secret")

    def test_querylog_keeps_operator_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text(
                "ports: {dns: 53, http: 4000}\n"
                "queryLog:\n  type: console\n  logRetentionDays: 3\n"
                "  fields: [question, duration]\n  ignore:\n    sudn: true\n"
            )
            configure.configure(path, "abc123")
            after = yaml.safe_load(path.read_text())["queryLog"]
            self.assertEqual(after["type"], "mysql")
            self.assertIn("blocky:abc123@tcp", after["target"])
            self.assertEqual(after["logRetentionDays"], 3)
            self.assertEqual(after["fields"], ["question", "duration"])
            self.assertEqual(after["ignore"], {"sudn": True})

    def test_port_lists_are_accepted_when_every_entry_uses_the_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("ports:\n  dns: [53, 192.168.1.5:53]\n  http: [127.0.0.1:4000]\n")
            configure.configure(path, "abc123")
            self.assertEqual(yaml.safe_load(path.read_text())["ports"]["dns"], [53, "192.168.1.5:53"])
            other = Path(tmp) / "other.yml"
            other.write_text("ports:\n  dns: [53, 5353]\n  http: 4000\n")
            with self.assertRaises(ValueError):
                configure.configure(other, "abc123")

    def test_generated_config_keeps_a_header_with_the_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("ports: {dns: 53, http: 4000}\n")
            configure.configure(path, "abc123")
            self.assertTrue(path.read_text().startswith("# yaml-language-server:"))

    def test_failed_env_write_leaves_the_previous_file_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / "grafana.env"
            path.write_text("GF_SECURITY_ADMIN_PASSWORD=stare-haslo\n")
            with patch.object(configure.os, "replace", side_effect=OSError("dysk pełny")):
                with self.assertRaises(OSError):
                    configure.write_env(path, {"GF_SECURITY_ADMIN_PASSWORD": "nowe"})
            self.assertEqual(path.read_text(), "GF_SECURITY_ADMIN_PASSWORD=stare-haslo\n")
            self.assertEqual(list(folder.glob("*.tmp")), [])

    def test_disable_pprof_changes_nothing_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            original = (
                "ports: {dns: 53, http: 4000}\n"
                "blocking: {loading: {strategy: failOnError}}\n"
                "queryLog: {type: mysql, target: blocky:x@tcp(127.0.0.1:3307)/blocky, logRetentionDays: 3}\n"
            )
            path.write_text(original)
            backup = configure.disable_pprof(path)
            self.assertEqual(backup.read_text(), original)
            after = yaml.safe_load(path.read_text())
            self.assertEqual(after["pprof"], {"enable": False})
            self.assertEqual(after["blocking"]["loading"]["strategy"], "failOnError")
            self.assertEqual(after["queryLog"]["logRetentionDays"], 3)
            self.assertIsNone(configure.disable_pprof(path))

    def test_disable_pprof_restores_the_file_when_validation_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            original = "ports: {dns: 53, http: 4000}\npprof: {enable: true}\n"
            path.write_text(original)
            with self.assertRaises(RuntimeError):
                configure.disable_pprof(path, validate=lambda _: (_ for _ in ()).throw(RuntimeError("zła konfiguracja")))
            self.assertEqual(path.read_text(), original)
            self.assertEqual(list(Path(tmp).glob("*.backup-*")), [])

    def test_directory_is_closed_before_the_file_gets_its_mode(self):
        # Plik z hasłem bazy (0644, bo UID 100 musi go czytać) nie może przez chwilę
        # leżeć w katalogu przechodnim dla innych użytkowników: najpierw zamykamy
        # katalog na 0700, dopiero potem nadajemy plikowi tryb.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("ports: {dns: 53, http: 4000}\n")
            calls = []
            original = configure.os.chmod

            def record(target, mode):
                calls.append((Path(target), mode))
                original(target, mode)

            with patch.object(configure.os, "chmod", record):
                configure.configure(path, "abc123")
            relevant = [call for call in calls if call[0] in (path, path.parent)]
            self.assertEqual(len(relevant), 2)
            self.assertEqual(relevant[0][0], path.parent)
            self.assertEqual(relevant[0][1], configure.DIRECTORY_MODE)
            self.assertEqual(relevant[1][0], path)
            self.assertEqual(relevant[1][1], configure.CONFIG_MODE)

    def test_disable_pprof_rejects_a_scalar(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("ports: {dns: 53, http: 4000}\npprof: true\n")
            with self.assertRaises(ValueError):
                configure.disable_pprof(path)



    # --- T25: opcja hasla root zalezy od stanu katalogu danych, nie od kontenera ------

    def test_root_option_is_required_for_a_fresh_data_directory(self):
        # Stan katalogu danych, nie obecnosc kontenera: na pustym wolumenie baza
        # inicjalizuje sie od zera i wymaga opcji hasla root.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "mariadb.env").write_text(
                "MARIADB_DATABASE=blocky\nMARIADB_USER=blocky\nMARIADB_PASSWORD=old-secret\n")
            with self.assertRaises(ValueError) as caught:
                configure.credentials(folder, db_state="fresh")
            self.assertIn("hasła root", str(caught.exception))
            # Zainicjowany katalog danych ignoruje opcje root, wiec ich brak jest w porzadku.
            self.assertEqual(configure.credentials(folder, db_state="initialised"), "old-secret")

    def test_unknown_data_state_requires_the_root_option(self):
        # Nie da sie stwierdzic stanu katalogu: wymagamy root, chyba ze operator
        # potwierdzi stan jawnie.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "mariadb.env").write_text(
                "MARIADB_DATABASE=blocky\nMARIADB_USER=blocky\nMARIADB_PASSWORD=old-secret\n")
            with self.assertRaises(ValueError) as caught:
                configure.credentials(folder, db_state="unknown")
            self.assertIn("hasła root", str(caught.exception))

    def test_root_option_satisfies_the_fresh_data_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "mariadb.env").write_text(
                "MARIADB_DATABASE=blocky\nMARIADB_USER=blocky\nMARIADB_PASSWORD=old-secret\n"
                "MARIADB_RANDOM_ROOT_PASSWORD=1\n")
            self.assertEqual(configure.credentials(folder, db_state="fresh"), "old-secret")
            self.assertEqual(configure.credentials(folder, db_state="unknown"), "old-secret")

    def test_db_state_can_be_given_on_the_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "mariadb.env").write_text(
                "MARIADB_DATABASE=blocky\nMARIADB_USER=blocky\nMARIADB_PASSWORD=old-secret\n")
            failed = subprocess.run(
                [sys.executable, str(ROOT / "scripts/configure.py"), "credentials",
                 "--directory", str(folder), "--db-state", "fresh"],
                capture_output=True, text=True)
            self.assertEqual(failed.returncode, 1)
            self.assertIn("hasła root", failed.stderr)
            ok = subprocess.run(
                [sys.executable, str(ROOT / "scripts/configure.py"), "credentials",
                 "--directory", str(folder), "--db-state", "initialised"],
                capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0)
            unknown_state = subprocess.run(
                [sys.executable, str(ROOT / "scripts/configure.py"), "credentials",
                 "--directory", str(folder), "--db-state", "gdzie"],
                capture_output=True, text=True)
            self.assertEqual(unknown_state.returncode, 2)

    # --- T19: tryb pliku zmieniamy w tej samej oslonie co tresc ---------------------

    def test_failed_mode_change_restores_the_previous_content(self):
        # Tryb pliku z haslem bazy zmieniamy w tej samej oslonie co zapis tresci:
        # bledny tryb musi cofnac tresc do poprzedniej, inaczej zostawialby nowa
        # konfiguracje bez mozliwosci powrotu.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            original = "ports: {dns: 53, http: 4000}\n"
            path.write_text(original)
            real_chmod = configure.os.chmod

            def failing_chmod(target, mode):
                if Path(target) == path:
                    raise PermissionError("brak uprawnien")
                return real_chmod(target, mode)

            with patch.object(configure.os, "chmod", side_effect=failing_chmod):
                with self.assertRaises(PermissionError):
                    configure.configure(path, "abc123")
            self.assertEqual(path.read_text(), original)
            self.assertEqual(list(Path(tmp).glob("*.backup-*")), [])

    # --- #13: odtwarzanie config.yml po przerwanym zapisie --------------------------

    def test_broken_config_is_recognised_by_its_content(self):
        good = "ports: {dns: 53, http: 4000}\nblocking: {loading: {strategy: fast}}\n"
        self.assertIsNone(configure.config_problem(good))
        self.assertIn("pusty", configure.config_problem(""))
        self.assertIn("pusty", configure.config_problem("   \n"))
        # Ucięty plik: parser YAML nie potrafi go odczytać.
        self.assertIsNotNone(configure.config_problem("ports: {dns: 53, http: 4000\n"))
        # Plik bez opcjonalnych sekcji jest poprawny: Blocky użyje wartości domyślnych,
        # więc nie jest to powód do odtworzenia pliku z kopii.
        self.assertIsNone(configure.config_problem("ports: {dns: 53, http: 4000}\n"))
        # Sekcja, która nie jest mapą YAML, to już uszkodzenie.
        self.assertIn("mapą YAML", configure.config_problem("ports: 5\n"))
        self.assertIn("mapą YAML", configure.config_problem("blocking: true\n"))
        self.assertIn("mapą YAML", configure.config_problem("blocking: {loading: 7}\n"))
        self.assertIn("nie jest mapą YAML", configure.config_problem("just a string\n"))

    def test_broken_config_is_restored_from_the_newest_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("")
            (Path(tmp) / "config.yml.backup-20260101T000000000000Z").write_text(
                "ports: {dns: 53, http: 4000}\nblocking: {loading: {strategy: fast}}\n")
            (Path(tmp) / "config.yml.backup-20260102T000000000000Z").write_text(
                "ports: {dns: 53, http: 4000}\nblocking: {loading: {strategy: fast}}\n"
                "pprof: {enable: false}\n")
            inode = path.stat().st_ino
            with patch.object(configure.sys, "stderr", io.StringIO()) as errors:
                restored = configure.recover_config(path)
            self.assertEqual(restored, Path(tmp) / "config.yml.backup-20260102T000000000000Z")
            self.assertIn("pprof", path.read_text())
            # Kontener montuje config.yml po inode: podmiana pliku zerwałaby montowanie.
            self.assertEqual(path.stat().st_ino, inode)
            self.assertIn("przywrócono", errors.getvalue())

    def test_broken_config_without_a_backup_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("")
            with self.assertRaises(ValueError) as caught:
                configure.recover_config(path)
            self.assertIn("brak kopii", str(caught.exception))

    def test_broken_backup_is_not_restored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("")
            (Path(tmp) / "config.yml.backup-20260101T000000000000Z").write_text("ports: {")
            with self.assertRaises(ValueError) as caught:
                configure.recover_config(path)
            self.assertIn("też jest uszkodzona", str(caught.exception))

    def test_read_only_mode_reports_a_broken_config_without_restoring_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("")
            (Path(tmp) / "config.yml.backup-20260101T000000000000Z").write_text(
                "ports: {dns: 53, http: 4000}\nblocking: {loading: {strategy: fast}}\n")
            with patch.object(configure.sys, "stderr", io.StringIO()) as errors:
                restored = configure.recover_config(path, read_only=True)
            self.assertIsNone(restored)
            self.assertEqual(path.read_text(), "")
            self.assertIn("pusty", errors.getvalue())

    def test_newest_backup_sorts_by_the_stamp_not_by_the_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("")
            # Znaczniki o różnej szerokości: sortowanie po napisie wybrałoby krótszy.
            (Path(tmp) / "config.yml.backup-20260102T000000Z").write_text("nowszy\n")
            (Path(tmp) / "config.yml.backup-20260101T000000123456Z").write_text("starszy\n")
            self.assertEqual(configure.newest_backup(path),
                             Path(tmp) / "config.yml.backup-20260102T000000Z")

    # --- R6: brak sekcji to ostrzeżenie, uszkodzona struktura to powód do odtworzenia ---

    def test_config_without_the_optional_sections_is_only_a_warning(self):
        # Schemat Blocky nie wymaga żadnej sekcji (`ports.dns` ma wartość domyślną 53),
        # więc brak `ports` albo `blocking.loading` to ostrzeżenie: pliku nie nadpisujemy
        # treścią kopii i aktualizacji nie odmawiamy.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            original = "upstreams:\n  - 1.1.1.1\n"
            path.write_text(original)
            (Path(tmp) / "config.yml.backup-20260101T000000000000Z").write_text(
                "ports: {dns: 53, http: 4000}\n")
            with patch.object(configure.sys, "stderr", io.StringIO()) as errors:
                restored = configure.recover_config(path)
            self.assertIsNone(restored)
            self.assertEqual(path.read_text(), original)
            self.assertIn("nie ma sekcji", errors.getvalue())
            self.assertIn("wartości domyślnych", errors.getvalue())

    def test_missing_sections_are_named(self):
        self.assertEqual(configure.missing_sections("upstreams: [1.1.1.1]\n"),
                         ["ports", "blocking.loading"])
        self.assertEqual(configure.missing_sections("ports: {dns: 53}\n"), ["blocking.loading"])
        self.assertEqual(configure.missing_sections("ports: {dns: 53}\nblocking: {loading: {}}\n"), [])

    # --- R6: uszkodzona najnowsza kopia nie blokuje odzysku ---------------------------

    def test_older_good_backup_is_used_when_the_newest_one_is_broken(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("")
            (Path(tmp) / "config.yml.backup-20260101T000000000000Z").write_text(
                "ports: {dns: 53, http: 4000}\nblocking: {loading: {strategy: fast}}\n")
            (Path(tmp) / "config.yml.backup-20260102T000000000000Z").write_text("ports: {")
            with patch.object(configure.sys, "stderr", io.StringIO()) as errors:
                restored = configure.recover_config(path)
            self.assertEqual(restored, Path(tmp) / "config.yml.backup-20260101T000000000000Z")
            self.assertIn("blocking", path.read_text())
            self.assertIn("przywrócono", errors.getvalue())

    def test_restored_config_gets_the_password_from_mariadb_env(self):
        # Przywracana treść niesie DSN z hasłem sprzed zmiany: hasło przepisujemy
        # z mariadb.env, bo inaczej dziennik zapytań przestałby działać po cichu.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "blocky"
            (base / "monitoring").mkdir(parents=True)
            (base / "monitoring" / "mariadb.env").write_text(
                "MARIADB_DATABASE=blocky\nMARIADB_USER=blocky\nMARIADB_PASSWORD=nowe-haslo\n")
            path = base / "config.yml"
            path.write_text("")
            (base / "config.yml.backup-20260101T000000000000Z").write_text(
                "ports: {dns: 53, http: 4000}\n"
                "queryLog: {type: mysql, target: 'blocky:stare-haslo@tcp(127.0.0.1:3307)/blocky'}\n")
            with patch.object(configure.sys, "stderr", io.StringIO()) as errors:
                configure.recover_config(path)
            self.assertIn("nowe-haslo", path.read_text())
            self.assertNotIn("stare-haslo", path.read_text())
            self.assertIn("mariadb.env", errors.getvalue())

    def test_a_url_dsn_gets_the_password_rewritten_in_place(self):
        # DSN w formie URL ma dwukropek w schemacie. Parser biorący pierwszy dwukropek z całego
        # napisu widział użytkownika `postgres` i hasło `//blocky:stare`, więc przepisanie hasła
        # zapisywało `postgres:nowe-haslo@…` — DSN bez użytkownika, którego Blocky nie wczyta.
        content = ("ports: {dns: 53, http: 4000}\n"
                   "queryLog: {type: postgresql, "
                   "target: 'postgres://blocky:stare@127.0.0.1:5432/blocky'}\n")
        new_content, changed = configure.restore_dsn_password(content, "nowe-haslo")
        self.assertTrue(changed)
        self.assertIn("postgres://blocky:nowe-haslo@127.0.0.1:5432/blocky", new_content)
        self.assertNotIn("stare", new_content)

    def test_split_dsn_reads_the_url_form_like_the_restore_script(self):
        # restore.sh rozpoznaje adres URL po `://` (dwukropek w schemacie nie jest separatorem
        # hasła). Parser w configure.py musi dawać ten sam wynik: odtwarzanie konfiguracji
        # przepisuje hasło w DSN-ie, który operator mógł zapisać w jednej z obu form.
        self.assertEqual(configure.split_dsn("postgres://blocky:haslo@127.0.0.1:5432/blocky"),
                         ("postgres://blocky", "haslo", "127.0.0.1:5432/blocky"))
        self.assertEqual(configure.split_dsn("blocky:haslo@tcp(127.0.0.1:3307)/blocky"),
                         ("blocky", "haslo", "tcp(127.0.0.1:3307)/blocky"))
        # `://` w haśle nie jest schematem, a `@` w haśle i w nazwie bazy nie jest separatorem.
        self.assertEqual(configure.split_dsn("blocky:ha://slo@tcp(127.0.0.1:3307)/blocky"),
                         ("blocky", "ha://slo", "tcp(127.0.0.1:3307)/blocky"))
        self.assertEqual(configure.split_dsn("blocky:has@lo@tcp(127.0.0.1:3307)/blo@cky"),
                         ("blocky", "has@lo", "tcp(127.0.0.1:3307)/blo@cky"))
        # Brak hasła przed `@`: format, którego nie rozumiemy — niczego nie przepisujemy.
        self.assertIsNone(configure.split_dsn("blocky@tcp(127.0.0.1:3307)/blocky"))

    def test_restored_config_without_a_password_source_keeps_the_dsn(self):
        # Bez mariadb.env nie ma hasła do przepisania: DSN zostaje jak był, ale operator
        # dostaje ostrzeżenie, zamiast cichego wyłączenia dziennika zapytań.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("")
            (Path(tmp) / "config.yml.backup-20260101T000000000000Z").write_text(
                "ports: {dns: 53, http: 4000}\n"
                "queryLog: {type: mysql, target: 'blocky:stare-haslo@tcp(127.0.0.1:3307)/blocky'}\n")
            with patch.object(configure.sys, "stderr", io.StringIO()) as errors:
                configure.recover_config(path)
            self.assertIn("stare-haslo", path.read_text())
            self.assertIn("mariadb.env", errors.getvalue())

    def test_recovery_without_a_dsn_does_not_warn_about_the_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("")
            (Path(tmp) / "config.yml.backup-20260101T000000000000Z").write_text(
                "ports: {dns: 53, http: 4000}\n")
            with patch.object(configure.sys, "stderr", io.StringIO()) as errors:
                configure.recover_config(path)
            self.assertNotIn("mariadb.env", errors.getvalue())

    def test_recovery_keeps_a_copy_of_the_replaced_content(self):
        # Zastępowana treść musi zostać na dysku: bez tej kopii odzysk nie miałby skąd wrócić.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            broken = "ports: {dns: 53, http: 4000\n"
            path.write_text(broken)
            (Path(tmp) / "config.yml.backup-20260101T000000000000Z").write_text(
                "ports: {dns: 53, http: 4000}\nblocking: {loading: {strategy: fast}}\n")
            with patch.object(configure.sys, "stderr", io.StringIO()):
                configure.recover_config(path)
            copies = list(Path(tmp).glob("config.yml.pre-recover-*"))
            self.assertEqual(len(copies), 1)
            self.assertEqual(copies[0].read_text(), broken)
            # Kopia niesie DSN z hasłem bazy, więc musi być zamknięta dla innych użytkowników.
            self.assertEqual(copies[0].stat().st_mode & 0o777, 0o600)

    # --- R6: rekurencyjny alias YAML nie może wywracać aktualizacji -------------------

    def test_recursive_yaml_alias_is_rejected(self):
        # `x: &x [*x]` tworzy prawdziwie cykliczną strukturę: porównanie dwóch takich
        # dokumentów kończyło się RecursionError.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yml"
            path.write_text("x: &x [*x]\nports: {dns: 53, http: 4000}\n")
            with self.assertRaises(ValueError) as caught:
                configure.configure(path, "abc123")
            self.assertIn("Rekurencyjny alias", str(caught.exception))
            self.assertEqual(path.read_text(), "x: &x [*x]\nports: {dns: 53, http: 4000}\n")

    def test_recursive_yaml_alias_is_reported_as_an_unreadable_config(self):
        problem = configure.config_problem("x: &x [*x]\nports: {dns: 53, http: 4000}\n")
        self.assertIsNotNone(problem)
        self.assertIn("rekurencyjny alias", problem)

    def test_recursive_yaml_alias_does_not_crash_the_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "config.yml").write_text("x: &x [*x]\nports: {dns: 53, http: 4000}\n")
            result = subprocess.run(
                [sys.executable, str(ROOT / "scripts/configure.py"), "config",
                 "--directory", str(base), "--config", str(base / "config.yml")],
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertNotIn("Traceback", result.stderr)
            self.assertIn("Rekurencyjny alias", result.stderr)

    # --- R6: duplikat klucza hasła w pliku env jest odmową ----------------------------

    def test_single_password_key_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mariadb.env"
            path.write_text("MARIADB_DATABASE=blocky\nMARIADB_USER=blocky\n"
                            "MARIADB_PASSWORD=jedyne\n")
            self.assertEqual(configure.read_env(path)["MARIADB_PASSWORD"], "jedyne")
            self.assertEqual(configure.validated_password(path), "jedyne")

    def test_duplicate_password_key_is_rejected_with_the_line_number(self):
        # Dwa wpisy `MARIADB_PASSWORD` dają dwa różne hasła zależnie od tego, który
        # czytający weźmie (configure.py bierze ostatni, restore.sh pierwszy).
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mariadb.env"
            path.write_text("MARIADB_DATABASE=blocky\nMARIADB_USER=blocky\n"
                            "MARIADB_PASSWORD=pierwsze\nMARIADB_PASSWORD=drugie\n")
            with self.assertRaises(ValueError) as caught:
                configure.read_env(path)
            self.assertIn("mariadb.env", str(caught.exception))
            self.assertIn("linia 4", str(caught.exception))
            self.assertIn("MARIADB_PASSWORD", str(caught.exception))

    def test_duplicate_of_another_key_is_still_allowed(self):
        # Odrzucamy tylko duplikaty kluczy haseł: pozostałe zmienne są nieszkodliwe.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "grafana.env"
            path.write_text("GF_SECURITY_ADMIN_PASSWORD=raz\nGF_SECURITY_ADMIN_PASSWORD=dwa\n")
            self.assertEqual(configure.read_env(path)["GF_SECURITY_ADMIN_PASSWORD"], "dwa")


if __name__ == "__main__":
    unittest.main()
