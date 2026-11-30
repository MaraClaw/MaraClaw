"""Read a long PDF that is nothing but text straight from pdfium, without docling's layout model.

The layout model costs about 1.3 s a page on 4 CPUs, so a PDF of 20 pages already outruns the 30 s `document_timeout` and
comes back truncated. A PDF whose every page holds text objects and nothing else (no image, path, shading, form or
unknown object) has no picture, scan, table border or drawing for the OCR and table models to read, so pdfium's text is
the document's text. What the fast path gives up is the structure docling adds: headings, reading order across columns,
bullets. Anything else, and any pdfium doubt, is `None` and the caller runs docling unchanged.

Only the parse child runs this. pypdfium2 comes with docling and is imported lazily, through the protocols of
`blank_pages`, so the API process never loads it.
"""

from __future__ import annotations

from typing import Final

from app.core.logging import logger
from app.services.document_parser.blank_pages import load_pdfium
from app.services.document_parser.docling_adapter import ParseOptions, _finish_pdf

# FPDF_PAGEOBJ_TEXT (fpdf_edit.h): the one page-object type a plain-text page has. Unknown, path, image, shading and
# form objects are 0, 2, 3, 4 and 5.
_PDFIUM_TEXT_OBJECT: Final = 1
# Characters pdfium must extract from every page. A page with fewer is a separator or a font pdfium cannot map to
# Unicode, and docling decides what it holds.
MIN_PAGE_CHARS: Final = 10


def plain_text_markdown(data: bytes, options: ParseOptions) -> str | None:
    """The text of a PDF with at least `plain_text_pdf_min_pages` pages, all of them text objects only, else `None`.

    Never raises: a password, a damaged file or any other pdfium failure is `None` too, so the docling path types the
    error exactly as it always did. At most `options.max_pages` pages are read; a longer document ends in the
    truncation note of the docling path.
    """
    if options.plain_text_pdf_min_pages <= 0:
        return None
    try:
        return _read(data, options)
    except Exception as exc:
        logger.debug(f"[DocumentParser] plain-text PDF path skipped: {type(exc).__name__}")
        return None


def _read(data: bytes, options: ParseOptions) -> str | None:
    with load_pdfium().PdfDocument(data) as document:
        total = len(document)
        if total < options.plain_text_pdf_min_pages:
            return None
        pages: list[str] = []
        for index in range(total):
            page = document[index]
            if any(page_object.type != _PDFIUM_TEXT_OBJECT for page_object in page.get_objects(max_depth=1)):
                return None
            text = "\n".join(page.get_textpage().get_text_range().splitlines()).strip()
            if len(text) < MIN_PAGE_CHARS:
                return None
            if index < options.max_pages:
                pages.append(text)
    return _finish_pdf("\n\n".join(pages), False, total, options)
