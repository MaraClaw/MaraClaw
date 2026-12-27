"""Copies through a fallback backend: the destination checks the legacy side adds and a legacy-only source's way in."""

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from app.services.storage_runtime.base import (
    ConditionalWriteResult,
    CopyRequest,
    StorageBackend,
    StorageVersion,
    WriteCondition,
    destination_conflict_result,
    kept_result,
)
from app.services.storage_runtime.quota_errors import StorageKeyPendingError
from app.services.storage_runtime.upload_source import open_upload_source


async def copy_batch(
    primary: StorageBackend, legacy: StorageBackend, copies: Sequence[CopyRequest]
) -> dict[str, ConditionalWriteResult]:
    """Copy inside the primary; a source only the legacy side holds is streamed from its materialized file.

    A conditional copy checks the destination on both sides, and the source and destination again once the legacy
    file is materialized. A destination only the legacy side holds is compared there and then guarded as absent
    in the primary. A legacy-only source only creates in the primary unless the request names the primary version
    to replace. A refused destination is never retried as a missing source.
    """
    results: dict[str, ConditionalWriteResult] = {}
    admitted: list[CopyRequest] = []
    for copy in copies:
        verdict = await _admit(primary, legacy, copy)
        if isinstance(verdict, CopyRequest):
            admitted.append(verdict)
        else:
            results[copy.source.key] = verdict
    if not admitted:
        return results
    sent = await primary.copy_batch_if_match(admitted)
    for copy in copies:
        if copy.source.key in results:
            continue
        answer = sent[copy.source.key]
        results[copy.source.key] = await _copy_legacy(primary, legacy, copy) if answer.key_gone else answer
    return results


async def _admit(
    primary: StorageBackend, legacy: StorageBackend, copy: CopyRequest
) -> CopyRequest | ConditionalWriteResult:
    """The request to send the primary, or the refusal when the legacy side contradicts the destination it expects.

    A destination read as absent must be absent on both sides. One read as existing is the primary's object, or a
    legacy-only file: that one is compared with the legacy side here and then only created in the primary, so the
    primary is told the destination must still be absent.
    """
    destination, key = copy.destination_version, copy.destination_key
    if destination is None:
        return copy
    if not destination.exists:
        return destination_conflict_result(key, exists=True) if await legacy.exists(key) else copy
    if await primary.exists(key):
        return copy
    if not await legacy.is_file(key):
        return destination_conflict_result(key, exists=False)
    if (await legacy.get_version(key)).token != destination.token:
        return destination_conflict_result(key, exists=True)
    return replace(copy, destination_version=StorageVersion(key=key, exists=False, is_dir=False))


async def _copy_legacy(primary: StorageBackend, legacy: StorageBackend, copy: CopyRequest) -> ConditionalWriteResult:
    try:
        file = await legacy.materialize(copy.source.key)
    except FileNotFoundError:
        return kept_result(copy.source.key, exists=False)
    if file is None:
        raise RuntimeError(f"Fallback file has no local copy: {copy.source.key}")
    try:
        if copy.destination_version is not None:
            source = await legacy.get_version(copy.source.key)
            if await primary.exists(copy.source.key):
                return kept_result(copy.source.key, exists=True)
            if not source.exists or source.is_dir or source.token != copy.source.token:
                return kept_result(copy.source.key, exists=source.exists)
        admitted = await _admit(primary, legacy, copy)
        if isinstance(admitted, ConditionalWriteResult):
            return admitted
        written = await _publish(primary, admitted, file.path)
    except StorageKeyPendingError as error:
        if error.sent:
            raise
        # Another change holds the destination, which a copy inside the primary answers in the same way.
        return destination_conflict_result(copy.destination_key, exists=True)
    finally:
        file.close()  # an owned temporary copy goes away whatever the primary said
    if written.ok:
        return written
    return ConditionalWriteResult(
        ok=False, conflict=True, current_version=written.current_version, destination_conflict=True
    )


async def _publish(primary: StorageBackend, copy: CopyRequest, path: Path) -> ConditionalWriteResult:
    """Put the file at the destination: only where nothing is, or over the one primary version the request names."""
    destination = copy.destination_version
    if destination is None or not destination.exists:
        return await primary.create_file_if_absent(copy.destination_key, path)
    with open_upload_source(path, with_md5=False) as source:
        return await primary.write_source_if_match(
            copy.destination_key, source, condition=WriteCondition(version_token=destination.token)
        )
