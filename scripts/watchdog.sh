#!/usr/bin/env bash
# Restart Blocky stack containers that are running but not answering.
# Docker restarts crashed containers by itself (--restart unless-stopped), but it
# never acts on an "unhealthy" container — a Blocky stuck in list initialisation
# would keep the DNS port closed until someone intervenes.
# Blocky has no host probe: it is restarted only on the image HEALTHCHECK status (>= v0.36).
# Older images report no health status at all, so Docker never marks them unhealthy and the
# watchdog leaves them alone — the script logs a journal warning when the image has no HEALTHCHECK.
# MariaDB, Prometheus and Grafana ship no HEALTHCHECK, so Docker keeps reporting them
# as running even when the service inside is wedged. The watchdog therefore probes
# those three from the host and keeps its own failure counter next to the Docker one.
# Containers stopped on purpose are deliberately left alone: Docker keeps the last
# health status on a stopped container, so an unhealthy-and-stopped container must
# never be resurrected by the watchdog.
set -euo pipefail

command -v docker >/dev/null || exit 0

# Wspólna blokada z update.sh, migrate.sh, restore.sh i retention.py: restart w trakcie
# aktualizacji trafiłby w kontener, który właśnie zmienia nazwę albo obraz.
lock_path=${BLOCKYSETUP_LOCK:-/run/blockysetup-update.lock}
if command -v flock >/dev/null 2>&1; then
    if { exec 9>"$lock_path"; } 2>/dev/null; then
        if ! flock -n 9; then
            logger -t blockysetup-watchdog 'Inna operacja BlockySetup trwa; pomijam kontrolę.' || true
            exit 0
        fi
    else
        logger -p user.err -t blockysetup-watchdog "Brak dostępu do blokady $lock_path; pomijam kontrolę." || true
        exit 0
    fi
fi

docker info >/dev/null 2>&1 || exit 0

# Liczniki kolejnych niepowodzeń i restartów bez poprawy. /run jest tymczasowy, więc
# liczniki giną z rebootem. Brak katalogu stanu oznaczałby liczniki-widma: próg
# probe_restart_after nigdy nie zostałby osiągnięty, a skrypt udawałby, że pilnuje
# usług. Dlatego nieudane utworzenie katalogu kończy pracę jawnym błędem.
state_dir=${BLOCKYSETUP_WATCHDOG_STATE:-/run/blockysetup-watchdog}
if ! mkdir -p "$state_dir" 2>/dev/null; then
    logger -p user.err -t blockysetup-watchdog "Nie mogę utworzyć katalogu stanu $state_dir — watchdog nie może pilnować usług." || true
    exit 1
fi

have_curl=false
if command -v curl >/dev/null 2>&1; then have_curl=true; fi

# Dwie kolejne kontrole z nieudaną sondą (przy timerze co 5 minut ok. 10 minut) zanim
# zrestartujemy usługę: pojedyncza nieudana kontrola nie może wywołać restartu.
probe_restart_after=2

# Katalog stanu na tym etapie istnieje (albo skrypt już zakończył pracę), więc liczniki
# zapisują się zawsze — brak licznika nie może być udawany jako brak awarii.
counter_get() {
    local file=$1 value=$2
    if [[ -f $state_dir/$file ]]; then
        value=$(cat "$state_dir/$file" 2>/dev/null || true)
        [[ $value =~ ^[0-9]+$ ]] || value=$2
    fi
    printf '%s\n' "$value"
}

counter_set() {
    # Licznika, którego nie da się zapisać, nie wolno traktować jak zera: próg eskalacji
    # przestałby działać, a watchdog udawałby, że pilnuje usług. Błąd zapisu kończy więc
    # pracę jawnym błędem, a log w journalu mówi dlaczego.
    if ! printf '%s\n' "$2" > "$state_dir/$1"; then
        logger -p user.err -t blockysetup-watchdog "Nie mogę zapisać licznika $1 w $state_dir — watchdog nie może pilnować usług." || true
        exit 1
    fi
}

counter_clear() {
    if ! rm -f "$state_dir/$1"; then
        logger -p user.err -t blockysetup-watchdog "Nie mogę usunąć licznika $1 w $state_dir — watchdog nie może pilnować usług." || true
        exit 1
    fi
}

# Ostrzeżenia powtarzane przy każdym przebiegu (timer co 5 minut) zalewały journal. Znakujemy
# je w katalogu stanu: wpis powstaje raz na dobę, a po restarcie hosta (katalog /run jest
# ulotny) ostrzeżenie wraca — nikt wtedy nie zeruje świeżego stanu.
warn_once() {
    local marker=$1 message=$2 today
    today=$(date -u +%Y-%m-%d)
    if [[ -f $marker ]] && [[ $(cat "$marker" 2>/dev/null || true) == "$today" ]]; then
        return 0
    fi
    logger -p user.err -t blockysetup-watchdog "$message" || true
    printf '%s\n' "$today" > "$marker" 2>/dev/null || true
}

# 0: usługa odpowiada, 1: nie odpowiada, 2: brak sondy dla tej usługi.
# Stan 2 to brak obserwacji, a nie sukces: liczników eskalacji nie wolno wtedy zerować.
# Trzy próby co 5 s odrzucają chwilowe potknięcie (np. zapis na karcie SD).
probe_service() {
    local name=$1 attempt
    for ((attempt=1; attempt<=3; attempt++)); do
        case $name in
            blocky-db)
                if docker exec blocky-db healthcheck.sh --connect --innodb_initialized >/dev/null 2>&1; then return 0; fi ;;
            blocky-prometheus)
                $have_curl || return 2
                if curl --max-time 5 -fsS http://127.0.0.1:9090/-/ready >/dev/null 2>&1; then return 0; fi ;;
            blocky-grafana)
                $have_curl || return 2
                if curl --max-time 5 -fsS http://127.0.0.1:3001/api/health >/dev/null 2>&1; then return 0; fi ;;
            *) return 2 ;;
        esac
        if (( attempt < 3 )); then sleep 5; fi
    done
    return 1
}

# Nieudany restart którejkolwiek usługi kończy przebieg błędem, ale dopiero po
# sprawdzeniu wszystkich: wyjście przy pierwszej porażce zostawiałoby pozostałe
# usługi bez próby restartu.
restart_failed=false
for name in blocky-db blocky blocky-prometheus blocky-grafana; do
    # Kontener może zniknąć między wywołaniami (aktualizacja, sprzątanie historii): pomijamy
    # wtedy tę usługę, zamiast kończyć całą pętlę i zostawiać pozostałe bez kontroli.
    docker inspect "$name" >/dev/null 2>&1 || continue
    running=$(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null) || continue
    # Zatrzymany celowo kontener zostaje nietknięty: Docker pamięta ostatni status zdrowia,
    # więc „unhealthy i zatrzymany" nie jest powodem do wskrzeszenia.
    [[ $running == true ]] || continue
    if [[ $name == blocky ]]; then
        # Blocky nie ma sondy hosta (wpada w "*) return 2"), więc jedynym wyzwalaczem
        # restartu jest HEALTHCHECK obrazu. Bez niego zawieszony kontener zostanie
        # niezauważony — ostrzegamy raz na dobę, żeby journal nie zalewał się wpisami.
        healthcheck=$(docker inspect --format '{{if .Config.Healthcheck}}yes{{else}}no{{end}}' "$name" 2>/dev/null) || healthcheck=''
        if [[ $healthcheck == no ]]; then
            warn_once "$state_dir/blocky.no-healthcheck" \
                "blocky: obraz nie ma HEALTHCHECK — watchdog nie zrestartuje zawieszonego kontenera."
        else
            # Znak zniknie, gdy obraz znów ma HEALTHCHECK: regresja ma być zgłoszona od nowa.
            rm -f "$state_dir/blocky.no-healthcheck" 2>/dev/null || true
        fi
    fi
    health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$name" 2>/dev/null) || continue
    streak=$(docker inspect --format '{{if .State.Health}}{{.State.Health.FailingStreak}}{{else}}0{{end}}' "$name" 2>/dev/null) || continue

    reason=''
    # Three consecutive failed checks avoid restarting a container that is only warming up.
    if [[ $health == unhealthy && $streak =~ ^[0-9]+$ ]] && (( streak >= 3 )); then
        reason="unhealthy ($streak prób)"
    fi
    probe_state=2
    if [[ -z $reason ]]; then
        probe_state=0
        probe_service "$name" || probe_state=$?
    fi
    if [[ -z $reason && $probe_state == 1 ]]; then
        failures=$(counter_get "$name.probe" 0)
        failures=$((failures + 1))
        counter_set "$name.probe" "$failures"
        if (( failures >= probe_restart_after )); then
            reason="sonda nie odpowiada ($failures kontrole)"
        fi
    fi

    if [[ -n $reason ]]; then
        restarts=$(counter_get "$name" 0)
        restarts=$((restarts + 1))
        counter_set "$name" "$restarts"
        if ! docker restart "$name" >/dev/null; then
            # Nieudany restart to nie sukces: licznika sond nie zerujemy (kolejna próba
            # nie może wymagać dwóch nowych nieudanych kontroli), a skrypt zapamiętuje
            # porażkę i kończy się błędem — udany kod wyjścia kłamałby, że usługa wróciła.
            # Pętla mimo to idzie dalej: pozostałe usługi też potrzebują swojej próby.
            logger -p user.err -t blockysetup-watchdog "$name: $reason — restart #$restarts nie powiódł się; sprawdź docker logs $name" || true
            restart_failed=true
            continue
        fi
        # Po restarcie licznik sond zerujemy: kolejny restart wymaga znów dwóch nieudanych kontroli.
        counter_clear "$name.probe"
        if (( restarts >= 3 )); then
            # Restarty nie pomagają: podnosimy wagę wpisu w journalu, ale nie przestajemy próbować.
            logger -p user.err -t blockysetup-watchdog "$name: $reason — restart #$restarts bez poprawy; sprawdź docker logs $name" || true
        else
            logger -t blockysetup-watchdog "$name: $reason — restart" || true
        fi
    elif [[ $probe_state == 0 ]]; then
        # Prawdziwa obserwacja zdrowia (sonda hosta odpowiedziała) zeruje eskalację:
        # licznik restartów i licznik nieudanych sond.
        counter_clear "$name"
        counter_clear "$name.probe"
    elif [[ $probe_state == 2 && $health == healthy ]]; then
        # Brak sondy hosta (stan 2) sam w sobie nie jest zdrowiem i nie zeruje liczników.
        # Wyjątkiem jest HEALTHCHECK obrazu: usługa naprawdę odpowiedziała.
        counter_clear "$name"
        counter_clear "$name.probe"
    fi
done

# Przebieg kończy się błędem, gdy którakolwiek próba restartu się nie powiodła.
if $restart_failed; then exit 1; fi
