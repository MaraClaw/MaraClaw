from __future__ import annotations

import asyncio
import contextlib
import io
import json
import math
import multiprocessing as mp
import os
import signal
import struct
import tempfile
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from threading import Event, Lock, Thread

import pytest

from app.config import get_settings
from app.core.domain.documents import DocumentType
from app.services.document_parser import (
    DocumentParseError,
    DocumentParseTimeoutError,
    EncryptedDocumentError,
    MalformedDocumentError,
    ScannedDocumentError,
    convert_document,
    convert_document_input_async,
    convert_document_isolated,
    convert_document_isolated_async,
    docling_adapter,
    runtime,
)
from app.services.document_parser.child_workers import (
    ParseJob,
    WarmJob,
    WarmLimits,
    WorkerEvent,
    WorkerRequest,
    convert_job,
    decode_worker_event,
    job_cpu_allowance,
    serve_parse_jobs,
)
from app.services.document_parser.docling_adapter import ParseOptions
from app.services.document_parser.service import parse_options
from document_input_fixtures import count_cleanups, owned_input

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "documents"
# One CPU and a half-second budget: each job may use 6 s of CPU time (the allowance adds 5 s of slack).
_ONE_CPU = ParseOptions(cpus=1, artifacts_path="", document_timeout_seconds=0.25, max_pages=1, max_file_bytes=1)
_SHORT_JOB = WorkerRequest(_ONE_CPU, 0.5)


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture
def docling_weights(monkeypatch: pytest.MonkeyPatch) -> None:
    """The model weights a PDF parse needs. Missing weights fail the test; they never skip it."""
    configured = os.environ.get("DOCLING_ARTIFACTS_PATH", "")
    assert configured, "DOCLING_ARTIFACTS_PATH must point at the docling model weights"
    assert Path(configured).is_dir(), "DOCLING_ARTIFACTS_PATH is not a directory"
    monkeypatch.setattr(get_settings(), "DOCLING_ARTIFACTS_PATH", configured)


def _drain_parked_workers() -> None:
    while runtime._IDLE_WORKERS:
        assert runtime._discard_parked(runtime._IDLE_WORKERS.pop())


@pytest.fixture(autouse=True)
def own_workers(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Each test starts and ends with no parked worker, so the pids it sees are its own."""
    _drain_parked_workers()
    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_WORKER_MAX_JOBS", 50)
    yield
    _drain_parked_workers()


def _parked() -> runtime._WarmWorker:
    assert len(runtime._IDLE_WORKERS) == 1
    return runtime._IDLE_WORKERS[0]


def _parked_pid() -> int:
    pid = _parked().process.pid
    assert pid is not None
    return pid


def _free_slots() -> int:
    taken = 0
    while runtime._CONVERT_PERMITS.acquire(blocking=False):
        taken += 1
    for _ in range(taken):
        runtime._CONVERT_PERMITS.release()
    return taken


def _assert_slots_free() -> None:
    assert _free_slots() == runtime.PARSE_SLOTS


def _assert_worker_discarded(worker: runtime._WarmWorker) -> None:
    """The worker is dead with its whole process group, is not parked, and its slot is free again."""
    assert worker.process.exitcode is not None
    assert worker.process.pid is not None
    with pytest.raises(ProcessLookupError):
        os.killpg(worker.process.pid, 0)
    assert not runtime._IDLE_WORKERS
    _assert_slots_free()


def _scratch_dirs(monkeypatch: pytest.MonkeyPatch, root: Path) -> Callable[[], set[str]]:
    """Jobs keep their files under ``root``; the returned call lists the job directories still there."""
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return lambda: {entry.name for entry in root.iterdir() if entry.name.startswith("docling-")}


def _observe_job_start(monkeypatch: pytest.MonkeyPatch, jobs: int = 1) -> Event:
    """Set once ``jobs`` workers have accepted a job and started it, counting from this call."""
    started = Event()
    lock = Lock()
    begun = 0
    hand_over = runtime._hand_over

    def observed(
        worker: runtime._WarmWorker, job: ParseJob, run: runtime._ParserRun, deadline: float, timeout_seconds: float
    ) -> bool:
        nonlocal begun
        began = hand_over(worker, job, run, deadline, timeout_seconds)
        if began:
            with lock:
                begun += 1
                if begun == jobs:
                    started.set()
        return began

    monkeypatch.setattr(runtime, "_hand_over", observed)
    return started


def _spawned_workers(monkeypatch: pytest.MonkeyPatch) -> list[runtime._WarmWorker]:
    """Every worker the runtime creates from now on, in the order it creates them."""
    made: list[runtime._WarmWorker] = []
    new_worker = runtime._new_warm_worker

    def observed(request: WorkerRequest, max_jobs: int) -> tuple[runtime._WarmWorker, Connection[object, object]]:
        worker, child_end = new_worker(request, max_jobs)
        made.append(worker)
        return worker, child_end

    monkeypatch.setattr(runtime, "_new_warm_worker", observed)
    return made


def _make_gate(root: Path, name: str) -> Path:
    """A FIFO a ``gated_job`` blocks on until ``_open_gate`` writes to it: a job the test holds, and releases, at will."""
    gate = root / name
    os.mkfifo(gate)
    return gate


def _open_gate(gate: Path) -> None:
    with gate.open("w", encoding="utf-8") as writer:
        _ = writer.write("go")


def gated_job(src_path: str, _filename: str, out_path: str, _err_path: str, _request: WorkerRequest) -> bool:
    """A job that ends once the test opens the FIFO its input names, and at once when its input is empty."""
    gate = Path(src_path).read_text(encoding="utf-8")
    if gate:
        with Path(gate).open(encoding="utf-8") as fifo:
            _ = fifo.read()
    _ = Path(out_path).write_text("gated", encoding="utf-8")
    return True


def unfit_job(_src_path: str, _filename: str, out_path: str, _err_path: str, _request: WorkerRequest) -> bool:
    """A job that delivers its result and then says the process is no longer fit for another."""
    _ = Path(out_path).write_text("unfit", encoding="utf-8")
    return False


_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-pool")


def pool_job(_src_path: str, _filename: str, out_path: str, _err_path: str, _request: WorkerRequest) -> bool:
    """A job that used a thread pool which outlives it, as docling's model threads do: its idle worker stays."""
    _ = _POOL.submit(len, "pooled").result()
    _ = Path(out_path).write_text("pooled", encoding="utf-8")
    return True


def busy_pool_job(_src_path: str, _filename: str, out_path: str, _err_path: str, _request: WorkerRequest) -> bool:
    """A job that returns while a task it gave a thread pool still runs: a model call docling could not cancel."""
    _ = _POOL.submit(Event().wait)
    _ = Path(out_path).write_text("left running", encoding="utf-8")
    return True


def thread_job(_src_path: str, _filename: str, out_path: str, _err_path: str, _request: WorkerRequest) -> bool:
    """A job that returns while a thread of its own still works: a stage thread docling abandoned."""
    Thread(target=Event().wait, daemon=False).start()
    _ = Path(out_path).write_text("left running", encoding="utf-8")
    return True


def _take_job(conn: Connection[object, object]) -> ParseJob:
    with contextlib.suppress(PermissionError):
        os.setsid()
    received = conn.recv()
    assert isinstance(received, ParseJob)
    return received


def _send_event(conn: Connection[object, object], kind: str, seq: int, *, fit: bool = False) -> None:
    conn.send_bytes(json.dumps({"kind": kind, "seq": seq, "fit": fit}).encode())


def frame_worker(conn: Connection[object, object], _job: WarmJob, _limits: WarmLimits) -> None:
    """A worker that answers its job with the bytes the input gives in hex, then stalls."""
    job = _take_job(conn)
    _ = os.write(conn.fileno(), bytes.fromhex(Path(job.src_path).read_text(encoding="utf-8")))
    signal.pause()


def events_worker(conn: Connection[object, object], _job: WarmJob, _limits: WarmLimits) -> None:
    """A worker that answers with the events the input lists as (kind, offset from the job's seq, fit), then stalls."""
    job = _take_job(conn)
    for kind, offset, fit in json.loads(Path(job.src_path).read_text(encoding="utf-8")):
        _send_event(conn, kind, job.seq + offset, fit=fit)
    signal.pause()


def dies_before_done_worker(conn: Connection[object, object], _job: WarmJob, _limits: WarmLimits) -> None:
    """A worker that starts its job, writes the answer the input names, and dies before it says done."""
    job = _take_job(conn)
    _send_event(conn, "started", job.seq)
    if Path(job.src_path).read_text(encoding="utf-8") == "result":
        _ = Path(job.out_path).write_text("late result", encoding="utf-8")
    else:
        failure = {
            "type": "ScannedDocumentError",
            "message": "no text",
            "part": None,
            "limit": None,
            "size_bytes": None,
        }
        _ = Path(job.err_path).write_text(json.dumps(failure), encoding="utf-8")
    os.kill(os.getpid(), signal.SIGKILL)


def stray_bytes_worker(conn: Connection[object, object], _job: WarmJob, _limits: WarmLimits) -> None:
    """A worker that serves jobs and claims to be fit, but sends one event nobody asked for after each done."""
    with contextlib.suppress(PermissionError):
        os.setsid()
    while conn.poll(60):
        try:
            received = conn.recv()
        except EOFError:
            return
        assert isinstance(received, ParseJob)
        _send_event(conn, "started", received.seq)
        _ = Path(received.out_path).write_text("served", encoding="utf-8")
        _send_event(conn, "done", received.seq, fit=True)
        _send_event(conn, "started", 0)


@pytest.mark.usefixtures("docling_weights")
def test_convert_when_documents_follow_each_other_then_one_warm_worker_reads_them_all() -> None:
    # Given a worker that read one document
    assert "Quarterly Report" in convert_document_isolated(_fixture("supported.docx"), "supported.docx")
    pid = _parked_pid()
    # When more documents of other types follow
    assert "Hello from PDF" in convert_document_isolated(_fixture("supported.pdf"), "supported.pdf")
    assert _parked_pid() == pid
    assert "Ada" in convert_document_isolated(_fixture("supported.docx"), "supported.docx")
    # Then the same process read all three
    assert _parked_pid() == pid
    assert _parked().jobs == 3


def test_convert_when_documents_of_two_callers_follow_each_other_then_neither_sees_the_other(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given
    scratch_dirs = _scratch_dirs(monkeypatch, tmp_path)
    first = convert_document_isolated(_fixture("supported.docx"), "first.docx")
    pid = _parked_pid()
    # When
    second = convert_document_isolated(_fixture("supported.pptx"), "second.pptx")
    # Then the worker is shared, the documents and their files are not
    assert _parked_pid() == pid
    assert "Quarterly Report" in first
    assert "Quarterly Report" not in second
    assert second == convert_document(_fixture("supported.pptx"), "second.pptx")
    assert not scratch_dirs()


def _docx(text: str) -> bytes:
    from docx import Document

    document = Document()
    _ = document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


@pytest.mark.usefixtures("docling_weights")
@pytest.mark.parametrize(
    ("suffix", "first", "second", "first_text", "second_text"),
    [
        pytest.param(
            ".docx",
            _docx("Zebra crossing at dawn"),
            _fixture("supported.docx"),
            "Zebra crossing",
            "Quarterly Report",
            id="docx",
        ),
        pytest.param(
            ".pdf", _fixture("supported.pdf"), _fixture("table_image.pdf"), "Hello from PDF", "Grace Hopper", id="pdf"
        ),
    ],
)
def test_convert_when_two_documents_of_one_type_follow_each_other_then_each_result_is_its_own(
    suffix: str, first: bytes, second: bytes, first_text: str, second_text: str
) -> None:
    # Given a worker that read one document, and so holds the converter for its type
    assert first_text in convert_document_isolated(first, f"first{suffix}")
    worker = _parked()
    # When another document of the same type, with other content, goes through that converter
    result = convert_document_isolated(second, f"second{suffix}")
    # Then it is read by the same process and holds nothing of the first
    assert _parked() is worker
    assert worker.jobs == 2
    assert second_text in result
    assert first_text not in result


def test_convert_when_a_worker_reached_its_job_limit_then_the_next_job_gets_a_new_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given
    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_WORKER_MAX_JOBS", 2)
    docx = _fixture("supported.docx")
    _ = convert_document_isolated(docx, "first.docx")
    first = _parked()
    # When the worker reads its second document
    _ = convert_document_isolated(docx, "second.docx")
    # Then it is retired and reaped, and the third document goes to a new worker
    assert not runtime._IDLE_WORKERS
    assert first.process.exitcode is not None
    assert "Quarterly Report" in convert_document_isolated(docx, "third.docx")
    assert _parked_pid() != first.process.pid


def test_convert_when_max_jobs_is_zero_then_every_document_gets_its_own_child(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_WORKER_MAX_JOBS", 0)
    children = {child.pid for child in mp.active_children()}
    # When / Then: no process outlives its document
    for name in ("first.docx", "second.docx"):
        assert "Quarterly Report" in convert_document_isolated(_fixture("supported.docx"), name)
        assert not runtime._IDLE_WORKERS
        assert {child.pid for child in mp.active_children()} == children


@pytest.mark.usefixtures("docling_weights")
@pytest.mark.parametrize(
    ("fixture", "error"),
    [
        ("malformed.docx", MalformedDocumentError),
        ("encrypted.pdf", EncryptedDocumentError),
        ("encrypted.docx", EncryptedDocumentError),
    ],
)
def test_convert_when_a_document_fails_typed_then_the_warm_worker_raises_the_same_error_and_stays(
    fixture: str, error: type[DocumentParseError]
) -> None:
    # Given
    data = _fixture(fixture)
    _ = convert_document_isolated(_fixture("supported.docx"), "supported.docx")
    pid = _parked_pid()
    with pytest.raises(error) as expected:
        _ = convert_document(data, fixture)
    # When
    with pytest.raises(error) as raised:
        _ = convert_document_isolated(data, fixture)
    # Then
    assert str(raised.value) == str(expected.value)
    assert getattr(raised.value, "part", None) == getattr(expected.value, "part", None)
    assert _parked_pid() == pid


def test_convert_when_the_job_times_out_then_the_worker_is_killed_and_the_next_job_gets_a_new_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a warm worker
    monkeypatch.setattr(runtime, "convert_job", gated_job)
    scratch_dirs = _scratch_dirs(monkeypatch, tmp_path)
    _ = convert_document_isolated(b"", "first.docx")
    worker = _parked()
    # When a job that never finishes outlives its budget
    with pytest.raises(DocumentParseTimeoutError):
        _ = convert_document_isolated(str(_make_gate(tmp_path, "never")).encode(), "stuck.docx", timeout_seconds=0.5)
    # Then
    _assert_worker_discarded(worker)
    assert not scratch_dirs()
    assert convert_document_isolated(b"", "second.docx") == "gated"
    assert _parked_pid() != worker.process.pid


async def test_convert_async_when_cancelled_mid_parse_then_the_worker_is_killed_before_the_slot_returns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a warm worker that has started a job it will not finish
    monkeypatch.setattr(runtime, "convert_job", gated_job)
    _ = await convert_document_isolated_async(b"", "first.docx")
    worker = _parked()
    started = _observe_job_start(monkeypatch)
    gate = _make_gate(tmp_path, "never")
    task = asyncio.create_task(convert_document_isolated_async(str(gate).encode(), "stuck.docx"))
    assert await asyncio.to_thread(started.wait, 60), "the worker never started the job"
    # When
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 30)
    # Then
    _assert_worker_discarded(worker)
    assert await convert_document_isolated_async(b"", "second.docx") == "gated"
    assert _parked_pid() != worker.process.pid


async def test_convert_input_async_when_the_job_finishes_then_the_worker_is_parked_and_the_spool_is_deleted_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a spooled input that a warm worker reads
    monkeypatch.setattr(runtime, "convert_job", gated_job)
    calls = count_cleanups(monkeypatch)
    source = await owned_input(b"")
    spool = source.path.parent
    # When
    with source:
        assert await convert_document_input_async(source, "first.docx") == "gated"
    # Then the worker is idle again, and the input went exactly once
    _ = _parked()
    assert not spool.exists()
    assert calls[str(spool)] == 1


async def test_convert_input_async_when_cancelled_mid_parse_then_the_spool_stays_until_the_worker_is_killed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a warm worker that has started a job, reading a spooled input, that it will not finish
    monkeypatch.setattr(runtime, "convert_job", gated_job)
    calls = count_cleanups(monkeypatch)
    _ = await convert_document_isolated_async(b"", "first.docx")
    worker = _parked()
    started = _observe_job_start(monkeypatch)
    source = await owned_input(str(_make_gate(tmp_path, "never")).encode())
    spool = source.path.parent
    present_when_killed: list[bool] = []
    discard = runtime._discard

    def observed_discard(busy: runtime._WarmWorker) -> bool:
        present_when_killed.append(spool.exists())
        return discard(busy)

    monkeypatch.setattr(runtime, "_discard", observed_discard)
    with source:
        task = asyncio.create_task(convert_document_input_async(source, "stuck.docx"))
        assert await asyncio.to_thread(started.wait, 60), "the worker never started the job"
        # When
        _ = task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 30)
    # Then the worker was killed while its input was still there, and the input went once, afterwards
    assert present_when_killed == [True]
    _assert_worker_discarded(worker)
    assert not spool.exists()
    assert calls[str(spool)] == 1


def test_convert_when_a_parked_worker_was_killed_then_the_next_job_runs_on_a_new_one() -> None:
    # Given
    docx = _fixture("supported.docx")
    _ = convert_document_isolated(docx, "supported.docx")
    pid = _parked_pid()
    # When
    os.kill(pid, signal.SIGKILL)
    # Then
    assert "Quarterly Report" in convert_document_isolated(docx, "supported.docx")
    assert _parked_pid() != pid


async def test_convert_async_when_the_busy_worker_is_killed_then_the_job_fails_and_the_next_gets_a_new_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a warm worker that has started a job it will not finish
    monkeypatch.setattr(runtime, "convert_job", gated_job)
    _ = await convert_document_isolated_async(b"", "first.docx")
    pid = _parked_pid()
    started = _observe_job_start(monkeypatch)
    gate = _make_gate(tmp_path, "never")
    task = asyncio.create_task(convert_document_isolated_async(str(gate).encode(), "stuck.docx"))
    assert await asyncio.to_thread(started.wait, 60), "the worker never started the job"
    # When
    os.kill(pid, signal.SIGKILL)
    # Then
    with pytest.raises(DocumentParseError, match=f"exited with code {-signal.SIGKILL}"):
        await asyncio.wait_for(task, 30)
    assert not runtime._IDLE_WORKERS
    _assert_slots_free()
    assert await convert_document_isolated_async(b"", "second.docx") == "gated"
    assert _parked_pid() != pid


async def test_convert_when_a_worker_idles_past_its_limit_then_it_exits_and_the_next_job_gets_a_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a worker that idles out after half a second
    monkeypatch.setattr(runtime, "WORKER_IDLE_SECONDS", 0.5)
    docx = _fixture("supported.docx")
    _ = await convert_document_isolated_async(docx, "supported.docx")
    worker = _parked()
    # When
    await asyncio.to_thread(worker.process.join, 30)
    # Then it left on its own, and the next document gets a new worker
    assert worker.process.exitcode == 0
    assert "Quarterly Report" in await convert_document_isolated_async(docx, "supported.docx")
    assert _parked_pid() != worker.process.pid


async def test_shutdown_when_workers_are_parked_and_busy_then_no_worker_process_remains(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given two warm workers: two jobs that ran side by side have finished, and a third now holds one of them
    monkeypatch.setattr(runtime, "convert_job", gated_job)
    gates = [_make_gate(tmp_path, f"gate-{number}") for number in range(3)]
    both_started = _observe_job_start(monkeypatch, jobs=2)
    pair = asyncio.gather(
        *(
            convert_document_isolated_async(str(gate).encode(), f"{number}.docx")
            for number, gate in enumerate(gates[:2])
        )
    )
    assert await asyncio.to_thread(both_started.wait, 60), "the two workers never started their jobs"
    for gate in gates[:2]:
        await asyncio.wait_for(asyncio.to_thread(_open_gate, gate), 30)
    _ = await pair
    workers = list(runtime._IDLE_WORKERS)
    assert len(workers) == 2
    started = _observe_job_start(monkeypatch)
    busy = asyncio.create_task(convert_document_isolated_async(str(gates[2]).encode(), "busy.docx"))
    assert await asyncio.to_thread(started.wait, 60), "the worker never started the job"
    assert len(runtime._IDLE_WORKERS) == 1
    try:
        # When
        await asyncio.wait_for(runtime.shutdown_document_parser(), 30)
        with pytest.raises(DocumentParseError, match="stopped"):
            await asyncio.wait_for(busy, 30)
        # Then
        assert not runtime._IDLE_WORKERS
        alive = {child.pid for child in mp.active_children()}
        for worker in workers:
            assert worker.process.exitcode is not None
            assert worker.process.pid not in alive
    finally:
        runtime.reopen_document_parser()


def test_convert_when_a_parked_worker_declines_a_job_its_cpu_ceiling_cannot_fit_then_a_new_worker_runs_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a worker spawned for two 30 s jobs on one CPU: its CPU ceiling has no room for a 120 s job
    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_CPUS", 1)
    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_WORKER_MAX_JOBS", 2)
    docx = _fixture("supported.docx")
    _ = convert_document_isolated(docx, "first.docx", timeout_seconds=30)
    first = _parked()
    # When
    text = convert_document_isolated(docx, "second.docx", timeout_seconds=120)
    # Then
    assert "Quarterly Report" in text
    assert first.process.exitcode is not None
    assert _parked_pid() != first.process.pid


@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(b"\x00\x00", id="half-a-length"),
        pytest.param(struct.pack("!i", 200) + b"{", id="a-length-and-one-byte"),
        pytest.param(struct.pack("!i", 20), id="a-length-and-no-body"),
        pytest.param(struct.pack("!i", 1000) + b"x" * 1000, id="a-body-over-the-event-limit"),
        pytest.param(struct.pack("!i", 8) + b"not json", id="a-whole-frame-that-is-no-event"),
    ],
)
def test_convert_when_a_worker_sends_a_broken_frame_then_the_job_fails_and_the_worker_is_killed(
    monkeypatch: pytest.MonkeyPatch, frame: bytes
) -> None:
    # Given a worker that answers with that frame, and stays alive
    workers = _spawned_workers(monkeypatch)
    monkeypatch.setattr(runtime, "serve_parse_jobs", frame_worker)
    # When / Then: the parse thread is not left reading for the rest of the frame
    with pytest.raises(DocumentParseError):
        _ = convert_document_isolated(frame.hex().encode(), "report.docx")
    _assert_worker_discarded(workers[0])


@pytest.mark.parametrize(
    "events",
    [
        pytest.param([["started", 1, False]], id="started-for-another-job"),
        pytest.param([["declined", 1, False]], id="declined-another-job"),
        pytest.param([["done", 0, True]], id="done-before-started"),
        pytest.param([["started", 0, False], ["started", 0, False]], id="started-twice"),
        pytest.param([["started", 0, False], ["done", 1, True]], id="done-for-another-job"),
    ],
)
def test_convert_when_a_worker_answers_out_of_sequence_then_the_job_fails_and_the_worker_is_killed(
    monkeypatch: pytest.MonkeyPatch, events: list[list[object]]
) -> None:
    # Given a worker that answers with those events, and stays alive
    workers = _spawned_workers(monkeypatch)
    monkeypatch.setattr(runtime, "serve_parse_jobs", events_worker)
    # When / Then
    with pytest.raises(DocumentParseError):
        _ = convert_document_isolated(json.dumps(events).encode(), "report.docx")
    _assert_worker_discarded(workers[0])


@pytest.mark.parametrize(
    ("answer", "expected"),
    [("result", "late result"), ("scanned", ScannedDocumentError)],
    ids=["a-result", "a-typed-failure"],
)
def test_convert_when_a_worker_dies_after_writing_its_answer_then_the_answer_is_not_lost(
    monkeypatch: pytest.MonkeyPatch, answer: str, expected: str | type[DocumentParseError]
) -> None:
    # Given a worker that is killed (as RLIMIT_CPU would) after it wrote its answer and before it said done
    workers = _spawned_workers(monkeypatch)
    monkeypatch.setattr(runtime, "serve_parse_jobs", dies_before_done_worker)
    # When / Then: the caller gets what a one-shot child's files would have given it, not the exit code
    if isinstance(expected, str):
        assert convert_document_isolated(answer.encode(), "report.docx") == expected
    else:
        with pytest.raises(expected):
            _ = convert_document_isolated(answer.encode(), "report.docx")
    _assert_worker_discarded(workers[0])


def test_convert_when_a_parked_worker_has_sent_bytes_unasked_then_the_next_job_gets_a_new_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a worker that claims to be fit and sends one more event after its done, which the parent has not read
    workers = _spawned_workers(monkeypatch)
    monkeypatch.setattr(runtime, "serve_parse_jobs", stray_bytes_worker)
    assert convert_document_isolated(b"first", "first.docx") == "served"
    first = _parked()
    assert first.conn.poll(30), "the stray event never arrived"
    # When another job comes (it may be another tenant's)
    text = convert_document_isolated(b"second", "second.docx")
    # Then the stray bytes are not read as its answer: it runs on a new worker
    assert text == "served"
    assert len(workers) == 2
    assert first.process.exitcode is not None
    assert _parked_pid() != first.process.pid


@pytest.mark.parametrize(("document_timeout", "kept"), [(30.0, True), (0.0, False)], ids=["inside-it", "past-it"])
def test_convert_when_a_worker_claims_fit_after_a_job_past_doclings_time_limit_then_it_is_not_kept(
    monkeypatch: pytest.MonkeyPatch, document_timeout: float, kept: bool
) -> None:
    # Given a worker that says it is fit after every job
    workers = _spawned_workers(monkeypatch)
    monkeypatch.setattr(runtime, "convert_job", gated_job)
    options = ParseOptions(
        cpus=1, artifacts_path="", document_timeout_seconds=document_timeout, max_pages=1, max_file_bytes=1
    )
    # When a job takes as long as docling's own limit allows it, or longer
    text = runtime._run_isolated(
        b"",
        "report.docx",
        runtime.convert_worker,
        WorkerRequest(options, 30),
        timeout_seconds=30,
        warm=True,
    )
    # Then the parent does not take the worker's word for it
    assert text == "gated"
    if kept:
        assert _parked_pid() == workers[0].process.pid
    else:
        _assert_worker_discarded(workers[0])


def test_convert_when_the_worker_says_it_is_unfit_then_the_result_is_delivered_and_the_worker_is_discarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a worker whose job ends with fit=False
    workers = _spawned_workers(monkeypatch)
    monkeypatch.setattr(runtime, "convert_job", unfit_job)
    # When
    text = convert_document_isolated(b"", "report.docx")
    # Then
    assert text == "unfit"
    _assert_worker_discarded(workers[0])
    monkeypatch.setattr(runtime, "convert_job", gated_job)
    assert convert_document_isolated(b"", "next.docx") == "gated"
    assert _parked_pid() != workers[0].process.pid


@pytest.mark.parametrize("job", [thread_job, busy_pool_job], ids=["a-thread", "a-pool-task"])
def test_convert_when_a_job_leaves_work_running_then_the_worker_is_retired_and_the_next_job_gets_a_new_one(
    monkeypatch: pytest.MonkeyPatch, job: WarmJob
) -> None:
    # Given a job that returns while some of its own work still runs
    workers = _spawned_workers(monkeypatch)
    monkeypatch.setattr(runtime, "convert_job", job)
    # When
    text = convert_document_isolated(b"", "report.docx")
    # Then its result is delivered and the worker is not kept for a document that would share its CPUs
    assert text == "left running"
    _assert_worker_discarded(workers[0])
    monkeypatch.setattr(runtime, "convert_job", gated_job)
    assert convert_document_isolated(b"", "next.docx") == "gated"
    assert _parked_pid() != workers[0].process.pid


def test_convert_when_a_job_only_used_a_thread_pool_then_the_worker_stays_parked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given jobs that use a pool which outlives them, as docling's model threads do
    monkeypatch.setattr(runtime, "convert_job", pool_job)
    assert convert_document_isolated(b"", "first.docx") == "pooled"
    pid = _parked_pid()
    # When / Then: the pool's idle worker is not work left running
    assert convert_document_isolated(b"", "second.docx") == "pooled"
    assert _parked_pid() == pid
    assert _parked().jobs == 2


def test_convert_when_a_timed_out_worker_cannot_be_killed_then_its_slot_and_files_stay_quarantined(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a worker whose death cannot be confirmed
    monkeypatch.setattr(runtime, "convert_job", gated_job)
    scratch_dirs = _scratch_dirs(monkeypatch, tmp_path)
    workers = _spawned_workers(monkeypatch)
    kill = runtime.kill_process
    monkeypatch.setattr(runtime, "kill_process", lambda _process: False)
    # When its job times out
    with pytest.raises(DocumentParseTimeoutError) as raised:
        _ = convert_document_isolated(str(_make_gate(tmp_path, "never")).encode(), "stuck.docx", timeout_seconds=0.5)
    quarantined = runtime._QUARANTINED_JOBS.pop()
    try:
        # Then neither the slot nor the job's files are given back, and the worker is not parked
        assert not raised.value.child_reaped
        assert quarantined.process is workers[0].process
        assert len(scratch_dirs()) == 1
        assert _free_slots() == runtime.PARSE_SLOTS - 1
        assert not runtime._IDLE_WORKERS
    finally:
        # When the reaper confirms the kill, the files go and the slot returns
        monkeypatch.setattr(runtime, "kill_process", kill)
        runtime._reap_quarantine((quarantined,))
    assert quarantined.process.exitcode is not None
    assert not scratch_dirs()
    _assert_slots_free()


async def test_park_when_the_parser_was_shut_down_then_the_worker_is_not_kept_until_a_new_run() -> None:
    # Given a fit worker, and a job of the lane that is about to close
    run = runtime._new_run("parse")
    worker, child_end = runtime._new_warm_worker(_SHORT_JOB, 50)
    try:
        # When the parser is shut down, and reopened
        await asyncio.wait_for(runtime.shutdown_document_parser(), 30)
        # Then the closed lane's job does not park it, neither before nor after the lane reopens
        assert not runtime._park(worker, run)
        runtime.reopen_document_parser()
        assert not runtime._park(worker, run)
        assert not runtime._IDLE_WORKERS
        assert runtime._park(worker, runtime._new_run("parse"))
        assert _parked() is worker
    finally:
        runtime.reopen_document_parser()
        runtime._IDLE_WORKERS.clear()
        worker.conn.close()
        child_end.close()


def _burn_job(src_path: str, _filename: str, out_path: str, _err_path: str, _request: WorkerRequest) -> bool:
    """A job that keeps one CPU busy for the seconds of CPU time written in its input."""
    until = time.process_time() + float(Path(src_path).read_text(encoding="utf-8"))
    # The CPU clock is read only now and then: on macOS a thread that reads it all the time is never stopped by
    # RLIMIT_CPU.
    spins = 0
    while spins % 100_000 or time.process_time() < until:
        spins += 1
    _ = Path(out_path).write_text("done", encoding="utf-8")
    return True


def _start_worker(limits: WarmLimits) -> tuple[BaseProcess, Connection[ParseJob, object]]:
    parent_end, child_end = runtime._worker_pipe()
    process = mp.get_context("spawn").Process(target=serve_parse_jobs, args=(child_end, _burn_job, limits), daemon=True)
    process.start()
    child_end.close()
    return process, parent_end


def _run_job(
    conn: Connection[ParseJob, object], root: Path, seq: int, cpu_seconds: float, request: WorkerRequest
) -> list[WorkerEvent]:
    """Hand one job to a worker and collect its events until it finishes, declines it, or exits."""
    src = root / f"{seq}.txt"
    _ = src.write_text(str(cpu_seconds), encoding="utf-8")
    conn.send(ParseJob(seq, str(src), "job.txt", str(root / f"{seq}.md"), str(root / f"{seq}.json"), request))
    events: list[WorkerEvent] = []
    while conn.poll(60):
        try:
            events.append(decode_worker_event(conn.recv_bytes()))
        except EOFError:
            break
        if events[-1].kind != "started":
            break
    return events


def _stop_worker(process: BaseProcess, conn: Connection[ParseJob, object]) -> None:
    conn.close()
    process.join(10)
    if process.is_alive():
        process.kill()
        process.join()


def test_serve_parse_jobs_when_jobs_add_up_past_one_allowance_then_rlimit_cpu_spares_the_worker(
    tmp_path: Path,
) -> None:
    # Given a worker whose every job may use 6 s of CPU time
    assert job_cpu_allowance(_SHORT_JOB) == 6
    process, conn = _start_worker(WarmLimits(cpus=1, cpu_ceiling_seconds=600, idle_seconds=60))
    try:
        # When five jobs use 7.5 s of CPU time between them, more than one allowance
        for seq in range(1, 6):
            # Then every one finishes in the same, still living process
            assert _run_job(conn, tmp_path, seq, 1.5, _SHORT_JOB) == [
                WorkerEvent("started", seq),
                WorkerEvent("done", seq, fit=True),
            ]
        assert process.is_alive()
    finally:
        _stop_worker(process, conn)


def test_serve_parse_jobs_when_a_job_spins_then_rlimit_cpu_stops_the_worker(tmp_path: Path) -> None:
    # Given a worker that has served a job
    process, conn = _start_worker(WarmLimits(cpus=1, cpu_ceiling_seconds=600, idle_seconds=60))
    try:
        assert _run_job(conn, tmp_path, 1, 1.5, _SHORT_JOB)[-1] == WorkerEvent("done", 1, fit=True)
        # When the next job never stops computing
        events = _run_job(conn, tmp_path, 2, math.inf, _SHORT_JOB)
        # Then its own CPU allowance, not the lifetime ceiling, ends it
        assert events == [WorkerEvent("started", 2)]
        process.join(30)
        assert process.exitcode == -signal.SIGXCPU
    finally:
        _stop_worker(process, conn)


def test_serve_parse_jobs_when_a_used_worker_cannot_fit_the_next_job_under_its_ceiling_then_it_declines(
    tmp_path: Path,
) -> None:
    # Given a 20 s ceiling and jobs that may each use 25 s of CPU time
    long_job = WorkerRequest(_ONE_CPU, 20.0)
    assert job_cpu_allowance(long_job) > 20
    process, conn = _start_worker(WarmLimits(cpus=1, cpu_ceiling_seconds=20, idle_seconds=60))
    try:
        # When / Then: a new worker runs its first job under what the ceiling leaves, like a one-shot child
        assert _run_job(conn, tmp_path, 1, 0, long_job)[-1] == WorkerEvent("done", 1, fit=True)
        # and declines the second instead of starting it, then exits
        assert _run_job(conn, tmp_path, 2, 0, long_job) == [WorkerEvent("declined", 2)]
        process.join(30)
        assert process.exitcode == 0
        assert not (tmp_path / "2.md").exists()
    finally:
        _stop_worker(process, conn)


def test_serve_parse_jobs_when_the_parent_closes_the_pipe_then_the_worker_exits(tmp_path: Path) -> None:
    process, conn = _start_worker(WarmLimits(cpus=1, cpu_ceiling_seconds=600, idle_seconds=60))
    assert _run_job(conn, tmp_path, 1, 0, _SHORT_JOB)[-1] == WorkerEvent("done", 1, fit=True)
    conn.close()
    process.join(30)
    assert process.exitcode == 0


@pytest.mark.parametrize(
    ("max_resident_bytes", "fit"), [(1 << 40, True), (1, False)], ids=["under-the-limit", "over-the-limit"]
)
def test_serve_parse_jobs_when_the_process_holds_more_memory_than_its_limit_then_the_worker_says_it_is_unfit(
    tmp_path: Path, max_resident_bytes: int, fit: bool
) -> None:
    # Given a worker held to that much resident memory
    limits = WarmLimits(cpus=1, cpu_ceiling_seconds=600, idle_seconds=60, max_resident_bytes=max_resident_bytes)
    process, conn = _start_worker(limits)
    try:
        # When a job finishes
        events = _run_job(conn, tmp_path, 1, 0, _SHORT_JOB)
        # Then its result stands, and the worker retires itself only when it is over the limit
        assert events == [WorkerEvent("started", 1), WorkerEvent("done", 1, fit=fit)]
        assert (tmp_path / "1.md").read_text(encoding="utf-8") == "done"
        if fit:
            assert process.is_alive()
        else:
            process.join(30)
            assert process.exitcode == 0
    finally:
        _stop_worker(process, conn)


def test_convert_job_when_a_document_fails_typed_then_the_process_stays_fit(tmp_path: Path) -> None:
    # Given
    src = tmp_path / "in.bin"
    _ = src.write_bytes(_fixture("malformed.docx"))
    out, err = tmp_path / "out.md", tmp_path / "err.json"
    # When
    fit = convert_job(str(src), "malformed.docx", str(out), str(err), WorkerRequest(parse_options(), 45))
    # Then
    assert fit
    assert not out.exists()
    assert "MalformedDocumentError" in err.read_text(encoding="utf-8")


def test_convert_job_when_the_parse_ran_into_doclings_time_limit_then_the_process_is_unfit(tmp_path: Path) -> None:
    # Given a budget docling's own time limit has used up before the job begins
    src = tmp_path / "in.bin"
    _ = src.write_bytes(_fixture("supported.docx"))
    out, err = tmp_path / "out.md", tmp_path / "err.json"
    request = WorkerRequest(
        ParseOptions(cpus=1, artifacts_path="", document_timeout_seconds=0, max_pages=1, max_file_bytes=1 << 20), 45
    )
    # When / Then
    assert not convert_job(str(src), "supported.docx", str(out), str(err), request)
    assert "Quarterly Report" in out.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("raw", "event"),
    [
        (b'{"kind": "started", "seq": 7, "fit": false}', WorkerEvent("started", 7)),
        (b'{"kind": "done", "seq": 7, "fit": true}', WorkerEvent("done", 7, fit=True)),
        (b'{"kind": "declined", "seq": 7, "fit": false}', WorkerEvent("declined", 7)),
    ],
)
def test_decode_worker_event_when_valid_then_returns_the_event(raw: bytes, event: WorkerEvent) -> None:
    assert decode_worker_event(raw) == event


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"[]",
        b'{"kind": "exploded", "seq": 7, "fit": false}',
        b'{"kind": "done", "seq": true, "fit": true}',
        b'{"kind": "done", "seq": "7", "fit": true}',
        b'{"kind": "done", "seq": 7, "fit": 1}',
        b'{"kind": "done", "seq": 7}',
    ],
)
def test_decode_worker_event_when_unreadable_then_raises_value_error(raw: bytes) -> None:
    with pytest.raises(ValueError):
        _ = decode_worker_event(raw)


@pytest.mark.usefixtures("docling_weights")
def test_converter_cache_when_documents_were_read_then_holds_converters_and_pipelines_only() -> None:
    """After a PDF, a DOCX and a PPTX were read twice, nothing the converter cache reaches is document data.

    "Reaches" is every object ``gc.get_referents`` leads to from ``docling_adapter._converters``, in this process, which
    parsed through the same module cache a worker uses. Nothing there is a conversion result, input document, backend or
    page, a page image (PIL, or a uint8 image array), nor a string or bytes holding a line of the converted text or a
    stretch of an input file. What native code (pdfium, torch) keeps outside Python objects is not seen.
    """
    import numpy as np
    from docling.backend.abstract_backend import AbstractDocumentBackend
    from docling.datamodel.base_models import Page
    from docling.datamodel.document import ConversionResult, InputDocument
    from docling.document_converter import DocumentConverter
    from docling.pipeline.base_pipeline import BasePipeline
    from docling_core.types.doc.document import DoclingDocument
    from PIL import Image

    # Given
    names = ("supported.pdf", "table_image.pdf", "supported.docx", "supported.pptx")
    texts = [convert_document(_fixture(name), name) for name in names]
    pdf_converter = docling_adapter._converters[DocumentType.PDF][1]
    # When the same types are read again
    for name in names:
        _ = convert_document(_fixture(name), f"again{Path(name).suffix}")
    # Then the converter was reused, and nothing the cache reaches is a document
    assert docling_adapter._converters[DocumentType.PDF][1] is pdf_converter
    for _, converter in docling_adapter._converters.values():
        assert isinstance(converter, DocumentConverter)
        assert all(isinstance(pipeline, BasePipeline) for pipeline in converter.initialized_pipelines.values())
    lines = {line.strip() for text in texts for line in text.splitlines() if len(line.strip()) >= 8}
    chunks = [data[len(data) // 2 :][:48] for data in map(_fixture, names)]
    documents = (ConversionResult, InputDocument, DoclingDocument, AbstractDocumentBackend, Page, Image.Image)
    for reached in _reachable(docling_adapter._converters):
        assert not isinstance(reached, documents)
        assert not (isinstance(reached, np.ndarray) and reached.ndim >= 3 and reached.dtype == np.uint8)
        if isinstance(reached, (str, bytes, bytearray)):
            held = reached if isinstance(reached, str) else bytes(reached).decode("latin-1")
            assert not any(line in held for line in lines)
            assert not (isinstance(reached, (bytes, bytearray)) and any(chunk in reached for chunk in chunks))


def _reachable(root: object) -> list[object]:
    """Every object reachable from ``root``, without following modules, classes or functions into global state."""
    import gc
    import types

    opaque = (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.CodeType)
    seen: set[int] = set()
    found: list[object] = []
    pending: list[object] = [root]
    while pending:
        item = pending.pop()
        if id(item) in seen or isinstance(item, opaque):
            continue
        seen.add(id(item))
        found.append(item)
        pending.extend(gc.get_referents(item))
    return found
