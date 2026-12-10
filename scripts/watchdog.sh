#!/usr/bin/env bash
# Bring Blocky stack containers back after a crash or a power cut.
# Docker never restarts an unhealthy container on its own, so a Blocky stuck in
# list initialisation would keep the DNS port closed until someone intervenes.
set -euo pipefail

command -v docker >/dev/null || exit 0
docker info >/dev/null 2>&1 || exit 0

for name in blocky-db blocky blocky-prometheus blocky-grafana; do
    docker inspect "$name" >/dev/null 2>&1 || continue
    running=$(docker inspect --format '{{.State.Running}}' "$name")
    if [[ $running != true ]]; then
        logger -t blockysetup-watchdog "$name nie działa — uruchamiam ponownie" || true
        docker start "$name" >/dev/null || true
        continue
    fi
    health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$name")
    streak=$(docker inspect --format '{{if .State.Health}}{{.State.Health.FailingStreak}}{{else}}0{{end}}' "$name")
    # Three consecutive failed checks avoid restarting a container that is only warming up.
    if [[ $health == unhealthy && $streak -ge 3 ]]; then
        logger -t blockysetup-watchdog "$name jest unhealthy ($streak prób) — restart" || true
        docker restart "$name" >/dev/null || true
    fi
done
