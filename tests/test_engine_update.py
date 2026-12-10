import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).parents[1]
MOCK = '''#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ['ENGINE_TEST_LOG'], 'a') as f:
    f.write(json.dumps([name, *args]) + '\\n')
mode = os.environ.get('ENGINE_TEST_MODE', '')
if name == 'dpkg-query':
    if args[-1] in ('docker-ce', 'docker-ce-cli'):
        print('installed\\t2.0.0')
    elif args[0] == '-W' and len(args) > 3:
        print('docker-ce\\t3.0.0')
    else:
        sys.exit(1)
elif name == 'apt-mark':
    if mode == 'hold': print('docker-ce-cli')
elif name == 'apt-cache':
    if mode == 'mixed':
        # Obca gałąź i obca architektura mają wyższą wersję, ale nie wolno ich wybrać.
        print(args[-1] + ' | 9.0.0 | https://download.docker.com/linux/debian bookworm/stable amd64 Packages')
        print(args[-1] + ' | 3.0.0 | https://download.docker.com/linux/debian trixie/stable arm64 Packages')
    elif mode != 'missing':
        candidate = '2.0.0' if mode == 'same' else '3.0.0'
        codename = os.environ.get('ENGINE_TEST_REPO_CODENAME', 'trixie')
        arch = os.environ.get('ENGINE_TEST_REPO_ARCH', 'arm64')
        print(args[-1] + ' | ' + candidate + ' | https://download.docker.com/linux/debian ' + codename + '/stable ' + arch + ' Packages')
        print(args[-1] + ' | 4.0.0-rc | https://download.docker.com/linux/debian ' + codename + '/test ' + arch + ' Packages')
elif name == 'dpkg':
    if args[:1] == ['--print-architecture']:
        print(os.environ.get('ENGINE_TEST_ARCH', 'arm64'))
        sys.exit(0)
    sys.exit(subprocess.run(['/usr/bin/dpkg', *args]).returncode)
elif name == 'docker':
    if args[:2] == ['context', 'inspect']: print('unix:///var/run/docker.sock')
    elif args[0] == 'version': print('test-version')
    elif args[0] == 'ps':
        if mode == 'foreign-container':
            if '-a' in args:
                print('my-sidecar\\tUp 2 minutes')
            else:
                # Licznik rozróżnia listę sprzed aktualizacji od listy po aktualizacji:
                # obcy kontener znika z `docker ps` między tymi dwoma zrzutami.
                counter = os.environ['ENGINE_TEST_STATE']
                count = 0
                if os.path.exists(counter):
                    count = int(open(counter).read().strip() or 0)
                with open(counter, 'w') as handle:
                    handle.write(str(count + 1))
                if count == 0:
                    print('my-sidecar')
    elif args[0] == 'info' and os.path.exists(os.environ['ENGINE_TEST_DOWN']): sys.exit(1)
elif name == 'systemctl':
    # Nieudany postinst zostawia demona wyłączonego: start zawodzi, a `docker info` przestaje działać.
    if args[:2] == ['start', 'docker'] and mode == 'daemon-down':
        open(os.environ['ENGINE_TEST_DOWN'], 'w').close()
        sys.exit(1)
elif name == 'apt-get':
    if mode == 'apt-fail' and '-y' in args: sys.exit(1)
'''

# Atrapa kontroli zegara: skrypt woła ją przez `bash`, więc musi być zwykłym skryptem sh.
CLOCK_STUB = ('#!/bin/sh\n'
              'echo "[\\"time-sync\\", \\"$1\\"]" >> "$ENGINE_TEST_LOG"\n'
              'if [ "$ENGINE_TEST_MODE" = clock-fail ]; then\n'
              "  echo 'Zegar hosta nie jest zsynchronizowany' >&2\n"
              '  exit 1\n'
              'fi\n'
              'exit 0\n')


@unittest.skipUnless(os.geteuid() == 0, 'Script requires root')
class EngineUpdateTests(unittest.TestCase):
    def run_script(self, mode='', check=True, codename='trixie', arch='arm64',
                   repo_codename='trixie', repo_arch='arm64', seed_backups=(),
                   keep_engine_backups=None):
        with tempfile.TemporaryDirectory() as directory:
            task = Path(directory)
            binary = task / 'bin'
            binary.mkdir()
            for name in ('apt-get', 'apt-cache', 'dpkg-query', 'dpkg', 'apt-mark', 'docker',
                         'systemctl', 'sleep'):
                p = binary / name
                p.write_text(MOCK)
                p.chmod(0o755)
            os_release = 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\n'
            if codename is not None:
                os_release += f'VERSION_CODENAME={codename}\n'
            (task / 'os-release').write_text(os_release)
            if seed_backups:
                # Starsze kopie Engine sprzątane po udanej aktualizacji.
                backups = task / 'backups'
                backups.mkdir(exist_ok=True)
                for name in seed_backups:
                    (backups / name).mkdir()
            script = task / 'engine.sh'
            script.write_text((ROOT / 'update-docker-engine.sh').read_text()
                              .replace('/run/blockysetup-update.lock', str(task / 'lock'))
                              .replace('/opt/docker-engine-backups', str(task / 'backups'))
                              .replace('/etc/os-release', str(task / 'os-release')))
            # Atrapa kontroli zegara: skrypt szuka jej obok siebie, w scripts/.
            (task / 'scripts').mkdir()
            stub = task / 'scripts' / 'time-sync.sh'
            stub.write_text(CLOCK_STUB)
            stub.chmod(0o755)
            env = dict(os.environ, PATH=str(binary) + ':' + os.environ['PATH'],
                       ENGINE_TEST_LOG=str(task / 'calls'), ENGINE_TEST_MODE=mode,
                       ENGINE_TEST_ARCH=arch, ENGINE_TEST_REPO_CODENAME=repo_codename,
                       ENGINE_TEST_REPO_ARCH=repo_arch, ENGINE_TEST_DOWN=str(task / 'daemon-down'),
                       ENGINE_TEST_STATE=str(task / 'ps-counter'))
            env.pop('DOCKER_HOST', None)
            env.pop('DOCKER_CONTEXT', None)
            if keep_engine_backups is not None:
                env['BLOCKYSETUP_KEEP_ENGINE_BACKUPS'] = str(keep_engine_backups)
            result = subprocess.run(['bash', str(script), *(['--check'] if check else [])],
                                    env=env, capture_output=True, text=True)
            calls = [json.loads(line) for line in (task / 'calls').read_text().splitlines()]
            backups = list((task / 'backups').glob('*/packages-before.txt')) if (task / 'backups').exists() else []
            return result, calls, bool(backups)

    def test_check_only_simulates_and_does_not_restart(self):
        result, calls, backup = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c[0] == 'apt-get' and '--simulate' in c for c in calls))
        self.assertFalse(any(c[0] == 'apt-get' and '-y' in c for c in calls))
        self.assertFalse(any(c[:2] == ['systemctl', 'start'] for c in calls))
        self.assertFalse(backup)

    def test_update_pins_only_installed_packages_and_keeps_no_remove(self):
        result, calls, backup = self.run_script(check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        install = next(c for c in calls if c[0] == 'apt-get' and '-y' in c)
        self.assertIn('--only-upgrade', install)
        self.assertIn('--no-remove', install)
        self.assertEqual(install[-2:], ['docker-ce=3.0.0', 'docker-ce-cli=3.0.0'])
        self.assertFalse(any('upgrade' in c or 'full-upgrade' in c for c in calls))
        self.assertTrue(backup)

    def test_hold_is_not_removed_and_no_install_occurs(self):
        result, calls, _ = self.run_script('hold', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('hold', result.stderr)
        self.assertFalse(any(c[0] == 'apt-get' and 'install' in c for c in calls))
        self.assertNotIn(['apt-mark', 'unhold'], [c[:2] for c in calls])

    def test_missing_official_stable_source_aborts(self):
        result, calls, _ = self.run_script('missing', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(c[0] == 'apt-get' and 'install' in c for c in calls))

    def test_current_version_does_not_restart(self):
        result, calls, backup = self.run_script('same', check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c[:2] == ['systemctl', 'start'] for c in calls))
        self.assertFalse(backup)

    def test_apt_failure_restarts_daemon_and_does_not_claim_success(self):
        result, calls, backup = self.run_script('apt-fail', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('nie powiodła', result.stderr)
        self.assertTrue(backup)
        # A failed postinst can leave the daemon stopped; DNS must not stay down.
        self.assertIn(['systemctl', 'start', 'docker'], calls)

    def test_mixed_sources_pin_only_the_matching_release_and_architecture(self):
        # Wyższa wersja z obcej gałęzi i architektury nie może zostać wybrana.
        result, calls, _ = self.run_script('mixed', check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        install = next(c for c in calls if c[0] == 'apt-get' and '-y' in c)
        self.assertEqual(install[-2:], ['docker-ce=3.0.0', 'docker-ce-cli=3.0.0'])

    def test_candidate_from_another_release_is_rejected(self):
        result, calls, _ = self.run_script(codename='bookworm', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('bookworm/arm64', result.stderr)
        self.assertFalse(any(c[0] == 'apt-get' and 'install' in c for c in calls))

    def test_candidate_for_another_architecture_is_rejected(self):
        result, calls, _ = self.run_script(arch='amd64', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('trixie/amd64', result.stderr)
        self.assertFalse(any(c[0] == 'apt-get' and 'install' in c for c in calls))

    def test_missing_codename_aborts_before_touching_apt(self):
        result, calls, _ = self.run_script(codename=None, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('codename', result.stderr)
        self.assertFalse(any(c[0] == 'apt-get' for c in calls))

    def test_failed_daemon_start_still_reports_the_backup_path(self):
        result, calls, backup = self.run_script('daemon-down', check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn(['systemctl', 'start', 'docker'], calls)
        self.assertIn('Docker nie odpowiada', result.stderr)
        self.assertIn('Kopia:', result.stderr)
        self.assertTrue(backup)

    def test_clock_is_checked_before_the_package_lists_are_refreshed(self):
        # Po zaniku prądu zegar potrafi wskazywać czas sprzed resetu, a wtedy walidacja
        # certyfikatów wywraca `apt-get update` po HTTPS.
        result, calls, _ = self.run_script(check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        clock = next(index for index, call in enumerate(calls) if call[0] == 'time-sync')
        update = next(index for index, call in enumerate(calls)
                      if call[0] == 'apt-get' and 'update' in call)
        self.assertLess(clock, update)
        # Tryb zapisu doinstalowuje zależności zegara, tak jak install.sh i update.sh.
        self.assertEqual(calls[clock][1], '--ensure-deps')

    def test_check_mode_uses_the_read_only_clock_check(self):
        # Podgląd nie może niczego zmieniać na hoście, więc zegar sprawdzamy tylko
        # do odczytu.
        result, calls, _ = self.run_script(check=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        clock = next(call for call in calls if call[0] == 'time-sync')
        self.assertEqual(clock[1], '--check')

    def test_unsynchronised_clock_stops_the_update_before_apt(self):
        result, calls, _ = self.run_script('clock-fail', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('zegar', result.stderr.lower())
        self.assertFalse(any(call[0] == 'apt-get' for call in calls))

    def test_unrelated_containers_do_not_fail_the_update(self):
        # Skrypt odzyskuje wyłącznie cztery usługi BlockySetup: obcy kontener (np.
        # uruchomiony ręcznie z --restart=no) nie może wykładać aktualizacji.
        result, calls, _ = self.run_script('foreign-container', check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('my-sidecar', result.stderr)

    def test_old_engine_backups_are_pruned_after_a_successful_update(self):
        # Każda udana aktualizacja tworzy nowy katalog kopii, a sprzątanie ich nigdy nie
        # następowało — katalog rósł bez limitu.
        result, calls, backup = self.run_script(
            check=False, keep_engine_backups=3,
            seed_backups=('20260101T000000-1', '20260102T000000-2', '20260103T000000-3',
                          '20260104T000000-4', '20260105T000000-5', 'not-a-backup'))
        self.assertEqual(result.returncode, 0, result.stderr)
        removed = [line for line in result.stdout.splitlines()
                   if 'Usunięto starą kopię Dockera' in line]
        # Zostają najnowsze trzy (dwie stare + świeża kopia aktualizacji), reszta znika.
        self.assertEqual(len(removed), 3)
        self.assertIn('20260101T000000-1', result.stdout)
        self.assertIn('20260102T000000-2', result.stdout)
        self.assertIn('20260103T000000-3', result.stdout)
        self.assertNotIn('20260104T000000-4', result.stdout)
        self.assertNotIn('20260105T000000-5', result.stdout)
        # Katalog o nazwie niezgodnej ze wzorcem skryptu nigdy nie może zniknąć.
        self.assertNotIn('not-a-backup', result.stdout)


if __name__ == '__main__':
    unittest.main()
