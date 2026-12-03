#!/bin/bash
# Docker entrypoint: optionally bootstrap schema, then start the app.

set -e

# Validate before permission fixes, privilege changes, bootstrap or resource work.
# app.process_roles imports only the standard library (including before bootstrap).
PROCESS_ROLE="$(python -m app.process_roles)"
export PROCESS_ROLE
ALLOW_MIGRATION_FAILURE="${ALLOW_MIGRATION_FAILURE:-false}"

role_contains() {
    case ",${PROCESS_ROLE}," in
        *,all,*|*,"$1",*) return 0 ;;
        *) return 1 ;;
    esac
}

# --- Permission fixing and privilege dropping ---
if [ "$(id -u)" = '0' ]; then
    echo "[entrypoint] Detected root user, checking permissions..."
    TARGET_DIR="${AGENT_DATA_DIR:-/data/agents}"
    mkdir -p "${TARGET_DIR}"
    CURRENT_OWNER=$(stat -c '%U:%G' "${TARGET_DIR}" 2>/dev/null || echo "")
    if [ "${CURRENT_OWNER}" != "maraclaw:maraclaw" ]; then
        echo "[entrypoint] Directory ${TARGET_DIR} owner is '${CURRENT_OWNER}', fixing permissions..."
        chown -R maraclaw:maraclaw "${TARGET_DIR}"
    else
        echo "[entrypoint] Directory ${TARGET_DIR} is already owned by maraclaw:maraclaw, skipping chown."
    fi

    if [ -e /var/run/docker.sock ]; then
        SOCK_GID="$(stat -c '%g' /var/run/docker.sock 2>/dev/null || true)"
        echo "[entrypoint] docker.sock mode=$(stat -c '%a' /var/run/docker.sock) gid=${SOCK_GID:-unknown}"
        if [ -n "$SOCK_GID" ]; then
            if ! getent group "$SOCK_GID" >/dev/null 2>&1; then
                groupadd --gid "$SOCK_GID" dockerhost
            fi
            usermod -aG "$SOCK_GID" maraclaw
        fi
        if ! gosu maraclaw sh -c "test -w /var/run/docker.sock"; then
            echo "[entrypoint] docker.sock not writable by maraclaw; adjusting group"
            chgrp maraclaw /var/run/docker.sock 2>/dev/null || true
            chmod g+rw /var/run/docker.sock 2>/dev/null || true
        fi
        if ! gosu maraclaw sh -c "test -w /var/run/docker.sock"; then
            echo "[entrypoint] ERROR: docker.sock is not writable by maraclaw."
            echo "[entrypoint] Grant the container the socket GID (start-from-docker.sh --group-add) and do not chmod the host socket."
            exit 1
        fi
    fi

    echo "[entrypoint] Dropping privileges to 'maraclaw' and re-executing..."
    exec gosu maraclaw /bin/bash "$0" "$@"
fi
# -------------------------------------------------------

if [ -z "${INSTANCE_ID:-}" ]; then
    SAFE_PROCESS_ROLE="${PROCESS_ROLE//,/-}"
    _rand=$(cut -c1-8 /proc/sys/kernel/random/uuid 2>/dev/null || printf '%04x%04x' $RANDOM $RANDOM)
    INSTANCE_ID="${SAFE_PROCESS_ROLE}-$(hostname)-${_rand}"
    unset _rand
    export INSTANCE_ID
fi
echo "[entrypoint] INSTANCE_ID=${INSTANCE_ID}"

if role_contains "bootstrap"; then
    echo "[entrypoint] Step 1: Bootstrapping schema for PROCESS_ROLE=${PROCESS_ROLE}..."
    set +e
    BOOT_OUTPUT=$(python -m app.scripts.bootstrap_db 2>&1)
    BOOT_EXIT=$?
    set -e

    if [ $BOOT_EXIT -ne 0 ]; then
        echo ""
        echo "========================================================================"
        echo "[entrypoint] ERROR: Schema bootstrap FAILED (exit code $BOOT_EXIT)"
        echo "========================================================================"
        echo ""
        echo "$BOOT_OUTPUT"
        echo ""
        if [ "$ALLOW_MIGRATION_FAILURE" = "true" ]; then
            echo "[entrypoint] Continuing because ALLOW_MIGRATION_FAILURE=true"
        else
            exit $BOOT_EXIT
        fi
    else
        echo "[entrypoint] Schema bootstrap completed successfully."
    fi
else
    echo "[entrypoint] Step 1: Skipping schema bootstrap for PROCESS_ROLE=${PROCESS_ROLE}"
fi

echo "[entrypoint] Step 2: Starting uvicorn..."
if [ -z "${START_COMMAND:-}" ]; then
    # The default command bounds a frame before uvicorn parses it; a START_COMMAND you set keeps every flag to itself.
    WS_MAX_SIZE="$(python -m app.scripts.chat_frame_limit)"
    START_COMMAND="uvicorn app.main:app --host 0.0.0.0 --port 8000 --ws-max-size ${WS_MAX_SIZE}"
fi
# uvicorn finishes in-flight HTTP within this window after SIGTERM, then runs the lifespan cleanup.
export UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN="${UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN:-${SHUTDOWN_HTTP_GRACE_SECONDS:-30}}"
# uvicorn closes an idle connection after this many seconds (its own default is 5). Caddy's engine_proxy reuses idle
# connections for at most its keepalive (web-e and web-a docker/Caddyfile, at least 5 s less), so it never sends a
# request on a connection uvicorn is closing. Read from the environment, so a custom START_COMMAND gets it too.
: "${UVICORN_TIMEOUT_KEEP_ALIVE:=75}"; export UVICORN_TIMEOUT_KEEP_ALIVE
# bash execs the last command of -c (Debian's dash forks it), so the server replaces this process and gets SIGTERM.
exec bash -c "$START_COMMAND"
