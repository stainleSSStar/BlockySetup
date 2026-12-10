#!/usr/bin/env bash
# Restart Blocky stack containers that are running but unhealthy.
# Docker restarts crashed containers by itself (--restart unless-stopped), but it
# never acts on an "unhealthy" container — a Blocky stuck in list initialisation
# would keep the DNS port closed until someone intervenes.
# Containers stopped on purpose are deliberately left alone: Docker keeps the last
# health status on a stopped container, so an unhealthy-and-stopped container must
# never be resurrected by the watchdog.
set -euo pipefail

command -v docker >/dev/null || exit 0
docker info >/dev/null 2>&1 || exit 0

# Licznik kolejnych restartów bez poprawy. /run jest tymczasowy, więc licznik ginie z rebootem.
state_dir=${BLOCKYSETUP_WATCHDOG_STATE:-/run/blockysetup-watchdog}
mkdir -p "$state_dir" 2>/dev/null || state_dir=''

for name in blocky-db blocky blocky-prometheus blocky-grafana; do
    # Kontener może zniknąć między wywołaniami (aktualizacja, sprzątanie historii): pomijamy
    # wtedy tę usługę, zamiast kończyć całą pętlę i zostawiać pozostałe bez kontroli.
    docker inspect "$name" >/dev/null 2>&1 || continue
    health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$name" 2>/dev/null) || continue
    streak=$(docker inspect --format '{{if .State.Health}}{{.State.Health.FailingStreak}}{{else}}0{{end}}' "$name" 2>/dev/null) || continue
    running=$(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null) || continue
    # Three consecutive failed checks avoid restarting a container that is only warming up.
    if [[ $health == unhealthy && $streak -ge 3 && $running == true ]]; then
        restarts=0
        if [[ -n $state_dir && -f $state_dir/$name ]]; then
            restarts=$(cat "$state_dir/$name" 2>/dev/null || true)
            [[ $restarts =~ ^[0-9]+$ ]] || restarts=0
        fi
        restarts=$((restarts + 1))
        if [[ -n $state_dir ]]; then printf '%s\n' "$restarts" > "$state_dir/$name" || true; fi
        if (( restarts >= 3 )); then
            # Restarty nie pomagają: podnosimy wagę wpisu w journalu, ale nie przestajemy próbować.
            logger -p user.err -t blockysetup-watchdog "$name jest unhealthy ($streak prób) — restart #$restarts bez poprawy; sprawdź docker logs $name" || true
        else
            logger -t blockysetup-watchdog "$name jest unhealthy ($streak prób) — restart" || true
        fi
        docker restart "$name" >/dev/null || true
    elif [[ $health != unhealthy && -n $state_dir && -f $state_dir/$name ]]; then
        # Zdrowa obserwacja zeruje licznik eskalacji.
        rm -f "$state_dir/$name" || true
    fi
done
