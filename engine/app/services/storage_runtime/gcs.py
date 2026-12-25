"""Google Cloud Storage through its native JSON API, behind the S3 backends' behavior and the managed byte ledger.

One ``GCSClient`` serves every call: reads retry inside it and a write is never replayed, so the S3 backend's mutation
client and read client are the same object here. An object's generation is its ETag (``VersionId`` stays empty), which makes
a version token a generation: a write or delete that must match one lets the provider compare it (``ifGenerationMatch``)
instead of a read that can go stale before the send. Atomic creation is the S3 backend's own (``IfNoneMatch="*"``, which
the client sends as ``ifGenerationMatch=0``); the legacy S3-compatible GCS endpoint stays refused. The modules that build
the client load on first use, so importing this one needs none of them.
"""

import re
from collections.abc import Mapping
from functools import partial
from typing import TYPE_CHECKING, ClassVar, Final, assert_never, override

from botocore.exceptions import ClientError

from app.services.storage_runtime.base import ConditionalWriteResult, WriteCondition, deleted_result
from app.services.storage_runtime.quota_conditional import Payload, absent_is_creation
from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend
from app.services.storage_runtime.s3 import S3StorageBackend
from app.services.storage_runtime.s3_connection import S3Client
from app.services.storage_runtime.s3_create import written_result
from app.services.storage_runtime.s3_types import client_error_response, mapping_items
from app.services.storage_runtime.upload_source import UploadSource
from app.services.storage_runtime.utils import normalize_storage_key

if TYPE_CHECKING:
    from app.services.storage_runtime.gcs_client import GCSClient

# 3 to 222 characters of lowercase letters, digits, '-', '_' and '.', starting and ending with a letter or digit.
_BUCKET: Final = re.compile(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]")
_DOTTED_QUAD: Final = re.compile(r"[0-9]+(?:\.[0-9]+){3}")


def _checked_bucket(bucket: str) -> str:
    """``bucket`` when Google can name a bucket that way; the error names the setting that holds it."""
    if not bucket.strip():
        raise ValueError("GCS_BUCKET must name a Google Cloud Storage bucket")
    if (
        not _BUCKET.fullmatch(bucket)
        or _DOTTED_QUAD.fullmatch(bucket)
        or any(not label or len(label) > 63 for label in bucket.split("."))
    ):
        raise ValueError(f"GCS_BUCKET is not a valid Google Cloud Storage bucket name: {bucket!r}")
    return bucket


def _matched_generation(condition: WriteCondition | None) -> str | None:
    """The version an overwrite or delete must still find; a create-if-absent keeps its own atomic path."""
    return None if condition is None or condition.require_absent else condition.version_token


def _is_generation(token: str) -> bool:
    """Whether ``token`` can name an object generation; any other token is a version no object holds."""
    from app.services.storage_runtime.gcs_transport import generation

    try:
        _ = generation(token)
    except OSError:
        return False
    return True


def _refused(exc: ClientError) -> bool:
    """The provider answered that no object holds the generation: it changed (412) or is gone (404)."""
    return client_error_response(exc).get("ResponseMetadata", {}).get("HTTPStatusCode") in (404, 412)


class GCSStorageBackend(S3StorageBackend):
    # The client sends a write once: a 409 is the provider's refusal, not an S3 conditional race to replay.
    replays_conflict: ClassVar[bool] = False

    def __init__(
        self,
        *,
        bucket: str,
        prefix: str = "",
        credentials_file: str = "",
        signing_service_account: str = "",
        presign_ttl_seconds: int = 3600,
        max_pool_connections: int = 50,
        thread_lane_size: int = 32,
    ) -> None:
        super().__init__(
            bucket=_checked_bucket(bucket),
            prefix=prefix,
            presign_ttl_seconds=presign_ttl_seconds,
            max_pool_connections=max_pool_connections,
            thread_lane_size=thread_lane_size,
        )
        self.credentials_file: str = credentials_file
        self.signing_service_account: str = signing_service_account
        self._gcs: GCSClient | None = None

    def _gcs_client(self) -> GCSClient:
        """The one client, built on first use."""
        if self._gcs is None:
            from app.services.storage_runtime.gcs_auth import GCSAuth
            from app.services.storage_runtime.gcs_client import GCSClient
            from app.services.storage_runtime.gcs_transport import GCSTransport

            auth = GCSAuth(credentials_file=self.credentials_file, signing_service_account=self.signing_service_account)
            self._gcs = GCSClient(GCSTransport(auth, self.max_pool_connections))
        return self._gcs

    @override
    def _client_or_raise(self) -> S3Client:
        return self._gcs_client()

    @override
    def _read_client_or_raise(self) -> S3Client:
        return self._gcs_client()

    @override
    async def _object_exists(self, key: str) -> bool:
        """Answered by a listing, not a HEAD: the GCS client retries listings but sends ``head_object`` once."""
        object_key = self._object_key(key)
        client = self._read_client_or_raise()
        response = await self.lane.run(
            partial(client.list_objects_v2, Bucket=self.bucket, Prefix=object_key, MaxKeys=1)
        )
        return any(item.get("Key") == object_key for item in mapping_items(response.get("Contents")))

    @override
    def _can_carry(self, etag: str) -> bool:
        return _is_generation(etag)

    async def overwrite_if_generation(self, key: str, payload: Payload, generation: str) -> ConditionalWriteResult:
        """Overwrite ``key`` with one request the provider applies only while the object holds ``generation``.

        A conflict when it refused: the object changed, is gone, or no object can hold such a generation. Every other
        failure raises, and the send is never replayed.
        """
        if not _is_generation(generation):
            return ConditionalWriteResult(ok=False, conflict=True)
        client = self._gcs_client()
        object_key = self._object_key(key)
        content_type = payload.content_type or "application/octet-stream"
        body = payload.body

        def send() -> Mapping[str, object]:
            match body:
                case bytes():
                    return client.put_generation(
                        generation, Bucket=self.bucket, Key=object_key, Body=body, ContentType=content_type
                    )
                case UploadSource():
                    return client.put_generation(
                        generation,
                        Bucket=self.bucket,
                        Key=object_key,
                        Body=body.body(),
                        ContentLength=body.size,
                        ContentType=content_type,
                    )
                case _:
                    assert_never(body)

        try:
            response = await self.lane.run(send)
        except ClientError as exc:
            if _refused(exc):
                return ConditionalWriteResult(ok=False, conflict=True)
            raise
        return written_result(key, len(body) if isinstance(body, bytes) else body.size, response)

    async def delete_if_generation(self, key: str, generation: str) -> bool:
        """Delete ``key`` with one request the provider applies only while the object holds ``generation``.

        ``False`` when it refused: the object changed, was already gone, or no object can hold such a generation.
        Every other failure raises.
        """
        if not _is_generation(generation):
            return False
        client = self._gcs_client()
        try:
            await self.lane.run(partial(client.delete_generation, self.bucket, self._object_key(key), generation))
        except ClientError as exc:
            if _refused(exc):
                return False
            raise
        return True

    @override
    async def write_bytes_if_match(
        self,
        key: str,
        data: bytes,
        *,
        condition: WriteCondition | None = None,
        content_type: str | None = None,
    ) -> ConditionalWriteResult:
        condition = absent_is_creation(condition)
        generation = _matched_generation(condition)
        if generation is None:
            return await super().write_bytes_if_match(key, data, condition=condition, content_type=content_type)
        written = await self.overwrite_if_generation(key, Payload(data, content_type), generation)
        return written if written.ok else await self._changed_since(key)

    @override
    async def write_source_if_match(
        self,
        key: str,
        source: UploadSource,
        *,
        condition: WriteCondition | None = None,
        content_type: str | None = None,
    ) -> ConditionalWriteResult:
        condition = absent_is_creation(condition)
        generation = _matched_generation(condition)
        if generation is None:
            return await super().write_source_if_match(key, source, condition=condition, content_type=content_type)
        written = await self.overwrite_if_generation(key, Payload(source, content_type), generation)
        return written if written.ok else await self._changed_since(key)

    @override
    async def delete_if_match(self, key: str, *, condition: WriteCondition | None = None) -> ConditionalWriteResult:
        condition = absent_is_creation(condition)
        generation = _matched_generation(condition)
        if generation is None:
            return await super().delete_if_match(key, condition=condition)
        if await self.delete_if_generation(key, generation):
            return deleted_result(normalize_storage_key(key))
        return await self._changed_since(key)

    async def _changed_since(self, key: str) -> ConditionalWriteResult:
        """The conflict for a send the provider refused because the version moved on, with the version there now."""
        return ConditionalWriteResult(ok=False, conflict=True, current_version=await self.get_version(key))

    @override
    async def presign_download_url(
        self, key: str, filename: str | None = None, inline: bool = False, expires_in_seconds: int | None = None
    ) -> str | None:
        """The signed URL, or ``None`` when the client cannot sign (it answers with an empty string)."""
        return await super().presign_download_url(key, filename, inline, expires_in_seconds) or None


class ManagedGCSStorageBackend(ManagedS3StorageBackend, GCSStorageBackend):
    """The production GCS backend: every mutation under an agent prefix is charged to the agent's byte ledger first.

    The claim, settlement and tree-delete code is ``ManagedS3StorageBackend``'s; the provider calls, the shared client
    and the generation matches are ``GCSStorageBackend``'s. Being a ``GenerationStore``, it sends a version-matched
    overwrite or delete as one provider-compared request inside the claim, and a refusal for a changed version settles
    the claim as rejected.
    """
