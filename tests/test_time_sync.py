import ast
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / 'scripts' / 'time-sync.sh'
BASH = shutil.which('bash') or '/bin/bash'


def first_in_code(script, needle):
    """Pierwsze wystąpienie igły w linii kodu; linie komentarzy pomijamy.

    Nazwa programu w opisie pomocnika (`db_mariadb`) ani znacznik sekcji w heredocu
    (`# blockysetup:swap`) nie są wywołaniami, a to wywołania pilnujemy.
    """
    offset = 0
    for line in script.splitlines(keepends=True):
        if not line.lstrip().startswith('#') and needle in line:
            return offset + line.index(needle)
        offset += len(line)
    raise AssertionError(f'{needle} nie występuje w kodzie')


TIMEDATECTL = """#!/bin/sh
echo "timedatectl $*" >> "$LOG"
case "$1" in
  show)
    IFS= read -r value < "$STATE/sync"
    case "$*" in
      *--value*) printf '%s\\n' "$value" ;;
      *NTPSynchronized*) printf 'NTPSynchronized=%s\\n' "$value" ;;
      *) printf '\\n' ;;
    esac
    exit 0 ;;
  set-ntp)
    if [ -f "$STATE/installed" ] || [ "$FAKE_SETNTP" = ok ]; then exit 0; fi
    echo 'Failed to set ntp: NTP not supported' >&2
    exit 1 ;;
  *) echo 'fake timedatectl status'; exit 0 ;;
esac
"""

SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$LOG"
case "$1" in
  is-active)
    for unit in $FAKE_ACTIVE; do
      [ "$3" = "$unit" ] && exit 0
    done
    exit 3 ;;
  start)
    # dbus.service pojawia się dopiero po instalacji pakietu dbus.
    [ -f "$STATE/dbus" ] || { echo 'Failed to start dbus.service: Unit dbus.service not found.' >&2; exit 5; }
    exit 0 ;;
esac
exit 0
"""

APT_GET = """#!/bin/sh
echo "apt-get $*" >> "$LOG"
if [ "$1" = update ] && [ "${FAKE_APT_UPDATE:-ok}" != ok ]; then
  echo 'E: Unable to fetch packages' >&2
  exit 100
fi
if [ "$FAKE_APT" != ok ]; then
  echo 'E: Unable to fetch packages' >&2
  exit 100
fi
for arg in "$@"; do
  case "$arg" in
    dbus) : > "$STATE/dbus" ;;
    systemd-timesyncd) : > "$STATE/timesyncd" ;;
  esac
done
: > "$STATE/installed"
exit 0
"""

DPKG = """#!/bin/sh
echo "dpkg $*" >> "$LOG"
case "$2" in
  dbus) [ -f "$STATE/dbus" ] && exit 0 || exit 1 ;;
  systemd-timesyncd) [ -f "$STATE/timesyncd" ] && exit 0 || exit 1 ;;
esac
# Pakiety zainstalowane, ale niekoniecznie uruchomione: `dpkg -s` zwraca 0 także dla
# zatrzymanej usługi, więc skrypt sprawdza pakiety, a nie tylko `systemctl is-active`.
# Stan paczki czytamy z pola `Status:` — samo wyjście 0 nie wystarcza.
for spec in $FAKE_STATUS; do
  name=${spec%%=*}
  state=${spec#*=}
  if [ "$2" = "$name" ]; then
    case "$state" in
      installed) echo 'Status: install ok installed' ;;
      config-files) echo 'Status: deinstall ok config-files' ;;
      *) echo "Status: $state" ;;
    esac
    exit 0
  fi
done
for package in $FAKE_INSTALLED; do
  if [ "$2" = "$package" ]; then
    echo 'Status: install ok installed'
    exit 0
  fi
done
exit 1
"""

# Stan pakietu z bazy dpkg: `dpkg -s` potrafi zwrócić 0 dla pakietu, któremu został już
# tylko plik konfiguracyjny, więc skrypt czyta `${db:Status-Status}` i przyjmuje wyłącznie
# stan `installed`.
DPKG_QUERY = """#!/bin/sh
echo "dpkg-query $*" >> "$LOG"
last=''
for arg in "$@"; do last=$arg; done
case "$last" in
  systemd-timesyncd) [ -f "$STATE/timesyncd" ] && { echo 'installed'; exit 0; } ;;
esac
for spec in $FAKE_STATUS; do
  name=${spec%%=*}
  state=${spec#*=}
  if [ "$name" = "$last" ]; then echo "$state"; exit 0; fi
done
for package in $FAKE_INSTALLED; do
  if [ "$package" = "$last" ]; then echo 'installed'; exit 0; fi
done
exit 1
"""

SLEEP = """#!/bin/sh
echo "sleep $*" >> "$LOG"
IFS= read -r count < "$STATE/sleeps"
count=$(( count + 1 ))
printf '%s\\n' "$count" > "$STATE/sleeps"
if [ "$count" -ge "${FAKE_SYNC_AFTER:-1}" ]; then
  printf 'yes\\n' > "$STATE/sync"
fi
exit 0
"""

DATE = """#!/bin/sh
echo '2026-12-10 12:00:00 UTC'
exit 0
"""


class TimeSyncTests(unittest.TestCase):
    """scripts/time-sync.sh: włącza NTP tylko wtedy, gdy nic nie synchronizuje zegara."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.bin = self.folder / 'bin'
        self.bin.mkdir()
        self.state = self.folder / 'state'
        self.state.mkdir()
        (self.state / 'sync').write_text('no\n')
        (self.state / 'sleeps').write_text('0\n')
        self.log = self.folder / 'calls.log'
        for name, body in (('timedatectl', TIMEDATECTL), ('systemctl', SYSTEMCTL),
                           ('apt-get', APT_GET), ('dpkg', DPKG), ('dpkg-query', DPKG_QUERY),
                           ('sleep', SLEEP), ('date', DATE)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)

    def run_helper(self, *args, **overrides):
        env = {'PATH': str(self.bin), 'LOG': str(self.log), 'STATE': str(self.state),
               'FAKE_SETNTP': 'ok', 'FAKE_APT': 'ok', 'FAKE_APT_UPDATE': 'ok', 'FAKE_ACTIVE': '',
               'FAKE_SYNC_AFTER': '1', 'FAKE_INSTALLED': '', 'FAKE_STATUS': ''}
        env.update(overrides)
        result = subprocess.run([BASH, str(HELPER), *args], env=env,
                                capture_output=True, text=True)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return result, calls

    def test_synchronised_clock_passes_without_touching_services(self):
        (self.state / 'sync').write_text('yes\n')
        result, calls = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('zsynchronizowany', result.stdout)
        self.assertFalse(any('set-ntp' in call for call in calls))
        self.assertFalse(any(call.startswith('apt-get') for call in calls))
        self.assertFalse(any(call.startswith('sleep') for call in calls))

    def test_enables_timesyncd_when_nothing_synchronises(self):
        result, calls = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('timedatectl set-ntp true', calls)
        self.assertIn('sleep 2', calls)
        self.assertFalse(any(call.startswith('apt-get') for call in calls))
        self.assertIn('systemd-timesyncd', result.stdout)

    def test_installs_timesyncd_when_ntp_is_unsupported(self):
        result, calls = self.run_helper(FAKE_SETNTP='fail')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('apt-get install -y --no-install-recommends --no-remove systemd-timesyncd', calls)
        self.assertEqual(len([call for call in calls if 'set-ntp' in call]), 2)

    def test_package_install_refreshes_apt_lists_first(self):
        # Świeży system ma puste listy pakietów: bez `apt-get update` instalacja kończy się
        # „Unable to locate package”, a instalator przerywa pracę przed własnym `apt-get update`.
        result, calls = self.run_helper(FAKE_SETNTP='fail')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('apt-get update', calls)
        self.assertLess(calls.index('apt-get update'),
                        calls.index('apt-get install -y --no-install-recommends --no-remove systemd-timesyncd'))

    def test_failed_apt_update_is_not_treated_as_done(self):
        # Nieudane `apt-get update` nie może zostać zapamiętane jako wykonane: następny
        # pakiet musi spróbować odświeżyć listy jeszcze raz, inaczej instaluje się
        # po pustych listach APT.
        result, calls = self.run_helper('--ensure-deps', FAKE_APT_UPDATE='fail')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len([call for call in calls if call == 'apt-get update']), 2)
        self.assertIn('apt-get update nie powiodło się', result.stderr)

    def test_install_proceeds_after_a_failed_apt_update(self):
        # Nieudane odświeżenie list nie może zatrzymać instalacji: komunikat ostrzega
        # i próbuje dalej, zamiast kończyć skrypt błędem.
        result, calls = self.run_helper('--ensure-deps', FAKE_APT_UPDATE='fail')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('apt-get install -y --no-install-recommends --no-remove dbus', calls)
        self.assertIn('apt-get install -y --no-install-recommends --no-remove systemd-timesyncd', calls)

    def test_check_mode_reports_unsynchronised_clock_without_changing_anything(self):
        result, calls = self.run_helper('--check')
        self.assertEqual(result.returncode, 1)
        self.assertIn('tryb --check', result.stderr)
        self.assertFalse(any('set-ntp' in call for call in calls))
        # Tryb --check niczego nie zmienia: czyta stan (`timedatectl`, `systemctl is-active`),
        # ale nie włącza usługi, nie instaluje pakietu i nie czeka.
        self.assertFalse(any(call.startswith(('apt-get', 'sleep')) for call in calls))
        self.assertFalse(any(call.startswith('systemctl') and 'is-active' not in call
                             for call in calls))

    def test_check_mode_passes_on_a_synchronised_clock(self):
        (self.state / 'sync').write_text('yes\n')
        result, calls = self.run_helper('--check')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('zsynchronizowany', result.stdout)
        self.assertFalse(any(call.startswith(('apt-get', 'sleep')) for call in calls))
        self.assertFalse(any('set-ntp' in call for call in calls))

    def test_check_mode_cannot_be_combined_with_wait(self):
        result, calls = self.run_helper('--check', '--wait', '30')
        self.assertEqual(result.returncode, 2)
        self.assertIn('Użycie', result.stderr)
        self.assertEqual(calls, [])

    def test_fails_when_the_package_cannot_be_installed(self):
        result, _ = self.run_helper(FAKE_SETNTP='fail', FAKE_APT='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Nie udało się zainstalować', result.stderr)

    def test_running_chrony_is_left_alone_and_waited_for(self):
        result, calls = self.run_helper(FAKE_ACTIVE='chrony', FAKE_SYNC_AFTER='2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any('set-ntp' in call for call in calls))
        self.assertFalse(any(call.startswith('apt-get') for call in calls))
        self.assertFalse(any('restart' in call for call in calls))
        self.assertEqual(len([call for call in calls if call == 'sleep 2']), 2)
        self.assertIn('chrony', result.stdout)

    def test_running_openntpd_is_recognised_as_a_time_daemon(self):
        # openntpd nie raportuje stanu do systemd (`NTPSynchronized` zostaje `no`), ale jego
        # usługa pilnuje zegara — skrypt nie może uznać jej za martwą ani zakładać, że
        # zainstalowany pakiet oznacza zatrzymany demon.
        result, calls = self.run_helper(FAKE_ACTIVE='openntpd')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('openntpd', result.stdout)
        self.assertFalse(any('set-ntp' in call for call in calls))
        self.assertFalse(any(call.startswith('apt-get') for call in calls))
        self.assertNotIn('usługa nie działa', result.stderr)

    def test_installed_but_stopped_openntpd_is_reported_as_a_stopped_service(self):
        # Ten sam pakiet, ale zatrzymana usługa: komunikat musi wprost mówić, że usługa
        # nie działa — nie wolno mylić tego z „demon działa, a synchronizacji nie
        # potwierdzono".
        result, calls = self.run_helper(FAKE_INSTALLED='openntpd')
        self.assertEqual(result.returncode, 1)
        self.assertIn('openntpd', result.stderr)
        self.assertIn('usługa nie działa', result.stderr)
        self.assertFalse(any(call.startswith('apt-get') for call in calls))
        self.assertFalse(any('set-ntp' in call for call in calls))

    def test_package_left_in_config_files_state_is_not_treated_as_installed(self):
        # `dpkg -s` zwraca 0 także dla pakietu w stanie „deinstall ok config-files”:
        # taki pakiet nie ma już demona, więc skrypt nie może odmawiać instalacji
        # systemd-timesyncd i zostawiać zegara bez pilnowania.
        result, calls = self.run_helper(FAKE_STATUS='openntpd=config-files')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('systemd-timesyncd', result.stdout)
        self.assertNotIn('usługa nie działa', result.stderr)
        self.assertFalse(any(call.startswith('apt-get') for call in calls))

    def test_config_files_state_is_detected_without_dpkg_query(self):
        # Bez dpkg-query skrypt czyta stan z pola `Status:` i nie może się wywrócić.
        (self.bin / 'dpkg-query').unlink()
        result, calls = self.run_helper(FAKE_STATUS='openntpd=config-files')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('systemd-timesyncd', result.stdout)
        self.assertNotIn('usługa nie działa', result.stderr)

    def test_installed_package_is_detected_without_dpkg_query(self):
        # Ten sam zapasowy mechanizm musi rozpoznać pakiet faktycznie zainstalowany.
        (self.bin / 'dpkg-query').unlink()
        result, calls = self.run_helper(FAKE_INSTALLED='chrony')
        self.assertEqual(result.returncode, 1)
        self.assertIn('chrony', result.stderr)
        self.assertIn('usługa nie działa', result.stderr)

    def test_openntpd_synchronisation_state_is_reported_as_unverified(self):
        # Stan jednostki to jedyne potwierdzenie, jakie mamy: skrypt ma wprost powiedzieć,
        # że synchronizacja jest niesprawdzona, i pokazać, jak ją sprawdzić.
        result, calls = self.run_helper(FAKE_ACTIVE='openntpd')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('openntpd', result.stdout)
        self.assertIn('NIEZWERYFIKOWANY', result.stderr)
        self.assertIn('Sprawdź sam', result.stderr)

    def test_check_mode_accepts_a_running_openntpd(self):
        # Podgląd ma mówić to samo co tryb zapisu: działający openntpd to pilnowany zegar.
        result, calls = self.run_helper('--check', FAKE_ACTIVE='openntpd')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('openntpd', result.stdout)
        self.assertFalse(any(call.startswith(('apt-get', 'sleep')) for call in calls))

    def test_unsynchronised_clock_aborts_with_diagnostics(self):
        result, calls = self.run_helper(FAKE_ACTIVE='chrony', FAKE_SYNC_AFTER='99')
        self.assertEqual(result.returncode, 1)
        self.assertIn('nie został zsynchronizowany', result.stderr)
        self.assertIn('chrony', result.stderr)
        self.assertFalse(any('set-ntp' in call for call in calls))
        self.assertFalse(any('restart' in call for call in calls))

    def test_zero_wait_checks_once_without_sleeping(self):
        result, calls = self.run_helper('--wait', '0', FAKE_ACTIVE='chrony', FAKE_SYNC_AFTER='99')
        self.assertEqual(result.returncode, 1)
        self.assertFalse(any(call.startswith('sleep') for call in calls))

    def test_missing_wait_value_is_a_usage_error(self):
        result, calls = self.run_helper('--wait')
        self.assertEqual(result.returncode, 2)
        self.assertIn('Użycie', result.stderr)
        self.assertEqual(calls, [])

    def test_invalid_wait_value_is_a_usage_error(self):
        result, _ = self.run_helper('--wait', 'abc')
        self.assertEqual(result.returncode, 2)

    def test_missing_timedatectl_is_refused(self):
        (self.bin / 'timedatectl').unlink()
        result, calls = self.run_helper()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Brak timedatectl', result.stderr)
        self.assertEqual(calls, [])

    def test_skip_variable_bypasses_the_check(self):
        result, calls = self.run_helper(BLOCKYSETUP_SKIP_TIME_CHECK='1')
        self.assertEqual(result.returncode, 0)
        self.assertIn('Pominięto kontrolę czasu', result.stderr)
        self.assertEqual(calls, [])

    def test_helper_never_sets_the_clock_by_hand(self):
        source = HELPER.read_text()
        for forbidden in ('set-time', 'hwclock', 'systemctl restart', 'date -s', 'date --set'):
            self.assertNotIn(forbidden, source)

    def test_install_checks_time_before_any_change(self):
        script = (ROOT / 'install.sh').read_text()
        self.assertIn('time-sync.sh', script)
        self.assertLess(script.index('time-sync.sh'), script.index('dietpi-software'))
        self.assertLess(script.index('time-sync.sh'), script.index('systemctl enable --now docker'))

    def test_restore_checks_time_before_touching_containers(self):
        script = (ROOT / 'restore.sh').read_text()
        self.assertIn('time-sync.sh', script)
        # Kontrola wstępna tylko czyta stan (inspect, próba hasła, właściciel obrazu, resztki
        # w wolumenie). Pierwsza zmiana — zatrzymanie usług, zrzut bazy, podmiana wolumenu —
        # musi wypaść po kontroli zegara.
        clock = first_in_code(script, 'bash "$repo/scripts/time-sync.sh" --ensure-deps')
        for mutation in ('docker stop blocky', 'docker restart blocky', 'mariadb-dump',
                         'grafana_volume_run "$grafana_swap_script"', 'stamp=$(date -u'):
            self.assertLess(clock, first_in_code(script, mutation), mutation)

    def test_update_checks_time_before_the_first_docker_call(self):
        source = (ROOT / 'scripts' / 'update.py').read_text()
        self.assertIn('check_clock(read_only=args.check, ensure_deps=not args.check)', source)
        main = next(node for node in ast.parse(source).body
                    if isinstance(node, ast.FunctionDef) and node.name == 'main')
        # Pozycja w źródle (wiersz, kolumna) samego wywołania: check_clock i run_update
        # leżą w jednej instrukcji `with`, więc porównanie instrukcji nic by nie rozróżniło.
        calls = [call for statement in main.body
                 for call in ast.walk(statement) if isinstance(call, ast.Call)]

        def position_of(name):
            for call in calls:
                if isinstance(call.func, ast.Name) and call.func.id == name:
                    return (call.lineno, call.col_offset)
            raise AssertionError(f'main() nie wywołuje {name}')

        clock = position_of('check_clock')
        # Przed kontrolą zegara wolno jedynie czytać lokalny kontekst Dockera: `docker context
        # show/inspect` nie łączy się z demonem ani z rejestrem, więc zły zegar im nie przeszkadza,
        # a pakietów zegara nie instalujemy na hoście, którego i tak nie zaktualizujemy.
        for call in calls:
            if (call.lineno, call.col_offset) < clock \
                    and isinstance(call.func, ast.Name) and call.func.id == 'docker':
                self.assertIsInstance(call.args[0], ast.Constant)
                self.assertEqual(call.args[0].value, 'context')
        # Pierwsza operacja na kontenerach musi wypaść po kontroli zegara.
        self.assertLess(clock, position_of('run_update'))

    def test_migrate_checks_time_before_reading_state(self):
        source = (ROOT / 'scripts' / 'migrate.py').read_text()
        self.assertIn('check_clock(read_only=not args.apply, ensure_deps=args.apply)', source)
        self.assertLess(source.index('check_clock(read_only=not args.apply, ensure_deps=args.apply)'),
                        source.index('state = detect()'))

    def test_install_ensures_clock_dependencies(self):
        script = (ROOT / 'install.sh').read_text()
        self.assertIn('time-sync.sh" --ensure-deps', script)

    def test_restore_ensures_clock_dependencies(self):
        # restore.sh nie ma trybu tylko do odczytu: każde uruchomienie zmienia stan hosta.
        script = (ROOT / 'restore.sh').read_text()
        self.assertIn('time-sync.sh" --ensure-deps', script)

    def test_ensure_deps_installs_dbus_and_starts_the_bus(self):
        # Minimalna instalacja Debiana nie ma pakietu dbus: bez szyny systemowej timedatectl
        # nie odczyta stanu zegara, więc instalator i migracja muszą go doinstalować same.
        result, calls = self.run_helper('--ensure-deps')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('apt-get install -y --no-install-recommends --no-remove dbus', calls)
        self.assertEqual(len([call for call in calls if call.startswith('systemctl start dbus.service')]), 2)

    def test_ensure_deps_leaves_a_running_bus_alone(self):
        result, calls = self.run_helper('--ensure-deps', FAKE_ACTIVE='dbus.service')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call.startswith('systemctl start dbus.service') for call in calls))
        self.assertFalse(any(call.startswith('apt-get') and 'dbus' in call for call in calls))

    def test_ensure_deps_does_not_touch_a_running_ntp_daemon(self):
        # Działającego chrony nie wolno zastąpić systemd-timesyncd: dwa demony NTP naraz
        # to przepychanka o zegar.
        result, calls = self.run_helper('--ensure-deps', FAKE_ACTIVE='dbus.service chrony',
                                        FAKE_SYNC_AFTER='2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call.startswith('apt-get') for call in calls))
        self.assertFalse(any('set-ntp' in call for call in calls))
        self.assertIn('chrony', result.stdout)

    def test_ensure_deps_guards_a_synchronised_but_unwatched_clock(self):
        # Zegar poprawny, ale nic go nie pilnuje: bez --ensure-deps skrypt kończy bez zmian,
        # a po restarcie zegar znów może się rozjechać.
        (self.state / 'sync').write_text('yes\n')
        result, calls = self.run_helper('--ensure-deps')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('apt-get install -y --no-install-recommends --no-remove systemd-timesyncd', calls)
        self.assertIn('timedatectl set-ntp true', calls)
        self.assertIn('systemd-timesyncd', result.stdout)

    def test_ensure_deps_does_not_reinstall_timesyncd(self):
        (self.state / 'timesyncd').write_text('')
        result, calls = self.run_helper('--ensure-deps', FAKE_ACTIVE='dbus.service')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call.startswith('apt-get') and 'systemd-timesyncd' in call
                             for call in calls))
        self.assertIn('timedatectl set-ntp true', calls)

    def test_ensure_deps_refreshes_apt_lists_once(self):
        result, calls = self.run_helper('--ensure-deps')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len([call for call in calls if call == 'apt-get update']), 1)

    def test_ensure_deps_aborts_when_dbus_cannot_be_installed(self):
        result, calls = self.run_helper('--ensure-deps', FAKE_APT='fail')
        self.assertEqual(result.returncode, 1)
        self.assertIn('dbus', result.stderr)
        self.assertFalse(any('set-ntp' in call for call in calls))

    def test_check_mode_cannot_be_combined_with_ensure_deps(self):
        result, calls = self.run_helper('--check', '--ensure-deps')
        self.assertEqual(result.returncode, 2)
        self.assertIn('Użycie', result.stderr)
        self.assertEqual(calls, [])

    def test_skip_variable_bypasses_dependency_changes(self):
        result, calls = self.run_helper('--ensure-deps', BLOCKYSETUP_SKIP_TIME_CHECK='1')
        self.assertEqual(result.returncode, 0)
        self.assertIn('Pominięto kontrolę czasu', result.stderr)
        self.assertEqual(calls, [])

    def test_installed_but_stopped_daemon_blocks_a_second_time_daemon(self):
        # Zatrzymana usługa nie znaczy „nie zainstalowana": pakiety demonów czasu w Debianie
        # dostarczają `time-daemon` i jednocześnie są z nim sprzeczne, więc instalacja
        # systemd-timesyncd usunęłaby chrony.
        result, calls = self.run_helper(FAKE_INSTALLED='chrony')
        self.assertEqual(result.returncode, 1)
        self.assertIn('chrony', result.stderr)
        self.assertFalse(any(call.startswith('apt-get') for call in calls))
        self.assertFalse(any('set-ntp' in call for call in calls))

    def test_ensure_deps_refuses_to_install_timesyncd_over_another_daemon(self):
        result, calls = self.run_helper('--ensure-deps', FAKE_ACTIVE='dbus.service',
                                        FAKE_INSTALLED='ntpsec')
        self.assertEqual(result.returncode, 1)
        self.assertIn('ntpsec', result.stderr)
        self.assertIn('time-daemon', result.stderr)
        self.assertFalse(any(call.startswith('apt-get') for call in calls))

    def test_package_install_never_removes_another_package(self):
        # `apt-get install` bez --no-remove potrafi po cichu usunąć konfliktujący pakiet.
        result, calls = self.run_helper(FAKE_SETNTP='fail')
        self.assertEqual(result.returncode, 0, result.stderr)
        installs = [call for call in calls if call.startswith('apt-get install')]
        self.assertTrue(installs)
        for call in installs:
            self.assertIn('--no-remove', call)


if __name__ == '__main__':
    unittest.main()
