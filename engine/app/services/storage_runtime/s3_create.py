from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import ClassVar, Final, override

from botocore.exceptions import ClientError, ParamValidationError

from app.services.storage_runtime.base import (
    AtomicCreateUnsupportedError,
    ConditionalWriteResult,
    StorageConditionalRaceError,
    StorageVersion,
    WriteCondition,
)
from app.services.storage_runtime.s3_connection import S3Connection, S3PutArguments, response_version_id
from app.services.storage_runtime.s3_types import client_error_response
from app.services.storage_runtime.upload_source import UploadSource, open_upload_source
from app.services.storage_runtime.utils import normalize_storage_key

CONFLICT_ATTEMPTS: Final = 3
"""How many times a conditional write that met a 409 ``ConditionalRequestConflict`` is sent before it gives up."""


def written_result(key: str, size: int, response: Mapping[str, object]) -> ConditionalWriteResult:
    """The version a PUT stored, as its own answer names it; nothing reads the object back."""
    return ConditionalWriteResult(
        ok=True,
        current_version=StorageVersion(
            key=normalize_storage_key(key),
            exists=True,
            is_dir=False,
            size=size,
            etag=str(response.get("ETag") or "").strip('"'),
            version_id=response_version_id(response),
        ),
    )


class S3CreateBackend(S3Connection):
    # A 409 is S3's `ConditionalRequestConflict`: the same request may be sent again. A backend whose write is never
    # replayed (native GCS) sets this to False, and its first 409 reaches the caller as the provider sent it.
    replays_conflict: ClassVar[bool] = True

    @override
    async def create_bytes_if_absent(
        self, key: str, data: bytes, content_type: str | None = None
    ) -> ConditionalWriteResult:
        if self._is_gcs():
            raise AtomicCreateUnsupportedError("GCS S3-compatible endpoint", key)
        client = self._client_or_raise()
        for attempt in range(CONFLICT_ATTEMPTS):
            try:
                response = await self.lane.run(
                    partial(
                        client.put_object,
                        Bucket=self.bucket,
                        Key=self._object_key(key),
                        Body=data,
                        ContentType=content_type or "application/octet-stream",
                        IfNoneMatch="*",
                    )
                )
            except ParamValidationError as exc:
                raise AtomicCreateUnsupportedError("S3 SDK model", key) from exc
            except ClientError as exc:
                result = self._create_failure(exc, key, attempt)
                if result is None:
                    continue
                return result
            return written_result(key, len(data), response)
        raise StorageConditionalRaceError(key, CONFLICT_ATTEMPTS)

    @override
    async def create_file_if_absent(
        self, key: str, path: Path, content_type: str | None = None
    ) -> ConditionalWriteResult:
        """Stream ``path`` as one PutObject; the worker opens, sends and closes the file."""
        if self._is_gcs():
            raise AtomicCreateUnsupportedError("GCS S3-compatible endpoint", key)
        return await self.lane.run(partial(self._put_file, self._sender(key, content_type, absent=True), key, path))

    async def create_from_source(
        self, key: str, source: UploadSource, content_type: str | None
    ) -> ConditionalWriteResult:
        """Stream an already-open source as one PutObject that fails on an occupied key; the caller closes it."""
        if self._is_gcs():
            raise AtomicCreateUnsupportedError("GCS S3-compatible endpoint", key)
        return await self.lane.run(partial(self._put_source, self._sender(key, content_type, absent=True), key, source))

    @override
    async def _put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> ConditionalWriteResult:
        # GCS S3-compatible API requires an explicit Content-Type; without it
        # the V4 signature body-hash is calculated on an empty content-type,
        # but GCS applies a different default - causing SignatureDoesNotMatch.
        resolved_ct = content_type or "application/octet-stream"
        client = self._client_or_raise()
        response = await self.lane.run(
            partial(
                client.put_object,
                Bucket=self.bucket,
                Key=self._object_key(key),
                Body=data,
                ContentType=resolved_ct,
            )
        )
        return written_result(key, len(data), response)

    async def put_source(self, key: str, source: UploadSource, content_type: str | None) -> ConditionalWriteResult:
        """Stream an already-open source as one unconditional PutObject; the caller closes it."""
        return await self.lane.run(
            partial(self._put_source, self._sender(key, content_type, absent=False), key, source)
        )

    @override
    async def write_source_if_match(
        self,
        key: str,
        source: UploadSource,
        *,
        condition: WriteCondition | None = None,
        content_type: str | None = None,
    ) -> ConditionalWriteResult:
        if condition is not None and condition.require_absent:
            return await self.create_from_source(key, source, content_type)
        current = await self.get_version(key)
        if condition is not None and condition.version_token is not None and current.token != condition.version_token:
            return ConditionalWriteResult(ok=False, conflict=True, current_version=current)
        return await self.put_source(key, source, content_type)

    def _sender(
        self, key: str, content_type: str | None, *, absent: bool
    ) -> Callable[[UploadSource], Mapping[str, object]]:
        client = self._client_or_raise()
        object_key = self._object_key(key)

        def send(source: UploadSource) -> Mapping[str, object]:
            arguments: S3PutArguments = {
                "Bucket": self.bucket,
                "Key": object_key,
                "Body": source.body(),
                "ContentLength": source.size,
                "ContentType": content_type or "application/octet-stream",
            }
            if absent:
                arguments["IfNoneMatch"] = "*"
                if source.publication_id is not None:
                    arguments["Metadata"] = {"maraclaw-publication": source.publication_id}
            return client.put_object(**arguments)

        return send

    def _create_failure(self, exc: ClientError, key: str, attempt: int) -> ConditionalWriteResult | None:
        """A 412 is an occupied key and ``None`` retries a 409 (raised as sent if not `replays_conflict`); all else propagates."""
        response = client_error_response(exc)
        code = response.get("Error", {}).get("Code", "")
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        match status, code:
            case (412, _) | (_, "PreconditionFailed" | "412"):
                return ConditionalWriteResult(ok=False, conflict=True)
            case (409, _) | (_, "ConditionalRequestConflict"):
                if not self.replays_conflict:
                    raise exc
                if attempt == CONFLICT_ATTEMPTS - 1:
                    raise StorageConditionalRaceError(key, CONFLICT_ATTEMPTS) from exc
                return None
            case (_, "NotImplemented" | "UnsupportedOperation" | "InvalidRequest" | "InvalidArgument"):
                raise AtomicCreateUnsupportedError("S3 endpoint", key) from exc
            case _:
                raise exc

    def _put_source(
        self, send: Callable[[UploadSource], Mapping[str, object]], key: str, source: UploadSource
    ) -> ConditionalWriteResult:
        """Send ``source`` from the lane worker, rewinding for each 409 retry; the caller keeps ownership and closes it."""
        for attempt in range(CONFLICT_ATTEMPTS):
            try:
                response = send(source)
            except ParamValidationError as exc:
                raise AtomicCreateUnsupportedError("S3 SDK model", key) from exc
            except ClientError as exc:
                result = self._create_failure(exc, key, attempt)
                if result is None:
                    continue
                return result
            return written_result(key, source.size, response)
        raise StorageConditionalRaceError(key, CONFLICT_ATTEMPTS)

    def _put_file(
        self, send: Callable[[UploadSource], Mapping[str, object]], key: str, path: Path
    ) -> ConditionalWriteResult:
        with open_upload_source(path, with_md5=False) as source:
            return self._put_source(send, key, source)
