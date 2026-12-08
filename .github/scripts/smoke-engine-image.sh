#!/usr/bin/env bash
# Boots an engine image the way a deploy does (the image's own entrypoint and HEALTHCHECK, no launcher, no extra
# environment beyond what a fresh database needs) and fails when it does not become healthy, answer /api/ready, carry the
# Zalo bridges, write its log lines through at once, or stop inside its stop timeout.
# Usage: smoke-engine-image.sh <image>
# Environment (required): SMOKE_DATABASE_URL and SMOKE_REDIS_URL, a blank PostgreSQL database and a Redis as the engine
#   container reaches them (the entrypoint bootstraps the schema). Services published on the Docker host are reachable at
#   host.docker.internal, which the container is given on Linux runners and Docker Desktop alike.
# Environment (optional): SMOKE_CONTAINER_NAME (default maraclaw-engine-smoke-<pid>), SMOKE_READY_SECONDS (default 60).
# Runs on Linux runners and macOS (bash 3.2, no GNU-only flags). Every wait is bounded; the container it starts is removed
# on exit and its logs are printed when a check fails.
set -euo pipefail

image="${1:-}"
if [ -z "$image" ] || [ -z "${SMOKE_DATABASE_URL:-}" ] || [ -z "${SMOKE_REDIS_URL:-}" ]; then
    echo "usage: SMOKE_DATABASE_URL=... SMOKE_REDIS_URL=... $0 <image>" >&2
    exit 2
fi
name="${SMOKE_CONTAINER_NAME:-maraclaw-engine-smoke-$$}"
ready_seconds="${SMOKE_READY_SECONDS:-60}"
created=0

log() { printf '[smoke] %s\n' "$*"; }

cleanup() {
    status=$?
    if [ "$created" = 1 ]; then
        if [ "$status" -ne 0 ]; then
            echo "[smoke] health state:" >&2
            docker inspect --format '{{json .State.Health}}' "$name" >&2 || true
            echo "[smoke] last container logs:" >&2
            docker logs --tail 200 "$name" >&2 || true
        fi
        docker rm --force "$name" >/dev/null 2>&1 || true
    fi
    exit "$status"
}
trap cleanup EXIT

fail() {
    echo "[smoke] FAIL: $*" >&2
    exit 1
}

exec_in_container() {
    docker exec "$name" "$@"
}

# --- The Zalo Personal bridge is in the image: built entry point and production dependencies ---
log "checking the Zalo Personal bridge in $image"
docker run --rm --entrypoint test "$image" -f /app/connectors/zalo_personal/dist/src/bridge.js \
    || fail "/app/connectors/zalo_personal/dist/src/bridge.js is missing from the image"
docker run --rm --workdir /app/connectors/zalo_personal --entrypoint node "$image" --input-type=module --eval '
import { readFileSync } from "node:fs";
const { dependencies } = JSON.parse(readFileSync("package.json", "utf8"));
for (const dependency of Object.keys(dependencies)) {
    await import(dependency);
    console.log("zalo dependency loads: " + dependency);
}
' || fail "a production dependency of the Zalo Personal bridge does not load in the image"

log "checking the Zalo Bot bridge in $image"
zalo_bot_reply="$(printf '{}\n' | docker run --rm -i --network none --workdir /app/connectors/zalo_bot \
    --entrypoint sh "$image" -ec '
        test -s vendor/zalo-bot-js/LICENSE
        test ! -e node_modules
        exec node dist/src/bridge.js
    ')" || fail "the Zalo Bot bridge must start with its SDK license and without runtime npm packages"
[ "$zalo_bot_reply" = '{"ok":false,"code":"invalid_request"}' ] || fail "the Zalo Bot bridge returned an invalid frame"

# --- Timeouts come from the image: the stop timeout is what start-from-docker.sh configures (HTTP grace + cleanup budget + margin) ---
stop_timeout="$(docker run --rm --entrypoint python "$image" -c '
from app.config import SHUTDOWN_KILL_MARGIN_SECONDS, Settings
fields = Settings.model_fields
print(fields["SHUTDOWN_HTTP_GRACE_SECONDS"].default + fields["SHUTDOWN_CLEANUP_BUDGET_SECONDS"].default + SHUTDOWN_KILL_MARGIN_SECONDS)
')"
case "$stop_timeout" in
    ''|*[!0-9]*) fail "could not read the stop timeout from the image (got '$stop_timeout')" ;;
esac
start_period_ns="$(docker image inspect --format '{{json .Config.Healthcheck}}' "$image" | sed -n 's/.*"StartPeriod":\([0-9][0-9]*\).*/\1/p')"
if [ -z "$start_period_ns" ] || [ "$start_period_ns" -eq 0 ]; then
    fail "the image has no HEALTHCHECK start period"
fi
start_period=$((start_period_ns / 1000000000))

# --- Boot: no PYTHONUNBUFFERED here, so the image has to provide it ---
log "starting $name (stop timeout ${stop_timeout}s, health start period ${start_period}s)"
docker run --detach --name "$name" --stop-timeout "$stop_timeout" --add-host host.docker.internal:host-gateway \
    -e "DATABASE_URL=$SMOKE_DATABASE_URL" \
    -e "REDIS_URL=$SMOKE_REDIS_URL" \
    -e "SECRET_KEY=smoke-secret-key-for-ci-only" \
    -e "JWT_SECRET_KEY=smoke-jwt-secret-key-for-ci-only" \
    -e "PLATFORM_ADMIN_EMAIL=smoke-platform-admin@example.com" \
    -e "PLATFORM_ADMIN_PASSWORD=smoke-platform-admin-password" \
    -e "KABERS_ORG_ADMIN_EMAIL=smoke-org-admin@example.com" \
    -e "KABERS_ORG_ADMIN_PASSWORD=smoke-org-admin-password" \
    "$image" >/dev/null
created=1

log "waiting for the image HEALTHCHECK (/api/live) to turn healthy"
deadline=$((SECONDS + start_period))
while :; do
    health="$(docker inspect --format '{{.State.Health.Status}}' "$name")"
    if [ "$health" = healthy ]; then
        break
    fi
    if [ "$(docker inspect --format '{{.State.Running}}' "$name")" != true ]; then
        fail "the container stopped (exit code $(docker inspect --format '{{.State.ExitCode}}' "$name")) before it became healthy"
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
        fail "the container is still '$health' after its ${start_period}s health start period"
    fi
    sleep 2
done
log "healthy"

# A line from the Python log sink written during startup has to be readable now, while the process runs. A block-buffered
# stdout keeps it back until the buffer fills or the process exits.
startup_line='[db] psycopg pool opened'
logs="$(docker logs "$name" 2>&1)"
case "$logs" in
    *"$startup_line"*) log "startup log line is visible through docker logs before readiness" ;;
    *) fail "'$startup_line' is not in docker logs of the running container: log lines are being held back" ;;
esac

log "waiting for /api/ready"
deadline=$((SECONDS + ready_seconds))
until ready="$(exec_in_container curl --silent --show-error --fail --max-time 5 http://localhost:8000/api/ready 2>&1)"; do
    if [ "$SECONDS" -ge "$deadline" ]; then
        fail "/api/ready did not answer within ${ready_seconds}s (last answer: $ready)"
    fi
    sleep 2
done
case "$ready" in
    *'"status":"ready"'*) log "/api/ready answered: $ready" ;;
    *) fail "/api/ready answered without a ready status: $ready" ;;
esac

# --- Stop: SIGTERM has to reach the server through tini and the entrypoint, and the server has to finish before the kill ---
log "stopping $name (docker stop uses the configured ${stop_timeout}s timeout)"
stopped_from=$SECONDS
docker stop "$name" >/dev/null
elapsed=$((SECONDS - stopped_from))
exit_code="$(docker inspect --format '{{.State.ExitCode}}' "$name")"
# 0 and 143 (128 + SIGTERM, uvicorn re-raises the signal after its shutdown) are clean; 137 is the kill after the timeout.
case "$exit_code" in
    0|143) ;;
    *) fail "the container exited with code $exit_code after ${elapsed}s (137 means docker killed it at the ${stop_timeout}s stop timeout)" ;;
esac
if [ "$elapsed" -ge "$stop_timeout" ]; then
    fail "docker stop took ${elapsed}s, not under the ${stop_timeout}s stop timeout"
fi
log "stopped in ${elapsed}s with exit code $exit_code"

shutdown_line='[db] psycopg pool closed'
logs="$(docker logs "$name" 2>&1)"
case "$logs" in
    *"$shutdown_line"*) log "shutdown log line is in docker logs" ;;
    *) fail "'$shutdown_line' is not in docker logs after the stop: the last log lines were lost" ;;
esac

log "OK: $image is healthy, ready, carries both Zalo bridges, flushes its logs and stops cleanly"
