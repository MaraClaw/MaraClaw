from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from app.services.document_parser import (
    DocumentParseError,
    OwnedDocumentInput,
    ScannedDocumentError,
    convert_document_input_async,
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


def _is_text_document(filename: str) -> bool:
    return is_plain_text_document(filename) or Path(filename).suffix.lower() in {".txt", ".md", ".json", ".csv", ".log"}


def _unsupported_document_text(filename: str) -> str | None:
    """The reply for a file the parser does not read; None for an office document it does."""
    if needs_extraction(filename):
        return None
    suffix = Path(filename).suffix.lower()
    return unsupported_read_document_message(suffix or filename)


async def _read_document_from_input_async(
    source: OwnedDocumentInput,
    filename: str,
    max_chars: int = 8000,
    *,
    on_scanned: Callable[[int], Awaitable[str]],
    before_parse: Callable[[int], Awaitable[str | None]],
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
    if (known := await before_parse(max_chars)) is not None:
        return known
    try:
        content = await convert_document_input_async(source, filename, max_output_chars=max_chars)
    except ScannedDocumentError:
        return await on_scanned(max_chars)
    except DocumentParseError as exc:
        return format_parse_failure(exc)
    except OSError as exc:
        return f"Document read failed: {str(exc)[:200]}"
    return content if content.strip() else _EMPTY_DOCUMENT
