"""The answer for a scanned PDF an agent reads: the text its OCR job published, or what to do while there is none."""

import uuid
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Final

import anyio.to_thread

from app.core.domain.documents import DocumentOcrState, DocumentScope
from app.records.document_ocr_job import (
    OWNER_OUTSTANDING_LIMIT,
    DocumentOcrAdmission,
    DocumentOcrOccupied,
    DocumentOcrOutput,
    DocumentOcrResult,
)
from app.services.document_ocr_jobs import document_ocr_result
from app.services.document_parser import MAX_INPUT_BYTES, DocumentTooLargeError, decode_text_bytes, format_parse_failure
from app.services.document_sidecar import queue_ocr_for_scanned, sidecar_destination, sidecar_rel_options
from app.services.storage_runtime.base import StorageBackend, StorageReadLimitExceededError

from . import document_reading

OCR_STATUS_UNREADABLE: Final = (
    "Document read failed: the OCR status of this scanned PDF could not be read. Try again later."
)
_FAILED: Final = "OCR of this scanned PDF failed, so no text is available. Upload the PDF again to retry."
_SUPERSEDED: Final = (
    "OCR of this scanned PDF was dropped because the file changed while it was queued. Upload the PDF again."
)
_EMPTY: Final = "No text could be recognized in this document."
_NOT_QUEUED: Final = "This PDF has no text layer (scanned) and its background OCR could not be queued. Try again later."


@dataclass(slots=True)
class ScannedPdf:
    """A stored PDF the reader found to hold no text layer, known by the digest and size of the bytes it spooled.

    The OCR text answers only through the job for exactly these bytes, and only once the file that job published
    reads back as the very bytes it recorded: a name beside the PDF, whoever wrote it, is never taken for the output.
    """

    storage: StorageBackend
    storage_key: str
    normalized: str
    filename: str
    content_sha256: str
    content_md5: str
    size_bytes: int
    agent_id: uuid.UUID
    enterprise_tenant: uuid.UUID | None
    _looked_up: tuple[DocumentOcrResult | None] | None = field(default=None, init=False, repr=False)

    @property
    def scope(self) -> DocumentScope:
        return DocumentScope.AGENT if self.enterprise_tenant is None else DocumentScope.ENTERPRISE

    async def ocr_result(self) -> DocumentOcrResult | None:
        """The result of the job for exactly these bytes, once the stored object still holds them; asked once per read.

        A failed lookup or object check raises, and the next call asks again.
        """
        if self._looked_up is None:
            found = await document_ocr_result(
                scope=self.scope,
                agent_id=self.agent_id,
                tenant_id=self.enterprise_tenant,
                storage_key=self.storage_key,
                content_sha256=self.content_sha256,
            )
            self._looked_up = (found if found is None or await self._object_holds_the_bytes() else None,)
        return self._looked_up[0]

    async def _object_holds_the_bytes(self) -> bool:
        """Whether the object at the key holds exactly the bytes of a spool made from independent ranged reads of it.

        An object that changes between two of those reads can be spooled as bytes it never held. Its size and content
        hash normally say what it holds now. A GCS generation or multipart ETag isn't a digest, so for those
        objects verify the actual SHA-256 from a single bounded GET.
        """
        version = await self.storage.get_version_bounded(self.storage_key, MAX_INPUT_BYTES)
        if not version.exists or version.is_dir or version.size != self.size_bytes:
            return False
        if version.content_hash in (self.content_sha256, self.content_md5):
            return True
        if not version.etag:
            return False
        snapshot = await self.storage.read_snapshot_bounded(self.storage_key, self.size_bytes)
        return snapshot.sha256 == self.content_sha256

    async def answer(self, result: DocumentOcrResult | None, max_chars: int) -> str:
        """The reply for this scan given its job's result: the verified output text, or what to do next."""
        if result is None:
            return await self._queue_ocr()
        match result.state:
            case DocumentOcrState.PENDING | DocumentOcrState.RUNNING:
                return self._in_progress()
            case DocumentOcrState.FAILED:
                return _FAILED
            case DocumentOcrState.SUPERSEDED:
                return _SUPERSEDED
            case DocumentOcrState.EMPTY:
                return _EMPTY
            case DocumentOcrState.DONE:
                return await self._answer_done(result, max_chars)

    async def _answer_done(self, result: DocumentOcrResult, max_chars: int) -> str:
        match result.publication:
            case DocumentOcrOutput() as output:
                return await self._output_text(output, max_chars)
            case DocumentOcrOccupied():
                return await self._answer_collision(result.sidecar_keys)
            case None:  # Settled before outputs were recorded: nothing proves where, or whether, its text went.
                return await self._queue_ocr()

    async def _output_text(self, output: DocumentOcrOutput, max_chars: int) -> str:
        """The text of the recorded output, once the bytes read back are exactly those the job wrote.

        The read is bounded by the recorded size, and the identity is checked before the bytes are decoded or
        truncated. An output that is gone is made again; one that changed is reported and never replaced by another name.
        """
        if output.size_bytes > MAX_INPUT_BYTES:
            return format_parse_failure(DocumentTooLargeError("too large", size_bytes=output.size_bytes))
        try:
            raw = await self.storage.read_bytes_bounded(output.key, output.size_bytes)
        except FileNotFoundError:
            return await self._queue_ocr()
        except StorageReadLimitExceededError:
            return self._changed_reply(output)
        if not await anyio.to_thread.run_sync(output.holds, raw):
            return self._changed_reply(output)
        return document_reading._truncate_document_text(decode_text_bytes(raw), max_chars)

    async def _answer_collision(self, candidate_keys: tuple[str, ...]) -> str:
        """Every name the OCR may use held somebody else's file: say so, unless one has been freed since."""
        for key in candidate_keys:
            if not await self.storage.exists(key):
                return await self._queue_ocr()
        names = " and ".join(self._user_path(key) for key in candidate_keys)
        return (
            "OCR of this scanned PDF finished, but its text could not be saved because every file name it may use is "
            f"already taken by another file ({names}); they were left untouched. Rename or delete one of them, then "
            "read this PDF again to run OCR again."
        )

    def _changed_reply(self, output: DocumentOcrOutput) -> str:
        name = self._user_path(output.key)
        return (
            f"OCR of this scanned PDF saved its text as {name}, but that file was changed afterwards, so it is not "
            f"returned as the OCR result. Read {name} directly to use it as it is now, or delete it and read this PDF "
            "again to run OCR again."
        )

    async def _queue_ocr(self) -> str:
        admission = await queue_ocr_for_scanned(
            scope=self.scope,
            agent_id=self.agent_id if self.enterprise_tenant is None else None,
            tenant_id=self.enterprise_tenant,
            storage_key=self.storage_key,
            sidecar_keys=sidecar_rel_options(self.storage_key, self.filename),
            filename=self.filename,
            content_sha256=self.content_sha256,
            size_bytes=self.size_bytes,
        )
        match admission:
            case None:
                return _NOT_QUEUED
            case DocumentOcrAdmission.CAPACITY:
                return self._queue_full()
            case DocumentOcrAdmission.ACTIVE:
                return self._in_progress()
            case DocumentOcrAdmission.ADMITTED:
                return (
                    "This PDF has no text layer (scanned). OCR was started in the background and may take a while. "
                    f"Retry read_document in a few minutes; the text will be saved as {self._destination()}."
                )

    def _in_progress(self) -> str:
        return (
            "OCR of this scanned PDF is in progress in the background and may take a while. "
            f"Retry read_document in a few minutes; the text will be saved as {self._destination()}."
        )

    def _queue_full(self) -> str:
        owner = "this agent" if self.scope == DocumentScope.AGENT else "the company knowledge base"
        return (
            f"This PDF has no text layer (scanned) and its OCR was not started: {owner} already has "
            f"{OWNER_OUTSTANDING_LIMIT} scans waiting. Retry read_document once some of them have finished."
        )

    def _destination(self) -> str:
        return sidecar_destination(sidecar_rel_options(self.normalized, self.filename))

    def _user_path(self, key: str) -> str:
        """The path an agent reads for a storage key beside the PDF: the PDF's own path with that key's file name."""
        return str(PurePosixPath(self.normalized).with_name(PurePosixPath(key).name))
