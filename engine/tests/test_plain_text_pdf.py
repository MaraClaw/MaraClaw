from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from app.config import get_settings
from app.services.document_parser import (
    EncryptedDocumentError,
    MalformedDocumentError,
    convert_document,
    convert_document_isolated,
    plain_text_pdf,
)
from app.services.document_parser.blank_pages import Pdfium, load_pdfium
from app.services.document_parser.docling_adapter import _PAGES_TRUNCATED_NOTE, ParseOptions
from app.services.document_parser.plain_text_pdf import MIN_PAGE_CHARS, plain_text_markdown
from app.services.document_parser.service import parse_options

ENGINE = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "documents"
PAGES = 25
MARKERS = [f"Marker {index:03d} lorem ipsum dolor sit amet" for index in range(PAGES)]


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _options(*, min_pages: int, max_pages: int = 200) -> ParseOptions:
    return ParseOptions(
        cpus=1,
        artifacts_path="",
        document_timeout_seconds=30.0,
        max_pages=max_pages,
        max_file_bytes=64 * 1024 * 1024,
        plain_text_pdf_min_pages=min_pages,
    )


def _text_pdf(pages: list[str], *, ruled: frozenset[int] = frozenset(), formed: frozenset[int] = frozenset()) -> bytes:
    """A text PDF with one line per page. A page in `ruled` also draws a filled rule, which is a path object; a page in
    `formed` also places a form XObject that holds nothing but a picture.
    """
    font_id = 3 + 2 * len(pages)
    form_id = font_id + 1
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{' '.join(f'{3 + 2 * i} 0 R' for i in range(len(pages)))}] /Count {len(pages)} >>".encode(),
    ]
    for index, text in enumerate(pages):
        rule = " 72 650 400 2 re f" if index in ruled else ""
        placed = " /Fm0 Do" if index in formed else ""
        xobject = f" /XObject << /Fm0 {form_id} 0 R >>" if index in formed else ""
        stream = f"BT /F1 24 Tf 72 700 Td ({text}) Tj ET{rule}{placed}".encode()
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {4 + 2 * index} 0 R "
            f"/Resources << /Font << /F1 {font_id} 0 R >>{xobject} >> >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    if formed:
        picture = b"q 20 0 0 20 0 0 cm /Im0 Do Q"
        objects.append(
            f"<< /Type /XObject /Subtype /Form /BBox [0 0 20 20] /Resources << /XObject << /Im0 {form_id + 1} 0 R >> >> "
            f"/Length {len(picture)} >>\nstream\n".encode()
            + picture
            + b"\nendstream"
        )
        objects.append(
            b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray /BitsPerComponent 8 "
            b"/Length 1 >>\nstream\n\x00\nendstream"
        )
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


def _merge(*sources: tuple[bytes, list[int]]) -> bytes:
    """One PDF made of the listed pages of each source, in order."""
    pdfium = load_pdfium()
    with pdfium.PdfDocument.new() as merged:
        for data, pages in sources:
            with pdfium.PdfDocument(data) as source:
                merged.import_pages(source, pages)
        buffer = io.BytesIO()
        merged.save(buffer)
    return buffer.getvalue()


@pytest.fixture
def docling_weights(monkeypatch: pytest.MonkeyPatch) -> str:
    """The model weights a docling parse needs. Missing weights fail the test; they never skip it."""
    configured = os.environ.get("DOCLING_ARTIFACTS_PATH", "")
    assert configured, "DOCLING_ARTIFACTS_PATH must point at the docling model weights"
    assert Path(configured).is_dir(), "DOCLING_ARTIFACTS_PATH is not a directory"
    monkeypatch.setattr(get_settings(), "DOCLING_ARTIFACTS_PATH", configured)
    return configured


_CONVERT_SCRIPT = """
import json, os, sys
from pathlib import Path
from app.core.domain.documents import DocumentType
from app.services.document_parser.docling_adapter import ParseOptions, convert_to_markdown

data = Path(sys.argv[1]).read_bytes()
options = ParseOptions(
    cpus=2,
    artifacts_path=os.environ.get("DOCLING_ARTIFACTS_PATH", ""),
    document_timeout_seconds=120.0,
    max_pages=200,
    max_file_bytes=len(data) + 1,
    plain_text_pdf_min_pages=int(sys.argv[2]),
)
markdown = convert_to_markdown(data, DocumentType.PDF, options)
loaded = sorted({"docling", "torch", "transformers"} & set(sys.modules))
Path(sys.argv[3]).write_text(json.dumps({"markdown": markdown, "loaded": loaded}), encoding="utf-8")
"""


def _convert_in_fresh_interpreter(pdf: bytes, tmp_path: Path, *, min_pages: int) -> tuple[str, list[str]]:
    """The Markdown of `pdf` and which of docling, torch and transformers a clean `python -I` ended up importing."""
    source = tmp_path / "document.pdf"
    # Native libraries can flush diagnostics to stdout even after the child writes its result.
    report_path = tmp_path / "report.json"
    _ = source.write_bytes(pdf)
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", _CONVERT_SCRIPT, str(source), str(min_pages), str(report_path)],
        cwd=ENGINE,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-800:]
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert isinstance(report, dict)
    markdown, loaded = report["markdown"], report["loaded"]
    assert isinstance(markdown, str)
    assert isinstance(loaded, list)
    return markdown, [str(module) for module in loaded]


def test_plain_text_markdown_when_every_page_is_text_then_returns_each_page_in_order() -> None:
    markdown = plain_text_markdown(_text_pdf(MARKERS), _options(min_pages=20))
    assert markdown is not None
    chunks = markdown.split("\n\n")
    assert len(chunks) == PAGES
    assert all(marker in chunk for marker, chunk in zip(MARKERS, chunks, strict=True))


def test_plain_text_markdown_when_page_count_equals_the_threshold_then_reads_it_and_one_below_does_not() -> None:
    pdf = _text_pdf(MARKERS)
    assert plain_text_markdown(pdf, _options(min_pages=PAGES)) is not None
    assert plain_text_markdown(pdf, _options(min_pages=PAGES + 1)) is None


def test_plain_text_markdown_when_threshold_is_zero_then_the_fast_path_is_off() -> None:
    assert plain_text_markdown(_text_pdf(MARKERS), _options(min_pages=0)) is None


def test_plain_text_markdown_when_over_page_cap_then_reads_the_cap_and_ends_in_the_docling_note() -> None:
    pdf = _text_pdf(MARKERS)
    capped = plain_text_markdown(pdf, _options(min_pages=20, max_pages=10))
    assert capped is not None
    assert MARKERS[9] in capped
    assert MARKERS[10] not in capped
    assert capped.endswith(_PAGES_TRUNCATED_NOTE.format(pages=10))
    whole = plain_text_markdown(pdf, _options(min_pages=20, max_pages=PAGES))
    assert whole is not None
    assert MARKERS[-1] in whole
    assert _PAGES_TRUNCATED_NOTE.format(pages=PAGES) not in whole


def test_plain_text_markdown_when_only_a_page_past_the_cap_is_not_text_then_the_pages_read_decide() -> None:
    pdf = _text_pdf(MARKERS, ruled=frozenset({PAGES - 1}))
    capped = plain_text_markdown(pdf, _options(min_pages=20, max_pages=20))
    assert capped is not None
    assert MARKERS[19] in capped
    assert capped.endswith(_PAGES_TRUNCATED_NOTE.format(pages=20))
    assert plain_text_markdown(pdf, _options(min_pages=20, max_pages=PAGES)) is None


@pytest.mark.parametrize(
    "pdf",
    [
        pytest.param(_text_pdf(MARKERS, ruled=frozenset({13})), id="a-rule-on-one-page"),
        pytest.param(_text_pdf(MARKERS, formed=frozenset({13})), id="a-form-holding-a-picture"),
        pytest.param(_text_pdf([*MARKERS[:-1], "x" * (MIN_PAGE_CHARS - 1)]), id="a-page-with-too-few-characters"),
        pytest.param(
            _merge((_text_pdf(MARKERS[:-1]), list(range(PAGES - 1))), (_fixture("scanned_text.pdf"), [0])),
            id="a-scanned-page",
        ),
        pytest.param(
            _merge((_text_pdf(MARKERS[:-1]), list(range(PAGES - 1))), (_fixture("table_image.pdf"), [0])),
            id="a-table-and-a-picture",
        ),
    ],
)
def test_plain_text_markdown_when_a_page_is_not_only_text_then_docling_keeps_the_document(pdf: bytes) -> None:
    assert plain_text_markdown(pdf, _options(min_pages=20)) is None


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(_fixture("encrypted.pdf"), id="password"),
        pytest.param(b"%PDF-1.4\nthis is no document", id="damaged"),
        pytest.param(b"", id="empty"),
    ],
)
def test_plain_text_markdown_when_pdfium_cannot_read_the_document_then_none(data: bytes) -> None:
    assert plain_text_markdown(data, _options(min_pages=1)) is None


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_plain_text_markdown_when_the_process_is_interrupted_then_the_interrupt_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch, interrupt: type[BaseException]
) -> None:
    def load_interrupted() -> Pdfium:
        raise interrupt

    monkeypatch.setattr(plain_text_pdf, "load_pdfium", load_interrupted)
    with pytest.raises(interrupt):
        _ = plain_text_markdown(_text_pdf(MARKERS), _options(min_pages=1))


def test_parse_options_fills_the_fast_path_threshold_from_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_PLAIN_TEXT_PDF_MIN_PAGES", 7)
    assert parse_options().plain_text_pdf_min_pages == 7


def test_convert_document_isolated_when_pdf_is_only_long_text_then_the_child_returns_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_PLAIN_TEXT_PDF_MIN_PAGES", 20)
    markdown = convert_document_isolated(_text_pdf(MARKERS), "long.pdf")
    assert all(marker in markdown for marker in MARKERS)


def test_fast_path_does_not_load_docling_torch_or_transformers(tmp_path: Path) -> None:
    markdown, loaded = _convert_in_fresh_interpreter(_text_pdf(MARKERS), tmp_path, min_pages=20)
    assert all(marker in markdown for marker in MARKERS)
    assert loaded == []


def test_api_process_import_does_not_load_pypdfium2_or_the_fast_path() -> None:
    probe = (
        "import app.main, sys\n"
        "loaded = {'pypdfium2', 'app.services.document_parser.plain_text_pdf'} & set(sys.modules)\n"
        "sys.exit(f'loaded {sorted(loaded)}' if loaded else 0)\n"
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", probe], cwd=ENGINE, capture_output=True, text=True, timeout=120, check=False
    )
    assert done.returncode == 0, done.stderr[-500:]


@pytest.mark.usefixtures("docling_weights")
@pytest.mark.parametrize(("min_pages", "reason"), [(3, "fewer pages than the threshold"), (0, "the fast path is off")])
def test_convert_to_markdown_when_the_fast_path_does_not_apply_then_docling_reads_the_pdf(
    tmp_path: Path, min_pages: int, reason: str
) -> None:
    markdown, loaded = _convert_in_fresh_interpreter(_text_pdf(MARKERS[:2]), tmp_path, min_pages=min_pages)
    assert "docling" in loaded, reason
    assert MARKERS[0] in markdown
    assert MARKERS[1] in markdown


@pytest.mark.usefixtures("docling_weights")
@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        pytest.param("scanned_text.pdf", "INVOICE 4821", id="a-scan"),
        pytest.param("table_image.pdf", "Gizmo", id="a-table-and-a-picture"),
    ],
)
def test_convert_to_markdown_when_a_page_is_not_only_text_then_docling_reads_the_document(
    tmp_path: Path, fixture: str, expected: str
) -> None:
    pdf = _merge((_text_pdf(MARKERS[:1]), [0]), (_fixture(fixture), [0]))
    markdown, loaded = _convert_in_fresh_interpreter(pdf, tmp_path, min_pages=2)
    assert "docling" in loaded
    assert expected in markdown


@pytest.mark.usefixtures("docling_weights")
@pytest.mark.parametrize(
    ("name", "data", "error"),
    [
        pytest.param("encrypted.pdf", _fixture("encrypted.pdf"), EncryptedDocumentError, id="password"),
        pytest.param("damaged.pdf", b"%PDF-1.4\nthis is no document", MalformedDocumentError, id="damaged"),
    ],
)
def test_convert_document_when_the_fast_path_is_on_and_pdfium_fails_then_the_typed_error_is_unchanged(
    name: str, data: bytes, error: type[Exception]
) -> None:
    with pytest.raises(error):
        convert_document(data, name, options=replace(parse_options(), plain_text_pdf_min_pages=1))
