"""Run untrusted docling conversion off the event loop with hard bounds."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import multiprocessing as mp
import socket
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from multiprocessing.connection import Connection
from pathlib import Path
from threading import Event, Lock
from typing import Final, Literal, cast

from app.config import get_settings
from app.core.logging import logger
from app.core.thread_slots import SlotsClosedError, ThreadSlots
from app.services.document_parser.child_workers import (
    ParseJob,
    WarmLimits,
    WorkerEvent,
    WorkerRequest,
    convert_job,
    convert_worker,
    decode_sheets,
    decode_worker_error as _error_from_payload,
    decode_worker_event,
    job_cpu_allowance,
    ocr_worker,
    serve_parse_jobs,
    xlsx_sheets_worker,
)
from app.services.document_parser.errors import (
    DocumentParseError,
    DocumentParseTimeoutError,
    DocumentTooLargeError,
)
from app.services.document_parser.service import (
    INPUT_FILENAME,
    MAX_INPUT_BYTES,
    TIMEOUT_SECONDS,
    OwnedDocumentInput,
    parse_options,
)
from app.services.document_parser.worker_cleanup import ProcessLike, kill_process

# What one parse slot is budgeted. A warm worker levels off at 1.6-1.7 GiB resident, its high-water mark (VmHWM) is
# 2.15-2.2 GiB, and it retires itself above _WORKER_RESIDENT_BYTES (2.5 GiB): 2 GiB covers where a worker normally peaks.
PARSE_WORKER_BYTES: Final = 2 * 1024**3


def parse_slots(memory_gib: int) -> int:
    """Parse jobs ``memory_gib`` GiB run at once: one per ``PARSE_WORKER_BYTES``, and at least one."""
    return max(1, memory_gib * 1024**3 // PARSE_WORKER_BYTES)


PARSE_SLOTS: Final = parse_slots(get_settings().DOCUMENT_PARSER_MEMORY_GIB)
_Worker = Callable[[str, str, str, str, WorkerRequest], None]
# What a job reads: bytes it writes into a scratch directory of its own, or the directory of a spooled input that holds
# them already.
_JobInput = bytes | tempfile.TemporaryDirectory[str]
# The parse lane (DOCX, PDF text, previews) and the OCR lane never share a slot: an OCR run takes minutes and would hold
# up every parse queued behind it.
_Lane = Literal["parse", "ocr"]
_CONVERT_PERMITS = ThreadSlots(PARSE_SLOTS, name="document-parser")
_OCR_PERMITS = ThreadSlots(1, name="document-ocr")
# A job holds a slot for as long as its thread runs, so these threads never queue and never touch the default executor.
_parser_threads: ThreadPoolExecutor | None = ThreadPoolExecutor(
    max_workers=PARSE_SLOTS, thread_name_prefix="document-parser"
)
_ocr_threads: ThreadPoolExecutor | None = ThreadPoolExecutor(max_workers=1, thread_name_prefix="document-ocr")
_PARSER_LOCK = Lock()
# A warm parse worker that gets no job for this long exits by itself. An idle worker holds 1.2-1.7 GB, a new one costs
# its first parse a few seconds of start-up: five minutes keeps the workers through a burst of uploads.
WORKER_IDLE_SECONDS: Final = 300.0
# An event is a few dozen bytes of JSON; a longer message means the worker is broken.
_EVENT_MAX_BYTES: Final = 256
_STOP_CHECK_SECONDS: Final = 0.02
_JOB_SEQUENCE = itertools.count(1)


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


@dataclass(eq=False, slots=True)
class _WarmWorker:
    """A persistent parse child: parked in ``_IDLE_WORKERS`` or held by the one job it runs."""

    process: ProcessLike
    conn: Connection[ParseJob, object]
    max_jobs: int
    jobs: int = 0


_RUNNING_JOBS: set[_ParserRun] = set()
_QUARANTINED_JOBS: list[_QuarantinedJob] = []
# Never more than the parse slots: a job spawns a worker only when none is parked.
_IDLE_WORKERS: list[_WarmWorker] = []


def reopen_document_parser() -> None:
    global _parser_threads, _ocr_threads
    with _PARSER_LOCK:
        if _parser_threads is None:
            _parser_threads = ThreadPoolExecutor(max_workers=PARSE_SLOTS, thread_name_prefix="document-parser")
            _CONVERT_PERMITS.reopen()
        if _ocr_threads is None:
            _ocr_threads = ThreadPoolExecutor(max_workers=1, thread_name_prefix="document-ocr")
            _OCR_PERMITS.reopen()


async def shutdown_document_parser() -> None:
    """Stop admitting parser jobs, stop idle warm workers and reap quarantined children off-loop.

    Parser threads are not joined: a running job sees its stop flag and kills its own child or warm worker.
    """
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
        idle = tuple(_IDLE_WORKERS)
        _IDLE_WORKERS.clear()
    for executor in executors:
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
    if running:
        logger.warning("[shutdown] Document parser closed with {} jobs in flight", running)
    if quarantined or idle:
        # The parse executor may be full of unresponsive jobs. Reap independently under the lifecycle step's budget.
        reaper = ThreadPoolExecutor(max_workers=1, thread_name_prefix="document-parser-reaper")
        try:
            await asyncio.get_running_loop().run_in_executor(reaper, _reap_on_shutdown, quarantined, idle)
        finally:
            reaper.shutdown(wait=False, cancel_futures=True)


def _reap_on_shutdown(quarantined: tuple[_QuarantinedJob, ...], idle: tuple[_WarmWorker, ...]) -> None:
    for worker in idle:
        if not _discard_parked(worker):
            logger.warning("[shutdown] Idle document parser worker pid={} could not be reaped", worker.process.pid)
    _reap_quarantine(quarantined)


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


def _remove_scratch(scratch: tempfile.TemporaryDirectory[str]) -> None:
    with contextlib.suppress(OSError):
        scratch.cleanup()


def _release_cancelled_job(job: Future[str], run: _ParserRun, scratch: tempfile.TemporaryDirectory[str] | None) -> None:
    """A work item the executor cancelled never ran, so no worker has seen its input: free the slot and the spool."""
    if job.cancelled():
        if scratch is not None:
            _remove_scratch(scratch)
        _finish_run(run)


def convert_document_isolated(
    data: bytes,
    filename: str,
    *,
    max_output_chars: int | None = None,
    timeout_seconds: float = TIMEOUT_SECONDS,
) -> str:
    """Convert office bytes in a killable warm parse worker, or a fresh child when ``DOCUMENT_PARSER_WORKER_MAX_JOBS`` is 0.

    Bounds input size, output length, wall-clock time, and concurrent workers. A job past the parse slots waits for one
    in arrival order, with no limit; ``timeout_seconds`` starts once it has one. Unreaped workers quarantine capacity.
    """
    return _run_isolated(
        data,
        filename,
        convert_worker,
        _request(timeout_seconds, max_output_chars),
        timeout_seconds=timeout_seconds,
        warm=True,
    )


async def convert_document_isolated_async(
    data: bytes,
    filename: str,
    *,
    max_output_chars: int | None = None,
    timeout_seconds: float = TIMEOUT_SECONDS,
) -> str:
    return await _run_owned_async(
        data,
        filename,
        convert_worker,
        _request(timeout_seconds, max_output_chars),
        timeout_seconds=timeout_seconds,
        warm=True,
    )


async def convert_document_input_async(
    source: OwnedDocumentInput,
    filename: str,
    *,
    max_output_chars: int | None = None,
    timeout_seconds: float = TIMEOUT_SECONDS,
) -> str:
    """``convert_document_isolated_async`` for an input spooled to disk, which waits for its slot as a file, not as bytes.

    The call owns ``source`` from its first step: the spool is deleted once no worker can read it, whether the call
    returns, raises or is cancelled, and the caller's ``close`` afterwards does nothing.
    """
    return await _run_owned_async(
        source,
        filename,
        convert_worker,
        _request(timeout_seconds, max_output_chars),
        timeout_seconds=timeout_seconds,
        warm=True,
    )


async def ocr_document_isolated_async(
    data: bytes,
    filename: str,
    *,
    max_output_chars: int | None = None,
    timeout_seconds: float | None = None,
    max_pages: int,
) -> str:
    """Read a scanned PDF with granite-docling in a killable child, on the OCR lane.

    Takes minutes a page. The lane has one slot of its own, so a run never delays a DOCX/PDF parse; another run waits
    for it in arrival order, with no limit. Blank pages among the first ``max_pages`` are skipped before the model is
    loaded; pages past that cap are not read and the text says so. Raises ``UnsupportedDocumentError`` when no text is
    recognized (every page blank included) and ``DocumentParseTimeoutError`` once the child is killed at
    ``DOCUMENT_OCR_TIMEOUT_SECONDS``.
    """
    budget = get_settings().DOCUMENT_OCR_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    request = WorkerRequest(parse_options(budget, max_pages=max_pages), budget, max_output_chars)
    return await _run_owned_async(
        data,
        filename,
        ocr_worker,
        request,
        timeout_seconds=budget,
        lane="ocr",
    )


def extract_xlsx_sheets_isolated(
    data: bytes,
    filename: str,
    *,
    timeout_seconds: float = TIMEOUT_SECONDS,
) -> list[dict[str, object]]:
    """Run openpyxl sheet extraction in the same isolated worker pool."""
    raw = _run_isolated(
        data,
        filename,
        xlsx_sheets_worker,
        _request(timeout_seconds, None),
        timeout_seconds=timeout_seconds,
    )
    return decode_sheets(raw)


async def extract_xlsx_sheets_isolated_async(
    data: bytes,
    filename: str,
    *,
    timeout_seconds: float = TIMEOUT_SECONDS,
) -> list[dict[str, object]]:
    raw = await _run_owned_async(
        data,
        filename,
        xlsx_sheets_worker,
        _request(timeout_seconds, None),
        timeout_seconds=timeout_seconds,
    )
    return decode_sheets(raw)


async def extract_xlsx_sheets_input_async(
    source: OwnedDocumentInput,
    filename: str,
    *,
    timeout_seconds: float = TIMEOUT_SECONDS,
) -> list[dict[str, object]]:
    """``extract_xlsx_sheets_isolated_async`` for a spooled input.

    The call owns ``source`` as ``convert_document_input_async`` does.
    """
    raw = await _run_owned_async(
        source,
        filename,
        xlsx_sheets_worker,
        _request(timeout_seconds, None),
        timeout_seconds=timeout_seconds,
    )
    return decode_sheets(raw)


def _request(timeout_seconds: float, max_output_chars: int | None) -> WorkerRequest:
    return WorkerRequest(parse_options(timeout_seconds), timeout_seconds, max_output_chars)


async def _run_owned_async(
    source: bytes | OwnedDocumentInput,
    filename: str,
    worker: _Worker,
    request: WorkerRequest,
    *,
    timeout_seconds: float,
    lane: _Lane = "parse",
    warm: bool = False,
) -> str:
    # A spooled input is the runtime's before the first wait, so the caller keeps nothing while the job queues and a
    # failure anywhere below deletes it. The exits that delete it never overlap: this one, only while nothing was
    # submitted or the submit failed; `_release_cancelled_job`, only for work that never ran; `_settle_job` and
    # `_reap_quarantine`, only once the child is confirmed gone.
    scratch: tempfile.TemporaryDirectory[str] | None
    job_input: _JobInput
    if isinstance(source, bytes):
        scratch, job_input = None, source
    else:
        scratch = job_input = source.take()
    try:
        _check_input_size(len(source) if isinstance(source, bytes) else source.size_bytes)
        run = _new_run(lane)
        try:
            await run.permits.acquire_async()
        except SlotsClosedError as exc:
            raise DocumentParseError("Document parser is closed") from exc
        try:
            with _PARSER_LOCK:
                _admit_run(run)
                try:
                    job = run.executor.submit(
                        partial(
                            _run_in_slot,
                            job_input,
                            filename,
                            worker,
                            request,
                            timeout_seconds=timeout_seconds,
                            run=run,
                            warm=warm,
                        )
                    )
                except BaseException:
                    _RUNNING_JOBS.remove(run)
                    raise
        except BaseException:
            run.permits.release()
            raise
    except BaseException:
        if scratch is not None:
            _remove_scratch(scratch)
        raise
    job.add_done_callback(partial(_release_cancelled_job, run=run, scratch=scratch))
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
    warm: bool = False,
) -> str:
    _check_input_size(len(data))
    run = _new_run("parse")
    try:
        _ = run.permits.acquire()
    except SlotsClosedError as exc:
        raise DocumentParseError("Document parser is closed") from exc
    try:
        with _PARSER_LOCK:
            _admit_run(run)
    except DocumentParseError:
        run.permits.release()
        raise
    return _run_in_slot(data, filename, worker, request, timeout_seconds=timeout_seconds, run=run, warm=warm)


def _check_input_size(size_bytes: int) -> None:
    if size_bytes > MAX_INPUT_BYTES:
        raise DocumentTooLargeError(
            f"Document is too large to read safely ({size_bytes / 1024 / 1024:.1f} MB).",
            size_bytes=size_bytes,
        )


def _parse_timeout(timeout_seconds: float) -> DocumentParseTimeoutError:
    return DocumentParseTimeoutError(
        f"Document parse timed out after {timeout_seconds:.0f}s. "
        "The file may be too large or too complex to extract safely."
    )


def _run_in_slot(
    job_input: _JobInput,
    filename: str,
    worker: _Worker,
    request: WorkerRequest,
    *,
    timeout_seconds: float,
    run: _ParserRun,
    warm: bool = False,
) -> str:
    """Run one job in the slot the caller holds; the slot returns only once its child is confirmed reaped or parked.

    An executor queues a work item before it starts the thread that would run it. When that start fails, `submit` raises
    and the caller takes its slot and input back, but the item stays queued for a later thread: it is refused here, since
    its run is no longer admitted, without reading, deleting or releasing anything.
    """
    with _PARSER_LOCK:
        admitted = run in _RUNNING_JOBS
    if not admitted:
        raise DocumentParseError("Document parse was abandoned")
    reaped = True
    try:
        if warm and (max_jobs := get_settings().DOCUMENT_PARSER_WORKER_MAX_JOBS):
            return _warm_job(job_input, filename, request, timeout_seconds=timeout_seconds, run=run, max_jobs=max_jobs)
        return _spawn_job(
            job_input,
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
    job_input: _JobInput,
    filename: str,
    worker: _Worker,
    request: WorkerRequest,
    *,
    timeout_seconds: float,
    run: _ParserRun,
) -> str:
    tmp = None if isinstance(job_input, bytes) else job_input
    spawned: ProcessLike | None = None
    started = False
    child_reaped = True
    try:
        if run.stopped.is_set():
            raise DocumentParseError("Document parse was stopped")
        if tmp is None:
            tmp = tempfile.TemporaryDirectory(prefix="docling-")
        src, out, err = _job_files(tmp, job_input)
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
                raise _parse_timeout(timeout_seconds)
            spawned.join(min(_STOP_CHECK_SECONDS, remaining))
        if (markdown := _read_output(out, err)) is not None:
            return markdown
        raise _exit_error(spawned)
    except (OSError, ValueError, AssertionError, RuntimeError) as exc:
        raise DocumentParseError(f"Document read failed: {exc}") from exc
    finally:
        if spawned is not None and (started or spawned.pid is not None):
            child_reaped = kill_process(spawned)
        _settle_job(spawned, tmp, run, child_reaped=child_reaped)


def _warm_job(
    job_input: _JobInput,
    filename: str,
    request: WorkerRequest,
    *,
    timeout_seconds: float,
    run: _ParserRun,
    max_jobs: int,
) -> str:
    """Run one parse on a parked warm worker, or on a new one; the worker is parked again only after a clean finish.

    Anything but a result or a typed failure that leaves the worker fit (timeout, stop, crash, a broken protocol,
    ``max_jobs`` reached, a job that ran into docling's own time limit) kills its whole process group, and the next job
    gets a new worker. The worker's own ``fit`` flag is a claim, not proof: the parent checks the time itself.
    """
    tmp = None if isinstance(job_input, bytes) else job_input
    worker: _WarmWorker | None = None
    keep = False
    child_reaped = True
    try:
        if run.stopped.is_set():
            raise DocumentParseError("Document parse was stopped")
        if tmp is None:
            tmp = tempfile.TemporaryDirectory(prefix="docling-")
        src, out, err = _job_files(tmp, job_input)
        job = ParseJob(next(_JOB_SEQUENCE), str(src), filename, str(out), str(err), request)
        deadline = time.monotonic() + timeout_seconds
        worker = _take_parked_worker()
        if worker is not None and not _hand_over(worker, job, run, deadline, timeout_seconds):
            # The parked worker exited, had bytes pending, or declined a job its CPU ceiling cannot fit: one new worker.
            child_reaped = _discard(worker)
            if not child_reaped:
                raise DocumentParseError("Document parser cleanup failed")
            worker = None
        if worker is None:
            worker, child_end = _new_warm_worker(request, max_jobs)
            try:
                if run.stopped.is_set():
                    raise DocumentParseError("Document parse was stopped")
                worker.process.start()
            finally:
                child_end.close()
            if not _hand_over(worker, job, run, deadline, timeout_seconds):
                raise _exit_error(worker.process)
        began = time.monotonic()
        done = _await_done(worker, job.seq, run, deadline, timeout_seconds)
        worker.jobs += 1
        keep = (
            done is not None
            and done.fit
            and time.monotonic() - began < request.options.document_timeout_seconds
            and worker.jobs < worker.max_jobs
        )
        # A worker that died after writing its answer still gives it, as a one-shot child's files do.
        if (markdown := _read_output(out, err)) is not None:
            return markdown
        if done is None:
            raise _exit_error(worker.process)
        raise DocumentParseError("Document read failed: extractor returned no content")
    except (OSError, ValueError, AssertionError, RuntimeError) as exc:
        raise DocumentParseError(f"Document read failed: {exc}") from exc
    finally:
        if worker is not None and child_reaped and not (keep and _park(worker, run)):
            child_reaped = _discard(worker)
        _settle_job(None if worker is None else worker.process, tmp, run, child_reaped=child_reaped)


def _job_files(tmp: tempfile.TemporaryDirectory[str], job_input: _JobInput) -> tuple[Path, Path, Path]:
    """The input, output and error files of one job, in its own directory; bytes are written as the input there."""
    root = Path(tmp.name)
    src = root / INPUT_FILENAME
    if isinstance(job_input, bytes):
        try:
            _ = src.write_bytes(job_input)
        except OSError as exc:
            raise DocumentParseError(f"Document read failed: {exc}") from exc
    return src, root / "output.md", root / "error.json"


def _read_output(out: Path, err: Path) -> str | None:
    """The job's Markdown; raises its typed failure. None when the child wrote neither."""
    try:
        if err.exists():
            raise _error_from_payload(err.read_text(encoding="utf-8"))
        if out.exists():
            return out.read_text(encoding="utf-8")
    except OSError as exc:
        raise DocumentParseError(f"Document read failed: {exc}") from exc
    return None


def _settle_job(
    process: ProcessLike | None,
    tmp: tempfile.TemporaryDirectory[str] | None,
    run: _ParserRun,
    *,
    child_reaped: bool,
) -> None:
    """Remove the job's files once its process is gone; otherwise quarantine them with the slot, and raise."""
    if tmp is not None:
        if child_reaped:
            _remove_scratch(tmp)
        elif process is not None:
            job = _QuarantinedJob(process, tmp, run.permits)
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


def _cpu_ceiling(request: WorkerRequest, max_jobs: int) -> int:
    # Room for every job of the worker's life to use its whole allowance (plus a second of rounding each) and one more
    # for start-up: a worker is recycled by its job count, so a job sized like the first is never declined.
    return (max_jobs + 1) * (job_cpu_allowance(request) + 1)


def _new_warm_worker(request: WorkerRequest, max_jobs: int) -> tuple[_WarmWorker, Connection[object, object]]:
    """A worker not started yet, and the pipe end it inherits; the parent closes that end once it is started."""
    parent_end, child_end = _worker_pipe()
    limits = WarmLimits(request.options.cpus, _cpu_ceiling(request, max_jobs), WORKER_IDLE_SECONDS)
    process = mp.get_context("spawn").Process(
        target=serve_parse_jobs, args=(child_end, convert_job, limits), daemon=True
    )
    return _WarmWorker(process, parent_end, max_jobs), child_end


def _worker_pipe() -> tuple[Connection[ParseJob, object], Connection[object, object]]:
    """``multiprocessing.Pipe()`` as POSIX builds it, with typed ends: the parent sends jobs, the worker sends events.

    The parent's end never blocks. ``recv_bytes`` reads a frame to its advertised length, so on a blocking end a worker
    that sends half an event and stalls would hold the parse thread, and its slot, with no deadline and no stop check.
    A frame that is not whole once its first byte is readable fails the read instead (an ``OSError``, a broken worker to
    ``_next_event``). An event is written whole and a job is under a kilobyte, far below the socket buffer, so a healthy
    worker never meets either.
    """
    parent_socket, child_socket = socket.socketpair()
    parent_socket.setblocking(False)
    parent_end: Connection[ParseJob, object] = Connection(parent_socket.detach())
    child_end: Connection[object, object] = Connection(child_socket.detach())
    return parent_end, child_end


def _take_parked_worker() -> _WarmWorker | None:
    """The most recently parked worker that is still alive, or None."""
    while True:
        with _PARSER_LOCK:
            if not _IDLE_WORKERS:
                return None
            worker = _IDLE_WORKERS.pop()
        if worker.process.is_alive():
            return worker
        # It exited while parked (idle exit, or killed) and is reaped already, so its pid may be reused: no signal.
        worker.conn.close()


def _park(worker: _WarmWorker, run: _ParserRun) -> bool:
    """Keep a fit worker for the next job; False once the job was stopped or its lane closed."""
    with _PARSER_LOCK:
        if run.stopped.is_set() or run.executor is not _lane_executor(run.lane):
            return False
        _IDLE_WORKERS.append(worker)
        return True


def _discard(worker: _WarmWorker) -> bool:
    """Kill the worker's whole process group and reap it; False when that is not confirmed."""
    worker.conn.close()
    return worker.process.pid is None or kill_process(worker.process)


def _discard_parked(worker: _WarmWorker) -> bool:
    if worker.process.is_alive():
        return _discard(worker)
    worker.conn.close()
    return True


def _hand_over(worker: _WarmWorker, job: ParseJob, run: _ParserRun, deadline: float, timeout_seconds: float) -> bool:
    """Send the job; False when the worker is gone, declined it before starting it, or had something to say unasked."""
    # A parked worker has nothing to send. Bytes waiting are stray output (or its exit): they would be read as the answer
    # to this job, which may be another tenant's.
    if worker.conn.poll(0):
        return False
    try:
        worker.conn.send(job)
    except OSError:
        return False
    event = _next_event(worker, run, deadline, timeout_seconds)
    if event is None:
        return False
    _expect(event, job.seq, "declined", "started")
    return event.kind == "started"


def _await_done(
    worker: _WarmWorker, seq: int, run: _ParserRun, deadline: float, timeout_seconds: float
) -> WorkerEvent | None:
    """Wait for the started job to finish; None when the worker's stream ended first (it exited)."""
    event = _next_event(worker, run, deadline, timeout_seconds)
    if event is not None:
        _expect(event, seq, "done")
    return event


def _expect(event: WorkerEvent, seq: int, *kinds: str) -> None:
    if event.seq != seq or event.kind not in kinds:
        raise DocumentParseError("Document read failed: the parser worker sent an unexpected event")


def _next_event(worker: _WarmWorker, run: _ParserRun, deadline: float, timeout_seconds: float) -> WorkerEvent | None:
    """The worker's next event; None once its end of the pipe is closed or broken (it exited)."""
    while True:
        if run.stopped.is_set():
            raise DocumentParseError("Document parse was stopped")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _parse_timeout(timeout_seconds)
        if worker.conn.poll(min(_STOP_CHECK_SECONDS, remaining)):
            try:
                raw = worker.conn.recv_bytes(_EVENT_MAX_BYTES)
            except EOFError, OSError:
                return None
            return decode_worker_event(raw)


def _exit_error(process: ProcessLike) -> DocumentParseError:
    # Its pipe closes as it exits, so the exit code follows at once.
    process.join(1)
    exitcode = process.exitcode
    if exitcode is None or exitcode == 0:
        return DocumentParseError("Document read failed: extractor returned no content")
    return DocumentParseError(f"Document read failed: extractor exited with code {exitcode}")
