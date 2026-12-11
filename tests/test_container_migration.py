import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class MigrationTests(unittest.TestCase):
    def run_guard(self, image="mariadb:11.4", volume="blocky_db_data", password="original", labels=None,
                  image_tags=("mariadb:11.4",), identity=True):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "mariadb.env").write_text("MARIADB_PASSWORD=original\nMARIADB_USER=blocky\n"
                                               "MARIADB_DATABASE=blocky\n")
            environment = ["MARIADB_PASSWORD=" + password]
            if identity:
                environment += ["MARIADB_USER=blocky", "MARIADB_DATABASE=blocky"]
            container = {"Config": {"Image": image, "Labels": labels,
                                      "Env": environment},
                         "Image": "sha256:abc",
                         "Mounts": [{"Type": "volume", "Name": volume, "Destination": "/var/lib/mysql"}]}
            (folder / "container.json").write_text(json.dumps([container]))
            (folder / "image.json").write_text(json.dumps([{"Id": "sha256:abc", "RepoTags": list(image_tags),
                                                            "RepoDigests": []}]))
            docker = folder / "docker"
            docker.write_text("#!/bin/sh\n"
                              'if [ "$1" = image ] && [ "$2" = inspect ]; then cat "$IMAGE_FIXTURE"; exit 0; fi\n'
                              'if [ "$2" != blocky-db ]; then echo "Error: No such container: $2" >&2; exit 1; fi\n'
                              'cat "$FIXTURE"\n')
            docker.chmod(0o755)
            env = dict(os.environ, PATH=str(folder) + ":" + os.environ["PATH"],
                       FIXTURE=str(folder / "container.json"),
                       IMAGE_FIXTURE=str(folder / "image.json"))
            return subprocess.run([sys.executable, str(ROOT / "scripts/check-containers.py"), str(folder)],
                                  env=env, capture_output=True, text=True)

    def test_adopts_previous_manual_database(self):
        self.assertEqual(self.run_guard().returncode, 0)

    def test_rejects_unrelated_volume(self):
        self.assertNotEqual(self.run_guard(volume="another_database").returncode, 0)

    def test_rejects_wrong_credentials_without_printing_password(self):
        result = self.run_guard(password="private-secret")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("private-secret", result.stderr)
        self.assertNotIn("original", result.stderr)

    def test_rerun_accepts_installer_image_id(self):
        self.assertEqual(self.run_guard(image="sha256:abc", labels={"io.blockysetup.managed": "true"}).returncode, 0)

    def test_rerun_rejects_foreign_image_with_managed_label(self):
        # Sama etykieta nie wystarcza: obraz musi naprawdę pochodzić ze znanego repozytorium.
        result = self.run_guard(image="sha256:abc", labels={"io.blockysetup.managed": "true"},
                                image_tags=("evil/mariadb:latest",))
        self.assertNotEqual(result.returncode, 0)

    def test_rejects_container_without_blocky_identity(self):
        # Tożsamość bazy opisuje, na czym zainicjalizowano wolumen: kontener bez niej
        # (albo z inną) pasuje do innego zestawu danych niż mariadb.env.
        self.assertNotEqual(self.run_guard(identity=False).returncode, 0)
