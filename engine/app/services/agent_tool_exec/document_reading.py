from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from app.services.document_parser import (
    MAX_INPUT_BYTES,
    DocumentParseError,
    DocumentTooLargeError,
    ScannedDocumentError,
    convert_document_isolated,
    convert_document_isolated_async,
    decode_text_bytes,
    format_parse_failure,
    is_plain_text_document,
    needs_extraction,
    unsupported_read_document_message,
)

_READ_DOCUMENT_MAX_CHARS = 20000
_EMPTY_DOCUMENT = "(Document is empty or uses unsupported formatting)"


def _truncate_document_text(content: str, max_chars: int) -> str:
    if len(content) <= max_chars:
        return content
    return content[:max_chars] + f"\n\n...[truncated, {len(content)} chars total]"


def _local_document_text(data: bytes, filename: str, max_chars: int) -> str | None:
    if len(data) > MAX_INPUT_BYTES:
        return format_parse_failure(DocumentTooLargeError("too large", size_bytes=len(data)))

    suffix = Path(filename).suffix.lower()
    if is_plain_text_document(filename) or suffix in {".txt", ".md", ".json", ".csv", ".log"}:
        return _truncate_document_text(decode_text_bytes(data), max_chars)

    if not needs_extraction(filename):
        return unsupported_read_document_message(suffix or filename)
    return None


def _read_document_from_bytes(data: bytes, filename: str, max_chars: int = 8000) -> str:
    """Parse already-loaded document bytes. Shared by disk and storage readers."""
    max_chars = min(max(int(max_chars), 1), _READ_DOCUMENT_MAX_CHARS)
    local = _local_document_text(data, filename, max_chars)
    if local is not None:
        return local
    try:
        content = convert_document_isolated(data, filename, max_output_chars=max_chars)
    except DocumentParseError as exc:
        return format_parse_failure(exc)
    except OSError as exc:
        return f"Document read failed: {str(exc)[:200]}"

    if not content.strip():
        return _EMPTY_DOCUMENT
    return content


async def _read_document_from_bytes_async(
    data: bytes,
    filename: str,
    max_chars: int = 8000,
    *,
    on_scanned: Callable[[int], Awaitable[str]] | None = None,
) -> str:
    """Parse already-loaded bytes; ``on_scanned`` answers for a scanned PDF, given the clamped ``max_chars``."""
    max_chars = min(max(int(max_chars), 1), _READ_DOCUMENT_MAX_CHARS)
    local = _local_document_text(data, filename, max_chars)
    if local is not None:
        return local
    try:
        content = await convert_document_isolated_async(data, filename, max_output_chars=max_chars)
    except ScannedDocumentError as exc:
        return await on_scanned(max_chars) if on_scanned is not None else format_parse_failure(exc)
    except DocumentParseError as exc:
        return format_parse_failure(exc)
    except OSError as exc:
        return f"Document read failed: {str(exc)[:200]}"
    return content if content.strip() else _EMPTY_DOCUMENT


def _load_document(ws: Path, rel_path: str, tenant_id: str | None) -> tuple[bytes, str] | str:
    from app.services import agent_tools

    try:
        file_path = agent_tools._resolve_tool_source_path(ws, rel_path, tenant_id=tenant_id)
    except ValueError as exc:
        return str(exc)

    if not file_path.exists():
        return f"File not found: {rel_path}"
    if file_path.is_dir():
        return f"Path is a directory, not a document: {rel_path}"

    try:
        file_size = file_path.stat().st_size
    except OSError:
        file_size = 0
    if file_size > MAX_INPUT_BYTES:
        return format_parse_failure(DocumentTooLargeError("too large", size_bytes=file_size))

    try:
        data = file_path.read_bytes()
    except OSError as exc:
        return f"Document read failed: {str(exc)[:200]}"
    return data, file_path.name


def _read_document_sync(ws: Path, rel_path: str, max_chars: int = 8000, tenant_id: str | None = None) -> str:
    """Synchronous document extraction. Must run outside the uvicorn event loop."""
    loaded = _load_document(ws, rel_path, tenant_id)
    if isinstance(loaded, str):
        return loaded
    data, filename = loaded
    return _read_document_from_bytes(data, filename, max_chars)


async def _read_document_async(ws: Path, rel_path: str, max_chars: int = 8000, tenant_id: str | None = None) -> str:
    loaded = await asyncio.to_thread(_load_document, ws, rel_path, tenant_id)
    if isinstance(loaded, str):
        return loaded
    data, filename = loaded
    return await _read_document_from_bytes_async(data, filename, max_chars)
