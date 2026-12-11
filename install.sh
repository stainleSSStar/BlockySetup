#!/usr/bin/env bash
set -euo pipefail

usage() {
    echo 'Użycie: bash install.sh [--monitoring-only] [--bind-api-local] [--with-watchdog] [--with-update-timer] [--units-only] [--recover-data] [--allow-no-dns]' >&2
}

mode=all
recover_data=false
allow_no_dns=false
bind_api_local=false
with_watchdog=false
with_update_timer=false
units_only=false
for argument in "$@"; do
    case $argument in
        --monitoring-only) mode=monitoring ;;
        --bind-api-local) bind_api_local=true ;;
        --with-watchdog) with_watchdog=true ;;
        --with-update-timer) with_update_timer=true ;;
        --units-only) units_only=true ;;
        --recover-data) recover_data=true ;;
        --allow-no-dns) allow_no_dns=true ;;
        -h|--help) usage; exit 0 ;;
        # Nieznana flaga to błąd wywołania: bez tej gałęzi instalator przechodził do pełnej
        # instalacji, a `bash install.sh --help` wymieniał kontenery na działającym serwerze.
        *) usage; exit 1 ;;
    esac
done

# Kontrola roota po parsowaniu: `--help` i błędne wywołanie działają bez uprawnień.
[[ $EUID == 0 ]] || { echo 'Uruchom jako root.' >&2; exit 1; }

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

install_units() {
    install -m 0755 "$repo/scripts/watchdog.sh" /usr/local/sbin/blockysetup-watchdog
    install -d -m 0755 /etc/blockysetup
    printf 'BLOCKYSETUP_REPO=%s\n' "$repo" > /etc/blockysetup/repo.env
    install -m 0644 "$repo/systemd/blockysetup-watchdog.service" /etc/systemd/system/
    install -m 0644 "$repo/systemd/blockysetup-update-check.service" /etc/systemd/system/
    install -m 0644 "$repo/systemd/blockysetup-watchdog.timer" /etc/systemd/system/
    install -m 0644 "$repo/systemd/blockysetup-update-check.timer" /etc/systemd/system/
    systemctl daemon-reload
}

# Katalog repozytorium i pliki wykonywane jako root muszą należeć do roota i nie mogą
# być zapisywalne dla innych użytkowników: timer odpala $repo/update.sh z uprawnieniami
# roota, więc zapis przez innego użytkownika to wykonanie jego kodu jako root.
require_root_owned() {
    local path=$1 owner mode
    [[ -e $path ]] || return 0
    owner=$(stat -c '%U' -- "$path") || return 1
    mode=$(stat -c '%a' -- "$path") || return 1
    if [[ $owner != root ]]; then
        echo "$path należy do $owner, a musi należeć do roota (wykonuje się jako root)." >&2
        return 1
    fi
    # Bit zapisu dla grupy (0020) albo dla innych (0002): każdy z nich pozwala podmienić
    # kod wykonywany z uprawnieniami roota.
    if (( 8#$mode & 0022 )); then
        echo "$path jest zapisywalny dla grupy albo innych użytkowników, a wykonuje się jako root." >&2
        return 1
    fi
    return 0
}

# Właściciel katalogu instalacji i pliku konfiguracji: hasło bazy trafia do
# plików w /opt/blocky, a inny właściciel podmieniłby je przed startem
# kontenera. Tryb obu ścieżek normalizujemy zaraz obok, więc tu wystarczy
# sam właściciel — bez kontroli bitów zapisu.
require_root_owner() {
    local path=$1 owner
    [[ -e $path ]] || return 0
    owner=$(stat -c '%U' -- "$path") || return 1
    if [[ $owner != root ]]; then
        echo "$path należy do $owner, a musi należeć do roota (plik z hasłem bazy)." >&2
        return 1
    fi
    return 0
}

# Timer odpala update.sh przez `exec`, więc plik musi być wykonywalny: plik
# należący do roota, ale bez bitu +x, przechodziłby kontrolę własności, a timer
# by odrzucił samo uruchomienie.
require_executable() {
    local path=$1
    [[ -e $path ]] || return 0
    if [[ ! -x $path ]]; then
        echo "$path nie ma bitu wykonywania (+x), a timer uruchamia go jako root." >&2
        return 1
    fi
    return 0
}

# Wszystko, co timery wykonują jako root: katalog repozytorium, skrypty
# pomocnicze, jednostki systemd oraz skrypty wywoływane ręcznie. Brak kontroli
# własności oznacza wykonanie obcego kodu z uprawnieniami roota.
require_root_owned_paths() {
    # migrate.sh wykonuje scripts/migrate.py przez `exec`, więc oba pliki są kodem roota.
    local owned_path
    for owned_path in "$repo" "$repo/scripts" "$repo/systemd" "$repo/update.sh" \
        "$repo/scripts/update.py" \
        "$repo/scripts/watchdog.sh" "$repo/scripts/time-sync.sh" \
        "$repo/scripts/retention.py" "$repo/scripts/dnsprobe.py" \
        "$repo/scripts/prometheus_target.py" "$repo/scripts/configure.py" \
        "$repo/scripts/check-containers.py" "$repo/scripts/migrate.py" \
        "$repo/restore.sh" "$repo/migrate.sh" "$repo/install.sh" \
        "$repo/update-docker-engine.sh" \
        "$repo/systemd/blockysetup-update-check.service" \
        "$repo/systemd/blockysetup-watchdog.service" \
        "$repo/systemd/blockysetup-update-check.timer" \
        "$repo/systemd/blockysetup-watchdog.timer"; do
        require_root_owned "$owned_path" || return 1
    done
    require_executable "$repo/update.sh" || return 1
    return 0
}

# Własność repozytorium sprawdzamy PRZED pierwszą zmianą: instalator uruchamia
# skrypty z repozytorium jako root, a timer dodatkowo odpala $repo/update.sh.
# Kontrola po podmianie plików i kontenerów jest za późna — wycofanie musiałoby
# cofać zmiany, których nie powinno być.
require_root_owned_paths || exit 1

if $units_only; then
    # Tylko jednostki systemd: bez odtwarzania kontenerów, bez zmian w konfiguracji i bez
    # kontroli zegara — włączenie watchdoga na działającym serwerze nie może przerywać DNS.
    install_units
    $with_watchdog && systemctl enable --now blockysetup-watchdog.timer
    $with_update_timer && systemctl enable --now blockysetup-update-check.timer
    echo "Zainstalowano jednostki systemd z $repo."
    exit 0
fi

# Wspólna blokada z update.sh, migrate.sh, restore.sh i update-docker-engine.sh: instalator
# nie może zmieniać kontenerów w trakcie aktualizacji ani odtwarzania.
exec 9>/run/blockysetup-update.lock
flock -n 9 || { echo 'Inna aktualizacja BlockySetup już działa.' >&2; exit 1; }

# Zdalny daemon z DOCKER_HOST albo kontekstu dawałby wyniki o innym hoście: lokalne ścieżki
# bind-mountów i porty dotyczyłyby nie tej maszyny. update.py i update-docker-engine.sh
# odrzucają to samo, więc sprawdzamy to przed pierwszą zmianą.
if [[ -n ${DOCKER_HOST-} || -n ${DOCKER_CONTEXT-} ]]; then
    echo 'Instalator obsługuje tylko lokalny Docker (usuń DOCKER_HOST/DOCKER_CONTEXT).' >&2
    exit 1
fi

# Przerwany przebieg (Ctrl-C, SIGTERM) wycofuje tylko to, co nie zdążyło się zastosować:
# kontenery wycofane bez następcy oraz konfigurację, której Blocky jeszcze nie potwierdził.
pending_recovery=''
backup=''
config_committed=false
blocky_touched=false
abort_handled=false
completed=false
# Flagi kompletności kopii: wycofanie korzysta z kopii tylko wtedy, gdy jest
# w całości zapisana (kopia tymczasowa weryfikowana, potem przeniesiona).
config_backup_ready=false
monitoring_backup_ready=false
# Usługi monitoringu, których następca (nowy kontener) stoi już w miejscu starego:
# plików monitoringu dla nich nie przywracamy, bo następca korzysta z nowych plików.
replaced_services=''
# Czy przywróciliśmy pliki danej usługi monitoringu: kontener czyta je przy
# starcie, więc po ich przywróceniu musi zostać zrestartowany.
monitoring_prometheus_restored=false
monitoring_grafana_restored=false
# Zatrzymywane archiwalne kontenery bazy: podnosimy je przy wycofaniu, o ile
# następca (blocky-db) nie przejął już bazy; nazwa trafia tu przed `docker stop`.
archival_stopped=''
# Kontenery, które istniały przed wycofaniem. `recover` rozróżnia po tym stary kontener
# (zatrzymany, wciąż pod swoją nazwą, bo rename się nie udał) od nowego, niedokończonego
# (z tą samą nazwą) — usunięcie starego skasowałoby bazę. Czy rename się udał, ustala
# stan Dockera (`docker inspect NAZWA-before-ZNACZNIK`), a nie zmienna w skrypcie.
retired_present=''
# Polityka restartu każdego kontenera, odczytana przed wycofaniem: `docker update
# --restart=no` kasuje oryginał, a `recover` musi go przywrócić.
retired_policy=''
# Usługi monitoringu bez poprzednika: ich nowy kontener wycofanie usuwa, więc
# plików monitoringu dla nich nie przywracamy (pozostają te z repo).
fresh_services=''
# Budżet oczekiwania na faktyczne zatrzymanie kontenera. W oknie zatrzymywania
# `State.Running` wciąż wynosi true, a `docker start` jest wtedy cichym no-op
# (HTTP 304, kod 0) — skrypt wziąłby bezczynny start za sukces. Po przekroczeniu
# budżetu stanu nie potwierdziliśmy, więc przerywamy (fail closed).
stop_wait_attempts=30
# Stan zabezpieczenia nowego kontenera bazy po nieudanym starcie: 'secured' —
# zatrzymany i z wyłączonym autostartem, 'stopped-only' — zatrzymany, ale
# autostart włączony, 'running-only' — nie udało się go zatrzymać, autostart
# włączony, 'running-autostart-off' — nie udało się go zatrzymać, autostart
# wyłączony. Komunikaty muszą mówić prawdę, więc czytają ten stan, a nie
# domyślają się sukcesu.
db_guard_state=''

# Stan kontenera o podanej nazwie: 'running' — działa, 'stopped' — zatrzymany,
# 'absent' — nie ma go, 'unknown' — nie dało się potwierdzić (demon nie
# odpowiada albo `inspect` zawiódł). Rozróżnienie 'absent' i 'unknown' jest
# istotne: wycofanie woli przerwać niż zgadywać, że kontenera nie ma — zgadywanie
# kończyło się skasowaniem cudzego kontenera po nazwie.
container_status() {
    local name=$1 state names entry
    if state=$(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null); then
        if [[ $state == true ]]; then printf 'running'; else printf 'stopped'; fi
        return 0
    fi
    # `docker inspect` zawodzi także przy istniejącym kontenerze, więc sam błąd
    # nie wystarcza: brak kontenera odróżniamy od awarii demona listą kontenerów
    # (ta zawodzi, gdy demona nie ma) — tak samo, jak w restore.sh.
    if ! names=$(docker ps -a --format '{{.Names}}' 2>/dev/null); then
        printf 'unknown'
        return 1
    fi
    for entry in $names; do
        if [[ $entry == "$name" ]]; then
            # Kontener istnieje, ale nie wiemy, czy działa — stan jest niepewny.
            printf 'unknown'
            return 1
        fi
    done
    printf 'absent'
    return 0
}

# Czy kontener należy do tej instalacji? Każdy kontener BlockySetup dostaje
# znacznik io.blockysetup.managed; obcy kontener go nie ma. Bez tego
# potwierdzenia nie wolno kasować kontenera tylko dlatego, że nosi naszą nazwę.
container_is_managed() {
    local name=$1 marker
    marker=$(docker inspect --format '{{index .Config.Labels "io.blockysetup.managed"}}' "$name" 2>/dev/null) || return 1
    [[ $marker == true ]]
}

# Po `docker stop` czekamy na faktyczne zatrzymanie kontenera: w oknie
# zatrzymywania `State.Running` wciąż wynosi true, a `docker start` jest wtedy
# cichym no-op (304, kod 0) — skrypt wziąłby bezczynny start za sukces.
# Budżet prób ogranicza oczekiwanie; po jego przekroczeniu stanu nie
# potwierdziliśmy, więc przerywamy (fail closed).
wait_container_stopped() {
    local name=$1 attempt status
    for ((attempt=1; attempt<=${stop_wait_attempts:-30}; attempt++)); do
        status=$(container_status "$name") || return 1
        if [[ $status != running ]]; then return 0; fi
        sleep 1
    done
    return 1
}

# Usunięcie kontenera, o którym potwierdziliśmy, że należy do naszej instalacji
# (nosi znacznik io.blockysetup.managed). Obcego kontenera nigdy nie usuwamy:
# nazwa mogła zostać zajęta przez kogoś innego w trakcie instalacji, a
# `docker rm -f` po nazwie skasowałby wtedy jego dane.
remove_new_container() {
    local name=$1 status
    status=$(container_status "$name") || status=unknown
    case $status in
        absent) return 0 ;;
        unknown)
            echo "Nie udało się ustalić, czy kontener $name istnieje — nie usuwam go." >&2
            return 1 ;;
    esac
    if ! container_is_managed "$name"; then
        echo "Kontener $name nie ma znacznika io.blockysetup.managed — nie usuwam go (to nie jest kontener tej instalacji)." >&2
        return 1
    fi
    docker rm -f "$name" >/dev/null 2>&1 || return 1
}

# Dziennik odzysku bazy czytamy tylko w poszukiwaniu nazw kontenerów, które nadal
# istnieją: stary wpis (kontener usunięty ręcznie) nie może skutkować błędem
# `docker start` i niepokoić operatora. Zapisujemy nazwy w tym samym układzie
# (oddzielone spacją, z spacją na końcu), w jakim Python je dopisuje.
read_recovery_journal() {
    local file=$1 names name kept='' status
    [[ -n $file && -f $file ]] || return 0
    names=$(cat "$file" 2>/dev/null) || return 0
    for name in $names; do
        case $name in
            blocky-db-before-*) ;;
            *) continue ;;
        esac
        # Stan czytamy razem z istnieniem kontenera: sam `inspect` zawodzi także
        # przy istniejącym kontenerze, a chwilowy błąd nie może zgubić nazwy w
        # dzienniku (kontener zostałby zatrzymany na zawsze).
        status=$(container_status "$name") || status=unknown
        case $status in
            absent)
                # Kontenera nie ma (usunięty ręcznie): stary wpis nie może
                # skutkować błędem `docker start` i niepokoić operatora.
                continue ;;
            *)
                # Kontener istnieje albo stanu nie dało się potwierdzić (padły
                # demon): nazwę zostawiamy, żeby `docker start` zgłosił błąd
                # zamiast ciszy, a następny przebieg dokończył odzysk.
                kept="$kept$name "
                ;;
        esac
    done
    printf '%s' "$kept"
}
# Wycofanie zmian, których nie udało się zastosować: kontenery wycofane bez następcy,
# kopie konfiguracji i pliki monitoringu podmienione w trakcie przebiegu. Jeden punkt
# wejścia dla sygnału, błędu i nieoczekiwanego zakończenia — każda z tych dróg musi
# cofnąć te same zmiany.
abort_run() {
    local status=$1 name undone=0 restore_source recovered='' restored new_db_note=''
    local journal_left='' db_autostart_ok=true container_state
    # Po zakończonym przebiegu nie ma czego wycofywać: sygnał w oknie końcowych
    # komunikatów (albo błąd `echo` na zamkniętym potoku) nie może cofnąć instalacji,
    # którą skrypt już zamknął. Wcześniej `completed` pilnował tylko pułapki EXIT.
    if $completed; then exit "$status"; fi
    # Sygnał może dobiec w trakcie wycofania: drugi raz niczego nie cofamy.
    if $abort_handled; then exit "$status"; fi
    abort_handled=true
    trap - INT TERM ERR EXIT
    # Wyrenderowany prometheus.yml.new zostawał na dysku po przerwaniu instalacji;
    # błąd sprzątania nie może przerwać wycofywania.
    if [[ -n ${prometheus_new-} ]]; then rm -f "$prometheus_new" || true; fi
    # Pliki monitoringu przywracamy PRZED odzyskiem kontenerów: Prometheus
    # i Grafana montują je z /opt/blocky/monitoring, więc podmiana plików pod
    # działającym kontenerem unieważnia bind-mount.
    if restore_monitoring; then
        undone=1
        # Kopia monitoringu była tylko buforem wycofania — po jej użyciu ją usuwamy.
        rm -rf "$monitoring_backup"
    fi
    for name in ${pending_recovery-}; do
        if recover "$name"; then
            # Kontener wstał już z przywróconymi plikami monitoringu, więc drugi raz
            # go nie restartujemy.
            recovered="$recovered $name"
        else
            echo "Nie udało się przywrócić kontenera $name." >&2
        fi
        undone=1
    done
    # Ścieżkę kopii znamy z dwóch źródeł: z configure.py (gdy zwrócił ją poprawnie)
    # i z własnej kopii zrobionej przed wywołaniem — ta druga działa także wtedy, gdy
    # configure.py zawiódł w trakcie zapisu.
    restore_source=${backup-}
    [[ -n $restore_source ]] || restore_source=${config_backup_local-}
    if [[ -n $restore_source && $config_committed != true ]]; then
        if restore_config "$restore_source"; then
            # Celowo zatrzymany blocky nie może zostać uruchomiony przez wycofanie.
            if $blocky_touched; then docker restart blocky >/dev/null 2>&1 || true; fi
            undone=1
        fi
    fi
# Zatrzymywane archiwalne kontenery bazy wracają do pracy, o ile następca
    # (blocky-db) nie przejął już bazy — dwie MariaDB na jednym datadirze się
    # wykluczają, ale sam kontener musi działać.
    # Dziennik odzysku czytamy teraz: sygnał mógł dobiec w trakcie Pythona,
    # gdy lista w skrypcie była jeszcze pusta, a zatrzymane kontenery muszą
    # wrócić do pracy. Dziennika NIE usuwamy w tym miejscu: kasujemy go
    # dopiero po udanym podniesieniu kontenerów (niżej). Wcześniej plik znikał
    # przed startem, więc przy pierwszym błędzie wpisy przepadały, a następny
    # przebieg nie mógł dokończyć odzysku.
    if [[ -n ${db_stopped_file-} && -f $db_stopped_file ]]; then
        archival_stopped="${archival_stopped-} $(read_recovery_journal "$db_stopped_file")"
    fi
    for name in ${archival_stopped-}; do
        if ! $db_autostart_ok; then
            # Autostartu nowej bazy nie udało się wyłączyć: archiwum zostaje
            # zatrzymane, a nazwa zostaje w dzienniku do następnego przebiegu.
            journal_left="$journal_left $name"
            continue
        fi
        if docker inspect blocky-db >/dev/null 2>&1 &&
            [[ $(docker inspect --format '{{.State.Running}}' blocky-db 2>/dev/null) == true ]]; then
            echo "Baza działa na kontenerze blocky-db; archiwalny $name zostaje zatrzymany." >&2
            # Nazwa zostaje w dzienniku odzysku: następny przebieg ma dokończyć
            # odzysku. Bez tego wpisu plik dziennika znikał (pusta lista `journal_left`),
            # a kolejny przebieg pomija ścieżkę odzysku, bo `blocky-db` już istnieje —
            # archiwum zostawało zatrzymane na zawsze.
            journal_left="$journal_left $name"
            continue
        fi
        # Nazwa trafia na listę przed `docker stop`, więc kontener może wciąż działać
        # (`stop` zwrócił błąd): podnoszenie go byłoby bezskuteczne.
        container_state=$(container_status "$name") || container_state=unknown
        if [[ $container_state == running ]]; then
            # Może to okno zatrzymywania (proces umiera, `State.Running` wciąż
            # true): `docker start` byłby wtedy cichym no-op (304, kod 0), a
            # kontener po chwili stanąłby. Czekamy na koniec zatrzymywania; jeśli
            # kontener naprawdę działa, zostawiamy go w spokoju.
            if ! wait_container_stopped "$name"; then
                echo "Kontener $name wciąż działa — zostawiam go w spokoju." >&2
                # Nazwa zostaje w dzienniku odzysku: stanu kontenera nie
                # potwierdziliśmy do końca, więc następny przebieg musi go jeszcze
                # sprawdzić. Bez tego wpisu dziennik znikał i droga odzysku ginęła.
                journal_left="$journal_left $name"
                continue
            fi
        fi
        # Nowy blocky-db nie może wznieść się obok archiwum: wyłączamy mu autostart.
        # Bez potwierdzenia wyłączenia archiwum NIE podnosimy — po restarcie hosta
        # wstałyby obok siebie na tym samym wolumenie (dwie MariaDB na jednym
        # datadirze). Sam kontener jest zatrzymany (inaczej powyżej zakończylibyśmy
        # pętlę).
        new_db_note=''
        if docker inspect blocky-db >/dev/null 2>&1; then
            if ! docker update --restart=no blocky-db >/dev/null 2>&1; then
                echo "Nie udało się wyłączyć autostartu kontenera blocky-db — nie podnoszę archiwalnego kontenera $name (oba wstałyby po restarcie hosta na tym samym wolumenie). Wyłącz autostart ręcznie: docker update --restart=no blocky-db" >&2
                db_autostart_ok=false
                journal_left="$journal_left $name"
                continue
            fi
            new_db_note='; nowy blocky-db pozostaje zatrzymany z wyłączonym autostartem'
        fi
        if docker start "$name" >/dev/null 2>&1; then
            # Archiwalny kontener wraca z polityką restartu, jaką miał przed
            # wycofaniem (blokada `retire` ustawia mu --restart=no): bez tego
            # baza zostałaby zatrzymana do następnego restartu hosta.
            docker update --restart=unless-stopped "$name" >/dev/null 2>&1 ||
                echo "Nie udało się przywrócić polityki restartu archiwalnego kontenera bazy $name." >&2
            echo "Archiwalny kontener bazy $name wrócił do pracy$new_db_note." >&2
        else
            echo "Nie udało się podnieść archiwalnego kontenera bazy $name." >&2
            journal_left="$journal_left $name"
        fi
    done
    # Dziennik odzysku kasujemy dopiero po udanym podniesieniu kontenerów:
    # nazwy, których nie udało się podnieść (np. przy padłym demonie), zostają
    # w pliku, żeby następny przebieg mógł dokończyć odzysk.
    if [[ -n ${db_stopped_file-} && -f $db_stopped_file ]]; then
        if [[ -z $journal_left ]]; then
            rm -f "$db_stopped_file" || true
        else
            : > "$db_stopped_file" || true
            for name in $journal_left; do
                printf '%s ' "$name" >> "$db_stopped_file" || true
            done
        fi
    fi
    # Monitoring czyta pliki przy starcie: kontener podniesiony przez `recover`
    # wstał już z przywróconymi plikami, więc restartuje się tylko ten, który
    # działał już przed ich przywróceniem.
    for name in blocky-prometheus blocky-grafana; do
        case $name in
            blocky-prometheus) restored=${monitoring_prometheus_restored:-false} ;;
            *) restored=${monitoring_grafana_restored:-false} ;;
        esac
        $restored || continue
        if [[ " $recovered " == *" $name "* ]]; then continue; fi
        if [[ $(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null) == true ]]; then
            docker restart "$name" >/dev/null 2>&1 ||
                echo "Nie udało się zrestartować $name po przywróceniu plików monitoringu." >&2
        fi
    done
    if (( undone )); then
        echo 'Kontenery, które zdążyły się podmienić, zostają w nowej wersji.' >&2
    fi
    exit "$status"
}

on_abort() {
    local signal=$1
    echo "Przerwano (sygnał $signal). Przywracam to, co nie zdążyło się zastosować." >&2
    abort_run $((128 + signal))
}

# `set -e` nie zawsze zdąży zgłosić błąd (np. w `if` albo po `||`), a każdy nieudany
# krok instalacji musi zostawić system w stanie sprzed zmiany.
on_error() {
    local status=$?
    echo "Błąd instalacji (kod $status). Przywracam to, co nie zdążyło się zastosować." >&2
    abort_run "$status"
}

# Wyjście bez błędu (albo `exit` w środku instalacji) też musi cofnąć zmiany: `exit 1`
# to nie to samo co sukces.
# Czy przebieg cokolwiek zmienił: od tego zależy, czy warto w ogóle mówić
# o wycofywaniu. Wyjście przed pierwszą zmianą nie wymaga żadnego wycofania.
something_touched() {
    if [[ -n ${pending_recovery-} ]]; then return 0; fi
    if [[ -n ${backup-} ]]; then return 0; fi
    if [[ ${config_backup_ready:-false} == true ]]; then return 0; fi
    if [[ ${monitoring_backup_ready:-false} == true ]]; then return 0; fi
    # Zatrzymany archiwalny kontener bazy to też zmiana: bez tego wpisu wycofanie
    # nie podniosłoby go z powrotem.
    if [[ -n ${archival_stopped-} ]]; then return 0; fi
    # Dziennik odzysku to też zmiana: sam plik oznacza, że ktoś zatrzymał
    # archiwalne kontenery, a wycofanie musi je podnieść.
    if [[ -n ${db_stopped_file-} && -f $db_stopped_file ]]; then return 0; fi
    if ${blocky_touched:-false}; then return 0; fi
    return 1
}

on_exit() {
    local status=$?
    if $completed; then return "$status"; fi
    if ! something_touched; then
        return "$status"
    fi
    echo "Instalacja zakończyła się kodem $status. Przywracam to, co nie zdążyło się zastosować." >&2
    abort_run "$status"
}

# Przywrócenie poprzedniej konfiguracji: ścieżka kopii bywa znana dopiero po powrocie
# z configure.py, ale plik musi dać się przywrócić także wtedy, gdy samo configure.py
# zawiodło (wtedy wskazuje na nią własna kopia zrobiona przed wywołaniem).
restore_config() {
    local source=${1:-${backup-}}
    [[ -n $source ]] || source=${config_backup_local-}
    if [[ -z $source ]]; then
        echo 'Brak kopii konfiguracji do przywrócenia.' >&2
        return 1
    fi
    # Własna kopia powstaje pod nazwą tymczasową i trafia na miejsce dopiero
    # po kontroli: niepełna kopia ucięłaby działający plik konfiguracji.
    if [[ $source == "${config_backup_local-}" && ${config_backup_ready:-false} != true ]]; then
        echo "Kopia konfiguracji ($source) jest niekompletna — nie ruszam config.yml." >&2
        return 1
    fi
    if [[ -z ${base-} || ! -f $source ]]; then
        echo "Kopia konfiguracji $source jest nieczytelna — nie przywracam config.yml." >&2
        return 1
    fi
    # Zapisujemy w miejscu: kontener montuje plik po inode.
    if ! cat "$source" > "$base/config.yml"; then
        echo "Nie udało się przywrócić konfiguracji; kopia: $source" >&2
        return 1
    fi
    echo 'Przywrócono wcześniejszą konfigurację Blocky.' >&2
}

# Przywrócenie plików monitoringu sprzed podmiany: kontenery montują je właśnie
# z /opt/blocky/monitoring, więc uszkodzony plik po podmianie obciąża ich bind-mount.
# Brak kopii oznacza, że nie było czego przywracać.
# Sprawdza, że kopia katalogu zawiera każdy plik źródła (rekurencyjnie):
# niekompletna kopia podczas wycofania skasowałaby żywe pliki monitoringu.
copy_directory_complete() {
    local source=$1 copy=$2 relative source_list copy_list
    # Sama obecność katalogu nie wystarczy: kopia bez pliku w podkatalogu (np. w
    # provisioning/datasources) też jest niekompletna, a wycofanie skasowałoby
    # nim żywe pliki monitoringu. Porównujemy listy plików i ich treść.
    source_list=$(cd "$source" && find . -type f | LC_ALL=C sort) || return 1
    copy_list=$(cd "$copy" && find . -type f | LC_ALL=C sort) || return 1
    [[ $source_list == "$copy_list" ]] || return 1
    while IFS= read -r relative; do
        [[ -n $relative ]] || continue
        cmp -s "$source/$relative" "$copy/$relative" || return 1
    done <<< "$source_list"
    # Symlinki: `find -type f` ich nie obejmuje, a kopia zgubiona symlink
    # przywróciłaby katalog o innej zawartości.
    source_list=$(cd "$source" && find . -type l | LC_ALL=C sort) || return 1
    copy_list=$(cd "$copy" && find . -type l | LC_ALL=C sort) || return 1
    [[ $source_list == "$copy_list" ]] || return 1
    while IFS= read -r relative; do
        [[ -n $relative ]] || continue
        [[ $(readlink "$source/$relative") == "$(readlink "$copy/$relative")" ]] || return 1
    done <<< "$source_list"
    # Katalogi (także puste): kopia bez katalogu nie opisuje drzewa, a wycofanie
    # opróżniłoby katalog, którego kopia nie zawiera.
    source_list=$(cd "$source" && find . -type d | LC_ALL=C sort) || return 1
    copy_list=$(cd "$copy" && find . -type d | LC_ALL=C sort) || return 1
    [[ $source_list == "$copy_list" ]] || return 1
    return 0
}

# Czy dana usługa została już zastąpiona nowym kontenerem? Dla takiej usługi
# plików monitoringu nie przywracamy — następca korzysta z nowych plików.
service_replaced() {
    local name=$1 entry
    for entry in ${replaced_services-}; do
        [[ $entry == "$name" ]] && return 0
    done
    return 1
}

# Czy usługa monitoringu powstała świeżo (bez poprzednika)? Jej nowy kontener
# wycofanie usuwa, więc plików monitoringu dla niej nie przywracamy — pozostają
# te z repo, a kontener i tak znika.
service_removed() {
    local name=$1 entry
    for entry in ${fresh_services-}; do
        [[ $entry == "$name" ]] && return 0
    done
    return 1
}

restore_monitoring() {
    local part
    monitoring_prometheus_restored=false
    monitoring_grafana_restored=false
    if [[ -z ${monitoring_backup-} || ! -d ${monitoring_backup-} || -z ${monitoring-} ]]; then
        return 1
    fi
    # Z niekompletnej kopii nie przywracamy nic: wolne miejsce na dysku mogło
    # uciąć katalog, a wycofanie skasowałoby nim działające pliki.
    if [[ ${monitoring_backup_ready:-false} != true ]]; then
        echo "Kopia monitoringu ($monitoring_backup) jest niekompletna — nie ruszam plików." >&2
        return 1
    fi
    # Usługa zastąpiona nowym kontenerem korzysta z nowych plików: przywrócenie
    # starych podmieniłoby konfigurację działającego kontenera. Świeża usługa
    # (bez poprzednika) zniknie razem ze swoim kontenerem, więc jej plików też
    # nie ruszamy — pozostają te z repo.
    if ! service_replaced blocky-prometheus && ! service_removed blocky-prometheus; then
        if [[ -f $monitoring_backup/prometheus.yml ]]; then
            # Pliki zapisujemy w miejscu: kontener montuje je po inode.
            cat "$monitoring_backup/prometheus.yml" > "$monitoring/prometheus.yml" || return 1
            monitoring_prometheus_restored=true
        elif [[ -f $monitoring/prometheus.yml ]]; then
            # Pliku nie było w kopii, czyli nie było go przed instalacją: utworzył go
            # instalator, więc wycofanie musi go usunąć (tak jak katalogi Grafany).
            rm -f "$monitoring/prometheus.yml" || return 1
        fi
    fi
    if ! service_replaced blocky-grafana && ! service_removed blocky-grafana; then
        for part in provisioning dashboards; do
            if [[ -d $monitoring_backup/$part ]]; then
                # Usuwamy zawartość, nie katalog: działająca Grafana ma go zamontowanego.
                mkdir -p "$monitoring/grafana/$part" || return 1
                find "$monitoring/grafana/$part" -mindepth 1 -delete || return 1
                cp -a "$monitoring_backup/$part/." "$monitoring/grafana/$part/" || return 1
                monitoring_grafana_restored=true
            elif [[ -d $monitoring/grafana/$part ]]; then
                # Katalogu nie było w kopii, więc przed instalacją go nie było: podmiana plików
                # utworzyła go z zawartością z repo. Opróżniamy go w miejscu — Grafana montuje
                # katalog po inode, więc samego katalogu nie usuwamy.
                find "$monitoring/grafana/$part" -mindepth 1 -delete || return 1
                monitoring_grafana_restored=true
            fi
        done
    fi
    return 0
}
trap 'on_abort 2' INT
trap 'on_abort 15' TERM
trap 'on_error' ERR
trap 'on_exit' EXIT

# Instalator obsługuje wyłącznie lokalnego Dockera: zdalny daemon dawałby wyniki o innym
# hoście, a lokalne ścieżki bind-mountów i porty dotyczyłyby nie tej maszyny.
require_local_docker() {
    local context endpoint
    context=$(docker context show 2>/dev/null) || { echo 'Nie udało się odczytać kontekstu Dockera.' >&2; return 1; }
    endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}' "$context" 2>/dev/null) ||
        { echo "Nie udało się odczytać punktu końcowego kontekstu $context." >&2; return 1; }
    [[ $endpoint == unix:///var/run/docker.sock ]] ||
        { echo "Instalator wymaga lokalnego /var/run/docker.sock (kontekst $context: $endpoint)." >&2; return 1; }
}
# Kontekst sprawdzamy PRZED `--ensure-deps`: doinstalowanie pakietów zegara zmienia
# hosta, a przy zdalnym demonie i tak nie wolno nam niczego tu robić. Brak Dockera to
# jeszcze nie błąd — kontekst sprawdzimy zaraz po jego instalacji.
docker_present=false
if command -v docker >/dev/null; then
    docker_present=true
    require_local_docker || exit 1
fi

# Zły zegar hosta psuje DoH (walidacja TLS), pobieranie list i wykresy Grafany. Kontrola
# przed pierwszą zmianą: instalator przerywa, gdy zegara nie da się zsynchronizować.
# `--ensure-deps` doinstalowuje pakiety, bez których timedatectl w ogóle nie działa (dbus)
# i nikt nie pilnuje zegara po restarcie (systemd-timesyncd).
bash "$repo/scripts/time-sync.sh" --ensure-deps
base=/opt/blocky
monitoring=$base/monitoring
# Dziennik odzysku bazy: nazwy archiwalnych kontenerów zatrzymanych przez
# odzysk. Ścieżka musi być znana od początku, bo wycofanie czyta dziennik
# także wtedy, gdy przerywamy Pythona w trakcie odzysku.
db_stopped_file="$base/.db-recovery-stopped.tmp"
blocky_version=v0.38.0
blocky_image=ghcr.io/0xerr0r/blocky:$blocky_version
db_image=mariadb:11.4.14
prom_image=prom/prometheus:v3.16.0
grafana_image=grafana/grafana:13.4.0
min_free_kb=$((2 * 1024 * 1024))
# Znacznik czasu bierzymy po kontroli zegara: nazwy kopii konfiguracji, zrzutów
# bezpieczeństwa i zachowanych kontenerów dostaną czas z już poprawionego zegara.
stamp=$(date -u +%Y%m%dT%H%M%S%6NZ)

if ! $docker_present; then
    command -v dietpi-software >/dev/null || { echo 'Zainstaluj Docker Engine przed instalacją.'; exit 1; }
    dietpi-software install 162
    require_local_docker || exit 1
fi
if ! python3 -c 'import yaml' >/dev/null 2>&1 || ! command -v curl >/dev/null || ! command -v ss >/dev/null; then
    apt-get update
    apt-get install -y python3 python3-yaml curl ca-certificates iproute2
fi
# Bez ss kontrole portów przechodziłyby po cichu, a konflikt na 53 wyszedłby dopiero
# po podmianie kontenera bazy.
command -v ss >/dev/null || { echo 'Brak programu ss (iproute2): kontrole portów nie mogą działać.' >&2; exit 1; }
systemctl enable --now docker
docker info >/dev/null

free_kb=$(df -Pk /opt | awk 'NR==2 {print $4}')
(( free_kb >= min_free_kb )) || { echo "Za mało wolnego miejsca w /opt (wymagane 2 GiB)."; exit 1; }
# Obrazy i wolumeny Dockera leżą w /var/lib/docker, a nie w /opt: brak miejsca tam
# blokuje pobranie obrazu i start kontenera, choć /opt ma zapas.
docker_free_kb=$(df -Pk /var/lib/docker 2>/dev/null | awk 'NR==2 {print $4}') || docker_free_kb=''
if [[ -n $docker_free_kb ]]; then
    (( docker_free_kb >= min_free_kb )) ||
        { echo "Za mało wolnego miejsca w /var/lib/docker (wymagane 2 GiB)."; exit 1; }
fi

mkdir -p "$monitoring"
# Hasło bazy trafia do config.yml (DSN w queryLog), więc katalog musi być zamknięty dla
# innych lokalnych użytkowników. Kontenery czytają zamontowane pliki po inode — tryb
# katalogu nadrzędnego ich nie dotyczy.
chmod 0700 "$base"
# Właściciel katalogu i konfiguracji musi być root: hasło bazy trafia do plików
# w /opt/blocky, a inny właściciel podmieniłby je przed startem kontenera.
require_root_owner "$base" || exit 1
if [[ ! -f $base/config.yml ]]; then
    [[ $mode == all ]] || { echo 'Brak /opt/blocky/config.yml'; exit 1; }
    install -m 0644 "$repo/config.yml" "$base/config.yml"
fi
# Tryb normalizujemy także dla istniejącego pliku: obraz Blocky działa jako UID 100,
# a config 0600 (naturalne „utwardzenie”) wywala walidację i start.
chmod 0644 "$base/config.yml"
require_root_owner "$base/config.yml" || exit 1

# Wersja obrazu, który faktycznie będzie używał konfiguracji: pprof wymaga Blocky >= v0.36.
running_version=$blocky_version
blocky_was_running=false
if docker container inspect blocky >/dev/null 2>&1; then
    running_image=$(docker inspect --format '{{.Config.Image}}' blocky)
    # Obraz, sieć, plik konfiguracji i wolumen cache sprawdza skrypt: po aktualizacji
    # referencja obrazu jest identyfikatorem sha256, więc sama biała lista prefiksów
    # odrzuciłaby kontener, który sami utworzyliśmy.
    python3 "$repo/scripts/check-containers.py" --blocky
    # Celowo zatrzymany blocky ma zostać zatrzymany: instalator go nie uruchamia.
    [[ $(docker inspect --format '{{.State.Running}}' blocky) == true ]] && blocky_was_running=true
    # Najpierw odcinamy digest, potem bierzemy tag: dla referencji z @sha256 kolejność
    # odwrotna dawałaby fragment hasza zamiast wersji, a to wyłączałoby pprof.
    running_version=${running_image%%@*}
    running_version=${running_version##*:}
    if [[ ! $running_version =~ ^v?[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        # Obraz pinowany digestem nie ma wersji w referencji — czytamy etykietę obrazu.
        image_id=$(docker inspect --format '{{.Image}}' blocky)
        running_version=$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$image_id" 2>/dev/null || true)
        [[ $running_version == '<no value>' ]] && running_version=''
    fi
else
    [[ $mode == all ]] || { echo 'Brak kontenera blocky'; exit 1; }
fi
# Porty Blocky sprawdzamy tylko wtedy, gdy Blocky zostanie uruchomiony.
# Kontener, który istnieje, ale był zatrzymany, zostaje zatrzymany (patrz
# niżej), więc portu nie zajmie, a obca usługa na 53 nie jest przeszkodą.
blocky_exists=false
blocky_running=false
if docker container inspect blocky >/dev/null 2>&1; then
    blocky_exists=true
    [[ $(docker inspect --format '{{.State.Running}}' blocky 2>/dev/null) == true ]] && blocky_running=true
fi
if ! $blocky_running && ! $blocky_exists && [[ $mode == all ]]; then
    # Bez potoku: `ss | grep -q` potrafi zakończyć się kodem 141 (SIGPIPE) przy pipefail.
    # Kod wyjścia `ss` sprawdzamy osobno: błąd narzędzia z pustym wynikiem to nie
    # „port wolny", tylko stan nieznany — wtedy odmawiamy, zamiast zakładać,
    # że port 53 albo 4000 jest wolny.
    if ! ss_list=$(ss -H -lntup '( sport = :53 or sport = :4000 )'); then
        echo 'Nie udało się sprawdzić portów 53 i 4000 (błąd programu ss). '\
             'Sprawdź, czy iproute2 działa, i spróbuj ponownie.' >&2
        exit 1
    fi
    if [[ -n $ss_list ]]; then
        echo 'Port 53 lub 4000 zajęty. Rozwiąż konflikt przed instalacją.'; exit 1
    fi
fi

# Stan bazy rozpoznajemy PRZED `configure.py credentials`: na pustym wolumenie MariaDB
# wymaga opcji hasła root, inaczej start kończy się błędem dopiero po wymianie kontenera.
db_volume_exists=false
if docker volume inspect blocky_db_data >/dev/null 2>&1; then db_volume_exists=true; fi
db_container_exists=false
if docker inspect blocky-db >/dev/null 2>&1; then db_container_exists=true; fi
# Pusty wolumen (bez katalogu mysql) oznacza, że baza jeszcze się nie inicjalizowała:
# kontener musi dostać hasło root, inaczej start kończy się błędem.
db_volume_empty=false
db_mountpoint_unknown=false
if $db_volume_exists; then
    db_mountpoint=$(docker volume inspect --format '{{.Mountpoint}}' blocky_db_data 2>/dev/null) ||
        db_mountpoint=''
    if [[ -n $db_mountpoint ]]; then
        if [[ ! -d $db_mountpoint/mysql ]]; then db_volume_empty=true; fi
    else
        db_mountpoint_unknown=true
    fi
fi

# Istniejąca Grafana trzyma hasło administratora w swojej bazie danych: wygenerowane nowe
# hasło nigdy jej nie zastąpi, a instalator twierdziłby, że stare zachowano. Bez pliku
# z hasłem odmawiamy — tak jak migrate.py.
grafana_existed=false
grafana_volume_exists=false
# Kontener i wolumen sprawdzamy osobno: kontener można usunąć, a dane (wraz z
# hasłem administratora w bazie Grafany) zostają w wolumenie blocky_grafana_data.
# Sam kontener zniknął — hasło administratora wciąż tam jest.
grafana_check() {
    if docker inspect blocky-grafana >/dev/null 2>&1; then
        grafana_existed=true
    fi
    if docker volume inspect blocky_grafana_data >/dev/null 2>&1; then
        grafana_volume_exists=true
    fi
    if ! $grafana_existed && ! $grafana_volume_exists; then
        return 0
    fi
    if [[ ! -f $monitoring/grafana.env ]] ||
        ! grep -qE '^GF_SECURITY_ADMIN_PASSWORD=.+$' "$monitoring/grafana.env"; then
        echo 'Grafana już istnieje (zachowany wolumen blocky_grafana_data), a '\
             '/opt/blocky/monitoring/grafana.env nie zawiera hasła administratora: hasła '\
             'w bazie Grafany nie da się odzyskać, a nowe niczego w niej nie zmieni. '\
             'Usuń wolumen blocky_grafana_data, jeśli chcesz zacząć od nowa.' >&2
        exit 1
    fi
}
grafana_check

credentials_args=(credentials --directory "$monitoring")
# Stan katalogu danych decyduje, czy MariaDB inicjalizuje się od zera (wtedy
# potrzebne jest hasło root), czy ma już własne dane, czy nie wiemy tego.
# Istnienie kontenera nie mówi nic o stanie bazy: wolumen może być pusty,
# a kontener istnieć.
db_state=initialised
if ! $db_volume_exists || $db_volume_empty; then
    db_state=fresh
elif $db_mountpoint_unknown && ! $recover_data; then
    # Nie umiemy odczytać punktu montowania: wolumenu nie ruszamy na własną odpowiedzialność.
    db_state=unknown
fi
credentials_args+=(--db-state "$db_state")
python3 "$repo/scripts/configure.py" "${credentials_args[@]}"
# Pliki env z hasłami powstają dopiero w configure.py: ich właściciel musi być
# root, bo hasło bazy trafia do pliku, który kontener czyta przy starcie.
# `require_root_owner` przepuszcza plik, którego jeszcze nie ma.
# Dla `mariadb.env` to właściwa kontrola: istniejący plik configure.py tylko
# `chmod`-uje, więc obcy właściciel przetrwałby do startu kontenera. `grafana.env`
# configure.py zawsze przepisuje atomowo jako root, więc tutaj kontrola potwierdza
# stan po konfiguracji — nie jest strażnikiem obcego właściciela.
require_root_owner "$monitoring/mariadb.env" || exit 1
require_root_owner "$monitoring/grafana.env" || exit 1
python3 "$repo/scripts/check-containers.py" "$monitoring"

# Przerwany w połowie poprzedni przebieg zostawia wolumen bez kontenera blocky-db.
# Odtwarzamy kontener na tym wolumenie tylko wtedy, gdy najnowszy zachowany kontener
# potwierdza hasło z mariadb.env. Obraz bierzemy z zachowanego kontenera: podniesienie
# wersji silnika bazy na istniejącym katalogu danych jest nieodwracalne.
db_recovery=''
if $db_volume_exists && ! $db_container_exists && ! $db_volume_empty; then
    db_recovery_flag=no-recover-data
    if $recover_data; then db_recovery_flag=recover-data; fi
    db_stopped_file="$base/.db-recovery-stopped.tmp"
    # Starego dziennika nie usuwamy: Python dopisuje do niego nazwy
    # zatrzymanych kontenerów, a wycofanie czyta cały plik — nazwy z
    # poprzedniego przebiegu też muszą wrócić do pracy.
    if ! db_recovery=$(python3 - "$monitoring/mariadb.env" "$repo/scripts/retention.py" \
        "$db_recovery_flag" "$db_stopped_file" <<'PY'
import importlib.util, json, re, subprocess, sys
import os
from pathlib import Path

try:
    recover_data = len(sys.argv) > 3 and sys.argv[3] == "recover-data"
    stopped_file = sys.argv[4] if len(sys.argv) > 4 else ""
    # Klucz sortowania bierzemy z retention.py: porównanie wszystkich cyfr znacznika jako
    # jednej liczby uznałoby dłuższy znacznik za nowszy niezależnie od daty.
    spec = importlib.util.spec_from_file_location('retention', sys.argv[2])
    retention = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(retention)
    # Plik env czytamy sami: `dict(...)` brałby ostatni wpis przy duplikacie, a dwa
    # różne hasła w jednym pliku to stan nieznany — hasło bazy musi być
    # jednoznaczne. Duplikat klucza hasła odrzucamy PRZED pierwszą komendą
    # mutującą (`docker stop`), więc odmowa nie zostawia zatrzymanych kontenerów.
    env = {}
    password_keys = ("MARIADB_PASSWORD", "MARIADB_ROOT_PASSWORD")
    for number, line in enumerate(Path(sys.argv[1]).read_text().splitlines(), start=1):
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            sys.exit(f"Plik {sys.argv[1]} ma w linii {number} wpis bez '=' — "
                     "nie umiem odczytać hasła bazy.")
        key, value = line.split("=", 1)
        if key in password_keys and key in env:
            sys.exit(f"Plik {sys.argv[1]} zawiera dwa przypisania {key} — hasło bazy "
                     "musi być jednoznaczne. Usuń duplikat i spróbuj ponownie.")
        env[key] = value
    names = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"],
                           capture_output=True, text=True, check=True).stdout.split()
    pattern = re.compile(r"^blocky-db-before-(\d{8}T\d{6,18})Z$")
    retired = []
    for name in names:
        match = pattern.match(name)
        if match:
            retired.append((retention.stamp_key(match.group(1)), name))
    retired.sort()
    if not retired:
        sys.exit("Istnieje wolumen bazy bez kontenera blocky-db i bez zachowanego kontenera. "
                 "Najpierw odtwórz kontener z jego oryginalnym hasłem.")
    # Bez jawnej zgody nie podnosimy archiwalnej bazy: obraz mógłby zmienić
    # format danych na istniejącym katalogu.
    if not recover_data:
        sys.exit(f"Wolumen blocky_db_data ma tylko zachowane kontenery "
                 f"(np. {retired[-1][1]}). Odzysk wymaga --recover-data: "
                 "sprawdź najpierw obraz, hasło i punkt montowania.")
    # Sprawdzamy wszystkich kandydatów, nie tylko najnowszego: kontener na tym samym
    # datadirze to drugi MariaDB, a bazę trzyma ten, który działa.
    matched = []
    for _, name in reversed(retired):
        raw = subprocess.run(["docker", "inspect", name],
                             capture_output=True, text=True, check=True).stdout
        info = json.loads(raw)[0]
        actual = dict(value.split("=", 1)
                      for value in (info.get("Config", {}).get("Env") or []) if "=" in value)
        # Kandydat musi używać tej samej bazy i użytkownika co żywy kontener:
        # inna baza w tym samym wolumenie to inny zestaw danych.
        if actual.get("MARIADB_USER") != "blocky" or actual.get("MARIADB_DATABASE") != "blocky":
            continue
        if not env.get("MARIADB_PASSWORD") or actual.get("MARIADB_PASSWORD") != env["MARIADB_PASSWORD"]:
            continue
        mounts = info.get("Mounts") or []
        if not any(mount.get("Type") == "volume" and mount.get("Name") == "blocky_db_data"
                   and mount.get("Destination") == "/var/lib/mysql" for mount in mounts):
            continue
        # Polityka restartu archiwum: `always` (ustawiona ręcznie) kazałaby mu
        # wstać po restarcie demona obok nowej bazy na tym samym wolumenie.
        # Brak odczytanej polityki to też „nie `no`" — wtedy autostart wyłączamy.
        policy = ((info.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name") or ""
        matched.append((name, bool((info.get("State") or {}).get("Running")), policy))
    if not matched:
        sys.exit("Żaden zachowany kontener bazy nie ma hasła z mariadb.env i wolumenu "
                 "blocky_db_data w /var/lib/mysql. Nie odtwarzam bazy automatycznie.")
    # Działający kontener na tym wolumenie trzyma bazę otwartą — zatrzymujemy go, żeby
    # nowy MariaDB nie dostał tego samego datadiru.
    # Nazwy zatrzymywanych kontenerów zapisujemy: przy wycofaniu trzeba je podnieść,
    # bo następca mógł jeszcze nie powstać.
    for name, running, policy in matched:
        if running:
            # Nazwę zapisujemy PRZED zatrzymaniem: `docker stop` może zwrócić błąd po
            # faktycznym zatrzymaniu kontenera (przerwane połączenie z demonem, sygnał),
            # a wycofanie musi wiedzieć, czego próbowaliśmy. Podniesienie kontenera, który
            # wciąż działa, jest bezskuteczne, ale niczego nie psuje.
            if stopped_file:
                with open(stopped_file, "a") as stream:
                    stream.write(f"{name} ")
                    stream.flush()
                    os.fsync(stream.fileno())
            subprocess.run(["docker", "stop", "--timeout", "60", name], check=True)
        # Archiwum nie może wstać samo po restarcie demona: z polityką `always`
        # (ustawioną ręcznie) wstałoby obok nowej bazy na tym samym wolumenie.
        # Dotyczy to KAŻDEGO dopasowanego archiwum — także tego, które już stało:
        # `docker stop` niczego w nim nie zmienia, a autostart zostawiony w stanie
        # `always` podniósłby je po restarcie demona. Wyłączamy autostart; wycofanie
        # przywraca `unless-stopped` po podniesieniu. Niepowodzenie = odmowa.
        if policy != "no":
            try:
                subprocess.run(["docker", "update", "--restart=no", name], check=True)
            except subprocess.CalledProcessError:
                sys.exit(f"Nie udało się wyłączyć autostartu archiwalnego kontenera bazy {name}. "
                         f"Wyłącz go ręcznie: docker update --restart=no {name}")
    print(matched[0][0])
except Exception as error:
    sys.exit(f"Nie udało się sprawdzić zachowanych kontenerów bazy ({type(error).__name__}).")
PY
    ); then
        # Python mógł zatrzymać część kontenerów, zanim się wywrócił: nazwy dopisuje
        # przed każdym `docker stop`. Dziennika NIE czytamy i nie usuwamy w tym miejscu —
        # `abort_run` czyta go sam (także razem z nazwami z poprzedniego przebiegu)
        # i kasuje dopiero po udanym podniesieniu wszystkich nazw; przy błędzie
        # `docker start` zostają w pliku nazwy, które nie wstały. Wcześniej dziennik
        # znikał tutaj, więc nieudane wycofanie gubiło je dla następnego przebiegu.
        # Odmowa dotyczy automatycznego odtworzenia kontenera bazy: wycofanie może
        # jeszcze podnieść archiwalny kontener zatrzymany w tym lub poprzednim
        # przebiegu.
        echo 'Odmowa dotyczy automatycznego odtworzenia kontenera bazy; wycofanie może '\
             'jeszcze podnieść archiwalny kontener bazy zatrzymany w tym lub poprzednim przebiegu.' >&2
        exit 1
    fi
    # Dziennik zostaje na dysku do wycofania albo do zakończenia instalacji (patrz wyżej).
    echo "Odtwarzam kontener blocky-db na istniejącym wolumenie (hasło potwierdzone w $db_recovery)."
fi

# Porty kontenerów sprawdzamy PO odzysku bazy: archiwalny kontener trzyma 3307
# (mapowanie 127.0.0.1:3307:3306), a instalator zatrzymuje go dopiero w odzysku.
# Wcześniejsza kontrola odrzucałaby samą siebie komunikatem o zajętym porcie.
for item in blocky-db:3307 blocky-prometheus:9090 blocky-grafana:3001; do
    name=${item%:*}; port=${item#*:}
    # Kontener, który istnieje, ale nie działa, portu nie trzyma — mimo togo
    # sprawdzamy go: podmiana podniesie kontener dopiero po instalacji.
    if docker inspect "$name" >/dev/null 2>&1 &&
        [[ $(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null) == true ]]; then
        continue
    fi
    if ! ss_list=$(ss -H -lntup "( sport = :$port )"); then
        # Błąd `ss` to stan nieznany, nie wolny port: bez potwierdzenia
        # nie wolno zakładać, że port jest wolny.
        echo "Nie udało się sprawdzić portu $port (błąd programu ss). Sprawdź, czy iproute2 działa, i spróbuj ponownie." >&2
        exit 1
    fi
    if [[ -n $ss_list ]]; then
        # Port 3307 może trzymać nasz własny kontener bazy (np. archiwalny podniesiony
        # przy wycofaniu): to nie obca usługa, tylko BlockySetup.
        running_names=$(docker ps --format '{{.Names}}' 2>/dev/null || true)
        if [[ $port == 3307 && $running_names == *blocky-db* ]]; then
            echo "Port 3307 zajęty przez kontener bazy BlockySetup. Zatrzymaj go przed instalacją: docker stop <nazwa kontenera>."; exit 1
        fi
        echo "Port $port zajęty przez inną usługę. Rozwiąż konflikt przed instalacją."; exit 1
    fi
done

# Retain existing monitoring images; fetch images for new services before replacement.
if docker inspect blocky-db >/dev/null 2>&1; then
    db_image=$(docker inspect --format '{{.Image}}' blocky-db)
elif [[ -n $db_recovery ]]; then
    # Wolumen utworzył ten obraz — nie pozwalamy instalatorowi podnieść wersji silnika bazy.
    db_image=$(docker inspect --format '{{.Image}}' "$db_recovery")
fi
if docker inspect blocky-prometheus >/dev/null 2>&1; then prom_image=$(docker inspect --format '{{.Image}}' blocky-prometheus); fi
if docker inspect blocky-grafana >/dev/null 2>&1; then grafana_image=$(docker inspect --format '{{.Image}}' blocky-grafana); fi
# W trybie --monitoring-only obraz Blocky zostaje ten, który już działa: pobieranie
# domyślnego obrazu tylko po to, by go zaraz nie użyć, blokuje instalację monitoringu,
# gdy GHCR jest niedostępne.
blocky_pull_image=$blocky_image
if [[ $mode == monitoring ]] && docker inspect blocky >/dev/null 2>&1; then
    blocky_pull_image=$(docker inspect --format '{{.Image}}' blocky)
fi
for image in "$blocky_pull_image" "$prom_image" "$grafana_image" "$db_image"; do
    [[ $image == sha256:* ]] && continue
    docker pull "$image"
done
# Konfigurację przygotowujemy i walidujemy PRZED wymianą kontenera bazy: błędny config
# = najpierw wymiana działającej bazy, potem abort.
# Własna kopia konfiguracji: ścieżka kopii z configure.py pojawia się dopiero po jego
# powrocie, a przy przerwanym zapisie właśnie jej brakuje — trap musi mieć skąd wrócić.
# Nazwa pasuje do reguły retention.py (config.yml.backup-*), więc kopia nie rośnie bez końca.
config_backup_local="$base/config.yml.backup-$stamp"
config_backup_tmp="$base/.config.yml.backup.tmp"
# Kopię zapisujemy pod nazwą tymczasową, fsyncujemy i porównujemy z oryginałem:
# przerwany `install` zostawiłby plik ucięty, a wycofanie skasowałoby nim
# działający config. Do miejsca przenosimy ją dopiero po kontroli.
rm -f "$config_backup_tmp"
if install -m 0600 "$base/config.yml" "$config_backup_tmp" &&
    { sync "$config_backup_tmp" 2>/dev/null || sync; } &&
    cmp -s "$base/config.yml" "$config_backup_tmp"; then
    mv -f "$config_backup_tmp" "$config_backup_local"
    config_backup_ready=true
else
    rm -f "$config_backup_tmp"
    echo 'Nie udało się w całości skopiować konfiguracji — przerywam instalację: configure.py zmienia aktywną konfigurację, a bez jej kopii wycofanie byłoby niemożliwe.' >&2
    exit 1
fi

# Punkt odniesienia dla sondy DNS: stan sprzed zmiany odróżnia regresję od awarii
# upstreamu (brak łączności). Bez działającego Blocky punktu odniesienia nie ma.
dns_baseline=''
if $blocky_was_running; then
    dns_baseline=fail
    # Trzy próby dwie sekundy apart: jednorazowy błąd sieci nie powinien
    # przekreślać instalacji, trzy porażki z rzędu to już awaria.
    for attempt in 1 2 3; do
        if python3 "$repo/scripts/dnsprobe.py" >/dev/null 2>&1; then dns_baseline=ok; break; fi
        if [[ $attempt -lt 3 ]]; then sleep 2; fi
    done
fi
configure_args=(config --directory "$monitoring" --config "$base/config.yml" --blocky-version "$running_version")
$bind_api_local && configure_args+=(--bind-api-local)
backup=$(python3 "$repo/scripts/configure.py" "${configure_args[@]}")
# Konfigurację waliduje obraz, który będzie obsługiwał zapytania: stary kontener
# może nie znać kluczy, które akceptuje najnowszy obraz.
validate_image=$blocky_image
if docker inspect blocky >/dev/null 2>&1; then
    validate_image=$(docker inspect --format '{{.Image}}' blocky)
fi
if ! docker run --rm --network host --mount type=bind,src="$base/config.yml",dst=/app/config.yml,readonly \
    "$validate_image" validate --config /app/config.yml; then
    restore_config || true; exit 1
fi

# Żywe pliki monitoringu zabezpieczamy kopią przed podmianą: kontenery monitoringu montują
# je właśnie z /opt/blocky/monitoring, więc uszkodzony plik po podmianie obciąża ich
# bind-mount do czasu poprawki. Kopia jest wyłącznie buforem wycofania — po zakończeniu
# przebiegu (albo po wycofaniu) usuwamy ją, żeby nie rosła w nieskończoność.
monitoring_backup="$base/monitoring.pre-install-$stamp"
monitoring_backup_tmp="$base/.monitoring.pre-install.tmp"
# Kopię budujemy pod nazwą tymczasową: przerwane `cp` zostawiłoby katalog
# niekompletny, a wycofanie kasowałoby nim żywe pliki monitoringu.
rm -rf "$monitoring_backup_tmp"
mkdir -p "$monitoring_backup_tmp"
monitoring_backup_complete=true
if [[ -f $monitoring/prometheus.yml ]]; then
    if ! cp -p "$monitoring/prometheus.yml" "$monitoring_backup_tmp/prometheus.yml" ||
        ! cmp -s "$monitoring/prometheus.yml" "$monitoring_backup_tmp/prometheus.yml"; then
        monitoring_backup_complete=false
    fi
fi
for part in provisioning dashboards; do
    if [[ -d $monitoring/grafana/$part ]]; then
        if ! cp -a "$monitoring/grafana/$part" "$monitoring_backup_tmp/$part" ||
            ! copy_directory_complete "$monitoring/grafana/$part" "$monitoring_backup_tmp/$part"; then
            monitoring_backup_complete=false
        fi
    fi
done
if $monitoring_backup_complete; then
    mv "$monitoring_backup_tmp" "$monitoring_backup"
    monitoring_backup_ready=true
else
    rm -rf "$monitoring_backup_tmp"
    echo 'Kopia plików monitoringu jest niekompletna — przerywam instalację: podmiana plików nie miałaby bufora wycofania.' >&2
    exit 1
fi

# Cel scrapowania Blocky pochodzi z `ports.http` aktywnej konfiguracji: sztywne
# 127.0.0.1:4000 w szablonie przestałoby zbierać metryki, gdy operator przenosi nasłuch
# API na adres LAN. Renderujemy do pliku tymczasowego — żywy plik zostaje nietknięty,
# dopóki nowy nie przejdzie walidacją promtool.
prometheus_new="$monitoring/prometheus.yml.new"
if ! python3 "$repo/scripts/prometheus_target.py" --config "$base/config.yml" \
    --template "$repo/monitoring/prometheus.yml" --output "$prometheus_new"; then
    rm -f "$prometheus_new"
    echo 'Nie udało się wyrenderować prometheus.yml; nie podmieniam plików monitoringu.' >&2
    exit 1
fi
# Uszkodzony prometheus.yml albo dashboard w repo dałby crash-loop monitoringu dopiero po
# podmianie kontenerów: sprawdzamy pliki, zanim cokolwiek wycofamy.
if ! docker run --rm --entrypoint promtool \
    --mount "type=bind,src=$prometheus_new,dst=/etc/prometheus/prometheus.yml,readonly" \
    "$prom_image" check config /etc/prometheus/prometheus.yml; then
    rm -f "$prometheus_new"
    echo 'prometheus.yml nie przechodzi walidacji promtool; nie podmieniam kontenerów.' >&2
    exit 1
fi
if ! python3 - "$repo/monitoring/grafana" <<'PY'
import json
from pathlib import Path
import sys

import yaml

problems = []
for path in sorted(Path(sys.argv[1]).rglob('*')):
    if not path.is_file():
        continue
    try:
        if path.suffix == '.json':
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                problems.append(f'{path.name}: dashboard musi być obiektem JSON')
        elif path.suffix in ('.yml', '.yaml'):
            yaml.safe_load(path.read_text())
    except (ValueError, yaml.YAMLError) as error:
        problems.append(f'{path.name}: {type(error).__name__}')
for problem in problems:
    print(problem, file=sys.stderr)
sys.exit(1 if problems else 0)
PY
then
    rm -f "$prometheus_new"
    echo 'Pliki provisioningu albo dashboardy Grafany są uszkodzone; nie podmieniam kontenerów.' >&2
    exit 1
fi

# Wszystko przeszło walidację — teraz podmieniamy pliki monitoringu.
install -m 0644 "$prometheus_new" "$monitoring/prometheus.yml"
rm -f "$prometheus_new"
mkdir -p "$monitoring/grafana"
# Katalog docelowy usuwamy przed kopią: inaczej w monitoringu zostają dashboardy i źródła
# danych, które usunęliśmy w repo, a Prometheus nadal by je serwował.
rm -rf "$monitoring/grafana/provisioning" "$monitoring/grafana/dashboards"
cp -R "$repo/monitoring/grafana/provisioning" "$repo/monitoring/grafana/dashboards" "$monitoring/grafana/"
# DietPi/root may use umask 077; the Grafana container runs as UID 472.
# These directories contain public dashboard definitions, not the .env secrets.
find "$monitoring/grafana" -type d -exec chmod 755 {} +
find "$monitoring/grafana" -type f -exec chmod 644 {} +
log_opts=(--log-driver json-file --log-opt max-size=10m --log-opt max-file=3)

# Polityka restartu kontenera w składni `docker update --restart=`. Odczytujemy ją przed
# wycofaniem, bo `docker update --restart=no` kasuje oryginał, a `recover` ma przywrócić
# dokładnie ten tryb (a nie `unless-stopped` na siłę).
restart_policy_of() {
    local name=$1 policy count
    policy=$(docker inspect --format '{{.HostConfig.RestartPolicy.Name}}' "$name" 2>/dev/null) || policy=''
    count=$(docker inspect --format '{{.HostConfig.RestartPolicy.MaximumRetryCount}}' "$name" 2>/dev/null) || count=''
    if [[ $policy == on-failure && -n $count && $count != 0 ]]; then
        printf 'on-failure:%s' "$count"
    elif [[ -n $policy ]]; then
        # Także `no` jest poprawną polityką: kontener celowo zatrzymany ma tak zostać.
        printf '%s' "$policy"
    else
        # Polityki nie dało się odczytać — kontenery BlockySetup i tak startują zawsze.
        printf 'unless-stopped'
    fi
}

# Polityka zapamiętana przy wycofaniu danego kontenera; bez wpisu bierzemy bezpieczną
# wartość domyślną (kontenery BlockySetup i tak startują z `--restart unless-stopped`).
policy_for() {
    local name=$1 entry
    for entry in ${retired_policy-}; do
        if [[ $entry == "$name="* ]]; then
            printf '%s' "${entry#*=}"
            return 0
        fi
    done
    printf 'unless-stopped'
}

# Stare kontenery są zachowywane pod nazwą NAZWA-before-DATA zamiast usuwane:
# przerwany przebieg (np. zanik prądu) nie zostawia osieroconego wolumenu.
retire() {
    local name=$1 policy status
    status=$(container_status "$name") || status=unknown
    case $status in
        absent)
            # Kontenera nie ma — nie ma czego wycofywać.
            return 0 ;;
        unknown)
            # Nie udało się potwierdzić, czy kontener istnieje. Nie zgadujemy:
            # przerywamy, zanim cokolwiek zmutujemy. Nazwę zapamiętujemy, bo
            # kontener może istnieć — wycofanie nie może go usunąć po nazwie.
            retired_present="${retired_present-} $name"
            pending_recovery="${pending_recovery-} $name"
            echo "Nie udało się ustalić, czy kontener $name istnieje — przerywam instalację." >&2
            return 1 ;;
    esac
    # Politykę restartu czytamy, zanim kontener zostanie wycofany.
    policy=$(restart_policy_of "$name")
    # Do `pending_recovery` dopisujemy nazwę PRZED pierwszą komendą mutującą: błąd w
    # połowie (przerwane `stop`, odrzucone `rename`) nie może zostawić usługi zatrzymanej
    # bez drogi powrotu — wycofanie musi wtedy wiedzieć o tym kontenerze.
    pending_recovery="${pending_recovery-} $name"
    retired_present="${retired_present-} $name"
    retired_policy="${retired_policy-} $name=$policy"
    # Domyślne 10 s potrafi ubić InnoDB w trakcie zapisu; 60 s daje czas na czyste zamknięcie.
    docker stop --timeout 60 "$name" >/dev/null
    # `docker stop` wraca po zatrzymaniu, ale kontener może zostać w stanie
    # "stopping" (przerwane `stop`, odebrana odpowiedź). W oknie zatrzymywania
    # `docker start` jest cichym no-op (304, kod 0), więc czekamy na faktyczne
    # zatrzymanie; po przekroczeniu budżetu przerywamy (fail closed).
    if ! wait_container_stopped "$name"; then
        echo "Kontener $name nie zatrzymał się w wyznaczonym czasie — przerywam instalację." >&2
        return 1
    fi
    docker rename "$name" "$name-before-$stamp"
    docker update --restart=no "$name-before-$stamp" >/dev/null
}

# Gdy tworzenie nowego kontenera zawiedzie, nowy obraz nie zdążył zapisać do
# wolumenu — powrót do zachowanego kontenera jest wtedy bezpieczne.
recover() {
    local name=$1 status
    if docker inspect "$name-before-$stamp" >/dev/null 2>&1; then
        # Zachowany kontener istnieje: nazwa należy do nowego (albo niedokończonego)
        # kontenera — usuwamy go i wracamy do zachowanego. Kasujemy tylko naszego
        # następcę (potwierdzonego znacznikiem): obcy kontener pod naszą nazwą
        # zostawiamy w spokoju, bo `docker rm -f` po nazwie skasowałby jego dane.
        remove_new_container "$name" || return 1
        docker rename "$name-before-$stamp" "$name" || return 1
        docker update --restart="$(policy_for "$name")" "$name" >/dev/null || return 1
        # Start w oknie zatrzymywania to cichy no-op (304, kod 0): czekamy na
        # faktyczne zatrzymanie, żeby start naprawdę coś zrobił.
        if ! wait_container_stopped "$name"; then
            echo "Kontener $name: nie udało się potwierdzić zatrzymania — nie uruchamiam go." >&2
            return 1
        fi
        docker start "$name" >/dev/null || return 1
        echo "Przywrócono poprzedni kontener $name." >&2
        return 0
    fi
    if [[ " ${retired_present-} " == *" $name "* ]]; then
        # Rename się nie udał: stary kontener wciąż ma swoją nazwę i jest tylko
        # zatrzymany. Nie usuwamy go — to jedyna kopia usługi.
        status=$(container_status "$name") || status=unknown
        if [[ $status == unknown ]]; then
            echo "Nie udało się ustalić stanu kontenera $name — nie uruchamiam go." >&2
            return 1
        fi
        if [[ $status == running ]]; then
            # Może to okno zatrzymywania: `docker start` byłby wtedy cichym
            # no-op (304, kod 0), a kontener po chwili stanąłby. Czekamy na koniec
            # zatrzymywania; jeśli wciąż działa, to naprawdę pracował.
            if ! wait_container_stopped "$name"; then
                status=$(container_status "$name") || status=unknown
                if [[ $status == running ]]; then
                    echo "Przywrócono stan kontenera $name (kontener już działał)." >&2
                    return 0
                fi
                echo "Kontener $name: nie udało się potwierdzić stanu — nie uruchamiam go." >&2
                return 1
            fi
        fi
        if docker start "$name" >/dev/null 2>&1; then
            echo "Przywrócono stan kontenera $name (rename do $name-before-$stamp się nie udał)." >&2
        else
            echo "Kontener $name pozostał zatrzymany: nie udało się go uruchomić. Sprawdź docker logs $name." >&2
            return 1
        fi
        return 0
    fi
    # Starego kontenera nie było: nazwa należy do niedokończonego nowego — usuwamy go.
    remove_new_container "$name" || return 1
}

# Usługa wróciła do starego kontenera (następca nie wstał): wycofanie nie ma już
# czego odtwarzać, a pliki monitoringu wracają do stanu sprzed instalacji.
mark_recovered() {
    local rest='' name
    for name in ${pending_recovery-}; do
        [[ $name == "$1" ]] || rest="$rest $name"
    done
    pending_recovery=$rest
}

# Następca stoi już w miejscu starego kontenera: plików monitoringu dla tej usługi
# nie przywracamy — nowy kontener korzysta z nowych plików.
mark_replaced() {
    mark_recovered "$1"
    replaced_services="${replaced_services-} $1"
}

# Rejestracja nazwy w kolejce wycofania, bez powtórek: tę samą nazwę dodaje
# `retire` (gdy był poprzednik) i zabezpieczenie świeżego kontenera.
remember_pending() {
    local name=$1 entry
    for entry in ${pending_recovery-}; do
        [[ $entry == "$name" ]] && return 0
    done
    pending_recovery="${pending_recovery-} $name"
}

# Nowy kontener bazy po nieudanym starcie: zatrzymujemy go i wyłączamy mu
# autostart. Bez tego wzniósłby się po restarcie hosta i zajął wolumen bazy
# mimo awarii — obok archiwalnego kontenera, z którym nie może pracować równocześnie.
# Wynik obu komend sprawdzamy: komunikat ma mówić prawdę, a stan trafia do
# `db_guard_state`, żeby wywołujący nie zapisał stanu rzekomego.
stop_new_database() {
    local stopped=false autostart=false
    db_guard_state='running-only'
    if docker stop --timeout 60 blocky-db >/dev/null 2>&1 &&
        wait_container_stopped blocky-db; then
        stopped=true
    fi
    if docker update --restart=no blocky-db >/dev/null 2>&1; then
        autostart=true
    fi
    if $stopped && $autostart; then
        db_guard_state=secured
        return 0
    fi
    if $stopped; then
        db_guard_state='stopped-only'
        return 1
    fi
    if $autostart; then
        db_guard_state='running-autostart-off'
    fi
    return 1
}

# Opis stanu zabezpieczenia nowego kontenera bazy: prawda, a nie opis z intencją.
# Komunikat wywołującego nie może twierdzić, że kontener został zatrzymany,
# jeśli nie udało się tego potwierdzić.
db_guard_note() {
    case ${db_guard_state-} in
        secured)
            printf 'nowy kontener blocky-db został zatrzymany z wyłączonym autostartem' ;;
        'stopped-only')
            printf 'nowy kontener blocky-db został zatrzymany, ale nie udało się wyłączyć mu autostartu (wyłącz go ręcznie: docker update --restart=no blocky-db)' ;;
        'running-autostart-off')
            printf 'nie udało się zatrzymać nowego kontenera blocky-db (autostart wyłączony; zatrzymaj go ręcznie: docker stop blocky-db)' ;;
        *)
            printf 'nie udało się zatrzymać nowego kontenera blocky-db, a autostart pozostał włączony (zatrzymaj go i wyłącz autostart ręcznie: docker stop blocky-db && docker update --restart=no blocky-db)' ;;
    esac
}

retire blocky-db
# Nazwę rejestrujemy PRZED `docker run`: sygnał w oknie między utworzeniem
# kontenera przez demona a rejestracją zostawiłoby świeży kontener bazy
# z --restart unless-stopped (tak jak dla Blocky).
remember_pending blocky-db
if ! docker run -d --name blocky-db --label io.blockysetup.managed=true --restart unless-stopped "${log_opts[@]}" \
    --pids-limit 1024 --security-opt no-new-privileges \
    -p 127.0.0.1:3307:3306 --env-file "$monitoring/mariadb.env" \
    --mount type=volume,src=blocky_db_data,dst=/var/lib/mysql "$db_image"; then
    recover blocky-db; exit 1
fi
mark_replaced blocky-db
db_up=false
for ((attempt=0; attempt<60; attempt++)); do
    if docker exec blocky-db healthcheck.sh --connect --innodb_initialized >/dev/null 2>&1; then db_up=true; break; fi
    sleep 2
done
if ! $db_up; then
    # Nowy obraz mógł już zapisać do wolumenu: nie wracamy automatycznie do starego.
    # Nowy kontener zatrzymujemy i wyłączamy mu autostart, zanim wywołamy wycofanie.
    stop_new_database || true
    echo "MariaDB nie jest gotowa: $(db_guard_note). Sprawdź docker logs blocky-db. Poprzedni kontener: blocky-db-before-$stamp" >&2
    exit 1
fi
if ! docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD" mariadb --user=blocky --database=blocky -e "SELECT 1"' >/dev/null; then
    stop_new_database || true
    echo "Baza odrzuciła hasło z mariadb.env (użytkownik blocky): $(db_guard_note). Sprawdź docker logs blocky-db." >&2
    exit 1
fi

if docker inspect blocky >/dev/null 2>&1; then
    if $blocky_was_running; then
        # Nieudany restart nie może zostawić nowej konfiguracji bez wycofania.
        if [[ -n $backup ]]; then
            docker restart blocky >/dev/null || { restore_config; exit 1; }
        else
            docker start blocky >/dev/null ||
                { echo 'Nie udało się uruchomić kontenera blocky.' >&2; exit 1; }
        fi
        blocky_touched=true
    else
        echo 'Kontener blocky był zatrzymany przed instalacją — zostawiam go zatrzymanym.' >&2
    fi
else
    # Obraz to `scratch` z USER 100, a port 53 wiąże przez file-caps na binarce. Jądro bierze je
    # pod uwagę tylko wtedy, gdy NET_BIND_SERVICE jest w zbiorze ograniczającym, a flaga
    # `no-new-privileges` wyłącza file-caps całkowicie — bind() na 53 kończy się wtedy EPERM
    # i cała sieć traci DNS. Dlatego Blocky dostaje każdą capability poza jedną, ale bez
    # no-new-privileges; pozostałe kontenery mają i jedno, i drugie.
    # Świeży kontener nie zostaje po nieudanej instalacji: wycofanie usuwa
    # niedokończonego następcę (`recover`), bo z --restart unless-stopped
    # podniósłby się po restarcie hosta i serwował szablon konfiguracji bez DSN.
    # Nazwę rejestrujemy PRZED `docker run`: sygnał w oknie między utworzeniem
    # kontenera przez demona a rejestracją zostawiłoby go z autostartem.
    pending_recovery="${pending_recovery-} blocky"
    blocky_touched=true
    if ! docker run -d --name blocky --label io.blockysetup.managed=true --restart unless-stopped --network host \
        --cap-drop ALL --cap-add NET_BIND_SERVICE --pids-limit 512 "${log_opts[@]}" -e TZ=Europe/Warsaw \
        --mount type=bind,src="$base/config.yml",dst=/app/config.yml,readonly \
        --mount type=volume,src=blocky_cache,dst=/app/cache "$blocky_image"; then
        # Usuwamy tylko potwierdzonego następcę: gdy pod naszą nazwą siedzi obcy
        # kontener, zostawiamy go w spokoju (i mówimy o tym wprost).
        remove_new_container blocky || true
        exit 1
    fi
    blocky_was_running=true
fi
if $blocky_was_running; then
    ready=false
    for ((attempt=0; attempt<60; attempt++)); do
        if docker exec blocky /app/blocky healthcheck >/dev/null 2>&1; then ready=true; break; fi
        sleep 2
    done
    if ! $ready; then
        echo 'Blocky nie przeszedł healthcheck. Sprawdź: docker logs --tail 100 blocky' >&2
        restore_config || true; docker restart blocky >/dev/null; exit 1
    fi
    # Funkcjonalna sonda DNS: `blocky healthcheck` potwierdza tylko, że na lokalne
    # zapytanie przyszła odpowiedź, a nie że Blocky rozwiązuje nazwy i ma upstreamy.
    dns_ok=false
    # Trzy próby dwie sekundy apart: jednorazowy błąd sieci nie powinien
    # przekreślać instalacji, trzy porażki z rzędu to już awaria.
    for attempt in 1 2 3; do
        if python3 "$repo/scripts/dnsprobe.py"; then
            dns_ok=true
            break
        fi
        if [[ $attempt -lt 3 ]]; then sleep 2; fi
    done
    if ! $dns_ok; then
        if [[ $dns_baseline == ok ]]; then
            echo 'Blocky nie rozwiązuje nazw zewnętrznych, a przed instalacją rozwiązywało — '\
                 'wycofuję zmienioną konfigurację.' >&2
            restore_config || true
            docker restart blocky >/dev/null 2>&1 || true
            exit 1
        fi
        if [[ -z $dns_baseline && $allow_no_dns != true ]]; then
            echo 'Blocky nie rozwiązuje nazw zewnętrznych, a nie działał wcześniej — '\
                 'wycofuję zmienioną konfigurację. Jeśli akceptujesz ten stan, '\
                 'uruchom instalację z --allow-no-dns.' >&2
            restore_config || true
            docker restart blocky >/dev/null 2>&1 || true
            exit 1
        fi
        echo 'Ostrzeżenie: Blocky nie rozwiązuje nazw, ale nie działało to także przed '\
             'instalacją — nie wycofuję konfiguracji. Sprawdź upstreamy i łączność.' >&2
    fi
    # Od tej chwili konfiguracja jest zatwierdzona: przerwanie dalszych kroków jej nie cofa.
    config_committed=true
    # Blocky tworzy tabelę log_entries w tle (creationAttempts/creationCooldown), więc pytamy
    # z tolerancją zamiast kończyć instalację wyścigiem tuż po healthchecku.
    schema_ready=false
    for ((attempt=0; attempt<30; attempt++)); do
        if docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD" mariadb --user=blocky --database=blocky -e "SELECT 1 FROM log_entries LIMIT 0"' >/dev/null 2>&1; then
            schema_ready=true; break
        fi
        sleep 2
    done
    if ! $schema_ready; then
        config_committed=false
        echo 'Baza nie ma tabeli log_entries albo nie przyjęła hasła z mariadb.env. Sprawdź docker logs blocky.' >&2
        restore_config || true; docker restart blocky >/dev/null; exit 1
    fi
else
    echo 'Kontrola gotowości Blocky pominięta: kontener był zatrzymany przed instalacją.' >&2
fi

retire blocky-prometheus
# Świeży monitoring (poprzednika nie było): plików monitoringu nie przywracamy,
# a nowy kontener wycofanie usunie przez `recover`.
if ! docker inspect "blocky-prometheus-before-$stamp" >/dev/null 2>&1; then
    fresh_services="${fresh_services-} blocky-prometheus"
    remember_pending blocky-prometheus
fi
docker run -d --name blocky-prometheus --label io.blockysetup.managed=true --restart unless-stopped --network host "${log_opts[@]}" \
    --pids-limit 256 --security-opt no-new-privileges \
    --mount type=bind,src="$monitoring/prometheus.yml",dst=/etc/prometheus/prometheus.yml,readonly \
    --mount type=volume,src=blocky_prometheus_data,dst=/prometheus "$prom_image" \
    --config.file=/etc/prometheus/prometheus.yml --storage.tsdb.path=/prometheus \
    --storage.tsdb.retention.time=15d --storage.tsdb.retention.size=2GB --web.listen-address=127.0.0.1:9090 \
    || { recover blocky-prometheus; exit 1; }
retire blocky-grafana
if ! docker inspect "blocky-grafana-before-$stamp" >/dev/null 2>&1; then
    fresh_services="${fresh_services-} blocky-grafana"
    remember_pending blocky-grafana
fi
docker run -d --name blocky-grafana --label io.blockysetup.managed=true --restart unless-stopped --network host "${log_opts[@]}" \
    --pids-limit 512 --security-opt no-new-privileges \
    --env-file "$monitoring/grafana.env" -e GF_SERVER_HTTP_PORT=3001 -e GF_USERS_ALLOW_SIGN_UP=false \
    -e GF_SECURITY_COOKIE_SAMESITE=lax -e GF_AUTH_ANONYMOUS_ENABLED=false \
    -e GF_ANALYTICS_REPORTING_ENABLED=false -e GF_ANALYTICS_CHECK_FOR_UPDATES=false \
    -e GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false -e GF_ANALYTICS_FEEDBACK_LINKS_ENABLED=false \
    --mount type=volume,src=blocky_grafana_data,dst=/var/lib/grafana \
    --mount type=bind,src="$monitoring/grafana/provisioning",dst=/etc/grafana/provisioning,readonly \
    --mount type=bind,src="$monitoring/grafana/dashboards",dst=/var/lib/grafana/dashboards,readonly \
    "$grafana_image" || { recover blocky-grafana; exit 1; }
wait_http() {
    local url=$1 container=$2
    for ((attempt=0; attempt<60; attempt++)); do
        if curl --max-time 3 -fsS "$url" >/dev/null 2>&1; then return 0; fi
        sleep 2
    done
    echo "$container nie odpowiada. Ostatnie logi:" >&2
    docker logs --tail 40 "$container" >&2
    return 1
}
prometheus_ready=true
grafana_ready=true
wait_http http://127.0.0.1:9090/-/ready blocky-prometheus || prometheus_ready=false
wait_http http://127.0.0.1:3001/api/health blocky-grafana || grafana_ready=false
# Następca jest "zastąpiony" dopiero po potwierdzeniu gotowości: przerwanie w oknie
# oczekiwania (do 120 s) wraca do poprzednich kontenerów, a nie zostawia świeży,
# niedziałający monitoring.
if $prometheus_ready; then mark_replaced blocky-prometheus; fi
if $grafana_ready; then mark_replaced blocky-grafana; fi
if ! $prometheus_ready || ! $grafana_ready; then
    # Nowy kontener nie przeszedł gotowości: wracamy do zachowanego, żeby monitoring działał.
    # Nowy obraz mógł zapisać do wolumenu (Grafana migruje schemat bazy), więc po powrocie
    # sprawdzamy gotowość i mówimy wprost, gdy poprzedni kontener nie wstał.
    if ! $prometheus_ready; then
        if docker inspect "blocky-prometheus-before-$stamp" >/dev/null 2>&1; then
            recover blocky-prometheus
            mark_recovered blocky-prometheus
            wait_http http://127.0.0.1:9090/-/ready blocky-prometheus ||
                echo 'Poprzedni kontener blocky-prometheus nie wstał po powrocie; sprawdź docker logs blocky-prometheus.' >&2
        else
            echo 'Brak zachowanego kontenera blocky-prometheus; wycofanie usunie nowy kontener (nieprzechodzący gotowości) — jego logi wypisano powyżej.' >&2
        fi
    fi
    if ! $grafana_ready; then
        if docker inspect "blocky-grafana-before-$stamp" >/dev/null 2>&1; then
            recover blocky-grafana
            mark_recovered blocky-grafana
            wait_http http://127.0.0.1:3001/api/health blocky-grafana ||
                echo "Poprzedni kontener blocky-grafana nie wstał po powrocie; nowy obraz mógł zmigrować wolumen blocky_grafana_data. Zachowany kontener: blocky-grafana-before-$stamp." >&2
        else
            echo 'Brak zachowanego kontenera blocky-grafana; wycofanie usunie nowy kontener (nieprzechodzący gotowości) — jego logi wypisano powyżej.' >&2
        fi
    fi
    exit 1
fi

if $with_watchdog || $with_update_timer; then
    install_units
    $with_watchdog && systemctl enable --now blockysetup-watchdog.timer
    $with_update_timer && systemctl enable --now blockysetup-update-check.timer
fi

# Instalacja jest zatwierdzona: od tej chwili wycofanie jej nie dotyczy, więc
# przerwanie w oknie retencji nie cofnie konfiguracji ani monitoringu.
completed=true
# Dziennik odzysku bazy nie jest już potrzebny: instalacja się powiodła, więc archiwalne
# kontenery zatrzymane przez odzysk zostają zatrzymane (z wyłączonym autostartem), a nowa
# baza przejmuje wolumen. Bez tego sprzątania dziennik z tego przebiegu trafiłby do
# następnego wycofania.
if [[ -n ${db_stopped_file-} ]]; then rm -f "$db_stopped_file" || true; fi
# Sprzątanie historii bierze tę samą blokadę, więc zwalniamy ją przed wywołaniem retention.py.
exec 9>&-
retention_report=''
if ! retention_report=$(python3 "$repo/scripts/retention.py" --backups /opt/blocky-backups --containers \
    --keep-backups 5 --keep-containers 3 --config-backups /opt/blocky --keep-config-backups 5 \
    --safety-dirs /opt/blocky-backups --keep-safety 3); then
    echo 'Nie posprzątano historii kopii.' >&2
    retention_report=''
fi
if [[ -n $retention_report ]]; then
    python3 - "$retention_report" <<'PY' || true
import json, sys
report = json.loads(sys.argv[1])
# Raport ma klucze zależne od podanych reguł, więc czytamy je defensywnie.
backups = sum(len(items) for items in report.get("backups", {}).values())
config_backups = len(report.get("config_backups", []))
safety_dirs = len(report.get("safety_dirs", []))
containers = len(report.get("containers", []))
if backups or config_backups or safety_dirs or containers:
    print(f"Sprzątanie historii: usunięto {backups} kopii, {config_backups} kopii configu, "
          f"{safety_dirs} katalogów bezpieczeństwa i {containers} starych kontenerów.")
PY
fi

if ! $blocky_was_running; then
    echo 'Blocky pozostał zatrzymany: był zatrzymany przed instalacją (uruchom go ręcznie, jeśli ma działać).'
fi
# Kopia plików monitoringu była wyłącznie buforem wycofania — po udanym przebiegu
# usuwamy ją, żeby nie rosła w nieskończoność.
if [[ -n ${monitoring_backup-} && -d ${monitoring_backup-} ]]; then
    rm -rf "$monitoring_backup"
fi
echo 'Gotowe. Grafana: http://IP_RPI:3001 — login admin.'
if $grafana_existed; then
    echo 'Istniejąca Grafana: zachowano dotychczasowe hasło i dane.'
elif $grafana_volume_exists; then
    echo 'Grafana: zachowany wolumen blocky_grafana_data (kontenera nie było) — hasło '\
         'administratora zostało w bazie Grafany, a hasło z /opt/blocky/monitoring/grafana.env '\
         'może do niej nie pasować.'
else
    echo 'Nowa instalacja: hasło w /opt/blocky/monitoring/grafana.env (GF_SECURITY_ADMIN_PASSWORD).'
fi
echo 'Dashboards → Blocky: statystyki oraz historia DNS. Historia zaczyna się od włączenia queryLog.'
echo 'Istniejące kontenery Blocky i monitoringu zachowały swoje obrazy — wersje podnosi update.sh.'
echo 'Strategia ładowania list: fast (DNS odpowiada od razu, listy dociągają się w tle).'
if $bind_api_local; then
    echo 'API i metryki Blocky są teraz tylko na 127.0.0.1:4000.'
else
    echo 'Powiązanie API Blocky bez zmian; pprof wyłączony, jeśli obraz to obsługuje.'
fi
