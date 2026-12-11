import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'check-containers.py'

DOCKER = """#!/bin/sh
if [ -n "$DOCKER_DAEMON_DOWN" ]; then
  echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?" >&2
  exit 1
fi
if [ "$1" = image ] && [ "$2" = inspect ]; then
  file="$FIXTURES/image-$3.json"
  missing=image
elif [ "$1" = inspect ]; then
  file="$FIXTURES/container-$2.json"
  missing=container
else
  exit 1
fi
if [ ! -f "$file" ]; then
  echo "Error: No such $missing: $2" >&2
  exit 1
fi
cat "$file"
exit 0
"""


def volume(name, target):
    return {'Type': 'volume', 'Name': name, 'Destination': target}


def container(image, mounts, labels=None, env=None, network='host', image_id='sha256:aaa'):
    return {
        'Config': {'Image': image, 'Labels': labels, 'Env': env},
        'HostConfig': {'NetworkMode': network},
        'Mounts': mounts,
        'Image': image_id,
        'State': {'Running': True},
    }


def image(repo_tags, repo_digests=(), image_id='sha256:aaa'):
    return {'Id': image_id, 'RepoTags': list(repo_tags), 'RepoDigests': list(repo_digests)}


class CheckContainersTests(unittest.TestCase):
    """check-containers.py: pochodzenie obrazu, montowania i hasło bazy."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        (self.folder / 'docker').write_text(DOCKER)
        (self.folder / 'docker').chmod(0o755)
        self.monitoring = self.folder / 'monitoring'
        self.monitoring.mkdir()
        # mariadb.env niesie tożsamość bazy: baza i użytkownik to zawsze `blocky`.
        (self.monitoring / 'mariadb.env').write_text(
            'MARIADB_PASSWORD=sekret\nMARIADB_USER=blocky\nMARIADB_DATABASE=blocky\n')

    def write(self, name, data):
        # `docker inspect` zwraca listę obiektów, więc atrapa ma ten sam kształt.
        (self.folder / f'container-{name}.json').write_text(json.dumps([data]))

    def write_image(self, data, image_id='sha256:aaa'):
        (self.folder / f'image-{image_id}.json').write_text(json.dumps([data]))

    def run_check(self, *args, daemon_down=False):
        env = dict(os.environ, PATH=f'{self.folder}:{os.environ["PATH"]}', FIXTURES=str(self.folder))
        if daemon_down:
            env['DOCKER_DAEMON_DOWN'] = '1'
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=env,
                              capture_output=True, text=True)

    def write_database(self, image_ref='mariadb:11.4.14', labels=None, env=None, mounts=None,
                       image_id='sha256:aaa'):
        self.write('blocky-db', container(
            image_ref,
            [volume('blocky_db_data', '/var/lib/mysql')] if mounts is None else mounts,
            labels=labels,
            env=(['MARIADB_PASSWORD=sekret', 'MARIADB_USER=blocky',
                  'MARIADB_DATABASE=blocky'] if env is None else env),
            image_id=image_id))

    def write_blocky(self, image_ref='ghcr.io/0xerr0r/blocky:v0.38.0', labels=None, network='host',
                     mounts=None, image_id='sha256:aaa'):
        if mounts is None:
            mounts = [{'Type': 'bind', 'Source': '/opt/blocky/config.yml', 'Destination': '/app/config.yml'},
                      volume('blocky_cache', '/app/cache')]
        self.write('blocky', container(image_ref, mounts, labels=labels, network=network,
                                       image_id=image_id))

    def test_known_image_with_expected_volume_passes(self):
        self.write_database()
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_containers_are_skipped(self):
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_foreign_image_with_managed_label_is_refused(self):
        # Sama etykieta nie wystarcza: obraz z obcego repozytorium nie może przejść.
        self.write_database(image_ref='evil/mariadb:latest', labels={'io.blockysetup.managed': 'true'})
        self.write_image(image(['evil/mariadb:latest']))
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 1)
        self.assertIn('ma inną konfigurację', result.stderr)

    def test_container_created_by_our_updater_passes_on_image_origin(self):
        # update.py tworzy kontenery z referencją po identyfikatorze obrazu.
        self.write_database(image_ref='sha256:aaa', labels={'io.blockysetup.managed': 'true'})
        self.write_image(image(['mariadb:11.4.14'], ['mariadb@sha256:bbb']))
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_digest_reference_without_known_origin_is_refused(self):
        self.write_database(image_ref='sha256:aaa', labels={'io.blockysetup.managed': 'true'})
        self.write_image(image(['evil/mariadb:latest']))
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 1)
        self.assertIn('ma inną konfigurację', result.stderr)

    def test_null_mounts_do_not_crash(self):
        # Docker zwraca `Mounts: null` dla kontenera bez montowań — to nie może być TypeError.
        self.write('blocky-db', container('mariadb:11.4.14', None, env=['MARIADB_PASSWORD=sekret']))
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 1)
        self.assertIn('ma inną konfigurację', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_null_labels_do_not_crash(self):
        self.write('blocky-db', container('mariadb:11.4.14', [volume('blocky_db_data', '/var/lib/mysql')],
                                          labels=None,
                                          env=['MARIADB_PASSWORD=sekret', 'MARIADB_USER=blocky',
                                               'MARIADB_DATABASE=blocky']))
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unreadable_container_json_is_reported(self):
        (self.folder / 'container-blocky-db.json').write_text('to nie jest JSON')
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie udało się odczytać kontenera blocky-db', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_daemon_error_is_refused_instead_of_skipping_the_container(self):
        # Demon nie odpowiada: to nie jest „brak kontenera”, lecz stan nieznany.
        # Kontener o nieznanym stanie może działać na wolumenie bazy, więc nie wolno
        # go pominąć i przejść dalej.
        self.write_database()
        result = self.run_check(str(self.monitoring), daemon_down=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie potwierdził stanu kontenera', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_missing_container_is_skipped_but_the_daemon_error_is_not(self):
        # Brak kontenera to brak obiektu (demon sam to potwierdza) — pomijamy go.
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_directory_argument_is_a_usage_error(self):
        result = self.run_check()
        self.assertEqual(result.returncode, 2)
        self.assertIn('podaj katalog monitoringu albo --blocky', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_database_password_mismatch_is_refused(self):
        self.write_database(env=['MARIADB_PASSWORD=inne'])
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 1)
        self.assertIn('hasło istniejącej bazy nie zgadza się', result.stderr)

    def test_database_without_password_in_env_is_refused(self):
        self.write_database(env=['MARIADB_ROOT_PASSWORD=root'])
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie można potwierdzić hasła', result.stderr)

    def test_missing_mariadb_env_is_reported(self):
        self.write_database()
        (self.monitoring / 'mariadb.env').unlink()
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie można odczytać hasła z mariadb.env', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_blocky_without_container_passes(self):
        result = self.run_check('--blocky')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_blocky_with_tag_image_passes(self):
        self.write_blocky()
        result = self.run_check('--blocky')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_legacy_blocky_mirror_passes(self):
        self.write_blocky(image_ref='spx01/blocky:v0.35.0')
        result = self.run_check('--blocky')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_blocky_created_by_our_updater_passes(self):
        self.write_blocky(image_ref='sha256:aaa', labels={'io.blockysetup.managed': 'true'})
        self.write_image(image(['ghcr.io/0xerr0r/blocky:v0.38.0']))
        result = self.run_check('--blocky')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_blocky_with_foreign_image_is_refused(self):
        self.write_blocky(image_ref='sha256:aaa', labels={'io.blockysetup.managed': 'true'})
        self.write_image(image(['evil/blocky:latest']))
        result = self.run_check('--blocky')
        self.assertEqual(result.returncode, 1)
        self.assertIn('musi używać obrazu ghcr.io/0xerr0r/blocky', result.stderr)

    def test_blocky_without_managed_label_and_digest_reference_is_refused(self):
        self.write_blocky(image_ref='sha256:aaa')
        self.write_image(image(['ghcr.io/0xerr0r/blocky:v0.38.0']))
        result = self.run_check('--blocky')
        self.assertEqual(result.returncode, 1)
        self.assertIn('musi używać obrazu', result.stderr)

    def test_blocky_without_host_network_is_refused(self):
        self.write_blocky(network='bridge')
        result = self.run_check('--blocky')
        self.assertEqual(result.returncode, 1)
        self.assertIn('host network', result.stderr)

    def test_blocky_without_config_mount_is_refused(self):
        self.write_blocky(mounts=[volume('blocky_cache', '/app/cache')])
        result = self.run_check('--blocky')
        self.assertEqual(result.returncode, 1)
        self.assertIn('/opt/blocky/config.yml', result.stderr)

    def test_blocky_without_cache_volume_is_refused(self):
        self.write_blocky(mounts=[{'Type': 'bind', 'Source': '/opt/blocky/config.yml',
                                   'Destination': '/app/config.yml'}])
        result = self.run_check('--blocky')
        self.assertEqual(result.returncode, 1)
        self.assertIn('blocky_cache', result.stderr)

    def test_blocky_mode_does_not_need_the_monitoring_directory(self):
        self.write_blocky()
        result = self.run_check('--blocky')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('mariadb.env', result.stderr)


    def test_database_without_user_and_database_is_refused(self):
        # Brak tożsamości w env kontenera: wolumen mógł zostać zainicjalizowany inną
        # bazą, a rozjazd wyszedłby dopiero po wymianie kontenera.
        self.write_database(env=['MARIADB_PASSWORD=sekret'])
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 1)
        self.assertIn('MARIADB_USER', result.stderr)

    def test_database_with_foreign_user_is_refused(self):
        self.write_database(env=['MARIADB_PASSWORD=sekret', 'MARIADB_USER=other',
                                 'MARIADB_DATABASE=blocky'])
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 1)
        self.assertIn('MARIADB_USER', result.stderr)

    def test_mariadb_env_without_identity_is_refused(self):
        self.write_database()
        (self.monitoring / 'mariadb.env').write_text('MARIADB_PASSWORD=sekret\n')
        result = self.run_check(str(self.monitoring))
        self.assertEqual(result.returncode, 1)
        self.assertIn('MARIADB_USER', result.stderr)


if __name__ == '__main__':
    unittest.main()
