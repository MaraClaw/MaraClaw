"""Cloudflare R2 through its S3-compatible API, behind the S3 backends' behavior and the managed byte ledger.

An account has one origin, ``https://<account>[.<jurisdiction>].r2.cloudflarestorage.com``, which takes SigV4 requests
in the region ``auto`` with path-style addressing. Where R2 differs from S3 it is settled here: the SDK's optional
checksums are off, the version id a PUT names is dropped so that a file has one version whichever call reports it, a 409
on a write is never sent again (it may be a bucket lock), no per-key ``DeleteObjects`` ETag check is relied on (R2
documents none), and a ``CopyObject`` destination guard travels as Cloudflare's
``cf-copy-destination-if-match`` or ``cf-copy-destination-if-none-match``, because a standard ``If-Match`` or
``If-None-Match`` guards nothing there. Every setting is checked on construction, and an error names its setting, never
the value, which may be a credential.
"""

import re
from collections.abc import Callable, Mapping
from typing import ClassVar, Final, Protocol, TypedDict, TypeIs, override

from botocore.config import Config

from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend
from app.services.storage_runtime.s3 import S3StorageBackend
from app.services.storage_runtime.s3_connection import S3Client

_LABEL: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# The account origin and nothing else: no other host, port, credentials, path, query or fragment.
_ENDPOINT: Final = re.compile(rf"https://{_LABEL.pattern}(?:\.(?:eu|us|fedramp))?\.r2\.cloudflarestorage\.com/?")
# 3 to 63 lowercase letters, digits and hyphens, neither first nor last a hyphen.
_BUCKET: Final = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
# The SDK's default puts a checksum on every request and checks every response; this asks for one only where required.
_CHECKSUMS_WHEN_REQUIRED: Final = Config(
    request_checksum_calculation="when_required", response_checksum_validation="when_required"
)
_DESTINATION_GUARDS: Final = {
    "If-Match": "cf-copy-destination-if-match",
    "If-None-Match": "cf-copy-destination-if-none-match",
}


class _CopyCall(TypedDict):
    """The part of botocore's request dict that the hook changes."""

    headers: dict[str, str]


class _Events(Protocol):
    def register(self, event_name: str, handler: Callable[..., None], /) -> None: ...


class _Meta(Protocol):
    events: _Events


class _EventedClient(Protocol):
    meta: _Meta


def _has_events(client: object) -> TypeIs[_EventedClient]:
    return hasattr(client, "meta")


def _is_config(value: object) -> TypeIs[Config]:
    return isinstance(value, Config)


def _guard_destination_on_cloudflare(*, params: _CopyCall, **_: object) -> None:
    """Rename CopyObject's destination guards to the names R2 reads; botocore signs the request after this runs."""
    headers = params["headers"]
    for standard, cloudflare in _DESTINATION_GUARDS.items():
        if standard in headers:
            headers[cloudflare] = headers.pop(standard)


def _drop_version_id(*, parsed: dict[str, object], **_call: object) -> None:
    """Remove the version id R2 names when it stores an object: it keeps no versions, and no HEAD reports that id."""
    _ = parsed.pop("VersionId", None)


def _check(setting: str, holds: bool, rule: str) -> None:
    if not holds:
        raise ValueError(f"{setting} {rule}")


def _account_origin(account_id: str, endpoint_url: str) -> str:
    """The origin ``endpoint_url`` gives, else the one ``account_id`` names; set together they name one account."""
    label = "must be one DNS label of lowercase letters, digits and hyphens"
    _check("R2_ACCOUNT_ID", not account_id or _LABEL.fullmatch(account_id) is not None, label)
    if not endpoint_url:
        _check("R2_ACCOUNT_ID", bool(account_id), "or R2_ENDPOINT_URL must name the Cloudflare account")
        return f"https://{account_id}.r2.cloudflarestorage.com"
    _check("R2_ENDPOINT_URL", _ENDPOINT.fullmatch(endpoint_url) is not None, "must be the account's R2 https origin")
    named = endpoint_url.removeprefix("https://").partition(".")[0]
    _check("R2_ENDPOINT_URL", not account_id or named == account_id, "names another account than R2_ACCOUNT_ID")
    return endpoint_url.removesuffix("/")


class R2StorageBackend(S3StorageBackend):
    # A 409 on a write may be a bucket lock, not S3's `ConditionalRequestConflict`: sending it again would not help.
    replays_conflict: ClassVar[bool] = False
    # R2 documents no per-key ETag check for `DeleteObjects`, so none is relied on.
    supports_delete_etags: ClassVar[bool] = False
    # A signed URL already names the account host; it takes no MinIO-style path prefix.
    rewrite_presigned_endpoint: ClassVar[bool] = False

    def __init__(
        self,
        *,
        bucket: str,
        account_id: str = "",
        endpoint_url: str = "",
        access_key_id: str,
        secret_access_key: str,
        prefix: str = "",
        presign_ttl_seconds: int = 3600,
        max_pool_connections: int = 50,
        thread_lane_size: int = 32,
    ) -> None:
        bucket_rule = "must be 3 to 63 lowercase letters, digits or hyphens, with no hyphen at either end"
        _check("R2_BUCKET", _BUCKET.fullmatch(bucket) is not None, bucket_rule)
        _check("R2_ACCESS_KEY_ID", bool(access_key_id.strip()), "must not be blank")
        _check("R2_SECRET_ACCESS_KEY", bool(secret_access_key.strip()), "must not be blank")
        _check("R2_PRESIGN_TTL_SECONDS", 1 <= presign_ttl_seconds <= 604_800, "must be from 1 to 604800 (seven days)")
        _check("R2_MAX_POOL_CONNECTIONS", max_pool_connections >= 1, "must be at least 1")
        _check("R2_THREAD_LANE_SIZE", thread_lane_size >= 1, "must be at least 1")
        super().__init__(
            bucket=bucket,
            prefix=prefix,
            region="auto",
            endpoint_url=_account_origin(account_id, endpoint_url),
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            presign_ttl_seconds=presign_ttl_seconds,
            max_pool_connections=max_pool_connections,
            thread_lane_size=thread_lane_size,
        )

    @override
    def _endpoint_config(self, retries: Mapping[str, int | str] | None = None) -> Config:
        merged = super()._endpoint_config(retries).merge(_CHECKSUMS_WHEN_REQUIRED)
        if not _is_config(merged):
            raise RuntimeError("botocore Config.merge did not return a Config")
        return merged

    @override
    def _new_client(self, config: Config) -> S3Client:
        client = super()._new_client(config)
        if not _has_events(client):
            raise RuntimeError("boto3 S3 client has no botocore event hooks")
        client.meta.events.register("before-call.s3.CopyObject", _guard_destination_on_cloudflare)
        client.meta.events.register("after-call.s3", _drop_version_id)
        return client


class ManagedR2StorageBackend(ManagedS3StorageBackend, R2StorageBackend):
    """The production R2 backend: every mutation under an agent prefix is charged to the agent's byte ledger first.

    The claim, settlement and tree-delete code is ``ManagedS3StorageBackend``'s; the account endpoint, the checksum
    settings and the copy guards are ``R2StorageBackend``'s.
    """
