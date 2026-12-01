from __future__ import annotations

import contextlib
import gc
import json
import math
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Final, Literal

from app.core.json_types import is_any_list, is_str_dict, json_loads_object, json_loads_value, object_mapping_from
from app.core.logging import logger
from app.services.document_parser.docling_adapter import ParseOptions
from app.services.document_parser.errors import (
    DocumentParseError,
    DocumentParseTimeoutError,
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
WorkerEventKind = Literal["started", "declined", "done"]
_EVENT_KINDS: Final[tuple[WorkerEventKind, ...]] = ("started", "declined", "done")


@dataclass(frozen=True, slots=True)
class WorkerRequest:
    """What the parent hands a spawned worker besides the file: limits and its own kill budget."""

    options: ParseOptions
    timeout_seconds: float
    max_output_chars: int | None = None


# The body of one job in a warm worker: same files as a one-shot child, True while the process stays fit for another.
WarmJob = Callable[[str, str, str, str, WorkerRequest], bool]


@dataclass(frozen=True, slots=True)
class ParseJob:
    """One job the parent hands a warm parse worker: files in the job's own directory and the job's limits."""

    seq: int
    src_path: str
    filename: str
    out_path: str
    err_path: str
    request: WorkerRequest


@dataclass(frozen=True, slots=True)
class WarmLimits:
    """What a warm parse worker is held to for its whole life, fixed when it is spawned."""

    cpus: int
    cpu_ceiling_seconds: int
    idle_seconds: float


@dataclass(frozen=True, slots=True)
class WorkerEvent:
    kind: WorkerEventKind
    seq: int
    fit: bool = False


def job_cpu_allowance(request: WorkerRequest) -> int:
    """CPU seconds one job may use. CPU time is summed over threads: the CPU cap times the kill budget, plus slack."""
    return math.ceil(request.options.cpus * request.timeout_seconds) + _CPU_LIMIT_MARGIN_SECONDS


def convert_worker(
    src_path: str,
    filename: str,
    out_path: str,
    err_path: str,
    request: WorkerRequest,
) -> None:
    """Spawn entrypoint of a one-shot parse child. Must stay a module-level function so it pickles."""
    _harden_child(request, _PARSE_AS_BYTES)
    _ = convert_job(src_path, filename, out_path, err_path, request)


def convert_job(src_path: str, filename: str, out_path: str, err_path: str, request: WorkerRequest) -> bool:
    """Parse one document into ``out_path``, or its failure into ``err_path``; False when the process is unfit after it."""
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
        return _fit_after(exc)
    return True


def _fit_after(exc: BaseException) -> bool:
    # A typed failure describes the document. A timeout inside docling may leave its stage threads running, a MemoryError
    # a bloated heap, and anything untyped is a bug: the process is not trusted with another document.
    if isinstance(exc, DocumentParseTimeoutError):
        return False
    if isinstance(exc, ResourceLimitedDocumentError):
        return exc.limit != "memory"
    return isinstance(exc, DocumentParseError)


def serve_parse_jobs(conn: Connection, job: WarmJob, limits: WarmLimits) -> None:
    """Spawn entrypoint of a warm parse worker: hardened once, then runs the parent's jobs one at a time.

    Exits when no job comes within ``limits.idle_seconds``, when the parent closes the pipe or dies, after a job that
    leaves it unfit, and instead of starting a job whose CPU allowance would cross the lifetime ceiling.
    """
    _harden_process(limits.cpus, _PARSE_AS_BYTES, limits.cpu_ceiling_seconds)
    with conn:
        while conn.poll(limits.idle_seconds):
            try:
                received: object = conn.recv()
            except EOFError:
                return
            if not isinstance(received, ParseJob):
                return
            # RLIMIT_CPU counts the whole life of the process, so each job gets its own allowance on top of what the
            # earlier ones used; the hard limit set at spawn stays the ceiling.
            soft = math.ceil(time.process_time()) + job_cpu_allowance(received.request)
            if soft > limits.cpu_ceiling_seconds:
                _send_event(conn, WorkerEvent("declined", received.seq))
                return
            _set_cpu_soft_limit(soft)
            _send_event(conn, WorkerEvent("started", received.seq))
            fit = job(received.src_path, received.filename, received.out_path, received.err_path, received.request)
            _send_event(conn, WorkerEvent("done", received.seq, fit))
            if not fit:
                return
            del received
            # The finished document's cyclic garbage goes now, while the worker idles, not during the next job.
            _ = gc.collect()


def _send_event(conn: Connection, event: WorkerEvent) -> None:
    # JSON, never a pickle: the parent must not unpickle what a process that read a document sends it.
    conn.send_bytes(json.dumps({"kind": event.kind, "seq": event.seq, "fit": event.fit}).encode())


def decode_worker_event(raw: bytes) -> WorkerEvent:
    """Read one event of a warm worker. Raises ``ValueError`` for anything else."""
    payload = json_loads_object(raw)
    kind, seq, fit = payload.get("kind"), payload.get("seq"), payload.get("fit")
    for known in _EVENT_KINDS:
        if kind == known and isinstance(seq, int) and not isinstance(seq, bool) and isinstance(fit, bool):
            return WorkerEvent(known, seq, fit)
    raise ValueError("unreadable worker event")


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
    _harden_process(request.options.cpus, address_space_bytes, job_cpu_allowance(request))


def _harden_process(cpus: int, address_space_bytes: int, cpu_seconds: int) -> None:
    with contextlib.suppress(OSError):
        os.setsid()
    _cap_cpus(cpus)
    # A request must never download weights. Both are read when huggingface_hub and transformers are imported.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    import resource

    limits = (
        ("cpu", resource.RLIMIT_CPU, cpu_seconds),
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


def _set_cpu_soft_limit(seconds: int) -> None:
    import resource

    try:
        resource.setrlimit(resource.RLIMIT_CPU, (seconds, resource.getrlimit(resource.RLIMIT_CPU)[1]))
    except (ValueError, OSError) as exc:
        logger.warning(f"[DocumentParser] Failed to apply the job cpu limit: {exc}")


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
