from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from app.services.document_parser import (
    MAX_INPUT_BYTES,
    DocumentParseError,
    DocumentTooLargeError,
    OwnedDocumentInput,
    ScannedDocumentError,
    convert_document_input_async,
    convert_document_isolated,
    decode_text_bytes,
    format_parse_failure,
    is_plain_text_document,
    needs_extraction,
    prepare_document_input_from_path,
    unsupported_read_document_message,
)

_READ_DOCUMENT_MAX_CHARS = 20000
_EMPTY_DOCUMENT = "(Document is empty or uses unsupported formatting)"


def _truncate_document_text(content: str, max_chars: int) -> str:
    if len(content) <= max_chars:
        return content
    return content[:max_chars] + f"\n\n...[truncated, {len(content)} chars total]"


def _is_text_document(filename: str) -> bool:
    return is_plain_text_document(filename) or Path(filename).suffix.lower() in {".txt", ".md", ".json", ".csv", ".log"}


def _unsupported_document_text(filename: str) -> str | None:
    """The reply for a file the parser does not read; None for an office document it does."""
    if needs_extraction(filename):
        return None
    suffix = Path(filename).suffix.lower()
    return unsupported_read_document_message(suffix or filename)


def _local_document_text(data: bytes, filename: str, max_chars: int) -> str | None:
    if len(data) > MAX_INPUT_BYTES:
        return format_parse_failure(DocumentTooLargeError("too large", size_bytes=len(data)))

    if _is_text_document(filename):
        return _truncate_document_text(decode_text_bytes(data), max_chars)
    return _unsupported_document_text(filename)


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


async def _read_document_from_input_async(
    source: OwnedDocumentInput,
    filename: str,
    max_chars: int = 8000,
    *,
    on_scanned: Callable[[int], Awaitable[str]] | None = None,
    before_parse: Callable[[int], Awaitable[str | None]] | None = None,
) -> str:
    """Parse a spooled document, which the parser takes over.

    ``on_scanned`` answers for a scanned PDF, given the clamped ``max_chars``. ``before_parse`` is asked the same
    before any parser call and answers for a document it already knows, or returns None to have it parsed.
    """
    max_chars = min(max(int(max_chars), 1), _READ_DOCUMENT_MAX_CHARS)
    if _is_text_document(filename):
        return _truncate_document_text(decode_text_bytes(await source.read_bytes()), max_chars)
    if (unsupported := _unsupported_document_text(filename)) is not None:
        return unsupported
    if before_parse is not None and (known := await before_parse(max_chars)) is not None:
        return known
    try:
        content = await convert_document_input_async(source, filename, max_output_chars=max_chars)
    except ScannedDocumentError as exc:
        return await on_scanned(max_chars) if on_scanned is not None else format_parse_failure(exc)
    except DocumentParseError as exc:
        return format_parse_failure(exc)
    except OSError as exc:
        return f"Document read failed: {str(exc)[:200]}"
    return content if content.strip() else _EMPTY_DOCUMENT


def _locate_document(ws: Path, rel_path: str, tenant_id: str | None) -> Path | str:
    """The file a read names, or the reply that says why it cannot be read."""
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
    return file_path


def _load_document(ws: Path, rel_path: str, tenant_id: str | None) -> tuple[bytes, str] | str:
    located = _locate_document(ws, rel_path, tenant_id)
    if isinstance(located, str):
        return located
    try:
        data = located.read_bytes()
    except OSError as exc:
        return f"Document read failed: {str(exc)[:200]}"
    return data, located.name


def _read_document_sync(ws: Path, rel_path: str, max_chars: int = 8000, tenant_id: str | None = None) -> str:
    """Synchronous document extraction. Must run outside the uvicorn event loop."""
    loaded = _load_document(ws, rel_path, tenant_id)
    if isinstance(loaded, str):
        return loaded
    data, filename = loaded
    return _read_document_from_bytes(data, filename, max_chars)


async def _read_document_async(ws: Path, rel_path: str, max_chars: int = 8000, tenant_id: str | None = None) -> str:
    located = await asyncio.to_thread(_locate_document, ws, rel_path, tenant_id)
    if isinstance(located, str):
        return located
    try:
        source = await prepare_document_input_from_path(located)
    except DocumentParseError as exc:
        return format_parse_failure(exc)
    except OSError as exc:
        return f"Document read failed: {str(exc)[:200]}"
    with source:
        return await _read_document_from_input_async(source, located.name, max_chars)
