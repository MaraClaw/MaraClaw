from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Final

from app.core.logging import logger
from app.services.document_parser import (
    MAX_INPUT_BYTES,
    DocumentTooLargeError,
    format_parse_failure,
    has_pdf_magic,
    prepare_document_input,
)
from app.services.storage_runtime.base import StorageBackend

from . import document_reading
from .scanned_documents import OCR_STATUS_UNREADABLE, ScannedPdf

# One ranged read per chunk of a stored original; on S3 each is a GET, so about 13 of them for a 50 MiB file.
_STORAGE_READ_CHUNK_BYTES: Final = 4 * 1024 * 1024


def _ranged_reader(storage: StorageBackend, key: str) -> Callable[[int], Awaitable[bytes]]:
    """``read(size)`` over a stored original in ranged reads: never a whole-object read, a hash or a promotion."""
    position = 0
    ended = False

    async def read(size: int) -> bytes:
        nonlocal position, ended
        if ended:
            return b""
        chunk = await storage.read_bytes_bounded(key, size, offset=position)
        position += len(chunk)
        ended = len(chunk) < size
        return chunk

    return read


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
        source = await prepare_document_input(
            _ranged_reader(storage, storage_key), MAX_INPUT_BYTES, chunk_size=_STORAGE_READ_CHUNK_BYTES
        )
    except DocumentTooLargeError as exc:
        return format_parse_failure(exc)
    with source:
        filename = Path(normalized).name or Path(rel_path).name
        is_pdf = has_pdf_magic(source.head)
        # What the closures below hold of the input is its digest and size, never its bytes.
        scan = ScannedPdf(
            storage=storage,
            storage_key=storage_key,
            normalized=normalized,
            filename=filename,
            content_sha256=source.sha256,
            content_md5=source.md5,
            size_bytes=source.size_bytes,
            agent_id=agent_id,
            enterprise_tenant=uuid.UUID(tenant_id) if is_enterprise and tenant_id is not None else None,
        )

        async def on_scanned(limit: int) -> str:
            """The answer for a PDF the parser found scanned: its job's output or state, a new job when it has none."""
            try:
                result = await scan.ocr_result()
            except Exception:
                logger.exception("[DocumentOcr] Could not read the OCR result of a scanned document")
                return OCR_STATUS_UNREADABLE
            return await scan.answer(result, limit)

        async def before_parse(limit: int) -> str | None:
            """The answer for a PDF whose exact bytes an OCR job covers, so no parse slot is taken; None to parse it."""
            if not is_pdf:
                return None
            try:
                result = await scan.ocr_result()
            except Exception:
                logger.exception("[DocumentOcr] Could not confirm the OCR job of a PDF against its object; parsing it")
                return None
            return None if result is None else await scan.answer(result, limit)

        return await document_reading._read_document_from_input_async(
            source, filename, max_chars, on_scanned=on_scanned, before_parse=before_parse
        )
