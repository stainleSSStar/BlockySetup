#!/usr/bin/env bash
# Restart Blocky stack containers that are running but unhealthy.
# Docker restarts crashed containers by itself (--restart unless-stopped), but it
# never acts on an "unhealthy" container — a Blocky stuck in list initialisation
# would keep the DNS port closed until someone intervenes.
# Containers stopped on purpose are deliberately left alone.
set -euo pipefail

command -v docker >/dev/null || exit 0
docker info >/dev/null 2>&1 || exit 0

for name in blocky-db blocky blocky-prometheus blocky-grafana; do
    docker inspect "$name" >/dev/null 2>&1 || continue
    health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$name")
    streak=$(docker inspect --format '{{if .State.Health}}{{.State.Health.FailingStreak}}{{else}}0{{end}}' "$name")
    # Three consecutive failed checks avoid restarting a container that is only warming up.
    if [[ $health == unhealthy && $streak -ge 3 ]]; then
        logger -t blockysetup-watchdog "$name jest unhealthy ($streak prób) — restart" || true
        docker restart "$name" >/dev/null || true
    fi
done
