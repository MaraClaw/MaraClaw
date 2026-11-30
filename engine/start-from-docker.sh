#!/usr/bin/env bash
# Build and run the MaraClaw backend from the project Dockerfile.
#
# .env handling:
#   This script sources `.env` (if present) into its own shell BEFORE applying
#   defaults, so `.env` can set IMAGE_NAME, PORT, APT_MIRROR, MARACLAW_PIP_*,
#   DETACH, PULL, etc. - same vars listed below as "Environment overrides".
#   Each variable defined in `.env` is then forwarded to the container via
#   `-e KEY` (docker reads the value from the host env, so JSON-quoted values
#   like CORS_ORIGINS survive correctly - unlike `--env-file`, which copies
#   lines literally including the wrapping quotes).
#
# Usage:
#   ./start-from-docker.sh                        # build + run (foreground)
#   ./start-from-docker.sh --build-only           # just build the image
#   ./start-from-docker.sh --no-build             # skip build, just run
#   ./start-from-docker.sh -- <extra docker run args>
#
# Environment overrides (set in .env OR on the command line):
#   IMAGE_NAME           image tag                       (default: maraclaw-engine:local)
#   CONTAINER_NAME       container name                  (default: maraclaw-engine)
#   PORT                 host port mapped to 8000        (default: 8000)
#   DATA_DIR             host dir mounted at /data and at the same host
#                        path (so agent `docker run -v` paths resolve) (default: ./.docker-data)
#   DOCKER_NETWORK       network for the engine + OpenClaw agent
#                        containers (default: maraclaw_network)
#   APT_MIRROR           build-time apt mirror           (e.g. mirrors.ustc.edu.cn)
#   MARACLAW_PIP_INDEX_URL, MARACLAW_PIP_TRUSTED_HOST      (build-time pip mirror)
#   MARACLAW_TORCH_INDEX_URL                               (build-time CPU PyTorch index; default download.pytorch.org/whl/cpu)
#   HF_ENDPOINT                                            (build-time Hugging Face mirror for the docling weights)
#   HF_TOKEN             Hugging Face token: a build secret for the weight download and, as any .env variable, passed
#                        to the container at run time
#   ENV_FILE             path to env file to source      (default: .env)
#   SHUTDOWN_HTTP_GRACE_SECONDS, SHUTDOWN_CLEANUP_BUDGET_SECONDS (or UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN)
#                        their sum plus 10 s is the container's --stop-timeout (default: 115)
#   DETACH=1             run detached (docker -d)
#   PULL=1               docker pull base image before build
#   CONTAINER_LOG_MAX_SIZE, CONTAINER_LOG_MAX_FILE
#                        json-file/local log rotation for this container (default: 10m, 3). Added only when the
#                        effective driver (an explicit --log-driver in the extra args, else the daemon default) is
#                        json-file or local; other drivers such as journald or awslogs get no size options.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Variables to NEVER forward into the container even if present in .env
# (they'd corrupt the container's shell environment).
ENV_DENYLIST_REGEX='^(PATH|HOME|USER|SHELL|PWD|OLDPWD|TMPDIR|LANG|LC_ALL|TERM|HOSTNAME|SHLVL|DISPLAY|_)$'

# ---- Load .env (host-side) -------------------------------------------------
ENV_FILE="${ENV_FILE:-.env}"
case "$ENV_FILE" in
    /*) ;;
    *) ENV_FILE="./$ENV_FILE" ;;
esac
ENV_KEYS=""
if [ -f "$ENV_FILE" ]; then
    echo "[docker-run] Sourcing $ENV_FILE into host shell"
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a

    # Collect KEY names declared in the file (KEY=... lines only, no comments).
    # We forward these to the container via -e KEY.
    ENV_KEYS=$(sed -nE 's/^([A-Za-z_][A-Za-z0-9_]*)=.*/\1/p' "$ENV_FILE" \
                   | sed -E "/$ENV_DENYLIST_REGEX/d" \
                   | sort -u)
fi

# ---- Defaults (applied AFTER sourcing .env so .env can override) -----------
IMAGE_NAME="${IMAGE_NAME:-maraclaw-engine:local}"
CONTAINER_NAME="${CONTAINER_NAME:-maraclaw-engine}"
PORT="${PORT:-8000}"
DATA_DIR="${DATA_DIR:-$SCRIPT_DIR/.docker-data}"

# docker stop waits this long between SIGTERM and SIGKILL: the uvicorn HTTP window, the lifespan cleanup budget and a
# 10 s margin for interpreter exit (app/config.py SHUTDOWN_KILL_MARGIN_SECONDS).
for key in UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN SHUTDOWN_HTTP_GRACE_SECONDS SHUTDOWN_CLEANUP_BUDGET_SECONDS; do
    value="${!key:-}"
    if [ -n "$value" ] && ! [[ "$value" =~ ^[0-9]+$ ]]; then
        echo "[docker-run] ERROR: $key=$value is not a whole number of seconds" >&2
        exit 1
    fi
done
HTTP_GRACE_SECONDS="${UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN:-${SHUTDOWN_HTTP_GRACE_SECONDS:-30}}"
STOP_TIMEOUT=$((10#$HTTP_GRACE_SECONDS + 10#${SHUTDOWN_CLEANUP_BUDGET_SECONDS:-75} + 10))

CONTAINER_LOG_MAX_SIZE="${CONTAINER_LOG_MAX_SIZE:-10m}"
CONTAINER_LOG_MAX_FILE="${CONTAINER_LOG_MAX_FILE:-3}"
if ! [[ "$CONTAINER_LOG_MAX_SIZE" =~ ^[1-9][0-9]*[kKmMgG]?$ ]] || ! [[ "$CONTAINER_LOG_MAX_FILE" =~ ^[1-9][0-9]*$ ]]; then
    echo "[docker-run] ERROR: CONTAINER_LOG_MAX_SIZE must be a size such as 10m and CONTAINER_LOG_MAX_FILE a positive count" >&2
    exit 1
fi

DO_BUILD=1
DO_RUN=1
EXTRA_RUN_ARGS=()

while [ $# -gt 0 ]; do
    case "$1" in
        --build-only) DO_RUN=0; shift ;;
        --no-build)   DO_BUILD=0; shift ;;
        --)           shift; EXTRA_RUN_ARGS+=("$@"); break ;;
        *)            EXTRA_RUN_ARGS+=("$1"); shift ;;
    esac
done

# Pick container engine: docker, else podman.
if command -v docker >/dev/null 2>&1; then
    ENGINE="docker"
elif command -v podman >/dev/null 2>&1; then
    ENGINE="podman"
else
    echo "[docker-run] ERROR: neither 'docker' nor 'podman' found in PATH" >&2
    exit 1
fi
echo "[docker-run] Using container engine: $ENGINE"

# Docker Desktop's VM disk is a sparse file on the macOS host disk and its own
# `df` over-reports. If the host fills up, the VM goes read-only and every
# running container breaks, so warn early. Warn only: never block a start.
if [ "$(uname -s)" = "Darwin" ]; then
    HOST_FREE_GB="$(df -Pk "${HOME:-}" 2>/dev/null | awk 'NR==2 {print int($4 / 1048576)}')" || HOST_FREE_GB=""
    if [ -n "$HOST_FREE_GB" ] && [ "$HOST_FREE_GB" -lt 10 ]; then
        echo "[docker-run] WARNING: only ${HOST_FREE_GB} GB free on the host disk; below ~5 GB the container VM can go read-only." >&2
    fi
fi

# Podman on macOS runs inside a Linux VM that does not share /Volumes/ paths
# by default.  If DATA_DIR is under /Volumes/ and is still the script default,
# redirect it to $HOME/.maraclaw-data which the VM always shares.  If the user
# explicitly set a /Volumes/ path we warn and exit with remediation steps.
if [ "$ENGINE" = "podman" ] && [[ "$DATA_DIR" == /Volumes/* ]]; then
    if [ "$DATA_DIR" = "$SCRIPT_DIR/.docker-data" ]; then
        DATA_DIR="$HOME/.maraclaw-data"
        echo "[docker-run] podman: /Volumes/ not shared with VM; redirecting DATA_DIR to $DATA_DIR"
    else
        echo "[docker-run] ERROR: DATA_DIR=$DATA_DIR is under /Volumes/ which is not shared with the podman VM." >&2
        echo "[docker-run] Fix: podman machine stop && podman machine set --volume \"$DATA_DIR:$DATA_DIR\" && podman machine start" >&2
        exit 1
    fi
fi

# ---- Build -----------------------------------------------------------------
if [ "$DO_BUILD" = "1" ]; then
    BUILD_ARGS=()
    [ -n "${APT_MIRROR:-}" ]                && BUILD_ARGS+=(--build-arg "APT_MIRROR=$APT_MIRROR")
    [ -n "${MARACLAW_PIP_INDEX_URL:-}" ]     && BUILD_ARGS+=(--build-arg "MARACLAW_PIP_INDEX_URL=$MARACLAW_PIP_INDEX_URL")
    [ -n "${MARACLAW_PIP_TRUSTED_HOST:-}" ]  && BUILD_ARGS+=(--build-arg "MARACLAW_PIP_TRUSTED_HOST=$MARACLAW_PIP_TRUSTED_HOST")
    [ -n "${MARACLAW_TORCH_INDEX_URL:-}" ]   && BUILD_ARGS+=(--build-arg "MARACLAW_TORCH_INDEX_URL=$MARACLAW_TORCH_INDEX_URL")
    [ -n "${HF_ENDPOINT:-}" ]               && BUILD_ARGS+=(--build-arg "HF_ENDPOINT=$HF_ENDPOINT")
    # A build secret, not a --build-arg: the token must not land in the image history.
    [ -n "${HF_TOKEN:-}" ]                 && BUILD_ARGS+=(--secret "id=hf_token,env=HF_TOKEN")
    [ "${PULL:-0}" = "1" ]                  && BUILD_ARGS+=(--pull)

    echo "[docker-run] Building image: $IMAGE_NAME"
    if [ "${#BUILD_ARGS[@]}" -gt 0 ]; then
        "$ENGINE" build "${BUILD_ARGS[@]}" -t "$IMAGE_NAME" -f Dockerfile .
    else
        "$ENGINE" build -t "$IMAGE_NAME" -f Dockerfile .
    fi
fi

if [ "$DO_RUN" = "0" ]; then
    echo "[docker-run] --build-only, skipping run"
    exit 0
fi

# ---- Run -------------------------------------------------------------------
mkdir -p "$DATA_DIR"
DATA_DIR="$(cd "$DATA_DIR" && pwd)"
AGENT_DATA_DIR="${DATA_DIR}/agents"
mkdir -p "$AGENT_DATA_DIR"

DOCKER_NETWORK="${DOCKER_NETWORK:-maraclaw_network}"
if ! "$ENGINE" network inspect "$DOCKER_NETWORK" >/dev/null 2>&1; then
    echo "[docker-run] Creating Docker network: $DOCKER_NETWORK"
    "$ENGINE" network create "$DOCKER_NETWORK" >/dev/null
fi

# Host docker socket so pywhales can start OpenClaw agent containers.
# Docker Desktop exposes a symlink at /var/run/docker.sock; mount the target.
DOCKER_SOCK=""
if [ -L /var/run/docker.sock ]; then
    DOCKER_SOCK="$(readlink /var/run/docker.sock)"
    case "$DOCKER_SOCK" in
        /*) ;;
        *) DOCKER_SOCK="$(cd "$(dirname /var/run/docker.sock)" && pwd)/$DOCKER_SOCK" ;;
    esac
elif [ -S /var/run/docker.sock ]; then
    DOCKER_SOCK="/var/run/docker.sock"
fi

# Remove any previous container with the same name.
if "$ENGINE" ps -a --format '{{.Names}}' | grep -Fxq "$CONTAINER_NAME"; then
    echo "[docker-run] Removing existing container: $CONTAINER_NAME"
    "$ENGINE" rm -f "$CONTAINER_NAME" >/dev/null
fi

RUN_ARGS=(
    --name "$CONTAINER_NAME"
    --stop-timeout "$STOP_TIMEOUT"
    --network "$DOCKER_NETWORK"
    --network-alias maraclaw-engine
    -p "${PORT}:8000"
    -v "${DATA_DIR}:/data"
    # Same-path mount: agent_manager passes host paths to `docker run -v`.
    -v "${DATA_DIR}:${DATA_DIR}"
    -v "${SCRIPT_DIR}/entrypoint.sh:/app/entrypoint.sh:ro"
    # The image's non-setuid Bubblewrap requires usable user namespaces.
    # Keep an explicit capability allowlist instead of using --privileged.
    --cap-add=SYS_ADMIN
    --cap-add=SETUID
    --cap-add=SETGID
    --cap-add=SYS_CHROOT
    --cap-add=SETPCAP
    --cap-add=NET_ADMIN
    --cap-add=SYS_PTRACE
    --security-opt seccomp=unconfined
    # Pin workspace roots to the host path so sibling containers can mount them.
    -e "AGENT_DATA_DIR=${AGENT_DATA_DIR}"
    -e "STORAGE_LOCAL_ROOT=${AGENT_DATA_DIR}"
    -e "DOCKER_NETWORK=${DOCKER_NETWORK}"
    # Detached/non-TTY runs fully buffer CPython stdout; without this, uvicorn
    # and the app logger appear silent in `docker logs` until the buffer fills.
    -e "PYTHONUNBUFFERED=1"
)

# Host `docker` is often macOS Mach-O and cannot run in the Linux engine.
# Mount a Linux CLI so pywhales works even on an older engine image.
# The default matches the Dockerfile's dockercli stage.
DOCKER_CLI_IMAGE="${DOCKER_CLI_IMAGE:-docker:29.10.1-cli}"
# One cached binary per image: a new tag is fetched instead of reusing an older CLI.
DOCKER_CLI_HOST="$DATA_DIR/.bin/$(printf '%s' "$DOCKER_CLI_IMAGE" | tr -c 'A-Za-z0-9._-' '_')"
if [ ! -x "$DOCKER_CLI_HOST" ]; then
    echo "[docker-run] Fetching Linux docker CLI from $DOCKER_CLI_IMAGE"
    helper="maraclaw-dockercli-$$"
    mkdir -p "$(dirname "$DOCKER_CLI_HOST")"
    "$ENGINE" create --name "$helper" "$DOCKER_CLI_IMAGE" >/dev/null
    "$ENGINE" cp "$helper:/usr/local/bin/docker" "$DOCKER_CLI_HOST"
    "$ENGINE" rm "$helper" >/dev/null
    chmod +x "$DOCKER_CLI_HOST"
fi
RUN_ARGS+=(-v "${DOCKER_CLI_HOST}:/usr/local/bin/docker:ro")

if [ -n "$DOCKER_SOCK" ] && [ -S "$DOCKER_SOCK" ]; then
    echo "[docker-run] Mounting Docker socket: $DOCKER_SOCK"
    RUN_ARGS+=(-v "${DOCKER_SOCK}:/var/run/docker.sock")
    if stat -c '%g' "$DOCKER_SOCK" >/dev/null 2>&1; then
        RUN_ARGS+=(--group-add "$(stat -c '%g' "$DOCKER_SOCK")")
    elif stat -f '%g' "$DOCKER_SOCK" >/dev/null 2>&1; then
        RUN_ARGS+=(--group-add "$(stat -f '%g' "$DOCKER_SOCK")")
    fi
else
    echo "[docker-run] WARNING: Docker socket not found; creating an agent will fail (docker CLI has no daemon)."
fi

# Forward each .env-declared variable from host env into the container.
# Using `-e KEY` (no =value) makes docker read the value from this shell's
# environment, where bash has already stripped wrapping quotes correctly.
if [ -n "$ENV_KEYS" ]; then
    forwarded_count=0
    while IFS= read -r key; do
        [ -z "$key" ] && continue
        # Skip paths pinned above so bind-mounts stay host-resolvable.
        [ "$key" = "AGENT_DATA_DIR" ] && continue
        [ "$key" = "STORAGE_LOCAL_ROOT" ] && continue
        [ "$key" = "DOCKER_NETWORK" ] && continue
        RUN_ARGS+=(-e "$key")
        forwarded_count=$((forwarded_count + 1))
    done <<< "$ENV_KEYS"
    echo "[docker-run] Forwarding $forwarded_count env vars from $ENV_FILE"
fi

# json-file never rotates, so bound it. Only json-file and local understand max-size; other drivers (journald, awslogs,
# ...) reject it and `docker run` fails. The effective driver is the last --log-driver in the extra run arguments,
# else the daemon default; when it cannot be determined, pass no size options. Extra --log-opt arguments still win.
LOG_DRIVER=""
previous=""
if [ "${#EXTRA_RUN_ARGS[@]}" -gt 0 ]; then
    for arg in "${EXTRA_RUN_ARGS[@]}"; do
        case "$arg" in
            --log-driver=*) LOG_DRIVER="${arg#--log-driver=}" ;;
            *) if [ "$previous" = "--log-driver" ]; then LOG_DRIVER="$arg"; fi ;;
        esac
        previous="$arg"
    done
fi
if [ -z "$LOG_DRIVER" ]; then
    LOG_DRIVER="$("$ENGINE" info --format '{{.LoggingDriver}}' 2>/dev/null || true)"
fi
case "$LOG_DRIVER" in
    json-file|local)
        RUN_ARGS+=(--log-opt "max-size=$CONTAINER_LOG_MAX_SIZE" --log-opt "max-file=$CONTAINER_LOG_MAX_FILE")
        ;;
esac

# ChatGPT sign-in: the engine serves the OAuth callback itself. A localhost redirect URI on its own port
# (the public Codex client only allows http://localhost:1455/auth/callback) must reach the engine, so publish it.
CHATGPT_LOCAL_REDIRECT_RE='^http://(localhost|127\.0\.0\.1):([0-9]+)/'
if [[ "${CHATGPT_OAUTH_REDIRECT_URI:-}" =~ $CHATGPT_LOCAL_REDIRECT_RE ]] && [ "${BASH_REMATCH[2]}" != "$PORT" ]; then
    RUN_ARGS+=(-p "${BASH_REMATCH[2]}:8000")
fi

if [ "${DETACH:-0}" = "1" ]; then
    RUN_ARGS+=(-d --restart unless-stopped)
else
    RUN_ARGS+=(--rm -it)
fi

echo "[docker-run] Starting container $CONTAINER_NAME on http://localhost:${PORT}"
echo "[docker-run] Warning: this launcher adds Linux capabilities, disables the default seccomp profile, and can mount the host Docker socket. A sandbox escape can reach the host."
if [ "${#EXTRA_RUN_ARGS[@]}" -gt 0 ]; then
    exec "$ENGINE" run "${RUN_ARGS[@]}" "${EXTRA_RUN_ARGS[@]}" "$IMAGE_NAME"
else
    exec "$ENGINE" run "${RUN_ARGS[@]}" "$IMAGE_NAME"
fi
