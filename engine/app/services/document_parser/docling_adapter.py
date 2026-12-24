"""The docling integration. Every docling import is lazy, so the API process never loads torch.

Only the isolated parser children run this at request time; the in-process helpers of `service` share it.
"""

from __future__ import annotations

import io
import logging
import sys
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Final, override

from app.core.domain.documents import DocumentType
from app.core.logging import logger
from app.services.document_parser.blank_pages import select_ocr_pages
from app.services.document_parser.errors import (
    DocumentParseError,
    DocumentParseTimeoutError,
    DocumentParseUnavailableError,
    EncryptedDocumentError,
    MalformedDocumentError,
    ResourceLimitedDocumentError,
    ScannedDocumentError,
    UnsupportedDocumentError,
)
from app.services.document_parser.sniff import (
    MAX_ARCHIVE_EXPANDED_BYTES,
    MAX_ARCHIVE_MEMBER_BYTES,
    MAX_ARCHIVE_MEMBERS,
    sniff_document,
)

if TYPE_CHECKING:
    from docling.datamodel.accelerator_options import AcceleratorOptions
    from docling.datamodel.document import ConversionResult
    from docling.datamodel.pipeline_options import VlmConvertOptions
    from docling.document_converter import DocumentConverter, FormatOption
    from docling_core.types.doc.document import DoclingDocument

# A spreadsheet that repeats more cells than this is refused instead of expanded.
ODS_MAX_REPEATED_CELLS: Final = 100_000
# Pages of a PDF read in one parse; docling reads the rest of the budget as time, this bounds the page count itself.
PDF_MAX_PAGES: Final = 200
_ODS_LOGGER: Final = "docling.backend.opendocument_backend"
# Docling's backend options declare their defaults positionally (`Field("x")`), which the type checker cannot see, so they
# are built by validation instead of by keyword.
_ARCHIVE_LIMITS: Final = {
    "max_total_bytes": MAX_ARCHIVE_EXPANDED_BYTES,
    "max_file_bytes": MAX_ARCHIVE_MEMBER_BYTES,
    "max_member_count": MAX_ARCHIVE_MEMBERS,
}
_PARSE_TRUNCATED_NOTE: Final = "...[truncated: parse time limit reached]"
_PAGES_TRUNCATED_NOTE: Final = "...[truncated: only the first {pages} pages were read]"
_OCR_PAGES_NOTE: Final = "...[OCR stopped after {pages} pages]"
_NO_TEXT_RECOGNIZED: Final = "No text could be recognized in this document"
_OCR_TIME_NOTE: Final = "...[OCR stopped: time limit reached]"
_OCR_UNREAD_NOTE: Final = "...[OCR could not read {pages} page(s)]"
_OCR_PRESET: Final = "granite_docling_v2_500m"
_OCR_DTYPE: Final = "float32"
# A page that reaches this has no closing </doclang>, so docling parses it to nothing: `_finish_ocr` reports it.
_OCR_MAX_NEW_TOKENS: Final = 2048
_OCR_PICTURE_CLASSES: Final = False
# Everything that decides what the OCR reads from the same pages. The worker keeps it in a job's checkpoint, so a model or
# option change makes a stored output stale and the pages are read again. The weights revision is not in it: a new one
# ships with an image rebuild, and a checkpoint only lives until its job settles.
OCR_MODEL_OPTIONS: Final = (
    f"{_OCR_PRESET};dtype={_OCR_DTYPE};max_new_tokens={_OCR_MAX_NEW_TOKENS};picture_classes={_OCR_PICTURE_CLASSES}"
)
_CHAIN_DEPTH: Final = 16


@dataclass(frozen=True, slots=True)
class ParseOptions:
    """Limits of one docling run. The parent resolves them from settings and hands them to the child."""

    cpus: int
    artifacts_path: str
    document_timeout_seconds: float
    max_pages: int
    max_file_bytes: int
    # A PDF of at least this many pages that is nothing but text is read from pdfium alone (`plain_text_pdf`); 0 turns
    # that off, which is what a caller that builds options by hand gets. `parse_options` fills it from the settings.
    plain_text_pdf_min_pages: int = 0


class _RepeatLimitError(Exception):
    """Raised out of docling's warning that a spreadsheet repeats more cells than allowed."""


class _RepeatLimitHandler(logging.Handler):
    def __init__(self, limit: int) -> None:
        super().__init__(level=logging.WARNING)
        self._limit: int = limit

    @override
    def emit(self, record: logging.LogRecord) -> None:
        # docling logs (sheet, limit, dropped) when a repeat goes over the limit, then keeps converting what fits.
        args = record.args
        if isinstance(args, tuple) and len(args) == 3 and args[1] == self._limit:
            raise _RepeatLimitError(self._limit)


@contextmanager
def _refuse_repeat_overflow(limit: int) -> Generator[None]:
    spreadsheet_logger = logging.getLogger(_ODS_LOGGER)
    handler = _RepeatLimitHandler(limit)
    previous_level = spreadsheet_logger.level
    spreadsheet_logger.setLevel(min(spreadsheet_logger.getEffectiveLevel(), logging.WARNING))
    spreadsheet_logger.addHandler(handler)
    try:
        yield
    finally:
        spreadsheet_logger.removeHandler(handler)
        spreadsheet_logger.setLevel(previous_level)


def convert_to_markdown(data: bytes, kind: DocumentType, options: ParseOptions) -> str:
    """Convert one sniffed document to raw Markdown. Raises a typed `DocumentParseError`."""
    if kind == DocumentType.PDF:
        # Imported here because `plain_text_pdf` reads `_finish_pdf` from this module.
        from app.services.document_parser.plain_text_pdf import plain_text_markdown

        if (markdown := plain_text_markdown(data, options)) is not None:
            return markdown
    try:
        return _convert(data, kind, options)
    except DocumentParseError:
        raise
    except Exception as exc:
        raise map_failure(exc) from exc


def ocr_to_markdown(data: bytes, options: ParseOptions) -> str:
    """Read a scanned PDF with granite-docling. Slow: only the OCR child runs this."""
    if sniff_document(data) != DocumentType.PDF:
        raise UnsupportedDocumentError("Only PDF documents can be read by OCR.")
    try:
        return _ocr(data, options)
    except DocumentParseError:
        raise
    except Exception as exc:
        raise map_failure(exc) from exc


def map_failure(exc: Exception) -> DocumentParseError:
    """Type a docling failure by the exception classes in its cause chain, never by message text."""
    chain = _cause_chain(exc)
    try:
        from docling.backend.utils.archive_limits import ArchiveLimitError
        from docling.exceptions import SecurityError
        from docling_parse.pdf_errors import PdfPasswordError
    except ImportError as import_error:
        return DocumentParseUnavailableError(f"docling is not installed: {import_error}")
    if any(isinstance(link, ImportError) for link in chain):
        return DocumentParseUnavailableError("A docling dependency is not installed.")
    if any(isinstance(link, _RepeatLimitError) for link in chain):
        return ResourceLimitedDocumentError("Spreadsheet repeats too many cells.", limit="max_repeated_cells")
    if any(isinstance(link, PdfPasswordError) for link in chain):
        return EncryptedDocumentError("Document is encrypted or password-protected.")
    if any(isinstance(link, ArchiveLimitError) for link in chain):
        return ResourceLimitedDocumentError("Document archive is over a safety limit.", limit="archive")
    if any(isinstance(link, SecurityError) for link in chain):
        return ResourceLimitedDocumentError("Document was refused by a docling safety check.", limit="security")
    if any(isinstance(link, MemoryError) for link in chain):
        return ResourceLimitedDocumentError("Document needs more memory than a parser may use.", limit="memory")
    if any(isinstance(link, (FileNotFoundError, ConnectionError)) for link in chain):
        return DocumentParseUnavailableError("Docling model weights are not installed.")
    logger.warning(f"[DocumentParser] docling failed: {' <- '.join(type(link).__name__ for link in chain)}")
    return MalformedDocumentError("Document could not be converted.")


def _cause_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    link: BaseException | None = exc
    while link is not None and link not in chain and len(chain) < _CHAIN_DEPTH:
        chain.append(link)
        link = link.__cause__ or link.__context__
    return chain


def _accelerator(cpus: int) -> AcceleratorOptions:
    from docling.datamodel.accelerator_options import AcceleratorOptions

    return AcceleratorOptions(num_threads=cpus, device="cpu")


def _require_artifacts(artifacts_path: str) -> Path:
    if not artifacts_path or not (root := Path(artifacts_path).expanduser()).is_dir():
        raise DocumentParseUnavailableError("Docling model weights are not installed.")
    return root


def _format_option(kind: DocumentType, options: ParseOptions) -> FormatOption | None:
    from docling.datamodel.backend_options import (
        EpubBackendOptions,
        MsExcelBackendOptions,
        MsPowerpointBackendOptions,
        MsWordBackendOptions,
        OdsBackendOptions,
    )
    from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions
    from docling.document_converter import (
        EpubFormatOption,
        ExcelFormatOption,
        OdsFormatOption,
        PdfFormatOption,
        PowerpointFormatOption,
        WordFormatOption,
    )

    match kind:
        case DocumentType.PDF:
            # RapidOCR reads the pictures of a page (a full page of a scan) and TableFormer rebuilds table cells. The torch
            # backend is explicit: onnxruntime is not installed, so the automatic choice would name an engine that is missing.
            # The language is explicit too: English, where docling defaults to `ch`. Both resolve to the same PP-OCRv6 small
            # weights. Every model reads its weights from the artifacts path, so a missing set fails the parse as unavailable.
            pipeline_options = PdfPipelineOptions(
                artifacts_path=_require_artifacts(options.artifacts_path),
                do_ocr=True,
                ocr_options=RapidOcrOptions(backend="torch", lang=["en"]),
                do_table_structure=True,
                accelerator_options=_accelerator(options.cpus),
                document_timeout=options.document_timeout_seconds,
            )
            return PdfFormatOption(pipeline_options=pipeline_options)
        case DocumentType.DOCX:
            return WordFormatOption(backend_options=MsWordBackendOptions.model_validate(_ARCHIVE_LIMITS))
        case DocumentType.PPTX:
            return PowerpointFormatOption(backend_options=MsPowerpointBackendOptions.model_validate(_ARCHIVE_LIMITS))
        case DocumentType.XLSX:
            return ExcelFormatOption(backend_options=MsExcelBackendOptions.model_validate(_ARCHIVE_LIMITS))
        case DocumentType.EPUB:
            return EpubFormatOption(backend_options=EpubBackendOptions.model_validate(_ARCHIVE_LIMITS))
        case DocumentType.ODS:
            return OdsFormatOption(
                backend_options=OdsBackendOptions.model_validate({"max_repeated_cells": ODS_MAX_REPEATED_CELLS})
            )
        case DocumentType.ODT | DocumentType.ODP:
            return None


# One converter per document type, kept for the options it was built with: a warm parse worker reuses its loaded models
# instead of building the pipeline again for every document. It holds converters and their pipelines, never a document.
_converters: dict[DocumentType, tuple[ParseOptions, DocumentConverter]] = {}


def _convert(data: bytes, kind: DocumentType, options: ParseOptions) -> str:
    from docling.datamodel.base_models import ConversionStatus, DocumentStream, InputFormat
    from docling.document_converter import DocumentConverter

    # The page cap and the size limit are passed to each conversion, and the fast path never reaches docling.
    built_for = replace(options, max_pages=0, max_file_bytes=0, plain_text_pdf_min_pages=0)
    cached = _converters.get(kind)
    if cached is not None and cached[0] == built_for:
        converter = cached[1]
    else:
        fmt = InputFormat(kind)
        option = _format_option(kind, options)
        converter = DocumentConverter(
            allowed_formats=[fmt],
            format_options=None if option is None else {fmt: option},
        )
        _converters[kind] = (built_for, converter)
    with _refuse_repeat_overflow(ODS_MAX_REPEATED_CELLS) if kind == DocumentType.ODS else nullcontext():
        result = converter.convert(
            DocumentStream(name=f"document.{kind}", stream=io.BytesIO(data)),
            raises_on_error=True,
            max_file_size=options.max_file_bytes,
            page_range=(1, options.max_pages) if kind == DocumentType.PDF else (1, sys.maxsize),
            max_zip_member_size=MAX_ARCHIVE_MEMBER_BYTES,
            max_zip_expanded_size=MAX_ARCHIVE_EXPANDED_BYTES,
            max_zip_member_count=MAX_ARCHIVE_MEMBERS,
        )
    markdown = result.document.export_to_markdown(image_placeholder="")
    if kind != DocumentType.PDF:
        return markdown
    return _finish_pdf(markdown, result.status == ConversionStatus.PARTIAL_SUCCESS, result.input.page_count, options)


def _finish_pdf(markdown: str, partial: bool, page_count: int, options: ParseOptions) -> str:
    if not markdown.strip():
        if partial:
            raise DocumentParseTimeoutError("Document parse time limit reached before any page was read.")
        raise ScannedDocumentError("PDF has no extractable text layer; text needs OCR.")
    if page_count > options.max_pages:
        markdown += "\n\n" + _PAGES_TRUNCATED_NOTE.format(pages=options.max_pages)
    if partial:
        markdown += "\n\n" + _PARSE_TRUNCATED_NOTE
    return markdown


def _ocr_options() -> VlmConvertOptions:
    from docling.datamodel.pipeline_options import VlmConvertOptions
    from docling.datamodel.vlm_engine_options import TransformersVlmEngineOptions

    # What `VlmConvertOptions.from_preset` builds for this preset (it has no stage options), written out because the
    # untyped `**overrides` of `from_preset` fail the strict type check. The Transformers engine is named: the preset's
    # own engine is auto-inline, which picks MLX, vLLM or Transformers from the machine. The dtype replaces bfloat16.
    preset = VlmConvertOptions.get_preset(_OCR_PRESET)
    return VlmConvertOptions(
        model_spec=preset.model_spec.model_copy(update={"max_new_tokens": _OCR_MAX_NEW_TOKENS}),
        engine_options=TransformersVlmEngineOptions(torch_dtype=_OCR_DTYPE),
        scale=preset.scale,
        max_size=preset.max_size,
    )


def _ocr(data: bytes, options: ParseOptions) -> str:
    # Blank pages are found before the model is touched: a document that is all blank never needs its weights.
    pages = select_ocr_pages(data, options.max_pages)
    if pages.count == 0:
        raise UnsupportedDocumentError(_NO_TEXT_RECOGNIZED)

    from docling.datamodel.base_models import DocumentStream, InputFormat
    from docling.datamodel.pipeline_options import VlmPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption
    from docling.pipeline.vlm_pipeline import VlmPipeline

    pipeline_options = VlmPipelineOptions(
        vlm_options=_ocr_options(),
        artifacts_path=_require_artifacts(options.artifacts_path),
        accelerator_options=_accelerator(options.cpus),
        document_timeout=options.document_timeout_seconds,
    )
    converter = DocumentConverter(
        allowed_formats=[InputFormat.PDF],
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_cls=VlmPipeline, pipeline_options=pipeline_options)},
    )
    result = converter.convert(
        DocumentStream(name="document.pdf", stream=io.BytesIO(pages.data)),
        raises_on_error=True,
        max_file_size=options.max_file_bytes,
        page_range=(1, pages.count),
    )
    return _finish_ocr(result, pages.total, options)


def _ocr_markdown(document: DoclingDocument) -> str:
    # A picture's classification is the model's guess at its kind ("Other" for a shape), not text read from the page.
    return document.export_to_markdown(image_placeholder="", include_picture_classification=_OCR_PICTURE_CLASSES)


def _finish_ocr(result: ConversionResult, total_pages: int, options: ParseOptions) -> str:
    from docling.datamodel.base_models import FailureCategory, VlmStopReason

    markdown = _ocr_markdown(result.document)
    # Docling types the cause: a time limit is an error of category TIMEOUT that names no page, a page it could not read
    # is an error that names the page, and a page that stopped at the token cap says so in its own stop reason.
    timed_out = any(error.category == FailureCategory.TIMEOUT for error in result.errors)
    unread = {error.page_no for error in result.errors if error.page_no is not None}
    capped = any(
        page.predictions.vlm_response is not None and page.predictions.vlm_response.stop_reason == VlmStopReason.LENGTH
        for page in result.pages
    )
    if not markdown.strip():
        if capped:
            raise ResourceLimitedDocumentError(
                "A page holds more text than the OCR reads in one pass, so no text could be read.",
                limit="ocr_page_tokens",
            )
        if timed_out:
            raise DocumentParseTimeoutError("OCR time limit reached before any page was read.")
        if unread:
            raise MalformedDocumentError("Document could not be converted.")
        raise UnsupportedDocumentError(_NO_TEXT_RECOGNIZED)
    if total_pages > options.max_pages:
        markdown += "\n\n" + _OCR_PAGES_NOTE.format(pages=options.max_pages)
    if unread:
        markdown += "\n\n" + _OCR_UNREAD_NOTE.format(pages=len(unread))
    if timed_out:
        markdown += "\n\n" + _OCR_TIME_NOTE
    return markdown
