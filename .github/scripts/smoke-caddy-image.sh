#!/usr/bin/env bash
# Boots a built Caddy front-end image (maraclaw-web-a / maraclaw-web-e) on its own and fails when /healthz does not answer
# or when the cache headers are wrong: index.html is never cached, a hashed build asset is cached for good.
# Usage: smoke-caddy-image.sh <image>
# Environment (optional): SMOKE_CONTAINER_NAME (default maraclaw-caddy-smoke-<pid>), SMOKE_READY_SECONDS (default 30).
# Runs on Linux runners and macOS (bash 3.2, curl, no GNU-only flags). The container is published on a random loopback
# port only, every wait is bounded and the container is removed on exit; its logs are printed when a check fails.
set -euo pipefail

image="${1:-}"
if [ -z "$image" ]; then
    echo "usage: $0 <image>" >&2
    exit 2
fi
name="${SMOKE_CONTAINER_NAME:-maraclaw-caddy-smoke-$$}"
ready_seconds="${SMOKE_READY_SECONDS:-30}"
created=0

log() { printf '[smoke] %s\n' "$*"; }

cleanup() {
    status=$?
    if [ "$created" = 1 ]; then
        if [ "$status" -ne 0 ]; then
            echo "[smoke] last container logs:" >&2
            docker logs --tail 100 "$name" >&2 || true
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

# Value of one response header (case-insensitive name) from the output of curl --dump-header.
header_value() {
    printf '%s\n' "$1" | tr -d '\r' | awk -F': ' -v wanted="$2" 'tolower($1) == tolower(wanted) { print $2; exit }'
}

expect_header() {
    local headers="$1" header="$2" expected="$3" label="$4" actual
    actual="$(header_value "$headers" "$header")"
    if [ "$actual" != "$expected" ]; then
        fail "$label: $header is '$actual', expected '$expected'"
    fi
    log "$label: $header: $actual"
}

docker run --detach --name "$name" --publish 127.0.0.1::8080 "$image" >/dev/null
created=1
published="$(docker port "$name" 8080/tcp)"
first_mapping="${published%%$'\n'*}"
base="http://127.0.0.1:${first_mapping##*:}"

log "waiting for $image on $base/healthz"
deadline=$((SECONDS + ready_seconds))
until health="$(curl --silent --show-error --fail --max-time 2 "$base/healthz" 2>&1)"; do
    if [ "$(docker inspect --format '{{.State.Running}}' "$name")" != true ]; then
        fail "the container stopped (exit code $(docker inspect --format '{{.State.ExitCode}}' "$name"))"
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
        fail "/healthz did not answer within ${ready_seconds}s (last answer: $health)"
    fi
    sleep 1
done
if [ "$health" != ok ]; then
    fail "/healthz answered '$health', expected 'ok'"
fi
log "/healthz: $health"

index_headers="$(curl --silent --show-error --fail --max-time 5 --dump-header - --output /dev/null "$base/")"
expect_header "$index_headers" Cache-Control 'no-cache, no-store, must-revalidate' 'index.html'

index_html="$(curl --silent --show-error --fail --max-time 5 "$base/")"
assets="$(printf '%s\n' "$index_html" | grep -oE '/assets/[A-Za-z0-9._-]+-[A-Za-z0-9_-]{8,}\.(js|css)' || true)"
asset="${assets%%$'\n'*}"
if [ -z "$asset" ]; then
    fail "index.html references no hashed /assets/ file"
fi
asset_headers="$(curl --silent --show-error --fail --max-time 5 --dump-header - --output /dev/null "$base$asset")"
expect_header "$asset_headers" Cache-Control 'public, max-age=31536000, immutable' "$asset"

log "OK: $image answers /healthz and sets the expected cache headers"
