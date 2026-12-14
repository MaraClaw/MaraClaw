"""Identify an inbound document from its bytes and bound its archive before docling reads it."""

from __future__ import annotations

import zipfile
import zlib
from io import BytesIO
from typing import Final

from app.core.domain.documents import DocumentType
from app.services.document_parser.errors import (
    EncryptedDocumentError,
    MalformedDocumentError,
    ResourceLimitedDocumentError,
    UnsupportedDocumentError,
)

# Zip containers (OOXML, ODF, EPUB) are bounded here on what their central directory declares, so a bomb is refused
# before docling decompresses anything. Docling's own archive limits are set to the same numbers.
MAX_ARCHIVE_MEMBERS: Final = 5_000
MAX_ARCHIVE_MEMBER_BYTES: Final = 64 * 1024 * 1024
MAX_ARCHIVE_EXPANDED_BYTES: Final = 256 * 1024 * 1024

_PDF_MAGIC: Final = b"%PDF-"
_PDF_MAGIC_WINDOW: Final = 1024
_CFB_MAGIC: Final = bytes.fromhex("d0cf11e0a1b11ae1")
_CFB_ENCRYPTED_PACKAGE: Final = "EncryptedPackage".encode("utf-16-le")
_ZIP_ENCRYPTED_FLAG: Final = 0x1
_MAX_PROBE_BYTES: Final = 4 * 1024 * 1024
_EPUB_MIMETYPE: Final = "application/epub+zip"
_ODF_MIMETYPES: Final[dict[str, DocumentType]] = {
    "application/vnd.oasis.opendocument.text": DocumentType.ODT,
    "application/vnd.oasis.opendocument.text-template": DocumentType.ODT,
    "application/vnd.oasis.opendocument.spreadsheet": DocumentType.ODS,
    "application/vnd.oasis.opendocument.spreadsheet-template": DocumentType.ODS,
    "application/vnd.oasis.opendocument.presentation": DocumentType.ODP,
    "application/vnd.oasis.opendocument.presentation-template": DocumentType.ODP,
}
_OOXML_MARKERS: Final[tuple[tuple[bytes, DocumentType], ...]] = (
    (b"wordprocessingml", DocumentType.DOCX),
    (b"presentationml", DocumentType.PPTX),
    (b"spreadsheetml", DocumentType.XLSX),
)


def has_pdf_magic(data: bytes) -> bool:
    """Whether the first 1 KiB of ``data``, all an owned input's ``head`` keeps, carries the PDF marker."""
    return _PDF_MAGIC in data[:_PDF_MAGIC_WINDOW]


def sniff_document(data: bytes) -> DocumentType | None:
    """Return the kind the bytes are, or None when they are no format this parser reads.

    Raises a typed failure for what the bytes already prove: an encrypted container, a legacy binary Office file, or
    an archive past the safety limits. The filename never decides, so a mis-named file still parses.
    """
    if has_pdf_magic(data):
        return DocumentType.PDF
    if data.startswith(_CFB_MAGIC):
        if _CFB_ENCRYPTED_PACKAGE in data:
            raise EncryptedDocumentError("Document is encrypted or password-protected.")
        raise UnsupportedDocumentError("Legacy binary Office documents are not supported.")
    if not zipfile.is_zipfile(BytesIO(data)):
        return None
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            return _sniff_archive(archive)
    except (zipfile.BadZipFile, NotImplementedError, EOFError, zlib.error) as exc:
        raise MalformedDocumentError("Document archive is damaged.") from exc


def _sniff_archive(archive: zipfile.ZipFile) -> DocumentType | None:
    infos = archive.infolist()
    _check_archive_limits(infos)
    if any(info.flag_bits & _ZIP_ENCRYPTED_FLAG for info in infos):
        raise EncryptedDocumentError("Document is encrypted or password-protected.")
    names = {info.filename for info in infos}
    if "mimetype" in names:
        mimetype = _read_probe(archive, "mimetype").decode("ascii", errors="replace").strip()
        if mimetype == _EPUB_MIMETYPE:
            return DocumentType.EPUB
        if (kind := _ODF_MIMETYPES.get(mimetype)) is not None:
            if "META-INF/manifest.xml" in names and b"encryption-data" in _read_probe(archive, "META-INF/manifest.xml"):
                raise EncryptedDocumentError("Document is encrypted or password-protected.")
            return kind
    if "[Content_Types].xml" in names:
        content_types = _read_probe(archive, "[Content_Types].xml")
        for marker, kind in _OOXML_MARKERS:
            if marker in content_types:
                if kind == DocumentType.XLSX and "xl/workbook.bin" in names:
                    raise UnsupportedDocumentError("Binary Excel workbooks are not supported.")
                return kind
    return None


def _check_archive_limits(infos: list[zipfile.ZipInfo]) -> None:
    if len(infos) > MAX_ARCHIVE_MEMBERS:
        raise ResourceLimitedDocumentError("Document archive has too many members.", limit="max_member_count")
    expanded = 0
    for info in infos:
        if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
            raise ResourceLimitedDocumentError("A document archive member is too large.", limit="max_file_bytes")
        expanded += info.file_size
    if expanded > MAX_ARCHIVE_EXPANDED_BYTES:
        raise ResourceLimitedDocumentError("Document archive expands too far.", limit="max_total_bytes")


def _read_probe(archive: zipfile.ZipFile, name: str) -> bytes:
    if archive.getinfo(name).file_size > _MAX_PROBE_BYTES:
        raise MalformedDocumentError(f"Document part {name} is implausibly large.", part=name)
    with archive.open(name) as member:
        return member.read(_MAX_PROBE_BYTES)
