"""STORAGE_BACKEND=cloudflare-r2: the settings, the facade's selection and the signed download it hands out."""

import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Literal
from urllib.parse import ParseResult, parse_qs, urlparse

import pytest
from pydantic import ValidationError
from pydantic_settings import BaseSettings

from app.config import Settings, StorageBackendType
from app.core.thread_slots import SlotsClosedError
from app.services.storage_runtime import facade
from app.services.storage_runtime.base import StorageBackend
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.r2 import ManagedR2StorageBackend

ACCOUNT = "0123456789abcdef0123456789abcdef"
HOST = f"{ACCOUNT}.r2.cloudflarestorage.com"
KEY_PATH = "/r2-bucket/r2-prefix/agent-1/report.txt"
R2_VALUES: dict[str, str | int | bool] = {
    "STORAGE_BACKEND": "cloudflare-r2",
    "R2_ACCOUNT_ID": ACCOUNT,
    "R2_BUCKET": "r2-bucket",
    "R2_PREFIX": "r2-prefix",
    "R2_ACCESS_KEY_ID": "r2-key",
    "R2_SECRET_ACCESS_KEY": "r2-secret",
    "R2_PRESIGN_TTL_SECONDS": 120,
    "R2_MAX_POOL_CONNECTIONS": 7,
    "R2_THREAD_LANE_SIZE": 3,
}
# What an R2 backend must never read: the S3 endpoint, region, credentials, bucket and prefix.
S3_VALUES: dict[str, str | int | bool] = {
    "S3_BUCKET": "s3-bucket",
    "S3_PREFIX": "s3-prefix",
    "S3_REGION": "us-east-1",
    "S3_ENDPOINT_URL": "http://minio:9000",
    "S3_ACCESS_KEY_ID": "s3-key",
    "S3_SECRET_ACCESS_KEY": "s3-secret",
}
# A jurisdiction endpoint stands in for the account id.
ENDPOINT_VALUES: dict[str, str | int | bool] = {
    **R2_VALUES,
    "R2_ACCOUNT_ID": "",
    "R2_ENDPOINT_URL": f"https://{ACCOUNT}.eu.r2.cloudflarestorage.com/",
}
SPELLINGS = ["cloudflare-r2", " CloudFlare-R2 ", "\tCLOUDFLARE-R2\n"]
OUT_OF_BOUNDS = [
    ("R2_PRESIGN_TTL_SECONDS", 0),
    ("R2_PRESIGN_TTL_SECONDS", 604_801),
    ("R2_MAX_POOL_CONNECTIONS", 0),
    ("R2_THREAD_LANE_SIZE", 0),
]
# Settings the backend refuses on construction, as (field, value); each must be named by the error.
REFUSED = [
    *(
        (name, blank)
        for name in ("R2_ACCOUNT_ID", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
        for blank in ("", "   ")
    ),
    *(
        ("R2_ACCOUNT_ID", value)
        for value in ("bad/account", "acct.evil.example", "acct@evil", "acct with space", "acct?x=1")
    ),
    *(("R2_BUCKET", value) for value in ("ab", "UPPER", "has space", "a/b", "-bucket", "bucket-", "b" * 64)),
    *OUT_OF_BOUNDS,
]
UNSAFE_ENDPOINTS = [
    f"http://{ACCOUNT}.eu.r2.cloudflarestorage.com",
    "https://example.com",
    f"https://{HOST}.evil.example",
    f"https://{HOST}@evil.example",
    f"https://{HOST}/some/path",
    f"https://{HOST}/?x=1",
]


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in tuple(os.environ):
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def fresh_facade(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(facade, "_storage_backend", None)
    monkeypatch.setattr(facade, "_storage_lane_open", True)
    yield
    facade.close_storage_lane()


def settings_with(monkeypatch: pytest.MonkeyPatch, **values: str | int | bool) -> Settings:
    for name, value in values.items():
        monkeypatch.setenv(name, str(value))
    # The typed base initializer skips the dotenv files, so no secret is read, and Pyright's synthesized Settings
    # signature omits _env_file.
    settings = Settings.__new__(Settings)
    BaseSettings.__init__(settings, _env_file=None)
    return settings


def use_settings(monkeypatch: pytest.MonkeyPatch, **values: str | int | bool) -> Settings:
    settings = settings_with(monkeypatch, **values)
    monkeypatch.setattr(facade, "get_settings", lambda: settings)
    return settings


def r2_primary(backend: StorageBackend) -> ManagedR2StorageBackend:
    """The metered R2 backend, whether or not the local fallback wraps it."""
    if isinstance(backend, FallbackStorageBackend):
        backend = backend.primary
    assert isinstance(backend, ManagedR2StorageBackend)
    return backend


def assert_refused_then_built(
    monkeypatch: pytest.MonkeyPatch, base: dict[str, str | int | bool], field: str, value: str | int
) -> None:
    """The backend (not the settings) refuses ``value`` for ``field`` with an error naming it and caches nothing."""
    good = settings_with(monkeypatch, **base)
    bad = good.model_copy(update={field: value})
    monkeypatch.setattr(facade, "get_settings", lambda: bad)
    with pytest.raises(ValueError, match=field):
        _ = facade.get_storage_backend()
    assert facade._storage_backend is None

    monkeypatch.setattr(facade, "get_settings", lambda: good)
    _ = r2_primary(facade.get_storage_backend())


async def signed(
    monkeypatch: pytest.MonkeyPatch,
    filename: str | None = None,
    inline: bool = False,
    expires: int | None = None,
    **values: str | int | bool,
) -> ParseResult:
    use_settings(monkeypatch, **{**S3_VALUES, **R2_VALUES, "STORAGE_LOCAL_FALLBACK_ENABLED": False, **values})
    url = await facade.get_storage_backend().presign_download_url("agent-1/report.txt", filename, inline, expires)
    assert url is not None
    return urlparse(url)


@pytest.mark.parametrize(
    ("spelling", "expected"),
    [
        (" S3 ", "s3"),
        ("gCs", "gcs"),
        ("Cloudflare-R2", "cloudflare-r2"),
        (" LOCAL ", "local"),
        ("", "local"),
        ("other", "local"),
    ],
)
def test_storage_settings_resolve_the_provider_before_a_client_is_built(
    monkeypatch: pytest.MonkeyPatch, spelling: str, expected: str
) -> None:
    backend = settings_with(monkeypatch, STORAGE_BACKEND=spelling).STORAGE_BACKEND
    assert isinstance(backend, StorageBackendType)
    assert str(backend) == expected


def test_r2_settings_default_to_blank_credentials_and_the_s3_tuning(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = settings_with(monkeypatch)
    blank = ("R2_ACCOUNT_ID", "R2_ENDPOINT_URL", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")

    assert [getattr(settings, name) for name in blank] == [""] * 5
    assert (
        settings.R2_PREFIX,
        settings.R2_PRESIGN_TTL_SECONDS,
        settings.R2_MAX_POOL_CONNECTIONS,
        settings.R2_THREAD_LANE_SIZE,
    ) == ("agents", 3600, 50, 32)


@pytest.mark.parametrize(("name", "value"), OUT_OF_BOUNDS)
def test_r2_option_outside_its_bound_is_refused(monkeypatch: pytest.MonkeyPatch, name: str, value: int) -> None:
    with pytest.raises(ValidationError, match=name):
        _ = settings_with(monkeypatch, **{name: value})


@pytest.mark.parametrize("ttl", [1, 604_800])
def test_r2_presign_ttl_is_accepted_at_both_bounds(monkeypatch: pytest.MonkeyPatch, ttl: int) -> None:
    settings = settings_with(monkeypatch, R2_PRESIGN_TTL_SECONDS=ttl)

    assert ttl == settings.R2_PRESIGN_TTL_SECONDS


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_r2_counts_as_managed_storage_without_building_a_backend(
    monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    # No bucket, account or key: a build would refuse, so the answer must come from the mode alone.
    _ = use_settings(monkeypatch, STORAGE_BACKEND=spelling)
    monkeypatch.setattr(facade, "_new_remote_backend", lambda _settings: pytest.fail("a backend was built"))

    assert facade.managed_storage_selected() is True


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_r2_backend_is_selected_with_its_own_settings_cached_whatever_the_spelling(
    monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    settings = use_settings(monkeypatch, **{**S3_VALUES, **R2_VALUES, "STORAGE_BACKEND": spelling})

    first = facade.get_storage_backend()
    backend = r2_primary(first)
    settings.STORAGE_BACKEND = StorageBackendType.LOCAL

    assert (
        backend.bucket,
        backend.prefix,
        backend.presign_ttl_seconds,
        backend.max_pool_connections,
        backend.lane.size,
    ) == ("r2-bucket", "r2-prefix", 120, 7, 3)
    assert facade.get_storage_backend() is first


@pytest.mark.parametrize(("pool", "threads", "size"), [(7, 3, 3), (2, 32, 2), (1, 1, 1)])
def test_r2_lane_is_sized_by_the_smaller_of_the_pool_and_the_threads(
    monkeypatch: pytest.MonkeyPatch, pool: int, threads: int, size: int
) -> None:
    use_settings(monkeypatch, **{**R2_VALUES, "R2_MAX_POOL_CONNECTIONS": pool, "R2_THREAD_LANE_SIZE": threads})

    assert r2_primary(facade.get_storage_backend()).lane.size == size


@pytest.mark.parametrize(("mirror", "promote"), [(True, False), (False, True)])
def test_r2_primary_is_wrapped_by_the_local_fallback_that_promotes_only_without_the_mirror(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mirror: bool, promote: bool
) -> None:
    use_settings(monkeypatch, **{**R2_VALUES, "STORAGE_LOCAL_ROOT": str(tmp_path), "WORKSPACE_MIRROR_ENABLED": mirror})

    backend = facade.get_storage_backend()

    assert isinstance(backend, FallbackStorageBackend)
    _ = r2_primary(backend)
    assert isinstance(backend.fallback, LocalStorageBackend)
    assert backend.fallback.root == tmp_path
    assert backend.promote is promote


@pytest.mark.parametrize("fallback", [True, False])
async def test_r2_lane_closes_and_reopens_with_the_shared_storage_lane_lifecycle(
    monkeypatch: pytest.MonkeyPatch, fallback: bool
) -> None:
    use_settings(monkeypatch, **{**R2_VALUES, "STORAGE_LOCAL_FALLBACK_ENABLED": fallback})
    lane = r2_primary(facade.get_storage_backend()).lane
    assert await lane.run(lambda: 7) == 7

    facade.close_storage_lane()
    with pytest.raises(SlotsClosedError):
        _ = await lane.run(lambda: pytest.fail("a closed storage lane ran work"))

    facade.reopen_storage_lane()
    assert await lane.run(lambda: 7) == 7


@pytest.mark.parametrize("fallback", [True, False])
async def test_r2_backend_created_after_shutdown_starts_with_a_closed_lane(
    monkeypatch: pytest.MonkeyPatch, fallback: bool
) -> None:
    use_settings(monkeypatch, **{**R2_VALUES, "STORAGE_LOCAL_FALLBACK_ENABLED": fallback})
    facade.close_storage_lane()

    lane = r2_primary(facade.get_storage_backend()).lane

    with pytest.raises(SlotsClosedError):
        _ = await lane.run(lambda: pytest.fail("a late storage lane ran work"))
    facade.reopen_storage_lane()
    assert await lane.run(lambda: 7) == 7


@pytest.mark.parametrize(("field", "value"), REFUSED)
def test_r2_backend_refuses_a_bad_setting_naming_it_and_caches_nothing(
    monkeypatch: pytest.MonkeyPatch, field: str, value: str | int
) -> None:
    assert_refused_then_built(monkeypatch, R2_VALUES, field, value)


@pytest.mark.parametrize("endpoint", UNSAFE_ENDPOINTS)
def test_an_unsafe_r2_endpoint_url_is_refused_and_not_cached(monkeypatch: pytest.MonkeyPatch, endpoint: str) -> None:
    assert_refused_then_built(monkeypatch, ENDPOINT_VALUES, "R2_ENDPOINT_URL", endpoint)


async def test_r2_presigned_url_names_the_account_host_the_bucket_and_the_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = await signed(monkeypatch)

    assert (url.scheme, url.netloc, url.path) == ("https", HOST, KEY_PATH)


def test_r2_endpoint_cannot_override_a_different_account(monkeypatch: pytest.MonkeyPatch) -> None:
    assert_refused_then_built(monkeypatch, R2_VALUES, "R2_ENDPOINT_URL", "https://another.eu.r2.cloudflarestorage.com")


@pytest.mark.parametrize(
    "endpoint",
    [
        f"https://{ACCOUNT}.eu.r2.cloudflarestorage.com/",
        f"https://{ACCOUNT}.eu.r2.cloudflarestorage.com",
        f"https://{ACCOUNT}.us.r2.cloudflarestorage.com",
        f"https://{ACCOUNT}.fedramp.r2.cloudflarestorage.com/",
    ],
)
async def test_r2_endpoint_url_signs_for_its_jurisdiction_host_when_there_is_no_account(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    url = await signed(monkeypatch, R2_ACCOUNT_ID="", R2_ENDPOINT_URL=endpoint)

    assert (url.scheme, url.netloc, url.path) == ("https", urlparse(endpoint).netloc, KEY_PATH)


async def test_r2_presign_uses_sigv4_with_the_auto_region_and_the_r2_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    query = parse_qs((await signed(monkeypatch)).query)

    assert query["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert re.fullmatch(r"r2-key/\d{8}/auto/s3/aws4_request", query["X-Amz-Credential"][0])


@pytest.mark.parametrize(("requested", "expected"), [(None, "120"), (60, "60")])
async def test_r2_presign_expires_after_the_requested_lifetime_else_the_configured_one(
    monkeypatch: pytest.MonkeyPatch, requested: int | None, expected: str
) -> None:
    query = parse_qs((await signed(monkeypatch, expires=requested)).query)

    assert query["X-Amz-Expires"] == [expected]


@pytest.mark.parametrize(("inline", "kind"), [(False, "attachment"), (True, "inline")])
async def test_r2_presign_sends_the_filename_disposition(
    monkeypatch: pytest.MonkeyPatch, inline: bool, kind: Literal["attachment", "inline"]
) -> None:
    query = parse_qs((await signed(monkeypatch, filename="report.txt", inline=inline)).query)

    assert query["response-content-disposition"] == [f"{kind}; filename=\"report.txt\"; filename*=UTF-8''report.txt"]
