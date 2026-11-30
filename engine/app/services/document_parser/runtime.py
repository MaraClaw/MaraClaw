"""Run untrusted docling conversion off the event loop with hard bounds."""

from __future__ import annotations

import asyncio
import contextlib
import multiprocessing as mp
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from threading import Event, Lock
from typing import Final, Literal, cast

from app.config import get_settings
from app.core.logging import logger
from app.core.thread_slots import SlotsClosedError, ThreadSlots
from app.services.document_parser.child_workers import (
    WorkerRequest,
    convert_worker,
    decode_sheets,
    decode_worker_error as _error_from_payload,
    ocr_worker,
    xlsx_sheets_worker,
)
from app.services.document_parser.errors import (
    DocumentParseError,
    DocumentParseTimeoutError,
    DocumentTooLargeError,
)
from app.services.document_parser.service import MAX_INPUT_BYTES, TIMEOUT_SECONDS, parse_options
from app.services.document_parser.worker_cleanup import ProcessLike, kill_process

SLOT_WAIT_SECONDS: Final = 5.0
MAX_CONCURRENCY: Final = 2
_Worker = Callable[[str, str, str, str, WorkerRequest], None]
# The parse lane (DOCX, PDF text, previews) and the OCR lane never share a slot: an OCR run takes minutes and must not
# starve the 5 s slot wait of a parse.
_Lane = Literal["parse", "ocr"]
_CONVERT_PERMITS = ThreadSlots(MAX_CONCURRENCY, name="document-parser")
_OCR_PERMITS = ThreadSlots(1, name="document-ocr")
# A job holds a slot for as long as its thread runs, so these threads never queue and never touch the default executor.
_parser_threads: ThreadPoolExecutor | None = ThreadPoolExecutor(
    max_workers=MAX_CONCURRENCY, thread_name_prefix="document-parser"
)
_ocr_threads: ThreadPoolExecutor | None = ThreadPoolExecutor(max_workers=1, thread_name_prefix="document-ocr")
_PARSER_LOCK = Lock()


@dataclass(eq=False, slots=True)
class _ParserRun:
    permits: ThreadSlots
    executor: ThreadPoolExecutor
    lane: _Lane = "parse"
    stopped: Event = field(default_factory=Event)


@dataclass(frozen=True, slots=True)
class _QuarantinedJob:
    process: ProcessLike
    directory: tempfile.TemporaryDirectory[str]
    permits: ThreadSlots


_RUNNING_JOBS: set[_ParserRun] = set()
_QUARANTINED_JOBS: list[_QuarantinedJob] = []


def reopen_document_parser() -> None:
    global _parser_threads, _ocr_threads
    with _PARSER_LOCK:
        if _parser_threads is None:
            _parser_threads = ThreadPoolExecutor(max_workers=MAX_CONCURRENCY, thread_name_prefix="document-parser")
            _CONVERT_PERMITS.reopen()
        if _ocr_threads is None:
            _ocr_threads = ThreadPoolExecutor(max_workers=1, thread_name_prefix="document-ocr")
            _OCR_PERMITS.reopen()


async def shutdown_document_parser() -> None:
    """Stop admitting parser jobs and reap quarantined children off-loop, without joining parser threads."""
    global _parser_threads, _ocr_threads
    with _PARSER_LOCK:
        executors = (_parser_threads, _ocr_threads)
        _parser_threads = _ocr_threads = None
        _ = _CONVERT_PERMITS.close()
        _ = _OCR_PERMITS.close()
        for run in _RUNNING_JOBS:
            run.stopped.set()
        running = len(_RUNNING_JOBS)
        quarantined = tuple(_QUARANTINED_JOBS)
        _QUARANTINED_JOBS.clear()
    for executor in executors:
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
    if running:
        logger.warning("[shutdown] Document parser closed with {} jobs in flight", running)
    if quarantined:
        # The parse executor may be full of unresponsive jobs. Reap independently under the lifecycle step's budget.
        reaper = ThreadPoolExecutor(max_workers=1, thread_name_prefix="document-parser-reaper")
        try:
            await asyncio.get_running_loop().run_in_executor(reaper, _reap_quarantine, quarantined)
        finally:
            reaper.shutdown(wait=False, cancel_futures=True)


def _reap_quarantine(jobs: tuple[_QuarantinedJob, ...]) -> None:
    for job in jobs:
        if kill_process(job.process):
            try:
                job.directory.cleanup()
            except OSError as exc:
                logger.warning("[shutdown] Could not remove quarantined parser scratch: {}", exc)
            finally:
                job.permits.release()
        else:
            with _PARSER_LOCK:
                _QUARANTINED_JOBS.append(job)
            logger.warning("[shutdown] Document parser child pid={} remains quarantined", job.process.pid)


def _lane_executor(lane: _Lane) -> ThreadPoolExecutor | None:
    return _parser_threads if lane == "parse" else _ocr_threads


def _new_run(lane: _Lane) -> _ParserRun:
    with _PARSER_LOCK:
        if (executor := _lane_executor(lane)) is None:
            raise DocumentParseError("Document parser is closed")
        return _ParserRun(_CONVERT_PERMITS if lane == "parse" else _OCR_PERMITS, executor, lane)


def _admit_run(run: _ParserRun) -> None:
    """Called under the parser lock after the slot is granted; reject a previous lifespan's waiter."""
    if run.executor is not _lane_executor(run.lane):
        raise DocumentParseError("Document parser is closed")
    _RUNNING_JOBS.add(run)


def _finish_run(run: _ParserRun, *, reaped: bool = True) -> None:
    with _PARSER_LOCK:
        _RUNNING_JOBS.remove(run)
    if reaped:
        run.permits.release()


def _release_cancelled_job(job: Future[str], run: _ParserRun) -> None:
    if job.cancelled():
        _finish_run(run)


def convert_document_isolated(
    data: bytes,
    filename: str,
    *,
    max_output_chars: int | None = None,
    timeout_seconds: float = TIMEOUT_SECONDS,
    slot_wait_seconds: float = SLOT_WAIT_SECONDS,
) -> str:
    """Convert office bytes in a killable child process.

    Bounds input size, output length, wall-clock time, and concurrent workers.
    Slot wait and parse use separate budgets. Unreaped workers quarantine capacity.
    """
    return _run_isolated(
        data,
        filename,
        convert_worker,
        _request(timeout_seconds, max_output_chars),
        timeout_seconds=timeout_seconds,
        slot_wait_seconds=slot_wait_seconds,
    )


async def convert_document_isolated_async(
    data: bytes,
    filename: str,
    *,
    max_output_chars: int | None = None,
    timeout_seconds: float = TIMEOUT_SECONDS,
    slot_wait_seconds: float = SLOT_WAIT_SECONDS,
) -> str:
    return await _run_owned_async(
        data,
        filename,
        convert_worker,
        _request(timeout_seconds, max_output_chars),
        timeout_seconds=timeout_seconds,
        slot_wait_seconds=slot_wait_seconds,
    )


async def ocr_document_isolated_async(
    data: bytes,
    filename: str,
    *,
    max_output_chars: int | None = None,
    timeout_seconds: float | None = None,
    slot_wait_seconds: float = SLOT_WAIT_SECONDS,
) -> str:
    """Read a scanned PDF with granite-docling in a killable child, on the OCR lane.

    Takes minutes a page. The lane has one slot of its own, so a run never delays a DOCX/PDF parse. Blank pages among
    the first ``DOCUMENT_OCR_MAX_PAGES`` are skipped before the model is loaded; pages past that cap are not read and the
    text says so. Raises ``UnsupportedDocumentError`` when no text is recognized (every page blank included) and
    ``DocumentParseTimeoutError`` once the child is killed at ``DOCUMENT_OCR_TIMEOUT_SECONDS``.
    """
    settings = get_settings()
    budget = settings.DOCUMENT_OCR_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    request = WorkerRequest(parse_options(budget, max_pages=settings.DOCUMENT_OCR_MAX_PAGES), budget, max_output_chars)
    return await _run_owned_async(
        data,
        filename,
        ocr_worker,
        request,
        timeout_seconds=budget,
        slot_wait_seconds=slot_wait_seconds,
        lane="ocr",
    )


def extract_xlsx_sheets_isolated(
    data: bytes,
    filename: str,
    *,
    timeout_seconds: float = TIMEOUT_SECONDS,
    slot_wait_seconds: float = SLOT_WAIT_SECONDS,
) -> list[dict[str, object]]:
    """Run openpyxl sheet extraction in the same isolated worker pool."""
    raw = _run_isolated(
        data,
        filename,
        xlsx_sheets_worker,
        _request(timeout_seconds, None),
        timeout_seconds=timeout_seconds,
        slot_wait_seconds=slot_wait_seconds,
    )
    return decode_sheets(raw)


async def extract_xlsx_sheets_isolated_async(
    data: bytes,
    filename: str,
    *,
    timeout_seconds: float = TIMEOUT_SECONDS,
    slot_wait_seconds: float = SLOT_WAIT_SECONDS,
) -> list[dict[str, object]]:
    raw = await _run_owned_async(
        data,
        filename,
        xlsx_sheets_worker,
        _request(timeout_seconds, None),
        timeout_seconds=timeout_seconds,
        slot_wait_seconds=slot_wait_seconds,
    )
    return decode_sheets(raw)


def _request(timeout_seconds: float, max_output_chars: int | None) -> WorkerRequest:
    return WorkerRequest(parse_options(timeout_seconds), timeout_seconds, max_output_chars)


async def _run_owned_async(
    data: bytes,
    filename: str,
    worker: _Worker,
    request: WorkerRequest,
    *,
    timeout_seconds: float,
    slot_wait_seconds: float,
    lane: _Lane = "parse",
) -> str:
    _check_input_size(data)
    run = _new_run(lane)
    try:
        async with asyncio.timeout(slot_wait_seconds):
            await run.permits.acquire_async()
    except TimeoutError as exc:
        raise _slot_timeout(slot_wait_seconds) from exc
    except SlotsClosedError as exc:
        raise DocumentParseError("Document parser is closed") from exc
    try:
        with _PARSER_LOCK:
            _admit_run(run)
            try:
                job = run.executor.submit(
                    partial(_run_in_slot, data, filename, worker, request, timeout_seconds=timeout_seconds, run=run)
                )
            except BaseException:
                _RUNNING_JOBS.remove(run)
                raise
    except BaseException:
        run.permits.release()
        raise
    job.add_done_callback(partial(_release_cancelled_job, run=run))
    owner = asyncio.wrap_future(job)
    try:
        return await asyncio.shield(owner)
    except asyncio.CancelledError:
        if job.cancelled():
            raise DocumentParseError("Document parser is closed") from None
        run.stopped.set()
        while not owner.done():
            try:
                await asyncio.shield(owner)
            except asyncio.CancelledError:
                continue
            except DocumentParseError:
                break
        with contextlib.suppress(DocumentParseError):
            _ = owner.result()
        raise


def _run_isolated(
    data: bytes,
    filename: str,
    worker: _Worker,
    request: WorkerRequest,
    *,
    timeout_seconds: float,
    slot_wait_seconds: float,
) -> str:
    _check_input_size(data)
    run = _new_run("parse")
    try:
        if not run.permits.acquire(timeout=slot_wait_seconds):
            raise _slot_timeout(slot_wait_seconds)
    except SlotsClosedError as exc:
        raise DocumentParseError("Document parser is closed") from exc
    try:
        with _PARSER_LOCK:
            _admit_run(run)
    except DocumentParseError:
        run.permits.release()
        raise
    return _run_in_slot(data, filename, worker, request, timeout_seconds=timeout_seconds, run=run)


def _check_input_size(data: bytes) -> None:
    if len(data) > MAX_INPUT_BYTES:
        raise DocumentTooLargeError(
            f"Document is too large to read safely ({len(data) / 1024 / 1024:.1f} MB).",
            size_bytes=len(data),
        )


def _slot_timeout(slot_wait_seconds: float) -> DocumentParseTimeoutError:
    return DocumentParseTimeoutError(
        f"Document parse timed out after {slot_wait_seconds:.0f}s waiting for a parser slot."
    )


def _run_in_slot(
    data: bytes,
    filename: str,
    worker: _Worker,
    request: WorkerRequest,
    *,
    timeout_seconds: float,
    run: _ParserRun,
) -> str:
    """Run one job in the slot the caller holds; the slot returns only once the child is confirmed reaped."""
    reaped = True
    try:
        return _spawn_job(
            data,
            filename,
            worker,
            request,
            timeout_seconds=timeout_seconds,
            run=run,
        )
    except DocumentParseTimeoutError as exc:
        reaped = exc.child_reaped
        raise
    finally:
        _finish_run(run, reaped=reaped)


def _spawn_job(
    data: bytes,
    filename: str,
    worker: _Worker,
    request: WorkerRequest,
    *,
    timeout_seconds: float,
    run: _ParserRun,
) -> str:
    tmp: tempfile.TemporaryDirectory[str] | None = None
    spawned: ProcessLike | None = None
    started = False
    child_reaped = True
    try:
        if run.stopped.is_set():
            raise DocumentParseError("Document parse was stopped")
        tmp = tempfile.TemporaryDirectory(prefix="docling-")
        root = Path(tmp.name)
        src = root / "input.bin"
        out = root / "output.md"
        err = root / "error.json"
        try:
            _ = src.write_bytes(data)
        except OSError as exc:
            raise DocumentParseError(f"Document read failed: {exc}") from exc
        ctx = mp.get_context("spawn")
        spawned = cast(
            "ProcessLike",
            ctx.Process(
                target=worker,
                args=(str(src), filename, str(out), str(err), request),
                daemon=True,
            ),
        )
        if run.stopped.is_set():
            raise DocumentParseError("Document parse was stopped")
        spawned.start()
        started = True
        deadline = time.monotonic() + timeout_seconds
        while spawned.is_alive():
            if run.stopped.is_set():
                raise DocumentParseError("Document parse was stopped")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DocumentParseTimeoutError(
                    f"Document parse timed out after {timeout_seconds:.0f}s. "
                    "The file may be too large or too complex to extract safely."
                )
            spawned.join(min(0.02, remaining))
        spawned.join(0)
        try:
            if err.exists():
                raise _error_from_payload(err.read_text(encoding="utf-8"))
            if out.exists():
                return out.read_text(encoding="utf-8")
        except OSError as exc:
            raise DocumentParseError(f"Document read failed: {exc}") from exc
        exitcode = getattr(spawned, "exitcode", None)
        if exitcode:
            raise DocumentParseError(f"Document read failed: extractor exited with code {exitcode}")
        raise DocumentParseError("Document read failed: extractor returned no content")
    except (OSError, ValueError, AssertionError, RuntimeError) as exc:
        raise DocumentParseError(f"Document read failed: {exc}") from exc
    finally:
        if spawned is not None and (started or spawned.pid is not None):
            child_reaped = kill_process(spawned)
        if tmp is not None:
            if child_reaped:
                with contextlib.suppress(OSError):
                    tmp.cleanup()
            elif spawned is not None:
                job = _QuarantinedJob(spawned, tmp, run.permits)
                with _PARSER_LOCK:
                    closing = run.executor is not _lane_executor(run.lane)
                    if not closing:
                        _QUARANTINED_JOBS.append(job)
                if closing:
                    # Shutdown already took its snapshot. The thread which still owns this child tries the reap.
                    _reap_quarantine((job,))
        if not child_reaped:
            raise DocumentParseTimeoutError(
                "Document parser cleanup failed; worker capacity quarantined.", child_reaped=False
            )
