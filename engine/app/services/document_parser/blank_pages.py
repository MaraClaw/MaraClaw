"""Pick the pages of a scanned PDF worth OCR: granite-docling spends as long on a blank page as on a full one.

Only the OCR child runs this, before the model is loaded. pypdfium2 comes with docling (`docling-slim[standard]`) and
ships no type information, so the few calls made here go through the protocols below, which `plain_text_pdf` shares.
"""

from __future__ import annotations

import importlib
import io
from collections.abc import Iterator
from dataclasses import dataclass
from types import TracebackType
from typing import TYPE_CHECKING, BinaryIO, Final, Protocol, Self, cast

from app.services.document_parser.errors import EncryptedDocumentError, MalformedDocumentError

if TYPE_CHECKING:
    from PIL import Image

# A page whose grayscale pixels vary less than this (standard deviation on the 0-255 scale, measured at
# _PROBE_SIDE_PIXELS) is blank. On the test fixtures: the uniform gray page 0.0, one 12 pt line of text 2.7, a scanned
# invoice 13.2. The threshold is low on purpose: a faint or noisy page still goes to OCR and costs its minutes, but a
# page with content is never dropped.
BLANK_PAGE_STDDEV: Final = 1.0
# Pages are drawn this many pixels on their longer side whatever their size, so the probe's memory stays bounded.
_PROBE_SIDE_PIXELS: Final = 256
# pdfium's FPDF_ERR_PASSWORD (fpdfview.h): the document asks for a password.
_PDFIUM_ERR_PASSWORD: Final = 4


class _Bitmap(Protocol):
    def to_pil(self) -> Image.Image: ...


class _PageObject(Protocol):
    @property
    def type(self) -> int: ...


class _TextPage(Protocol):
    def get_text_range(self) -> str: ...


class Page(Protocol):
    def get_size(self) -> tuple[float, float]: ...

    def render(self, *, scale: float, grayscale: bool) -> _Bitmap: ...

    def get_objects(self, *, max_depth: int) -> Iterator[_PageObject]: ...

    def get_textpage(self) -> _TextPage: ...


class Document(Protocol):
    def __enter__(self) -> Self: ...

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None: ...

    def __len__(self) -> int: ...

    def __getitem__(self, index: int) -> Page: ...

    def import_pages(self, pdf: Document, pages: list[int]) -> None: ...

    def save(self, dest: BinaryIO) -> None: ...


class _DocumentClass(Protocol):
    def __call__(self, data: bytes) -> Document: ...

    def new(self) -> Document: ...


class Pdfium(Protocol):
    PdfDocument: _DocumentClass
    PdfiumError: type[Exception]


def load_pdfium() -> Pdfium:
    return cast("Pdfium", importlib.import_module("pypdfium2"))


@dataclass(frozen=True, slots=True)
class OcrPages:
    """The pages of one PDF that need OCR."""

    # The PDF the model reads: the original when every candidate page needs OCR, else a copy holding just those pages.
    data: bytes
    # How many pages of `data` to read, from the first; 0 when every candidate page is blank.
    count: int
    # Pages of the original document, the pages past the cap included.
    total: int


def page_contrasts(data: bytes, max_pages: int) -> list[float]:
    """Pixel standard deviation of each of the first ``max_pages`` pages, at low resolution."""
    with _open(data) as document:
        return [_contrast(document[index]) for index in range(min(len(document), max_pages))]


def select_ocr_pages(data: bytes, max_pages: int) -> OcrPages:
    """Drop the blank pages among the first ``max_pages``. Pages are counted by position: the cap bounds the pages
    looked at, not the pages sent to OCR, so a blank page inside the cap never makes room for one beyond it.
    """
    with _open(data) as document:
        total = len(document)
        looked_at = min(total, max_pages)
        keep = [index for index in range(looked_at) if _contrast(document[index]) >= BLANK_PAGE_STDDEV]
        if len(keep) in (0, looked_at):
            return OcrPages(data, len(keep), total)
        with load_pdfium().PdfDocument.new() as subset:
            subset.import_pages(document, keep)
            buffer = io.BytesIO()
            subset.save(buffer)
    return OcrPages(buffer.getvalue(), len(keep), total)


def _open(data: bytes) -> Document:
    pdfium = load_pdfium()
    try:
        return pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        code: object = getattr(exc, "err_code", None)
        if code == _PDFIUM_ERR_PASSWORD:
            raise EncryptedDocumentError("Document is encrypted or password-protected.") from exc
        raise MalformedDocumentError("Document could not be converted.") from exc


def _contrast(page: Page) -> float:
    from PIL import ImageStat

    width, height = page.get_size()
    bitmap = page.render(scale=_PROBE_SIDE_PIXELS / max(width, height, 1.0), grayscale=True)
    return float(ImageStat.Stat(bitmap.to_pil()).stddev[0])
