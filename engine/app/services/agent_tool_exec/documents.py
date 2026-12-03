from __future__ import annotations

import multiprocessing as mp
import uuid
from pathlib import Path

from app.core.domain.documents import DocumentOcrState, DocumentScope
from app.core.logging import logger
from app.services.document_ocr_jobs import document_ocr_state
from app.services.document_parser import MAX_INPUT_BYTES, DocumentTooLargeError, decode_text_bytes, format_parse_failure
from app.services.document_sidecar import queue_ocr_for_scanned, sidecar_destination, sidecar_rel_options
from app.services.storage_runtime.base import StorageBackend, StorageReadLimitExceededError

from . import document_reading


def _read_document_worker(
    out_queue: mp.Queue[tuple[str, str]],
    ws_str: str,
    rel_path: str,
    max_chars: int,
    tenant_id: str | None,
) -> None:
    try:
        out_queue.put(
            (
                "ok",
                document_reading._read_document_sync(Path(ws_str), rel_path, max_chars=max_chars, tenant_id=tenant_id),
            )
        )
    except BaseException as exc:
        out_queue.put(("error", f"Document read failed: {str(exc)[:200]}"))


def _read_document_with_timeout(ws: Path, rel_path: str, max_chars: int = 8000, tenant_id: str | None = None) -> str:
    """Parse in the shared isolated document parser runtime (timeout/bounds live there)."""
    return document_reading._read_document_sync(ws, rel_path, max_chars=max_chars, tenant_id=tenant_id)


async def _read_document(ws: Path, rel_path: str, max_chars: int = 8000, tenant_id: str | None = None) -> str:
    """Read content from office documents (PDF, DOCX, XLSX, PPTX)."""
    return await document_reading._read_document_async(ws, rel_path, max_chars, tenant_id)


async def _scanned_document_text(
    storage: StorageBackend,
    *,
    storage_key: str,
    normalized: str,
    data: bytes,
    filename: str,
    agent_id: uuid.UUID,
    enterprise_tenant: uuid.UUID | None,
    max_chars: int,
) -> str:
    """Answer for a scanned PDF: its OCR sidecar, else where its OCR job stands (queueing one when there is none)."""
    for key in sidecar_rel_options(storage_key, filename):
        if not await storage.is_file(key):
            continue
        try:
            raw = await storage.read_bytes_bounded(key, MAX_INPUT_BYTES)
        except StorageReadLimitExceededError as exc:
            return format_parse_failure(DocumentTooLargeError("too large", size_bytes=exc.size_bytes))
        text = decode_text_bytes(raw)
        if text.strip():
            return document_reading._truncate_document_text(text, max_chars)

    try:
        state = await document_ocr_state(storage_key)
    except Exception:
        logger.exception("[DocumentOcr] Could not read the OCR state of a scanned document")
        return "Document read failed: the OCR status of this scanned PDF could not be read. Try again later."
    destination = sidecar_destination(sidecar_rel_options(normalized, filename))
    if state in (DocumentOcrState.PENDING, DocumentOcrState.RUNNING):
        return (
            "OCR of this scanned PDF is in progress in the background and may take a while. "
            f"Retry read_document in a few minutes; the text will be saved as {destination}."
        )
    if state == DocumentOcrState.FAILED:
        return "OCR of this scanned PDF failed, so no text is available. Upload the PDF again to retry."
    if state == DocumentOcrState.SUPERSEDED:
        return "OCR of this scanned PDF was dropped because the file changed while it was queued. Upload the PDF again."
    if state == DocumentOcrState.EMPTY:
        return "No text could be recognized in this document."

    queued = await queue_ocr_for_scanned(
        scope=DocumentScope.AGENT if enterprise_tenant is None else DocumentScope.ENTERPRISE,
        agent_id=agent_id if enterprise_tenant is None else None,
        tenant_id=enterprise_tenant,
        storage_key=storage_key,
        sidecar_keys=sidecar_rel_options(storage_key, filename),
        filename=filename,
        content=data,
    )
    if not queued:
        return "This PDF has no text layer (scanned) and its background OCR could not be queued. Try again later."
    return (
        "This PDF has no text layer (scanned). OCR was started in the background and may take a while. "
        f"Retry read_document in a few minutes; the text will be saved as {destination}."
    )


async def _read_document_from_storage(
    agent_id: uuid.UUID,
    rel_path: str,
    max_chars: int = 8000,
    tenant_id: str | None = None,
) -> str:
    from app.services import agent_tools
    from app.services.storage import get_storage_backend

    storage_key, normalized, is_enterprise = agent_tools._tool_storage_key(agent_id, rel_path, tenant_id)
    if is_enterprise and tenant_id in (None, ""):
        return f"File not found: {rel_path}"

    storage = get_storage_backend()
    if await storage.is_dir(storage_key):
        return f"Path is a directory, not a document: {rel_path}"
    if not await storage.is_file(storage_key):
        return f"File not found: {rel_path}"

    try:
        data = await storage.read_bytes_bounded(storage_key, MAX_INPUT_BYTES)
    except StorageReadLimitExceededError as exc:
        return format_parse_failure(DocumentTooLargeError("too large", size_bytes=exc.size_bytes))
    filename = Path(normalized).name or Path(rel_path).name

    async def on_scanned(limit: int) -> str:
        return await _scanned_document_text(
            storage,
            storage_key=storage_key,
            normalized=normalized,
            data=data,
            filename=filename,
            agent_id=agent_id,
            enterprise_tenant=uuid.UUID(tenant_id) if is_enterprise and tenant_id is not None else None,
            max_chars=limit,
        )

    return await document_reading._read_document_from_bytes_async(data, filename, max_chars, on_scanned=on_scanned)
