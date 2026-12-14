"""STORAGE_BACKEND=gcs: the settings, the facade's selection, and the lane and fallback it shares with S3."""

import os
from pathlib import Path
from types import ModuleType

import pytest
from pydantic import ValidationError
from pydantic_settings import BaseSettings

from app.config import Settings
from app.core.thread_slots import SlotsClosedError
from app.services import storage, storage_runtime as storage_package
from app.services.storage_runtime import facade
from app.services.storage_runtime.base import StorageBackend
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.gcs import GCSStorageBackend, ManagedGCSStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend

GCS_VALUES: dict[str, str | int | bool] = {
    "STORAGE_BACKEND": "gcs",
    "GCS_BUCKET": "gcs-bucket",
    "GCS_PREFIX": "gcs-prefix",
    "GCS_CREDENTIALS_FILE": "/run/secrets/gcs.json",
    "GCS_SIGNING_SERVICE_ACCOUNT": "signer@project.iam.gserviceaccount.com",
    "GCS_PRESIGN_TTL_SECONDS": 120,
    "GCS_MAX_POOL_CONNECTIONS": 7,
    "GCS_THREAD_LANE_SIZE": 3,
}
S3_VALUES: dict[str, str | int | bool] = {
    "S3_BUCKET": "s3-bucket",
    "S3_PREFIX": "s3-prefix",
    "S3_PRESIGN_TTL_SECONDS": 900,
    "S3_MAX_POOL_CONNECTIONS": 11,
    "S3_THREAD_LANE_SIZE": 5,
}


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in tuple(os.environ):
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def fresh_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(facade, "_storage_backend", None)
    monkeypatch.setattr(facade, "_storage_lane_open", True)


def settings_with(monkeypatch: pytest.MonkeyPatch, **values: str | int | bool) -> Settings:
    for name, value in values.items():
        monkeypatch.setenv(name, str(value))
    # Use the typed base initializer: it skips the dotenv files (so no secrets are read) and Pyright's synthesized
    # Settings signature omits _env_file.
    settings = Settings.__new__(Settings)
    BaseSettings.__init__(settings, _env_file=None)
    return settings


def use_settings(monkeypatch: pytest.MonkeyPatch, **values: str | int | bool) -> Settings:
    settings = settings_with(monkeypatch, **values)
    monkeypatch.setattr(facade, "get_settings", lambda: settings)
    return settings


def gcs_primary(backend: StorageBackend) -> ManagedGCSStorageBackend:
    if isinstance(backend, FallbackStorageBackend):
        backend = backend.primary
    assert isinstance(backend, ManagedGCSStorageBackend)
    return backend


def test_gcs_settings_default_to_a_blank_bucket_and_the_s3_tuning(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = settings_with(monkeypatch)

    assert (
        settings.GCS_BUCKET,
        settings.GCS_PREFIX,
        settings.GCS_CREDENTIALS_FILE,
        settings.GCS_SIGNING_SERVICE_ACCOUNT,
        settings.GCS_PRESIGN_TTL_SECONDS,
        settings.GCS_MAX_POOL_CONNECTIONS,
        settings.GCS_THREAD_LANE_SIZE,
    ) == ("", "agents", "", "", 3600, 50, 32)


def test_gcs_settings_read_their_own_environment_names_and_leave_s3_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = settings_with(monkeypatch, GCS_BUCKET="from-gcs", GCS_PREFIX="gcs-root", S3_BUCKET="from-s3")

    assert (settings.GCS_BUCKET, settings.GCS_PREFIX, settings.S3_BUCKET, settings.S3_PREFIX) == (
        "from-gcs",
        "gcs-root",
        "from-s3",
        "agents",
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GCS_PRESIGN_TTL_SECONDS", 0),
        ("GCS_PRESIGN_TTL_SECONDS", 604_801),
        ("GCS_MAX_POOL_CONNECTIONS", 0),
        ("GCS_THREAD_LANE_SIZE", 0),
    ],
)
def test_gcs_option_outside_its_bound_is_refused(monkeypatch: pytest.MonkeyPatch, name: str, value: int) -> None:
    with pytest.raises(ValidationError, match=name):
        _ = settings_with(monkeypatch, **{name: value})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GCS_PRESIGN_TTL_SECONDS", 1),
        ("GCS_PRESIGN_TTL_SECONDS", 604_800),
        ("GCS_MAX_POOL_CONNECTIONS", 1),
        ("GCS_THREAD_LANE_SIZE", 1),
    ],
)
def test_gcs_option_at_its_bound_is_accepted(monkeypatch: pytest.MonkeyPatch, name: str, value: int) -> None:
    assert getattr(settings_with(monkeypatch, **{name: value}), name) == value


@pytest.mark.parametrize("spelling", ["gcs", "GCS", " Gcs ", "\tGCS\n"])
def test_gcs_backend_is_selected_with_its_own_settings_whatever_the_spelling(
    monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    use_settings(monkeypatch, **{**S3_VALUES, **GCS_VALUES, "STORAGE_BACKEND": spelling})

    backend = gcs_primary(facade.get_storage_backend())

    assert (
        backend.bucket,
        backend.prefix,
        backend.credentials_file,
        backend.signing_service_account,
        backend.presign_ttl_seconds,
        backend.max_pool_connections,
        backend.lane.size,
    ) == ("gcs-bucket", "gcs-prefix", "/run/secrets/gcs.json", "signer@project.iam.gserviceaccount.com", 120, 7, 3)


def test_s3_selection_ignores_the_gcs_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    use_settings(
        monkeypatch,
        **{**GCS_VALUES, **S3_VALUES, "STORAGE_BACKEND": "s3", "STORAGE_LOCAL_FALLBACK_ENABLED": False},
    )

    backend = facade.get_storage_backend()

    assert isinstance(backend, ManagedS3StorageBackend)
    assert not isinstance(backend, GCSStorageBackend)
    assert (backend.bucket, backend.prefix, backend.presign_ttl_seconds, backend.max_pool_connections) == (
        "s3-bucket",
        "s3-prefix",
        900,
        11,
    )
    assert backend.lane.size == 5


def test_local_selection_ignores_the_gcs_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    use_settings(monkeypatch, **{**GCS_VALUES, "STORAGE_BACKEND": "local", "STORAGE_LOCAL_ROOT": str(tmp_path)})

    backend = facade.get_storage_backend()

    assert isinstance(backend, LocalStorageBackend)
    assert backend.root == tmp_path


@pytest.mark.parametrize("bucket", ["", "   "])
def test_a_blank_gcs_bucket_is_refused_by_the_backend_and_the_refusal_is_not_cached(
    monkeypatch: pytest.MonkeyPatch, bucket: str
) -> None:
    settings = use_settings(monkeypatch, STORAGE_BACKEND="gcs", GCS_BUCKET=bucket)

    with pytest.raises(ValueError, match="GCS_BUCKET"):
        _ = facade.get_storage_backend()
    assert facade._storage_backend is None

    settings.GCS_BUCKET = "gcs-bucket"
    assert gcs_primary(facade.get_storage_backend()).bucket == "gcs-bucket"


@pytest.mark.parametrize(("mirror", "promote"), [(True, False), (False, True)])
def test_gcs_primary_is_wrapped_by_the_local_fallback_that_promotes_only_without_the_mirror(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mirror: bool, promote: bool
) -> None:
    use_settings(
        monkeypatch,
        **{**GCS_VALUES, "STORAGE_LOCAL_ROOT": str(tmp_path), "WORKSPACE_MIRROR_ENABLED": mirror},
    )

    backend = facade.get_storage_backend()

    assert isinstance(backend, FallbackStorageBackend)
    assert isinstance(backend.primary, ManagedGCSStorageBackend)
    assert isinstance(backend.fallback, LocalStorageBackend)
    assert backend.fallback.root == tmp_path
    assert backend.promote is promote


def test_gcs_primary_stands_alone_when_the_local_fallback_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    use_settings(monkeypatch, **{**GCS_VALUES, "STORAGE_LOCAL_FALLBACK_ENABLED": False})

    backend = facade.get_storage_backend()

    assert isinstance(backend, ManagedGCSStorageBackend)


@pytest.mark.parametrize("fallback", [True, False])
async def test_gcs_lane_closes_and_reopens_with_the_shared_storage_lane_lifecycle(
    monkeypatch: pytest.MonkeyPatch, fallback: bool
) -> None:
    use_settings(monkeypatch, **{**GCS_VALUES, "STORAGE_LOCAL_FALLBACK_ENABLED": fallback})
    lane = gcs_primary(facade.get_storage_backend()).lane
    try:
        assert await lane.run(lambda: 7) == 7

        facade.close_storage_lane()
        with pytest.raises(SlotsClosedError):
            _ = await lane.run(lambda: pytest.fail("a closed storage lane ran work"))

        facade.reopen_storage_lane()
        assert await lane.run(lambda: 7) == 7
    finally:
        lane.close()


@pytest.mark.parametrize("fallback", [True, False])
async def test_gcs_backend_created_after_shutdown_starts_with_a_closed_lane(
    monkeypatch: pytest.MonkeyPatch, fallback: bool
) -> None:
    use_settings(monkeypatch, **{**GCS_VALUES, "STORAGE_LOCAL_FALLBACK_ENABLED": fallback})
    facade.close_storage_lane()

    lane = gcs_primary(facade.get_storage_backend()).lane
    try:
        with pytest.raises(SlotsClosedError):
            _ = await lane.run(lambda: pytest.fail("a late storage lane ran work"))

        facade.reopen_storage_lane()
        assert await lane.run(lambda: 7) == 7
    finally:
        lane.close()


@pytest.mark.parametrize("surface", [storage_package, storage], ids=["storage_runtime", "storage"])
def test_gcs_backend_is_exported_beside_s3_on_both_public_surfaces(surface: ModuleType) -> None:
    assert surface.GCSStorageBackend is GCSStorageBackend
    assert {"GCSStorageBackend", "S3StorageBackend"} <= set(surface.__all__)
