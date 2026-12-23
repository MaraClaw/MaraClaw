from __future__ import annotations

import asyncio
import importlib.metadata
import io
import json
import logging
import multiprocessing as mp
import os
import resource
import socket
import subprocess
import sys
import tomllib
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import pytest

from app.config import get_settings
from app.core.domain.documents import DocumentType
from app.core.logging import configure_logging
from app.services import document_parser
from app.services.document_parser import (
    MAX_INPUT_BYTES,
    OFFICE_EXTENSIONS,
    DocumentParseUnavailableError,
    EncryptedDocumentError,
    MalformedDocumentError,
    ResourceLimitedDocumentError,
    ScannedDocumentError,
    UnsupportedDocumentError,
    convert_document,
    convert_document_isolated,
    decode_text_bytes,
    extract_document_text,
    format_parse_failure,
    is_plain_text_document,
    needs_extraction,
    normalize_markdown,
    ocr_document_isolated_async,
    preview_kind,
    save_extracted_markdown,
)
from app.services.document_parser.blank_pages import BLANK_PAGE_STDDEV, page_contrasts, select_ocr_pages
from app.services.document_parser.child_workers import WorkerRequest, _write_worker_error
from app.services.document_parser.docling_adapter import _OCR_TIME_NOTE, _OCR_UNREAD_NOTE, _finish_ocr, _ocr_markdown
from app.services.document_parser.errors import DocumentParseError, DocumentParseTimeoutError, DocumentTooLargeError
from app.services.document_parser.runtime import (
    _CONVERT_PERMITS,
    _OCR_PERMITS,
    _error_from_payload,
    convert_worker,
)
from app.services.document_parser.service import TIMEOUT_SECONDS, ocr_document, parse_options
from scripts import fetch_docling_models, verify_docling

if TYPE_CHECKING:
    from docling.datamodel.document import ConversionResult

ENGINE = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "documents"
# A compound-file header: what a legacy .doc / .xls (or an encrypted OOXML package) starts with.
LEGACY_OFFICE = bytes.fromhex("d0cf11e0a1b11ae1") + b"\0" * 504


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture
def docling_weights(monkeypatch: pytest.MonkeyPatch) -> None:
    """The model weights a PDF parse and the OCR need. Missing weights fail the test; they never skip it."""
    configured = os.environ.get("DOCLING_ARTIFACTS_PATH", "")
    weights = Path(configured)
    assert configured, "DOCLING_ARTIFACTS_PATH must point at the docling model weights"
    assert weights.is_dir(), "DOCLING_ARTIFACTS_PATH is not a directory"
    monkeypatch.setattr(get_settings(), "DOCLING_ARTIFACTS_PATH", configured)


def _table_rows(markdown: str) -> list[list[str]]:
    """The cells of every Markdown pipe-table row, without the separator row."""
    rows = [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in markdown.splitlines()
        if line.startswith("|")
    ]
    return [row for row in rows if not all(set(cell) <= {"-", ":"} for cell in row)]


def _text_pdf(pages: list[str]) -> bytes:
    """A small text PDF with one line per page."""
    font_id = 3 + 2 * len(pages)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{' '.join(f'{3 + 2 * i} 0 R' for i in range(len(pages)))}] /Count {len(pages)} >>".encode(),
    ]
    for index, text in enumerate(pages):
        stream = f"BT /F1 24 Tf 72 700 Td ({text}) Tj ET".encode()
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {4 + 2 * index} 0 R "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    document = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(document))
        document += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    table = len(document)
    document += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    document += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    document += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{table}\n%%EOF\n".encode()
    return bytes(document)


def _odt(text: str) -> bytes:
    manifest = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.3">'
        '<manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.text"/>'
        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
        "</manifest:manifest>"
    )
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" office:version="1.3">'
        f"<office:body><office:text><text:p>{text}</text:p></office:text></office:body></office:document-content>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(zipfile.ZipInfo("mimetype"), "application/vnd.oasis.opendocument.text")
        archive.writestr("META-INF/manifest.xml", manifest)
        archive.writestr("content.xml", content)
    return buffer.getvalue()


def _epub(text: str) -> bytes:
    container = (
        '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    package = (
        '<?xml version="1.0" encoding="UTF-8"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
        'unique-identifier="id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">x'
        "</dc:identifier><dc:title>T</dc:title><dc:language>en</dc:language></metadata><manifest>"
        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/>'
        "</spine></package>"
    )
    page = (
        '<?xml version="1.0" encoding="UTF-8"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head>'
        f"<body><p>{text}</p></body></html>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip")
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("content.opf", package)
        archive.writestr("c1.xhtml", page)
    return buffer.getvalue()


def test_needs_extraction_covers_office_but_not_local_text() -> None:
    assert needs_extraction("report.docx")
    assert needs_extraction("deck.pptx")
    assert needs_extraction("sheet.xlsx")
    assert needs_extraction("notes.pdf")
    assert needs_extraction("notes.odt")
    assert needs_extraction("book.epub")
    assert not needs_extraction("notes.csv")
    assert not needs_extraction("readme.md")
    assert is_plain_text_document("notes.csv")
    assert decode_text_bytes(b"hello") == "hello"


def test_legacy_binary_formats_are_neither_extracted_nor_previewed() -> None:
    legacy = {".doc", ".dot", ".ppt", ".pot", ".pps", ".xls", ".xlsb", ".rtf"}
    assert OFFICE_EXTENSIONS.isdisjoint(legacy)
    for extension in legacy:
        assert not needs_extraction(f"legacy{extension}")
        assert preview_kind(f"legacy{extension}") is None


def test_preview_kind_when_supported_suffix_then_matches_its_viewer() -> None:
    assert preview_kind("notes.odt") == DocumentType.DOCX
    assert preview_kind("sheet.ods") == DocumentType.DOCX
    assert preview_kind("book.epub") == DocumentType.DOCX
    assert preview_kind("report.docm") == DocumentType.DOCX
    assert preview_kind("sheet.xlsm") == DocumentType.XLSX
    assert preview_kind("deck.ppsx") == DocumentType.PPTX
    assert preview_kind("deck.odp") == DocumentType.PPTX
    assert preview_kind("notes.pdf") == DocumentType.PDF


def test_decode_text_bytes_when_utf8_with_invalid_byte_then_keeps_cjk() -> None:
    payload = "Quarterly Report 你好 Ada".encode() + b"\xff"
    text = decode_text_bytes(payload)
    assert "你好" in text
    assert "浣犲ソ" not in text


def test_decode_text_bytes_when_gbk_then_decodes() -> None:
    assert decode_text_bytes("你好".encode("gbk")) == "你好"


def test_decode_text_bytes_when_cp1252_then_does_not_gbk_reinterpret() -> None:
    text = decode_text_bytes(b"Hello \x93world\x94")
    assert text.startswith("Hello ")
    assert "搘orld" not in text


def test_normalize_markdown_collapses_blank_lines_and_nulls() -> None:
    assert normalize_markdown("a\r\n\r\n\r\n\x00b  \n\n") == "a\n\nb"


@pytest.mark.parametrize(
    ("name", "needle"),
    [
        ("supported.docx", "Quarterly Report"),
        ("supported.pptx", "Hello from PPTX"),
        ("supported.xlsx", "Revenue"),
    ],
)
def test_convert_document_when_supported_then_returns_normalized_markdown(name: str, needle: str) -> None:
    markdown = convert_document(_fixture(name), name)
    assert needle in markdown
    assert "\x00" not in markdown
    assert "<!-- image -->" not in markdown


@pytest.mark.usefixtures("docling_weights")
def test_convert_document_when_text_pdf_then_returns_its_text() -> None:
    markdown = convert_document(_fixture("supported.pdf"), "supported.pdf")
    assert "Hello from PDF" in markdown
    assert "\x00" not in markdown


def test_convert_document_when_odt_then_returns_its_text() -> None:
    assert "Hello ODT body" in convert_document(_odt("Hello ODT body"), "notes.odt")


def test_convert_document_when_epub_then_returns_its_text() -> None:
    assert "Hello EPUB body" in convert_document(_epub("Hello EPUB body"), "book.epub")


@pytest.mark.parametrize(
    ("name", "as_name", "needle"),
    [
        ("supported.docx", "renamed.doc", "Quarterly Report"),
        ("supported.docx", "renamed.pdf", "Quarterly Report"),
        ("supported.xlsx", "renamed.docx", "Revenue"),
    ],
)
def test_convert_document_when_misnamed_then_bytes_decide_the_format(name: str, as_name: str, needle: str) -> None:
    assert needle in convert_document(_fixture(name), as_name)


@pytest.mark.usefixtures("docling_weights")
def test_convert_document_when_pdf_is_misnamed_then_parses_as_pdf() -> None:
    assert "Hello from PDF" in convert_document(_fixture("supported.pdf"), "renamed.docx")


@pytest.mark.usefixtures("docling_weights")
def test_convert_document_when_pdf_has_a_table_and_a_picture_then_rebuilds_the_rows_and_reads_the_picture() -> None:
    markdown = convert_document(_fixture("table_image.pdf"), "table_image.pdf")
    assert _table_rows(markdown) == [
        ["Item", "Qty", "Price"],
        ["Widget", "4", "12.50"],
        ["Gadget", "10", "3.75"],
        ["Gizmo", "1", "99.00"],
    ]
    assert "RECEIPT 7305" in markdown
    assert "Paid: 42 EUR by Grace Hopper" in markdown


@pytest.mark.usefixtures("docling_weights")
def test_convert_document_when_pdf_is_only_an_image_then_ocr_reads_it_in_the_parse() -> None:
    markdown = convert_document(_fixture("scanned_text.pdf"), "scanned_text.pdf")
    assert "INVOICE 4821" in markdown
    assert "Total due: 150 USD" in markdown


@pytest.mark.usefixtures("docling_weights")
def test_convert_document_when_over_page_cap_then_reads_the_first_pages_and_says_so() -> None:
    pdf = _text_pdf(["Page one", "Page two"])
    assert "Page two" in convert_document(pdf, "two.pdf")
    markdown = convert_document(pdf, "two.pdf", options=replace(parse_options(), max_pages=1))
    assert "Page one" in markdown
    assert "Page two" not in markdown
    assert markdown.endswith("]")


def test_convert_document_when_malformed_then_raises_typed_error() -> None:
    with pytest.raises(MalformedDocumentError) as exc:
        convert_document(_fixture("malformed.docx"), "malformed.docx")
    assert "malformed" in format_parse_failure(exc.value)


def test_convert_document_when_office_name_is_not_a_document_then_raises_malformed() -> None:
    with pytest.raises(MalformedDocumentError):
        convert_document(b"garbage", "bad.docx")


@pytest.mark.parametrize("name", ["encrypted.odt", "encrypted.pdf", "encrypted.docx"])
def test_convert_document_when_encrypted_then_raises_typed_error(name: str) -> None:
    with pytest.raises(EncryptedDocumentError):
        convert_document(_fixture(name), name)
    assert format_parse_failure(EncryptedDocumentError("document is encrypted")) == (
        "Document is encrypted or password-protected."
    )


def test_convert_document_when_resource_limited_then_raises_typed_error() -> None:
    with pytest.raises(ResourceLimitedDocumentError) as exc:
        convert_document(_fixture("resource_limited.ods"), "resource_limited.ods")
    assert exc.value.limit == "max_repeated_cells"
    assert "safety limit" in format_parse_failure(exc.value)


def test_convert_document_when_resource_limited_and_only_errors_are_logged_then_still_refuses() -> None:
    docling_logger = logging.getLogger("docling.backend.opendocument_backend")
    configure_logging(level="ERROR")
    try:
        level = docling_logger.level
        with pytest.raises(ResourceLimitedDocumentError) as exc:
            convert_document(_fixture("resource_limited.ods"), "resource_limited.ods")
        assert docling_logger.level == level
    finally:
        configure_logging()
    assert exc.value.limit == "max_repeated_cells"


def test_convert_document_when_archive_declares_too_many_members_then_raises_resource_limited() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "wordprocessingml")
        for index in range(5_001):
            archive.writestr(f"part{index}", b"")
    with pytest.raises(ResourceLimitedDocumentError) as exc:
        convert_document(buffer.getvalue(), "many.docx")
    assert exc.value.limit == "max_member_count"


@pytest.mark.usefixtures("docling_weights")
def test_convert_document_when_pdf_is_a_blank_scan_then_raises_scanned_not_unsupported() -> None:
    with pytest.raises(ScannedDocumentError) as exc:
        convert_document(_fixture("scanned.pdf"), "scanned.pdf")
    assert not isinstance(exc.value, UnsupportedDocumentError)
    assert format_parse_failure(exc.value) != format_parse_failure(UnsupportedDocumentError("x"))


@pytest.mark.parametrize("name", ["legacy.doc", "legacy.xls", "sheet.csv", "notes.rtf"])
def test_convert_document_when_legacy_or_text_format_then_raises_unsupported(name: str) -> None:
    data = b"a,b\n1,2\n" if name.endswith(".csv") else LEGACY_OFFICE
    with pytest.raises(UnsupportedDocumentError):
        convert_document(data, name)


@pytest.mark.parametrize("weights_dir", ["absent", ""])
def test_convert_document_when_pdf_weights_are_missing_then_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, weights_dir: str
) -> None:
    # "absent" is no directory at all; "" is an existing directory without the layout model in it.
    monkeypatch.setattr(get_settings(), "DOCLING_ARTIFACTS_PATH", str(tmp_path / weights_dir))
    with pytest.raises(DocumentParseUnavailableError):
        convert_document(_fixture("supported.pdf"), "supported.pdf")


def _weights_without(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing: str) -> list[object]:
    """Point the parser at the real weights minus one set and close the network; the list records connection attempts."""
    # Each model lives in its own directory: link every one but the missing set.
    real = Path(get_settings().DOCLING_ARTIFACTS_PATH)
    assert (real / missing).is_dir()
    weights = tmp_path / "weights"
    weights.mkdir()
    for entry in real.iterdir():
        if entry.name != missing:
            (weights / entry.name).symlink_to(entry.resolve())
    monkeypatch.setattr(get_settings(), "DOCLING_ARTIFACTS_PATH", str(weights))
    # A download attempt would also surface as an unavailable parse, so the network itself is watched.
    return _close_network(monkeypatch)


def _close_network(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Refuse every name lookup and connection; the list records the attempts."""
    attempts: list[object] = []

    def refuse(*args: object, **kwargs: object) -> NoReturn:
        attempts.append(args)
        raise ConnectionError("the network is closed")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    return attempts


@pytest.mark.usefixtures("docling_weights")
@pytest.mark.parametrize(
    "missing", ["docling-project--docling-layout-heron", "docling-project--docling-models", "RapidOcr"]
)
def test_convert_document_when_one_weight_set_is_missing_then_fails_closed_without_a_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing: str
) -> None:
    attempts = _weights_without(monkeypatch, tmp_path, missing)
    with pytest.raises(DocumentParseUnavailableError):
        convert_document(_fixture("table_image.pdf"), "table_image.pdf")
    assert attempts == []


@pytest.mark.usefixtures("docling_weights")
def test_ocr_document_when_the_granite_weights_are_missing_then_fails_closed_without_a_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The page has text, so the run gets past the blank-page skip and as far as the model.
    attempts = _weights_without(monkeypatch, tmp_path, "ibm-granite--granite-docling-v2-500m")
    with pytest.raises(DocumentParseUnavailableError):
        ocr_document(_fixture("scanned_text.pdf"), options=parse_options(max_pages=1))
    assert attempts == []


WEIGHTS_MANIFEST = "docling-weights.json"
# A file of a whole-repository snapshot: no pin covers it, only the sha256 the seal recorded.
LAYOUT_PREPROCESSOR = "docling-project--docling-layout-heron/preprocessor_config.json"


def _weights_view(real: Path, view: Path) -> Path:
    """Link every weight file of ``real`` into ``view``: no seal, and none of huggingface_hub's ``.cache`` bookkeeping."""
    for path in real.rglob("*"):
        relative = path.relative_to(real)
        if path.is_file() and relative != Path(WEIGHTS_MANIFEST) and ".cache" not in relative.parts:
            (view / relative).parent.mkdir(parents=True, exist_ok=True)
            (view / relative).symlink_to(path.resolve())
    return view


@pytest.fixture(scope="module")
def weights_seal(tmp_path_factory: pytest.TempPathFactory) -> str:
    """The manifest the fetch seals the configured weights with. Sealing reads every byte, so it runs once per module."""
    configured = os.environ.get("DOCLING_ARTIFACTS_PATH", "")
    assert configured, "DOCLING_ARTIFACTS_PATH must point at the docling model weights"
    view = _weights_view(Path(configured), tmp_path_factory.mktemp("sealed-weights"))
    fetch_docling_models.seal_artifact(view)
    return (view / WEIGHTS_MANIFEST).read_text(encoding="utf-8")


def _sealed_weights(tmp_path: Path, seal: str) -> Path:
    weights = _weights_view(Path(get_settings().DOCLING_ARTIFACTS_PATH), tmp_path / "weights")
    _ = (weights / WEIGHTS_MANIFEST).write_text(seal, encoding="utf-8")
    return weights


def _replace_link(path: Path, data: bytes) -> None:
    """Swap one linked weight file for a file of its own, so the real weights behind the link stay untouched."""
    assert path.is_symlink()
    path.unlink()
    _ = path.write_bytes(data)


def _verify_offline(monkeypatch: pytest.MonkeyPatch, weights: Path) -> tuple[int, list[object]]:
    """Run the image's verify_docling.py on ``weights`` with the network closed: its exit code and the connections tried."""
    monkeypatch.setattr(get_settings(), "DOCLING_ARTIFACTS_PATH", str(weights))
    for switch in verify_docling.OFFLINE_SWITCHES:
        monkeypatch.setenv(switch, "1")
    # main() puts the engine root first on sys.path, as it must when the image runs it by path.
    monkeypatch.setattr(sys, "path", list(sys.path))
    attempts = _close_network(monkeypatch)
    return verify_docling.main(), attempts


def _record_conversions(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    converted: list[str] = []

    def convert(data: bytes, filename: str, **_: object) -> str:
        converted.append(filename)
        return ""

    monkeypatch.setattr(document_parser, "convert_document", convert)
    return converted


@pytest.mark.usefixtures("docling_weights")
def test_verify_docling_when_the_weights_carry_no_seal_then_refuses_before_converting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given every weight file, as a stored cache or an image copy holds them without the fetch's manifest
    weights = _weights_view(Path(get_settings().DOCLING_ARTIFACTS_PATH), tmp_path / "weights")
    converted = _record_conversions(monkeypatch)
    # When the image's proof runs on them
    code, attempts = _verify_offline(monkeypatch, weights)
    # Then it refuses before any conversion, without touching the network
    assert code == 1
    assert converted == []
    assert attempts == []


@pytest.mark.usefixtures("docling_weights")
@pytest.mark.parametrize("damage", ["partial", "corrupt", "truncated", "moved lock"])
def test_verify_docling_when_the_sealed_weights_no_longer_match_then_refuses_before_converting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, weights_seal: str, damage: str
) -> None:
    # Given the sealed weights, then one file gone, one byte changed, one file cut short, or a lock that moved on
    weights = _sealed_weights(tmp_path, weights_seal)
    match damage:
        case "partial":
            (weights / "RapidOcr" / "PP-OCRv6_rec_small.pth").unlink()
        case "corrupt":
            dictionary = weights / "RapidOcr" / "ppocrv6_dict.txt"
            data = bytearray(dictionary.read_bytes())
            data[0] ^= 0x01
            _replace_link(dictionary, bytes(data))
        case "truncated":
            config = weights / LAYOUT_PREPROCESSOR
            _replace_link(config, config.read_bytes()[: config.stat().st_size // 2])
        case _:
            locked = importlib.metadata.version("docling")
            entry = f'name = "docling"\nversion = "{locked}"\n'
            text = fetch_docling_models.LOCK_FILE.read_text(encoding="utf-8")
            assert entry in text
            lock = tmp_path / "uv.lock"
            _ = lock.write_text(
                text.replace(entry, f'name = "docling"\nversion = "{locked}.post1"\n', 1), encoding="utf-8"
            )
            monkeypatch.setattr(fetch_docling_models, "LOCK_FILE", lock)
    converted = _record_conversions(monkeypatch)
    # When the image's proof runs on them
    code, attempts = _verify_offline(monkeypatch, weights)
    # Then it refuses before any conversion, without touching the network
    assert code == 1
    assert converted == []
    assert attempts == []


@pytest.mark.usefixtures("docling_weights")
def test_verify_docling_when_the_weights_are_the_sealed_artifact_then_converts_offline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, weights_seal: str
) -> None:
    # Given the sealed weights
    weights = _sealed_weights(tmp_path, weights_seal)
    # When the image's proof runs on them with the network closed
    code, attempts = _verify_offline(monkeypatch, weights)
    # Then its DOCX, PDF and table-and-picture PDF conversions all pass from the baked weights alone
    assert code == 0
    assert attempts == []


def test_extract_and_sidecar_when_supported_then_write_same_stem_utf8(tmp_path: Path) -> None:
    data = _fixture("supported.docx")
    original = tmp_path / "report.docx"
    original.write_bytes(data)

    text = extract_document_text(data, "report.docx")
    assert text is not None
    assert "Ada" in text

    sidecar = save_extracted_markdown(original, data, "report.docx")
    assert sidecar == tmp_path / "report.md"
    assert sidecar is not None
    written = sidecar.read_text(encoding="utf-8")
    assert written == text
    assert original.exists()


def test_extract_when_encrypted_then_returns_none() -> None:
    assert extract_document_text(_fixture("encrypted.odt"), "secret.odt") is None


def test_convert_document_when_too_large_then_rejects_before_docling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.document_parser.service.MAX_INPUT_BYTES", 8)
    with pytest.raises(DocumentTooLargeError) as exc:
        convert_document(b"0123456789", "big.pdf")
    assert exc.value.size_bytes == 10
    assert "too large to read safely" in format_parse_failure(exc.value)


def test_convert_document_isolated_when_supported_then_matches_in_process() -> None:
    data = _fixture("supported.xlsx")
    assert convert_document_isolated(data, "supported.xlsx") == convert_document(data, "supported.xlsx")


@pytest.mark.usefixtures("docling_weights")
def test_convert_document_isolated_when_text_pdf_then_returns_its_text() -> None:
    assert "Hello from PDF" in convert_document_isolated(_fixture("supported.pdf"), "supported.pdf")


@pytest.mark.usefixtures("docling_weights")
def test_convert_document_isolated_when_pdf_has_a_table_and_a_picture_then_returns_both_within_the_budget() -> None:
    markdown = convert_document_isolated(_fixture("table_image.pdf"), "table_image.pdf")
    assert _table_rows(markdown)[-1] == ["Gizmo", "1", "99.00"]
    assert "RECEIPT 7305" in markdown


@pytest.mark.usefixtures("docling_weights")
def test_convert_document_isolated_when_scanned_pdf_then_preserves_scanned_error() -> None:
    with pytest.raises(ScannedDocumentError):
        convert_document_isolated(_fixture("scanned.pdf"), "scanned.pdf")


def test_convert_document_isolated_when_resource_limited_then_preserves_the_limit() -> None:
    with pytest.raises(ResourceLimitedDocumentError) as exc:
        convert_document_isolated(_fixture("resource_limited.ods"), "resource_limited.ods")
    assert exc.value.limit == "max_repeated_cells"


def test_convert_document_isolated_when_worker_hangs_then_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    class HangingProcess:
        exitcode = None
        pid = None
        terminated = False
        killed = False

        def start(self) -> None:
            return None

        def join(self, _: float) -> None:
            return None

        def is_alive(self) -> bool:
            return not (self.terminated or self.killed)

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.killed = True

    class FakeContext:
        def Process(self, **_: object) -> HangingProcess:  # noqa: N802
            return HangingProcess()

    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_WORKER_MAX_JOBS", 0)
    monkeypatch.setattr("app.services.document_parser.runtime.mp.get_context", lambda _: FakeContext())
    with pytest.raises(DocumentParseTimeoutError):
        convert_document_isolated(_fixture("supported.pdf"), "supported.pdf", timeout_seconds=0.2)


def test_convert_document_isolated_when_ocr_lane_is_busy_then_the_parse_still_completes() -> None:
    assert _OCR_PERMITS is not _CONVERT_PERMITS
    assert _OCR_PERMITS.acquire(timeout=0)
    try:
        assert "Quarterly Report" in convert_document_isolated(_fixture("supported.docx"), "supported.docx")
    finally:
        _OCR_PERMITS.release()


@pytest.mark.usefixtures("docling_weights")
async def test_ocr_document_isolated_async_when_scanned_pdf_then_reads_its_text() -> None:
    # The one real granite run: the child is killed at the OCR budget, so this wait only bounds a stuck parent.
    budget = get_settings().DOCUMENT_OCR_TIMEOUT_SECONDS + 100
    markdown = await asyncio.wait_for(
        ocr_document_isolated_async(_fixture("scanned_text.pdf"), "scanned_text.pdf", max_pages=2), timeout=budget
    )
    assert "INVOICE 4821" in markdown


async def test_ocr_document_isolated_async_when_max_pages_is_given_then_the_child_reads_that_many_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a run that only records the request it would hand the child.
    seen: list[WorkerRequest] = []

    async def record(data: bytes, filename: str, worker: object, request: WorkerRequest, **limits: object) -> str:
        seen.append(request)
        return "text"

    monkeypatch.setattr("app.services.document_parser.runtime._run_owned_async", record)
    # When the OCR runs with a cap of three pages.
    await ocr_document_isolated_async(b"%PDF-1.4", "scan.pdf", max_pages=3)
    # Then the child's options carry that cap.
    assert [request.options.max_pages for request in seen] == [3]


async def test_ocr_document_isolated_async_when_every_page_is_blank_then_raises_unsupported_without_the_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The weights directory is empty: a run that got as far as granite would fail as unavailable instead.
    monkeypatch.setattr(get_settings(), "DOCLING_ARTIFACTS_PATH", str(tmp_path))
    with pytest.raises(UnsupportedDocumentError, match="No text could be recognized"):
        await asyncio.wait_for(
            ocr_document_isolated_async(_fixture("scanned.pdf"), "scanned.pdf", max_pages=2), timeout=120
        )


async def test_ocr_document_isolated_async_when_encrypted_then_raises_encrypted_without_the_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(get_settings(), "DOCLING_ARTIFACTS_PATH", str(tmp_path))
    with pytest.raises(EncryptedDocumentError):
        await asyncio.wait_for(
            ocr_document_isolated_async(_fixture("encrypted.pdf"), "encrypted.pdf", max_pages=2), timeout=120
        )


@pytest.mark.usefixtures("docling_weights")
def test_ocr_document_when_a_page_reaches_the_token_cap_then_raises_the_page_token_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The scanned page needs 37 tokens, so a cap of 8 stops real granite before the closing tag and the page comes back empty.
    monkeypatch.setattr("app.services.document_parser.docling_adapter._OCR_MAX_NEW_TOKENS", 8)
    with pytest.raises(ResourceLimitedDocumentError) as raised:
        ocr_document(_fixture("scanned_text.pdf"), options=parse_options(max_pages=1))
    assert raised.value.limit == "ocr_page_tokens"


def _ocr_result(
    text: str, *, failed_pages: tuple[int, ...] = (), capped_pages: tuple[int, ...] = (), timed_out: bool = False
) -> ConversionResult:
    """The facts docling gave for each case in a real granite run: error items, stop reasons and the document text."""
    from docling.datamodel.base_models import (
        ConversionStatus,
        DoclingComponentType,
        ErrorItem,
        FailureCategory,
        Page,
        PagePredictions,
        VlmPrediction,
        VlmStopReason,
    )
    from docling.datamodel.document import ConversionResult
    from docling_core.types.doc.document import DoclingDocument
    from docling_core.types.doc.labels import DocItemLabel

    def error(category: FailureCategory, page_no: int | None) -> ErrorItem:
        return ErrorItem(
            component_type=DoclingComponentType.PIPELINE,
            module_name="VlmPipeline",
            error_message="docling's own wording",
            category=category,
            page_no=page_no,
        )

    def page(page_no: int, stop_reason: VlmStopReason) -> Page:
        return Page(page_no=page_no, predictions=PagePredictions(vlm_response=VlmPrediction(stop_reason=stop_reason)))

    document = DoclingDocument(name="pages")
    if text:
        document.add_text(label=DocItemLabel.PARAGRAPH, text=text)
    errors = [error(FailureCategory.INFERENCE_FAILURE, page_no) for page_no in (*failed_pages, *capped_pages)]
    if timed_out:
        errors.append(error(FailureCategory.TIMEOUT, None))
    pages = [page(page_no, VlmStopReason.INFERENCE_ERROR) for page_no in failed_pages]
    pages += [page(page_no, VlmStopReason.LENGTH) for page_no in capped_pages]
    return ConversionResult.model_construct(
        status=ConversionStatus.PARTIAL_SUCCESS if errors else ConversionStatus.SUCCESS,
        errors=errors,
        pages=pages,
        document=document,
    )


@pytest.mark.parametrize(
    ("failed", "capped", "timed_out", "error", "limit"),
    [
        ((), (1,), False, ResourceLimitedDocumentError, "ocr_page_tokens"),
        ((), (1,), True, ResourceLimitedDocumentError, "ocr_page_tokens"),
        ((), (), True, DocumentParseTimeoutError, None),
        ((1,), (), False, MalformedDocumentError, None),
        ((), (), False, UnsupportedDocumentError, None),
    ],
    ids=["token_cap", "token_cap_then_time_limit", "time_limit", "page_failure", "nothing_recognized"],
)
def test_finish_ocr_when_no_page_was_read_then_doclings_typed_cause_picks_the_error(
    failed: tuple[int, ...],
    capped: tuple[int, ...],
    timed_out: bool,
    error: type[DocumentParseError],
    limit: str | None,
) -> None:
    result = _ocr_result("", failed_pages=failed, capped_pages=capped, timed_out=timed_out)
    with pytest.raises(error) as raised:
        _finish_ocr(result, 1, parse_options(max_pages=2))
    assert getattr(raised.value, "limit", None) == limit


@pytest.mark.parametrize(
    ("capped", "timed_out", "notes"),
    [
        ((), False, []),
        ((2, 3), False, [_OCR_UNREAD_NOTE.format(pages=2)]),
        ((), True, [_OCR_TIME_NOTE]),
        ((2,), True, [_OCR_UNREAD_NOTE.format(pages=1), _OCR_TIME_NOTE]),
    ],
    ids=["all_read", "pages_at_the_token_cap", "time_limit", "both"],
)
def test_finish_ocr_when_some_pages_were_read_then_the_text_stays_and_each_gap_is_noted(
    capped: tuple[int, ...], timed_out: bool, notes: list[str]
) -> None:
    result = _ocr_result("INVOICE 4821", capped_pages=capped, timed_out=timed_out)
    assert _finish_ocr(result, 1, parse_options(max_pages=3)) == "\n\n".join(["INVOICE 4821", *notes])


def test_ocr_markdown_when_a_picture_is_classified_other_then_only_the_real_paragraph_comes_through() -> None:
    from docling_core.types.doc.document import DoclingDocument
    from docling_core.types.doc.items.picture.meta import (
        PictureClassificationMetaField,
        PictureClassificationPrediction,
        PictureMeta,
    )
    from docling_core.types.doc.labels import DocItemLabel

    def shape_page() -> DoclingDocument:
        """What granite returns for a rectangle and an ellipse: pictures labeled `other`, no text item at all."""
        document = DoclingDocument(name="shapes")
        for _ in range(2):
            document.add_picture().meta = PictureMeta(
                classification=PictureClassificationMetaField(
                    predictions=[PictureClassificationPrediction(class_name="other", confidence=1.0)]
                )
            )
        return document

    assert _ocr_markdown(shape_page()) == ""
    page = shape_page()
    page.add_text(label=DocItemLabel.PARAGRAPH, text="Other")
    assert _ocr_markdown(page) == "Other"


def test_page_contrasts_when_blank_and_text_pages_then_only_the_blank_one_is_under_the_threshold() -> None:
    assert page_contrasts(_fixture("scanned.pdf"), 3) == [pytest.approx(0.0)]
    assert page_contrasts(_fixture("scanned_text.pdf"), 3)[0] >= BLANK_PAGE_STDDEV
    # One line of ordinary text is far enough above the threshold that a sparse page is never mistaken for a blank one.
    assert page_contrasts(_fixture("supported.pdf"), 3)[0] >= 2 * BLANK_PAGE_STDDEV
    assert page_contrasts(_text_pdf(["", "Page two"]), 3)[0] < BLANK_PAGE_STDDEV


def test_select_ocr_pages_when_every_page_has_content_then_keeps_the_original_bytes() -> None:
    pdf = _text_pdf(["Page one", "Page two"])
    pages = select_ocr_pages(pdf, 5)
    assert (pages.data, pages.count, pages.total) == (pdf, 2, 2)


def test_select_ocr_pages_when_every_page_is_blank_then_reads_none() -> None:
    pages = select_ocr_pages(_fixture("scanned.pdf"), 3)
    assert (pages.count, pages.total) == (0, 1)


def test_select_ocr_pages_when_some_pages_are_blank_then_only_the_others_go_to_ocr() -> None:
    pages = select_ocr_pages(_text_pdf(["", "Page two", "", "Page four"]), 4)
    assert (pages.count, pages.total) == (2, 4)
    assert len(page_contrasts(pages.data, 10)) == 2
    assert all(contrast >= BLANK_PAGE_STDDEV for contrast in page_contrasts(pages.data, 10))


def test_select_ocr_pages_when_a_blank_page_is_inside_the_cap_then_no_page_beyond_it_takes_its_place() -> None:
    pdf = _text_pdf(["Page one", "", "Page three"])
    pages = select_ocr_pages(pdf, 2)
    assert (pages.count, pages.total) == (1, 3)
    assert len(page_contrasts(pages.data, 10)) == 1


def test_select_ocr_pages_when_the_pdf_cannot_be_opened_then_raises_a_typed_error() -> None:
    with pytest.raises(EncryptedDocumentError):
        select_ocr_pages(_fixture("encrypted.pdf"), 3)
    with pytest.raises(MalformedDocumentError):
        select_ocr_pages(b"%PDF-1.4 not a document", 3)


def test_error_from_payload_when_invalid_json_then_typed_parse_error() -> None:
    error = _error_from_payload("{not json")
    assert isinstance(error, DocumentParseError)
    assert "unreadable error" in str(error)


def test_error_from_payload_when_scanned_then_rebuilds_the_scanned_error() -> None:
    payload = json.dumps({"type": "ScannedDocumentError", "message": "needs OCR"})
    assert isinstance(_error_from_payload(payload), ScannedDocumentError)


def test_error_from_payload_when_resource_limited_then_the_limit_survives_the_worker_boundary(tmp_path: Path) -> None:
    err = tmp_path / "err.json"
    _write_worker_error(str(err), ResourceLimitedDocumentError("too much text", limit="ocr_page_tokens"))
    rebuilt = _error_from_payload(err.read_text(encoding="utf-8"))
    assert isinstance(rebuilt, ResourceLimitedDocumentError)
    assert rebuilt.limit == "ocr_page_tokens"


def test_convert_worker_when_parse_fails_then_writes_typed_payload(tmp_path: Path) -> None:
    # Given: hardening belongs to the worker, never to the pytest parent.
    resources = (resource.RLIMIT_CPU, resource.RLIMIT_AS, resource.RLIMIT_FSIZE, resource.RLIMIT_CORE)
    parent_limits = {kind: resource.getrlimit(kind) for kind in resources}
    src = tmp_path / "in.bin"
    out = tmp_path / "out.md"
    err = tmp_path / "err.json"
    src.write_bytes(_fixture("encrypted.odt"))
    # When
    process = mp.get_context("spawn").Process(
        target=convert_worker,
        args=(str(src), "encrypted.odt", str(out), str(err), WorkerRequest(parse_options(), TIMEOUT_SECONDS)),
        daemon=True,
    )
    process.start()
    try:
        process.join(30)
        assert not process.is_alive(), "parser worker did not finish"
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
            process.join()
        process.close()
    # Then
    assert {kind: resource.getrlimit(kind) for kind in resources} == parent_limits
    assert not out.exists()
    payload = err.read_text(encoding="utf-8")
    assert "EncryptedDocumentError" in payload
    assert isinstance(_error_from_payload(payload), EncryptedDocumentError)


_CHILD_PROBE = """
import json, os, resource, sys
from app.services.document_parser.child_workers import WorkerRequest, _harden_child
from app.services.document_parser.docling_adapter import ParseOptions

options = ParseOptions(cpus=2, artifacts_path="", document_timeout_seconds=5.0, max_pages=1, max_file_bytes=1)
_harden_child(WorkerRequest(options, 10.0), 8 * 1024**3)
import torch

print(json.dumps({
    "threads": torch.get_num_threads(),
    "affinity": len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
    "cpu_limit": resource.getrlimit(resource.RLIMIT_CPU)[0],
    "offline": [os.environ.get("HF_HUB_OFFLINE"), os.environ.get("TRANSFORMERS_OFFLINE")],
}))
"""


def test_harden_child_when_cpu_cap_is_two_then_the_child_holds_to_two_cpus() -> None:
    probe = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", _CHILD_PROBE],
        cwd=ENGINE,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    report = json.loads(probe.stdout.strip().splitlines()[-1])
    assert report["threads"] == 2
    assert report["offline"] == ["1", "1"]
    # CPU time is summed over threads: 2 CPUs for a 10 s budget need at least 20 s of it, and far less than 10 CPUs' worth.
    assert 2 * 10 <= report["cpu_limit"] < 10 * 10
    if sys.platform == "linux":
        assert report["affinity"] == min(2, len(os.sched_getaffinity(0)))
    else:
        assert report["affinity"] is None


def test_api_process_import_does_not_load_docling_or_torch() -> None:
    probe = (
        "import app.main, sys\n"
        "loaded = {'torch', 'docling', 'transformers'} & set(sys.modules)\n"
        "sys.exit(f'loaded {sorted(loaded)}' if loaded else 0)\n"
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", probe], cwd=ENGINE, capture_output=True, text=True, timeout=120, check=False
    )
    assert done.returncode == 0, done.stderr[-500:]


def test_max_input_budget_matches_read_document_ceiling() -> None:
    assert MAX_INPUT_BYTES == 50 * 1024 * 1024


def test_pyproject_drops_anydoc_and_pins_cpu_torch_for_linux() -> None:
    pyproject = tomllib.loads((ENGINE / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = [str(entry).lower() for entry in pyproject["project"]["dependencies"]]
    assert not any("anydoc" in entry for entry in dependencies)
    uv = pyproject["tool"]["uv"]
    assert {"name": "pytorch-cpu", "url": "https://download.pytorch.org/whl/cpu", "explicit": True} in uv["index"]
    for package in ("torch", "torchvision"):
        assert uv["sources"][package] == [{"index": "pytorch-cpu", "marker": "sys_platform == 'linux'"}]
    assert 'name = "firecrawl-anydoc"' not in (ENGINE / "uv.lock").read_text(encoding="utf-8")
