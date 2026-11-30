"""Normalize docling Markdown and map its typed failures for inbound callers."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from io import BytesIO
from pathlib import Path
from typing import Final

from app.config import get_settings
from app.core.domain.documents import DocumentType
from app.core.json_types import is_any_list
from app.core.logging import logger
from app.schemas.content_response_files import PreviewDocumentType
from app.services.document_parser.docling_adapter import (
    PDF_MAX_PAGES,
    ParseOptions,
    convert_to_markdown,
    ocr_to_markdown,
)
from app.services.document_parser.errors import (
    DocumentParseError,
    DocumentParseUnavailableError,
    DocumentTooLargeError,
    EncryptedDocumentError,
    MalformedDocumentError,
    MissingDocumentPartError,
    ResourceLimitedDocumentError,
    ScannedDocumentError,
    UnsupportedDocumentError,
)
from app.services.document_parser.sniff import sniff_document

# Ordinary text stays local; CSV is never sent through docling.
TEXT_EXTENSIONS: Final[set[str]] = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".json",
    ".xml",
    ".yaml",
    ".yml",
    ".py",
    ".js",
    ".ts",
    ".html",
    ".htm",
    ".css",
    ".sql",
    ".sh",
    ".log",
    ".ini",
    ".cfg",
    ".conf",
    ".env",
    ".toml",
}

# Legacy binary formats (.doc .ppt .xls .rtf ...) are not read: docling has no backend for them.
_DOCUMENT_SUFFIXES: Final[dict[str, DocumentType]] = {
    ".docx": DocumentType.DOCX,
    ".docm": DocumentType.DOCX,
    ".pptx": DocumentType.PPTX,
    ".pptm": DocumentType.PPTX,
    ".ppsx": DocumentType.PPTX,
    ".ppsm": DocumentType.PPTX,
    ".xlsx": DocumentType.XLSX,
    ".xlsm": DocumentType.XLSX,
    ".odt": DocumentType.ODT,
    ".ods": DocumentType.ODS,
    ".odp": DocumentType.ODP,
    ".epub": DocumentType.EPUB,
    ".pdf": DocumentType.PDF,
}
OFFICE_EXTENSIONS: Final = frozenset(_DOCUMENT_SUFFIXES)
# The files-preview viewer each document type opens in.
_PREVIEW_KINDS: Final[dict[DocumentType, PreviewDocumentType]] = {
    DocumentType.PDF: DocumentType.PDF,
    DocumentType.XLSX: DocumentType.XLSX,
    DocumentType.DOCX: DocumentType.DOCX,
    DocumentType.ODT: DocumentType.DOCX,
    DocumentType.ODS: DocumentType.DOCX,
    DocumentType.EPUB: DocumentType.DOCX,
    DocumentType.PPTX: DocumentType.PPTX,
    DocumentType.ODP: DocumentType.PPTX,
}

_READ_DOCUMENT_SUPPORTED = "PDF, DOCX, XLSX, PPTX, TXT, MD, CSV"
_BLANK_LINE_RE = re.compile(r"\n{3,}")
MAX_INPUT_BYTES: Final = 50 * 1024 * 1024
MAX_OUTPUT_CHARS: Final = 2_000_000
PREVIEW_MAX_CHARS: Final = 8_000
IMAGE_UPLOAD_MAX_BYTES: Final = 10 * 1024 * 1024
IMAGE_EXTENSIONS: Final[set[str]] = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
# Wall-clock budget of a parse child. The ALB idle timeout is 60 s, so a request never waits longer than this.
TIMEOUT_SECONDS: Final = 45
# Docling stops reading PDF pages this long before the child is killed, so it can return the pages it finished.
_DOCUMENT_TIMEOUT_MARGIN_SECONDS: Final = 15.0


def document_type(filename: str) -> DocumentType | None:
    """Return the document type an office suffix names, or None for any other filename."""
    return _DOCUMENT_SUFFIXES.get(Path(filename).suffix.lower())


def needs_extraction(filename: str) -> bool:
    """Return True when the filename is an inbound office document."""
    return Path(filename).suffix.lower() in OFFICE_EXTENSIONS


def is_plain_text_document(filename: str) -> bool:
    """Return True when callers should decode the file as local text."""
    return Path(filename).suffix.lower() in TEXT_EXTENSIONS


def decode_text_bytes(content: bytes) -> str:
    """Decode ordinary text without sending it through docling.

    Strict UTF-8 first, then strict GBK. Only if both fail do we replace
    invalid UTF-8 bytes. Never reinterpret a mostly-UTF-8 buffer as GBK.
    """
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return content.decode("gbk")
    except UnicodeDecodeError:
        return content.decode("utf-8", errors="replace")


async def read_bytes_limited(
    read_chunk: Callable[..., Awaitable[bytes]],
    max_bytes: int = MAX_INPUT_BYTES,
    *,
    chunk_size: int = 1024 * 1024,
) -> bytes:
    """Read an upload/stream with a hard byte ceiling.

    Raises ``DocumentTooLargeError`` before the next chunk would exceed
    ``max_bytes``. Accepts both ``read(n)`` and argument-free ``read()``
    callables (test fakes).
    """
    try:
        first = await read_chunk(chunk_size)
    except TypeError:
        data = await read_chunk()
        if len(data) > max_bytes:
            raise DocumentTooLargeError(
                f"Document is too large to read safely ({len(data) / 1024 / 1024:.1f} MB).",
                size_bytes=len(data),
            ) from None
        return data
    chunks = [first]
    total = len(first)
    if total > max_bytes:
        raise DocumentTooLargeError(
            f"Document is too large to read safely ({total / 1024 / 1024:.1f} MB).",
            size_bytes=total,
        )
    while True:
        chunk = await read_chunk(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise DocumentTooLargeError(
                f"Document is too large to read safely ({total / 1024 / 1024:.1f} MB).",
                size_bytes=total,
            )
        chunks.append(chunk)
    return b"".join(chunks)


def preview_kind(filename: str) -> PreviewDocumentType | None:
    """Return the files-preview kind for an office suffix, or None."""
    doc_type = document_type(filename)
    return None if doc_type is None else _PREVIEW_KINDS[doc_type]


def extract_xlsx_sheets(data: bytes) -> list[dict[str, object]]:
    """Structured XLSX preview grid (title + row values). In-process helper."""
    from openpyxl import load_workbook

    wb = load_workbook(BytesIO(data), read_only=True, data_only=True)
    try:
        sheets: list[dict[str, object]] = []
        for ws in wb.worksheets[:5]:
            rows: list[list[str]] = []
            for row in ws.iter_rows(max_row=120, max_col=30, values_only=True):
                values = ["" if cell is None else str(cell) for cell in row]
                while values and not str(values[-1] or "").strip():
                    _ = values.pop()
                if any(value.strip() for value in values):
                    rows.append(values)
            sheets.append({"title": ws.title, "rows": rows})
        return sheets
    finally:
        wb.close()


def sheets_preview_text(sheets: list[dict[str, object]], max_chars: int | None = None) -> str:
    """Compact text view of an openpyxl sheets payload for preview JSON."""
    lines: list[str] = []
    for sheet in sheets:
        title = sheet.get("title")
        if isinstance(title, str) and title:
            lines.append(f"# {title}")
        rows = sheet.get("rows")
        if not is_any_list(rows):
            continue
        lines.extend(" | ".join("" if cell is None else str(cell) for cell in row) for row in rows if is_any_list(row))
    return _bound_output("\n".join(lines), max_chars or PREVIEW_MAX_CHARS)


def normalize_markdown(text: str) -> str:
    """Collapse docling Markdown into a stable UTF-8 string for every caller."""
    if not text:
        return ""
    cleaned = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in cleaned.split("\n")]
    collapsed = _BLANK_LINE_RE.sub("\n\n", "\n".join(lines))
    return collapsed.strip()


def format_parse_failure(exc: BaseException) -> str:
    """Stable caller-facing message for a typed parse failure."""
    if isinstance(exc, DocumentTooLargeError):
        return (
            f"Document is too large to read safely ({exc.size_bytes / 1024 / 1024:.1f} MB). "
            "Please split or convert it to a smaller text/Markdown excerpt first."
        )
    if isinstance(exc, EncryptedDocumentError):
        return "Document is encrypted or password-protected."
    if isinstance(exc, ResourceLimitedDocumentError):
        limit = f" ({exc.limit})" if exc.limit not in (None, "") else ""
        return f"Document exceeded a parser safety limit{limit}."
    if isinstance(exc, MissingDocumentPartError):
        part = f" ({exc.part})" if exc.part not in (None, "") else ""
        return f"Document is missing a required part{part}."
    if isinstance(exc, MalformedDocumentError):
        return "Document is malformed and could not be converted."
    if isinstance(exc, DocumentParseUnavailableError):
        return f"Document parsing is unavailable on this server: {exc}"
    if isinstance(exc, ScannedDocumentError):
        return "This PDF has no text layer (scanned or image-only); its text is read by background OCR."
    if isinstance(exc, UnsupportedDocumentError):
        return f"Unsupported file format. Supported: {_READ_DOCUMENT_SUPPORTED}"
    if isinstance(exc, DocumentParseError):
        return f"Document read failed: {str(exc)[:200]}"
    return f"Document read failed: {str(exc)[:200]}"


def unsupported_read_document_message(extension: str) -> str:
    return f"Unsupported file format: {extension}. Supported: {_READ_DOCUMENT_SUPPORTED}"


def parse_options(kill_budget_seconds: float = TIMEOUT_SECONDS, *, max_pages: int = PDF_MAX_PAGES) -> ParseOptions:
    """Docling limits for a run whose child is killed after ``kill_budget_seconds``."""
    settings = get_settings()
    return ParseOptions(
        cpus=settings.DOCUMENT_PARSER_CPUS,
        artifacts_path=settings.DOCLING_ARTIFACTS_PATH,
        document_timeout_seconds=max(kill_budget_seconds - _DOCUMENT_TIMEOUT_MARGIN_SECONDS, kill_budget_seconds / 2),
        max_pages=max_pages,
        max_file_bytes=MAX_INPUT_BYTES,
        plain_text_pdf_min_pages=settings.DOCUMENT_PARSER_PLAIN_TEXT_PDF_MIN_PAGES,
    )


def convert_document(
    data: bytes,
    filename: str,
    *,
    max_output_chars: int | None = None,
    options: ParseOptions | None = None,
) -> str:
    """Convert office-document bytes to normalized Markdown.

    Raises a typed ``DocumentParseError`` subclass. Does not spawn a process. The bytes decide the format; the
    filename only tells a damaged document from a file that is no document at all.
    """
    if len(data) > MAX_INPUT_BYTES:
        raise DocumentTooLargeError(
            f"Document is too large to read safely ({len(data) / 1024 / 1024:.1f} MB).",
            size_bytes=len(data),
        )
    kind = sniff_document(data)
    if kind is None:
        if Path(filename).suffix.lower() in OFFICE_EXTENSIONS:
            raise MalformedDocumentError("Document is not a valid file of its type.")
        raise UnsupportedDocumentError("Unsupported file format.")
    markdown = normalize_markdown(convert_to_markdown(data, kind, options or parse_options()))
    return _bound_output(markdown, max_output_chars)


def ocr_document(data: bytes, *, options: ParseOptions, max_output_chars: int | None = None) -> str:
    """Read a scanned PDF with OCR into normalized Markdown. Takes minutes; only the OCR child calls it."""
    markdown = normalize_markdown(ocr_to_markdown(data, options))
    return _bound_output(markdown, max_output_chars)


def convert_document_path(path: Path, *, max_output_chars: int | None = None) -> str:
    """Convert a local office document path to normalized Markdown."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise DocumentParseError(f"Could not read document: {exc}") from exc
    return convert_document(data, path.name, max_output_chars=max_output_chars)


def extract_document_text(data: bytes, filename: str) -> str | None:
    """Best-effort inbound extract. Returns None when conversion is impossible."""
    if not needs_extraction(filename):
        return None
    try:
        markdown = convert_document(data, filename)
    except DocumentParseError as exc:
        logger.error(f"[DocumentParser] Failed to extract from {filename}: {exc}")
        return None
    return markdown or None


def save_extracted_markdown(save_path: Path, data: bytes, filename: str) -> Path | None:
    """Write a same-stem UTF-8 Markdown sidecar next to the original file."""
    text = extract_document_text(data, filename)
    if text in (None, ""):
        return None
    md_path = save_path.parent / f"{save_path.stem}.md"
    _ = md_path.write_text(text, encoding="utf-8")
    logger.info(f"[DocumentParser] Extracted {len(text)} chars from {filename} -> {md_path.name}")
    return md_path


def reconstruct_parse_error(
    type_name: str,
    message: str,
    *,
    part: str | None = None,
    limit: str | None = None,
    size_bytes: int | None = None,
) -> DocumentParseError:
    """Rebuild a typed failure from an isolated worker payload."""
    if type_name == EncryptedDocumentError.__name__:
        return EncryptedDocumentError(message)
    if type_name == MalformedDocumentError.__name__:
        return MalformedDocumentError(message, part=part)
    if type_name == MissingDocumentPartError.__name__:
        return MissingDocumentPartError(message, part=part)
    if type_name == ResourceLimitedDocumentError.__name__:
        return ResourceLimitedDocumentError(message, limit=limit)
    if type_name == UnsupportedDocumentError.__name__:
        return UnsupportedDocumentError(message)
    if type_name == ScannedDocumentError.__name__:
        return ScannedDocumentError(message)
    if type_name == DocumentTooLargeError.__name__:
        return DocumentTooLargeError(message, size_bytes=size_bytes or 0)
    if type_name == DocumentParseUnavailableError.__name__:
        return DocumentParseUnavailableError(message)
    if type_name == "DocumentParseTimeoutError":
        from app.services.document_parser.errors import DocumentParseTimeoutError

        return DocumentParseTimeoutError(message)
    return DocumentParseError(message)


def _bound_output(markdown: str, max_output_chars: int | None) -> str:
    limit = MAX_OUTPUT_CHARS if max_output_chars is None else max(1, int(max_output_chars))
    if len(markdown) <= limit:
        return markdown
    return markdown[:limit] + f"\n\n...[truncated, {len(markdown)} chars total]"
