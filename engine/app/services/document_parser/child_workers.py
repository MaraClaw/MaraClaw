from __future__ import annotations

import contextlib
import json
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.core.json_types import is_any_list, is_str_dict, json_loads_object, json_loads_value, object_mapping_from
from app.core.logging import logger
from app.services.document_parser.docling_adapter import ParseOptions
from app.services.document_parser.errors import (
    DocumentParseError,
    DocumentTooLargeError,
    MalformedDocumentError,
    MissingDocumentPartError,
    ResourceLimitedDocumentError,
)
from app.services.document_parser.service import (
    convert_document,
    extract_xlsx_sheets,
    ocr_document,
    reconstruct_parse_error,
)

# docling imports torch (about 2.3 GB of address space) and a PDF parse maps about 5.4 GB; the OCR model needs more.
_PARSE_AS_BYTES: Final = 8 * 1024**3
_OCR_AS_BYTES: Final = 12 * 1024**3
_CHILD_FSIZE_BYTES: Final = 64 * 1024 * 1024
# CPU time is summed over threads, so the limit is the CPU cap times the wall-clock budget, plus this slack.
_CPU_LIMIT_MARGIN_SECONDS: Final = 5
_THREAD_ENV_VARS: Final = ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "DOCLING_NUM_THREADS")


@dataclass(frozen=True, slots=True)
class WorkerRequest:
    """What the parent hands a spawned worker besides the file: limits and its own kill budget."""

    options: ParseOptions
    timeout_seconds: float
    max_output_chars: int | None = None


def convert_worker(
    src_path: str,
    filename: str,
    out_path: str,
    err_path: str,
    request: WorkerRequest,
) -> None:
    """Spawn entrypoint. Must stay a module-level function so it pickles."""
    _harden_child(request, _PARSE_AS_BYTES)
    try:
        markdown = convert_document(
            Path(src_path).read_bytes(),
            filename,
            max_output_chars=request.max_output_chars,
            options=request.options,
        )
        _ = Path(out_path).write_text(markdown, encoding="utf-8")
    except BaseException as exc:
        _write_worker_error(err_path, exc)


def ocr_worker(
    src_path: str,
    filename: str,
    out_path: str,
    err_path: str,
    request: WorkerRequest,
) -> None:
    """Spawn entrypoint for the OCR of a scanned PDF. Must stay module-level."""
    del filename
    _harden_child(request, _OCR_AS_BYTES)
    try:
        markdown = ocr_document(
            Path(src_path).read_bytes(),
            max_output_chars=request.max_output_chars,
            options=request.options,
        )
        _ = Path(out_path).write_text(markdown, encoding="utf-8")
    except BaseException as exc:
        _write_worker_error(err_path, exc)


def xlsx_sheets_worker(
    src_path: str,
    filename: str,
    out_path: str,
    err_path: str,
    request: WorkerRequest,
) -> None:
    """Spawn entrypoint for structured XLSX preview. Must stay module-level."""
    del filename
    _harden_child(request, _PARSE_AS_BYTES)
    try:
        sheets = extract_xlsx_sheets(Path(src_path).read_bytes())
        _ = Path(out_path).write_text(json.dumps(sheets), encoding="utf-8")
    except BaseException as exc:
        _write_worker_error(err_path, exc)


def _harden_child(request: WorkerRequest, address_space_bytes: int) -> None:
    with contextlib.suppress(OSError):
        os.setsid()
    cpus = request.options.cpus
    _cap_cpus(cpus)
    # A request must never download weights. Both are read when huggingface_hub and transformers are imported.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    import resource

    cpu = math.ceil(cpus * request.timeout_seconds) + _CPU_LIMIT_MARGIN_SECONDS
    limits = (
        ("cpu", resource.RLIMIT_CPU, cpu),
        ("address space", resource.RLIMIT_AS, address_space_bytes),
        ("file size", resource.RLIMIT_FSIZE, _CHILD_FSIZE_BYTES),
        ("core dump", resource.RLIMIT_CORE, 0),
    )
    for name, kind, value in limits:
        # One refused limit must not leave the others off: macOS rejects RLIMIT_AS, and its child keeps the rest.
        try:
            resource.setrlimit(kind, (value, value))
        except (ValueError, OSError) as exc:
            logger.warning(f"[DocumentParser] Failed to apply the child {name} limit: {exc}")


def _cap_cpus(cpus: int) -> None:
    """Hold this process to ``cpus`` CPUs. Runs before docling or torch is imported: they read the variables then."""
    for name in _THREAD_ENV_VARS:
        os.environ[name] = str(cpus)
    if sys.platform == "linux":
        with contextlib.suppress(OSError):
            os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:cpus])


def _write_worker_error(err_path: str, exc: BaseException) -> None:
    payload = {
        "type": type(exc).__name__,
        "message": str(exc)[:2000],
        "part": exc.part if isinstance(exc, (MalformedDocumentError, MissingDocumentPartError)) else None,
        "limit": exc.limit if isinstance(exc, ResourceLimitedDocumentError) else None,
        "size_bytes": exc.size_bytes if isinstance(exc, DocumentTooLargeError) else None,
    }
    try:
        _ = Path(err_path).write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        raise SystemExit(1) from exc


def decode_sheets(raw: str) -> list[dict[str, object]]:
    try:
        payload = json_loads_value(raw)
    except json.JSONDecodeError as exc:
        raise DocumentParseError("Document read failed: extractor returned unreadable sheets") from exc
    if not is_any_list(payload):
        raise DocumentParseError("Document read failed: extractor returned unreadable sheets")
    return [object_mapping_from(item) for item in list[object](payload) if is_str_dict(item)]


def decode_worker_error(raw: str) -> DocumentParseError:
    try:
        payload = json_loads_object(raw)
    except Exception:
        return DocumentParseError("Document read failed: extractor returned unreadable error")
    if not payload:
        return DocumentParseError("Document read failed: extractor returned unreadable error")
    type_name = payload.get("type")
    message = payload.get("message")
    part = payload.get("part")
    limit = payload.get("limit")
    size_bytes = payload.get("size_bytes")
    return reconstruct_parse_error(
        type_name if isinstance(type_name, str) else DocumentParseError.__name__,
        message if isinstance(message, str) else "Document read failed",
        part=part if isinstance(part, str) else None,
        limit=limit if isinstance(limit, str) else None,
        size_bytes=size_bytes if isinstance(size_bytes, int) else None,
    )
