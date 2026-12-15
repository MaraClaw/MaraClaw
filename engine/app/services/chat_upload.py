"""Publish a staged attachment once and recover its original workspace path."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import HTTPException

from app.dao import chat_upload_dao as uploads
from app.services.document_parser import OwnedDocumentInput
from app.services.openclaw_update_exclusion import guest_write_section
from app.services.storage import guess_content_type, normalize_storage_key
from app.services.storage_runtime.base import (
    StorageBackend,
    StorageReadChangedError,
    StorageReadLimitExceededError,
    StorageVersion,
    WriteCondition,
)
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.gcs import GCSStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.quota_errors import StorageFileTooLargeError, StorageQuotaExceededError
from app.services.storage_runtime.s3 import S3StorageBackend


@dataclass(frozen=True, slots=True)
class Attachment:
    agent_id: UUID
    filename: str
    source: OwnedDocumentInput

    def key(self, name: str) -> str:
        return normalize_storage_key(f"{self.agent_id}/workspace/uploads/{name}")


def _publication_store(storage: StorageBackend) -> StorageBackend:
    # The fallback participates in filename occupancy, but an upload always
    # writes to the primary. Read-through promotion must not recreate a deletion.
    return storage.primary if isinstance(storage, FallbackStorageBackend) else storage


@dataclass(frozen=True, slots=True)
class StoredAttachment:
    filename: str
    storage: StorageBackend
    file: Attachment
    version: str | None
    token: UUID | None = None
    extracted: str | None = None
    publication_id: str | None = None

    @property
    def path(self) -> str:
        return f"workspace/uploads/{self.filename}"

    async def check_current(self) -> None:
        """Parsing can outlive a concurrent edit or deletion."""
        try:
            current = await _publication_store(self.storage).get_version_bounded(
                self.file.key(self.filename), self.file.source.size_bytes
            )
        except (FileNotFoundError, IsADirectoryError, StorageReadChangedError, StorageReadLimitExceededError) as exc:
            raise uploads.UploadConflictError("The upload changed during extraction; check the workspace") from exc
        if not current.exists or current.is_dir or not self._matches(current):
            raise uploads.UploadConflictError("The upload changed during extraction; check the workspace")

    def _matches(self, current: StorageVersion) -> bool:
        if self.version is not None and self.version != current.token:
            return False
        # Native GCS identifies an individual write by its generation. A digest
        # or S3 ETag alone cannot distinguish two writers of identical bytes.
        if isinstance(_publication_store(self.storage), GCSStorageBackend):
            return self.version is not None
        return self.publication_id is not None and self.publication_id == current.publication_id

    async def verified(self) -> StoredAttachment:
        try:
            snapshot = await _publication_store(self.storage).read_snapshot_bounded(
                self.file.key(self.filename), self.file.source.size_bytes
            )
        except (FileNotFoundError, IsADirectoryError, StorageReadChangedError, StorageReadLimitExceededError) as exc:
            raise uploads.UploadConflictError("The original upload is missing or changed; check the workspace") from exc
        if snapshot.sha256 != self.file.source.sha256 or not self._matches(snapshot.version):
            raise uploads.UploadConflictError("Cannot verify the original upload; check the workspace")
        return replace(self, version=snapshot.version.token)


async def _create(storage: StorageBackend, file: Attachment, token: UUID | None) -> StoredAttachment:
    suffix = Path(file.filename.lstrip(".")).suffix
    stem = file.filename.removesuffix(suffix)
    primary = _publication_store(storage)
    with await file.source.upload_source() as original:
        for counter in range(100):
            source = original
            name = file.filename if counter == 0 else f"{stem}_{counter}{suffix}"
            key = file.key(name)
            if token is not None:
                # Never reserve a pre-existing file (even one with identical
                # bytes) as a potential interrupted publication of ours.
                if await storage.exists(key):
                    continue
                if isinstance(primary, LocalStorageBackend):
                    source = replace(original, record_local_create=partial(uploads.reserve, token, name))
                elif isinstance(primary, S3StorageBackend) and not isinstance(primary, GCSStorageBackend):
                    source = replace(original, publication_id=uuid4().hex)
                await uploads.reserve(token, name, source.publication_id)
            try:
                result = await storage.write_source_if_match(
                    key, source, condition=WriteCondition(require_absent=True), content_type=guess_content_type(name)
                )
            except StorageQuotaExceededError, StorageFileTooLargeError:
                if token is not None:
                    await uploads.reserve(token, None)
                raise
            if result.ok:
                if token is None:
                    return StoredAttachment(name, storage, file, None)
                version = result.current_version
                if version is None:
                    raise uploads.UploadConflictError("Storage did not confirm a version; check the workspace")
                await uploads.published(token, version.token)
                return StoredAttachment(
                    name,
                    storage,
                    file,
                    version.token,
                    token,
                    publication_id=source.publication_id or version.publication_id,
                )
            if not result.conflict:
                raise HTTPException(status_code=503, detail="Storage did not accept the upload")
            if token is not None:
                await uploads.reserve(token, None)
    raise uploads.UploadConflictError("Too many attachments share this filename; rename the file")


@asynccontextmanager
async def store(
    storage: StorageBackend, file: Attachment, identity: uploads.UploadIdentity | None
) -> AsyncGenerator[StoredAttachment]:
    """A lost claim can recover only the already reserved file, never another suffix.

    Neither the guest lock nor a connection spans extraction. On failure, release
    only the lease: the candidate and any confirmed version remain durable.
    """
    token: UUID | None = None
    try:
        claim = await uploads.claim(identity, file.filename, file.source.sha256) if identity is not None else None
        if isinstance(claim, uploads.UploadReceipt):
            yield await StoredAttachment(
                claim.candidate,
                storage,
                file,
                claim.version,
                extracted=claim.extracted,
                publication_id=claim.publication_id,
            ).verified()
            return
        token = claim.token if claim is not None else None
        async with guest_write_section(file.agent_id):
            if claim is not None and claim.candidate is not None:
                stored = await StoredAttachment(
                    claim.candidate, storage, file, claim.version, token, publication_id=claim.publication_id
                ).verified()
                if claim.version is None and stored.version is not None:
                    await uploads.published(claim.token, stored.version)
            else:
                stored = await _create(storage, file, token)
        yield stored
        token = None  # completion already released the claim
    except uploads.UploadConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        if token is not None:
            await uploads.release(token)
