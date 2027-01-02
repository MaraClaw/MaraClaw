"""Server-side copies: the source guard and the destination condition both ride in the ``CopyObject`` request."""

from collections.abc import Sequence
from functools import partial
from typing import override

from botocore.exceptions import BotoCoreError, ClientError, ParamValidationError

from app.core.logging import logger
from app.services.storage_runtime.base import (
    AtomicCreateUnsupportedError,
    ConditionalWriteResult,
    CopyRequest,
    StorageConditionalRaceError,
    destination_conflict_result,
    kept_result,
)
from app.services.storage_runtime.s3_batch import copied_result, copy_conflict, quoted_etag
from app.services.storage_runtime.s3_connection import S3CopyArguments
from app.services.storage_runtime.s3_create import CONFLICT_ATTEMPTS, S3CreateBackend


class S3CopyBackend(S3CreateBackend):
    @override
    async def copy_batch_if_match(self, copies: Sequence[CopyRequest]) -> dict[str, ConditionalWriteResult]:
        """A server-side ``CopyObject`` per file, sent only while the source still has its listed ETag; no body is read.

        A destination version rides in the same request (``IfNoneMatch: *`` for an absent destination, ``IfMatch`` with
        the listed ETag for an existing one), so the provider compares it as it publishes. Every request is checked
        first: a destination condition this endpoint cannot enforce raises before the first copy is sent.
        """
        for copy in copies:
            self.ensure_copy_supported(copy)
        return {copy.source.key: await self.copy_if_match(copy) for copy in copies}

    def ensure_copy_supported(self, copy: CopyRequest) -> None:
        """Refuse, before anything is sent, a destination condition the provider cannot be held to."""
        destination = copy.destination_version
        if destination is None:
            return
        if self._is_gcs():
            raise AtomicCreateUnsupportedError("GCS S3-compatible endpoint", copy.destination_key)
        if destination.exists and not destination.etag:
            raise AtomicCreateUnsupportedError("a destination version without an ETag", copy.destination_key)

    def refusal_without_sending(self, copy: CopyRequest) -> ConditionalWriteResult | None:
        """The answer for a copy no object here can satisfy, given without a request; None for any other.

        A version whose ETag this provider could never have issued (none at all, or a local file's SHA-256 on GCS)
        names no object here: such a source is gone, and such an existing destination is not as the request expects.
        """
        if not self._can_carry(copy.source.etag):
            return kept_result(copy.source.key, exists=False)
        destination = copy.destination_version
        if destination is not None and destination.exists and not self._can_carry(destination.etag):
            return destination_conflict_result(copy.destination_key, exists=True)
        return None

    async def copy_if_match(self, copy: CopyRequest) -> ConditionalWriteResult:
        """Copy one object on the provider.

        A source that changed or is gone, or a destination that is not as the request expects, is a conflict that
        wrote nothing, and a version no object here can have is one without a request; a 409 is sent again up to
        ``CONFLICT_ATTEMPTS`` times; every other failure raises.
        """
        self.ensure_copy_supported(copy)
        if (refusal := self.refusal_without_sending(copy)) is not None:
            return refusal
        client = self._client_or_raise()
        arguments = self._copy_arguments(copy)
        for attempt in range(CONFLICT_ATTEMPTS):
            try:
                response = await self.lane.run(partial(client.copy_object, **arguments))
            except ParamValidationError as exc:
                if copy.destination_version is None:
                    raise
                raise AtomicCreateUnsupportedError("S3 SDK model", copy.destination_key) from exc
            except ClientError as exc:
                refused = await self._refusal(exc, copy, attempt)
                if refused is not None:
                    return refused
                continue
            return copied_result(copy.destination_key, copy.source.size, response)
        raise StorageConditionalRaceError(copy.destination_key, CONFLICT_ATTEMPTS)

    def _copy_arguments(self, copy: CopyRequest) -> S3CopyArguments:
        arguments: S3CopyArguments = {
            "Bucket": self.bucket,
            "Key": self._object_key(copy.destination_key),
            "CopySource": {"Bucket": self.bucket, "Key": self._object_key(copy.source.key)},
            "CopySourceIfMatch": quoted_etag(copy.source.etag),
        }
        destination = copy.destination_version
        if destination is not None and destination.exists:
            arguments["IfMatch"] = quoted_etag(destination.etag)
        elif destination is not None:
            arguments["IfNoneMatch"] = "*"
        return arguments

    async def _refusal(self, exc: ClientError, copy: CopyRequest, attempt: int) -> ConditionalWriteResult | None:
        """The answer for a copy the provider refused, None to send it again; any other failure raises."""
        conflict = copy_conflict(exc, copy.source.key)
        if copy.destination_version is None:
            if conflict is None:
                raise exc
            return conflict
        if conflict is None:
            return self._create_failure(exc, copy.destination_key, attempt)
        return await self._guard_that_refused(copy, conflict)

    async def _guard_that_refused(self, copy: CopyRequest, refusal: ConditionalWriteResult) -> ConditionalWriteResult:
        """A refused copy with a destination condition does not say which guard failed: the source settles it.

        The source still as listed means the destination was not as expected (``refusal`` knows whether anything was
        there); a source that changed or is gone is reported as such. The refusal is definitive whatever this read
        says, so a failed read leaves it unclassified instead of turning it into an unknown outcome.
        """
        try:
            source = await self.get_version(copy.source.key)
        except (BotoCoreError, ClientError) as exc:
            owner = copy.source.key.partition("/")[0]
            logger.warning(
                f"[storage] a refused copy of a file of {owner} could not be classified: {type(exc).__name__}"
            )
            return ConditionalWriteResult(ok=False, conflict=True)
        if source.exists and source.etag == copy.source.etag:
            occupied = refusal.current_version is not None and refusal.current_version.exists
            return destination_conflict_result(copy.destination_key, exists=occupied)
        return kept_result(copy.source.key, exists=source.exists)
