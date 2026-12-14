# ─── Backend Dockerfile (Optimized) ─────────────────────
# Multi-stage: deps → docling-fetch → docling-models → production
# Linux docker CLI for pywhales (host binaries are the wrong OS).
FROM docker:29.10.2-cli AS dockercli

FROM node:26.15.0-trixie-slim AS whatsapp
WORKDIR /bridge
COPY connectors/whatsapp/package.json connectors/whatsapp/package-lock.json ./
RUN npm ci
COPY connectors/whatsapp/ ./
RUN npm test && npm run build && npm prune --omit=dev

FROM node:26.15.0-trixie-slim AS zalo_personal
WORKDIR /bridge
COPY connectors/zalo_personal/package.json connectors/zalo_personal/package-lock.json ./
RUN npm ci
COPY connectors/zalo_personal/ ./
RUN npm test && npm prune --omit=dev

FROM node:26.15.0-trixie-slim AS zalo_bot
WORKDIR /bridge
COPY connectors/zalo_bot/package.json connectors/zalo_bot/package-lock.json ./
RUN npm ci --ignore-scripts
COPY connectors/zalo_bot/ ./
RUN npm test

FROM python:3.15.3-slim-trixie AS deps

ARG APT_MIRROR=deb.debian.org
WORKDIR /app
RUN if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
    sed -i "s/deb.debian.org/${APT_MIRROR}/g" /etc/apt/sources.list.d/debian.sources; \
    else \
    sed -i "s/deb.debian.org/${APT_MIRROR}/g" /etc/apt/sources.list; \
    fi && \
    apt-get update && \
    apt-get install -y --no-install-recommends \
        gcc=4:14.2.0-1 \
        g++=4:14.2.0-1 \
        libc6-dev=2.41-12+deb13u6 \
        libpq-dev=17.12-0+deb13u1 \
        libcairo2=1.18.4-1+b1 \
        libpango-1.0-0=1.56.3-1 \
        libpangocairo-1.0-0=1.56.3-1 \
        libgdk-pixbuf-2.0-0=2.42.12+dfsg-4+deb13u1 \
        shared-mime-info=2.4-5+b2 \
        pango1.0-tools=1.56.3-1 && \
    rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock ./
ARG MARACLAW_PIP_INDEX_URL
ARG MARACLAW_PIP_TRUSTED_HOST
ARG MARACLAW_TORCH_INDEX_URL
# The lock takes torch and torchvision from the CPU-only PyTorch index on Linux. PyPI alone cannot satisfy those pins, so the
# install reads both indexes; the hashes of the lock, not the index order, decide which artifact is accepted.
RUN set -eu; set --; \
    if [ -n "${MARACLAW_PIP_INDEX_URL:-}" ]; then set -- "$@" --index-url "$MARACLAW_PIP_INDEX_URL"; fi; \
    if [ -n "${MARACLAW_PIP_TRUSTED_HOST:-}" ]; then set -- "$@" --trusted-host "$MARACLAW_PIP_TRUSTED_HOST"; fi; \
    pip install --no-cache-dir "$@" uv==0.13.15 && \
    uv export --locked --no-dev --no-emit-project --format requirements.txt --output-file /tmp/requirements.txt && \
    uv pip install --system --no-cache --require-hashes "$@" \
        --extra-index-url "${MARACLAW_TORCH_INDEX_URL:-https://download.pytorch.org/whl/cpu}" \
        --index-strategy unsafe-best-match -r /tmp/requirements.txt && \
    rm -f /tmp/requirements.txt

# ─── Model weights ──────────────────────────────────────
# The docling weights at pinned revisions, sealed with their manifest (scripts/fetch_docling_models.py). Baked in, so the
# parser never downloads at runtime. A plain build fetches them in docling-fetch, which runs the script beside the deps
# stage's /app/uv.lock. CI fetches them once per run and passes the checked artifact as
# `--build-context docling-models=DIR`, which replaces the docling-models stage: docling-fetch is then never built, so a
# dependency change cannot invalidate the weights. HF_ENDPOINT points the download at a mirror. The optional hf_token
# build secret becomes HF_TOKEN for this one step (higher Hugging Face rate limits); a secret mount never reaches an image
# layer.
FROM deps AS docling-fetch
ARG HF_ENDPOINT
COPY scripts/fetch_docling_models.py /app/scripts/fetch_docling_models.py
RUN --mount=type=secret,id=hf_token,env=HF_TOKEN \
    set -eu; \
    if [ -z "${HF_ENDPOINT:-}" ]; then unset HF_ENDPOINT; fi; \
    python /app/scripts/fetch_docling_models.py /opt/docling-models

FROM scratch AS docling-models
COPY --from=docling-fetch /opt/docling-models /

# ─── Production ─────────────────────────────────────────
FROM python:3.15.3-slim-trixie AS production

ARG APT_MIRROR=deb.debian.org
ARG TINI_VERSION=0.19.0-3+b8
WORKDIR /app
# The log sink writes to stdout without flushing: on a pipe it is block-buffered, so lines wait for a full buffer and a
# killed process loses its last ones.
ENV PYTHONUNBUFFERED=1
RUN if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
    sed -i "s/deb.debian.org/${APT_MIRROR}/g" /etc/apt/sources.list.d/debian.sources; \
    else \
    sed -i "s/deb.debian.org/${APT_MIRROR}/g" /etc/apt/sources.list; \
    fi && \
    apt-get update && \
    apt-get install -y --no-install-recommends \
        "tini=${TINI_VERSION}" \
        libpq5=17.12-0+deb13u1 \
        curl=8.14.1-2+deb13u7 \
        shadowsocks-libev=3.3.5+ds-16 \
        gosu=1.17-3+b4 \
        bubblewrap=0.12.0-1~deb13u1 \
        libcairo2=1.18.4-1+b1 \
        libpango-1.0-0=1.56.3-1 \
        libpangocairo-1.0-0=1.56.3-1 \
        libgdk-pixbuf-2.0-0=2.42.12+dfsg-4+deb13u1 \
        shared-mime-info=2.4-5+b2 \
        pango1.0-tools=1.56.3-1 \
        fonts-wqy-microhei=0.2.0-beta-4 \
        fonts-wqy-zenhei=0.9.45-8 \
        fonts-noto-cjk=1:20240730+repack1-1 \
        chromium=156.0.8078.149-1~deb13u1 && \
    fc-cache -f && \
    rm -rf /var/lib/apt/lists/*

# Create user before COPY so --chown resolves correctly
RUN useradd --create-home maraclaw && \
    mkdir -p /data/agents && \
    chown -R maraclaw:maraclaw /data

# The weights come before the installed packages, so a dependency change does not copy them again.
COPY --from=docling-models --chown=maraclaw:maraclaw / /opt/docling-models
ENV DOCLING_ARTIFACTS_PATH=/opt/docling-models \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1

# Copy installed packages from deps stage
COPY --from=deps /usr/local/lib/python3.15/site-packages/ /usr/local/lib/python3.15/site-packages/
COPY --from=deps /usr/local/bin/ /usr/local/bin/
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=whatsapp /usr/local/bin/node /usr/local/bin/node

# Copy application code
COPY --chown=maraclaw:maraclaw . .
COPY --from=whatsapp --chown=maraclaw:maraclaw /bridge/package.json /app/connectors/whatsapp/package.json
COPY --from=whatsapp --chown=maraclaw:maraclaw /bridge/dist/ /app/connectors/whatsapp/dist/
COPY --from=whatsapp --chown=maraclaw:maraclaw /bridge/node_modules/ /app/connectors/whatsapp/node_modules/
COPY --from=zalo_personal --chown=maraclaw:maraclaw /bridge/package.json /app/connectors/zalo_personal/package.json
COPY --from=zalo_personal --chown=maraclaw:maraclaw /bridge/dist/ /app/connectors/zalo_personal/dist/
COPY --from=zalo_personal --chown=maraclaw:maraclaw /bridge/node_modules/ /app/connectors/zalo_personal/node_modules/
COPY --from=zalo_bot --chown=maraclaw:maraclaw /bridge/package.json /app/connectors/zalo_bot/package.json
COPY --from=zalo_bot --chown=maraclaw:maraclaw /bridge/dist/src/ /app/connectors/zalo_bot/dist/src/
COPY --from=zalo_bot --chown=maraclaw:maraclaw /bridge/dist/vendor/ /app/connectors/zalo_bot/dist/vendor/
RUN test "$(node --version)" = "v26.15.0"

# Prove docling converts in this image, offline from the baked weights (not host-only).
RUN python /app/scripts/verify_docling.py

# Bubblewrap 0.12 rejects setuid execution. Keep it unprivileged even if an
# upstream package supplies the bit; non-root sandboxing requires host userns.
RUN chmod +x /app/entrypoint.sh && \
    BWRAP_BIN="$(command -v bwrap)" && \
    test -n "${BWRAP_BIN}" && \
    chmod u-s "${BWRAP_BIN}"

# Note: USER is removed to allow entrypoint.sh to fix permissions of mounted volumes
# at runtime. The entrypoint script will drop privileges to 'maraclaw' after fixing permissions.

# Health check
# /api/live never touches the database pool and fails only after a required worker loop used up its
# restarts (or when the event loop is hung); /api/health and /api/ready keep their own meaning. The start
# period covers lifespan startup (pool, bootstrap, connector setup), during which uvicorn is not listening.
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD curl -f http://localhost:8000/api/live || exit 1

EXPOSE 8000
# entrypoint.sh runs `schema bootstrap (bootstrap_db)` then `uvicorn`
ENTRYPOINT ["tini", "-s", "--", "/bin/bash", "/app/entrypoint.sh"]
