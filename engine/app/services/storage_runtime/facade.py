"""Facade for selecting the configured storage backend."""

from __future__ import annotations

import mimetypes
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock

from app.config import Settings, StorageBackendType, get_settings
from app.core.thread_lanes import ThreadLane
from app.services.storage_runtime.base import StorageBackend
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.gcs import ManagedGCSStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend
from app.services.storage_runtime.r2 import ManagedR2StorageBackend

_storage_backend: StorageBackend | None = None
_backend_lock = Lock()
_storage_lane_open = True


def get_storage_backend() -> StorageBackend:
    global _storage_backend
    with _backend_lock:
        if _storage_backend is None:
            _storage_backend = _new_storage_backend()
        return _storage_backend


def managed_storage_selected() -> bool:
    """Whether the settings select a backend whose agent keys the quota ledger meters (s3, gcs or cloudflare-r2).

    It reads the settings alone, so no backend is built and no provider is reached, which ``get_storage_backend()``
    cannot promise (a GCS backend with no bucket refuses to build).
    """
    return _configured_backend(get_settings()) is not StorageBackendType.LOCAL


def _new_storage_backend() -> StorageBackend:
    settings = get_settings()
    local_root = settings.STORAGE_LOCAL_ROOT or settings.AGENT_DATA_DIR
    primary = _new_remote_backend(settings)
    if primary is None:
        return LocalStorageBackend(local_root)
    if not _storage_lane_open:
        primary.lane.close()
    if settings.STORAGE_LOCAL_FALLBACK_ENABLED:
        return FallbackStorageBackend(
            primary=primary, fallback=LocalStorageBackend(local_root), promote=not settings.WORKSPACE_MIRROR_ENABLED
        )
    return primary


def _configured_backend(settings: Settings) -> StorageBackendType:
    # Settings overrides made with model_copy(update=...) bypass Pydantic's enum conversion.
    return StorageBackendType(settings.STORAGE_BACKEND)


def _new_remote_backend(settings: Settings) -> ManagedS3StorageBackend | None:
    match _configured_backend(settings):
        case StorageBackendType.LOCAL:
            return None
        case StorageBackendType.S3:
            return ManagedS3StorageBackend(
                bucket=settings.S3_BUCKET,
                prefix=settings.S3_PREFIX,
                region=settings.S3_REGION,
                endpoint_url=settings.S3_ENDPOINT_URL,
                access_key_id=settings.S3_ACCESS_KEY_ID,
                secret_access_key=settings.S3_SECRET_ACCESS_KEY,
                presign_ttl_seconds=settings.S3_PRESIGN_TTL_SECONDS,
                max_pool_connections=settings.S3_MAX_POOL_CONNECTIONS,
                thread_lane_size=settings.S3_THREAD_LANE_SIZE,
            )
        case StorageBackendType.GCS:
            return ManagedGCSStorageBackend(
                bucket=settings.GCS_BUCKET,
                prefix=settings.GCS_PREFIX,
                credentials_file=settings.GCS_CREDENTIALS_FILE,
                signing_service_account=settings.GCS_SIGNING_SERVICE_ACCOUNT,
                presign_ttl_seconds=settings.GCS_PRESIGN_TTL_SECONDS,
                max_pool_connections=settings.GCS_MAX_POOL_CONNECTIONS,
                thread_lane_size=settings.GCS_THREAD_LANE_SIZE,
            )
        case StorageBackendType.CLOUDFLARE_R2:
            return ManagedR2StorageBackend(
                bucket=settings.R2_BUCKET,
                account_id=settings.R2_ACCOUNT_ID,
                endpoint_url=settings.R2_ENDPOINT_URL,
                access_key_id=settings.R2_ACCESS_KEY_ID,
                secret_access_key=settings.R2_SECRET_ACCESS_KEY,
                prefix=settings.R2_PREFIX,
                presign_ttl_seconds=settings.R2_PRESIGN_TTL_SECONDS,
                max_pool_connections=settings.R2_MAX_POOL_CONNECTIONS,
                thread_lane_size=settings.R2_THREAD_LANE_SIZE,
            )


def _existing_storage_lane() -> ThreadLane | None:
    backend = _storage_backend
    if isinstance(backend, FallbackStorageBackend):
        backend = backend.primary
    return backend.lane if isinstance(backend, ManagedS3StorageBackend) else None


def reopen_storage_lane() -> None:
    global _storage_lane_open
    with _backend_lock:
        _storage_lane_open = True
        if (lane := _existing_storage_lane()) is not None:
            lane.reopen()


def close_storage_lane() -> None:
    global _storage_lane_open
    with _backend_lock:
        _storage_lane_open = False
        if (lane := _existing_storage_lane()) is not None:
            lane.close()


@asynccontextmanager
async def materialized_local_path(key: str) -> AsyncGenerator[Path]:
    """Yield a local file for ``key`` and release it on exit; only a temporary copy is ever removed."""
    materialized = await get_storage_backend().materialize(key)
    if materialized is None:
        raise RuntimeError("Storage backend cannot materialize a local path")
    try:
        yield materialized.path
    finally:
        materialized.close()


def guess_content_type(filename: str) -> str:
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"
