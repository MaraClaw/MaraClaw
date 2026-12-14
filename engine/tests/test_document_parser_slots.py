"""The parse lane runs as many jobs as its memory budget allows; a job past that waits its turn and never fails for it."""

from __future__ import annotations

import asyncio
import hashlib
import json
import stat
import tempfile
import tracemalloc
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Semaphore, Thread
from typing import override

import pytest

from app.config import get_settings
from app.core.thread_slots import ThreadSlots
from app.services.document_parser import child_workers, runtime, service as parser_service
from app.services.document_parser.child_workers import WorkerRequest
from app.services.document_parser.errors import DocumentTooLargeError, EncryptedDocumentError
from document_input_fixtures import BytesStream, GeneratedStream, HeldParseLane, count_cleanups, owned_input
from materialize_fixtures import temp_files

A_DAY_SECONDS = 24 * 60 * 60


@dataclass
class GatedParser:
    """Fake children that write their output at once and stay alive until the gate named after their document opens."""

    gates: dict[str, Event]
    started: Semaphore = field(default_factory=lambda: Semaphore(0))
    order: list[str] = field(default_factory=list)

    def open_all(self) -> None:
        for gate in self.gates.values():
            gate.set()


class GatedChild:
    pid: int | None = None
    exitcode: int | None = 0

    def __init__(self, parser: GatedParser, target: Callable[..., object], args: tuple[object, ...]) -> None:
        self.parser, self.target, self.args = parser, target, args
        self.name = str(args[1])

    def start(self) -> None:
        _ = self.target(*self.args)
        self.parser.order.append(self.name)
        self.parser.started.release()

    def join(self, timeout: float | None = None) -> None:
        _ = self.parser.gates[self.name].wait(timeout)

    def is_alive(self) -> bool:
        return not self.parser.gates[self.name].is_set()

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


def use_gated_parser(monkeypatch: pytest.MonkeyPatch, names: list[str]) -> GatedParser:
    parser = GatedParser({name: Event() for name in names})

    def echo_worker(_src: str, _filename: str, out: str, _err: str, _request: WorkerRequest) -> None:
        _ = Path(out).write_text("parsed", encoding="utf-8")

    class Context:
        def Process(self, **kwargs: object) -> GatedChild:  # noqa: N802
            target, args = kwargs["target"], kwargs["args"]
            assert callable(target)
            assert isinstance(args, tuple)
            return GatedChild(parser, target, args)

    monkeypatch.setattr(runtime, "convert_worker", echo_worker)
    monkeypatch.setattr(runtime, "ocr_worker", echo_worker)
    monkeypatch.setattr(runtime.mp, "get_context", lambda _: Context())
    # These fakes stand in for a one-shot child; warm workers have real-process tests of their own.
    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_WORKER_MAX_JOBS", 0)
    return parser


async def queue_parse(name: str) -> asyncio.Task[str]:
    """Start a parse and let it reach its slot, so the jobs of a test arrive in the order they were started."""
    task = asyncio.create_task(runtime.convert_document_isolated_async(b"document", name, timeout_seconds=30))
    await asyncio.sleep(0)
    return task


@contextmanager
def clock_ahead(monkeypatch: pytest.MonkeyPatch, seconds: float) -> Generator[None]:
    loop = asyncio.get_running_loop()
    ahead = loop.time() + seconds
    with monkeypatch.context() as patch:
        patch.setattr(loop, "time", lambda: ahead)
        yield


async def let_a_day_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any timer set before this call is due once the loop's clock has jumped; a few turns let its callbacks run."""
    with clock_ahead(monkeypatch, A_DAY_SECONDS):
        for _ in range(5):
            await asyncio.sleep(0)


async def next_start(parser: GatedParser) -> None:
    assert await asyncio.to_thread(parser.started.acquire, True, 10), "no job started"


class RecordingSlots(ThreadSlots):
    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.requests: list[tuple[bool, float | None]] = []
        self.asked = Event()

    @override
    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        self.requests.append((blocking, timeout))
        self.asked.set()
        return super().acquire(blocking, timeout)


@pytest.mark.parametrize(("memory_gib", "slots"), [(1, 1), (2, 1), (3, 1), (4, 2), (5, 2), (6, 3), (12, 6), (256, 128)])
def test_parse_slots_when_a_memory_budget_is_given_then_it_is_one_slot_per_two_gib_and_at_least_one(
    memory_gib: int, slots: int
) -> None:
    assert runtime.parse_slots(memory_gib) == slots


async def test_convert_when_more_jobs_than_slots_then_they_are_served_in_arrival_order_and_none_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slots = runtime.PARSE_SLOTS
    names = [f"doc{index}.docx" for index in range(slots + 3)]
    parser = use_gated_parser(monkeypatch, names)
    jobs = [await queue_parse(name) for name in names]
    try:
        for _ in range(slots):
            await next_start(parser)
        assert set(parser.order) == set(names[:slots])
        assert runtime._CONVERT_PERMITS.snapshot() == (slots, 3)
        await let_a_day_pass(monkeypatch)
        assert not any(job.done() for job in jobs)
        for position, name in enumerate(names[slots:]):
            parser.gates[names[position]].set()
            await next_start(parser)
            assert parser.order[-1] == name
            assert runtime._CONVERT_PERMITS.snapshot() == (slots, 2 - position)
    finally:
        parser.open_all()
    assert await asyncio.wait_for(asyncio.gather(*jobs), 10) == ["parsed"] * len(names)
    assert runtime._CONVERT_PERMITS.snapshot() == (0, 0)


async def test_convert_when_a_queued_job_is_cancelled_then_it_leaves_the_queue_and_holds_no_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slots = runtime.PARSE_SLOTS
    running_names = [f"run{index}.docx" for index in range(slots)]
    queued_names = ["first.docx", "dropped.docx", "last.docx"]
    parser = use_gated_parser(monkeypatch, [*running_names, *queued_names])
    running = [await queue_parse(name) for name in running_names]
    for _ in range(slots):
        await next_start(parser)
    first, dropped, last = [await queue_parse(name) for name in queued_names]
    try:
        assert runtime._CONVERT_PERMITS.snapshot() == (slots, 3)
        dropped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dropped
        assert runtime._CONVERT_PERMITS.snapshot() == (slots, 2)
        parser.gates[running_names[0]].set()
        await next_start(parser)
        assert parser.order[-1] == "first.docx"
        parser.gates["first.docx"].set()
        await next_start(parser)
        assert parser.order[-1] == "last.docx"
    finally:
        parser.open_all()
    assert await asyncio.wait_for(asyncio.gather(*running, first, last), 10) == ["parsed"] * (slots + 2)
    assert "dropped.docx" not in parser.order
    assert runtime._CONVERT_PERMITS.snapshot() == (0, 0)


async def test_ocr_document_isolated_async_when_the_ocr_lane_is_busy_then_the_run_waits_for_it_without_a_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = use_gated_parser(monkeypatch, ["holder.pdf", "waiter.pdf"])
    holder = asyncio.create_task(runtime.ocr_document_isolated_async(b"holder", "holder.pdf", max_pages=1))
    await next_start(parser)
    waiter = asyncio.create_task(runtime.ocr_document_isolated_async(b"waiter", "waiter.pdf", max_pages=1))
    await asyncio.sleep(0)
    try:
        assert runtime._OCR_PERMITS.snapshot() == (1, 1)
        await let_a_day_pass(monkeypatch)
        assert not waiter.done()
        parser.gates["holder.pdf"].set()
        await next_start(parser)
        assert parser.order == ["holder.pdf", "waiter.pdf"]
    finally:
        parser.open_all()
    assert await asyncio.wait_for(asyncio.gather(holder, waiter), 10) == ["parsed", "parsed"]
    assert runtime._OCR_PERMITS.snapshot() == (0, 0)


def test_convert_document_isolated_when_every_slot_is_taken_then_it_blocks_without_a_limit_until_one_frees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = use_gated_parser(monkeypatch, ["late.docx"])
    parser.open_all()
    permits = RecordingSlots(1)
    monkeypatch.setattr(runtime, "_CONVERT_PERMITS", permits)
    assert permits.acquire(blocking=False)
    permits.requests.clear()
    permits.asked.clear()
    results: list[str] = []
    caller = Thread(target=lambda: results.append(runtime.convert_document_isolated(b"document", "late.docx")))
    caller.start()
    try:
        assert permits.asked.wait(10), "the caller never asked for a slot"
    finally:
        permits.release()
        caller.join(10)
    assert not caller.is_alive()
    assert results == ["parsed"]
    assert permits.requests == [(True, None)]


@pytest.mark.parametrize("owned", [False, True])
async def test_convert_when_the_thread_for_a_queued_job_cannot_start_then_that_job_never_runs_and_later_ones_do(
    monkeypatch: pytest.MonkeyPatch, owned: bool
) -> None:
    # Given: the executor queues a work item before it starts the thread that would run it, so a start that fails
    # leaves the item behind after the caller got the error and took its slot and spool back
    calls = count_cleanups(monkeypatch)
    parser = use_gated_parser(monkeypatch, ["lost.docx", "later.docx"])
    parser.open_all()
    ran: list[str] = []

    def recording_worker(_src: str, filename: str, out: str, _err: str, _request: WorkerRequest) -> None:
        ran.append(filename)
        _ = Path(out).write_text("parsed", encoding="utf-8")

    monkeypatch.setattr(runtime, "convert_worker", recording_worker)
    permits = ThreadSlots(1)
    monkeypatch.setattr(runtime, "_CONVERT_PERMITS", permits)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="document-parser")
    monkeypatch.setattr(runtime, "_parser_threads", executor)
    refused = Event()
    start = Thread.start

    def refuse_the_first_start(thread: Thread) -> None:
        if thread.name.startswith("document-parser") and not refused.is_set():
            refused.set()
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(Thread, "start", refuse_the_first_start)
    running_before = set(runtime._RUNNING_JOBS)
    source = await owned_input(b"lost") if owned else None
    spool = None if source is None else source.path.parent

    async def lose() -> str:
        if source is None:
            return await runtime.convert_document_isolated_async(b"lost", "lost.docx", timeout_seconds=30)
        with source:
            return await runtime.convert_document_input_async(source, "lost.docx", timeout_seconds=30)

    try:
        # When
        with pytest.raises(RuntimeError, match="start new thread"):
            _ = await lose()
        assert permits.snapshot() == (0, 0)
        later = await runtime.convert_document_isolated_async(b"later", "later.docx", timeout_seconds=30)
    finally:
        executor.shutdown(wait=True)
    # Then: the thread the later job started found the abandoned item first and refused it
    assert later == "parsed"
    assert ran == ["later.docx"]
    assert permits.snapshot() == (0, 0)
    assert set(runtime._RUNNING_JOBS) == running_before
    if spool is not None:
        assert not spool.exists()
        assert calls[str(spool)] == 1


SPOOL_CHUNK_BYTES = 64 * 1024
LARGE_INPUT_BYTES = 32 * 1024 * 1024


def sample(size: int) -> bytes:
    """Bytes that differ from block to block, so a chunk written out of place changes the digest."""
    return (bytes(range(251)) * (size // 251 + 1))[:size]


@pytest.mark.parametrize(
    "size", [0, 1, SPOOL_CHUNK_BYTES - 1, SPOOL_CHUNK_BYTES, SPOOL_CHUNK_BYTES + 1, 3 * SPOOL_CHUNK_BYTES + 7]
)
async def test_prepare_document_input_when_streamed_then_the_spool_holds_the_bytes_with_their_size_and_digests(
    size: int,
) -> None:
    data = sample(size)
    source = await parser_service.prepare_document_input(
        BytesStream(data).read, 4 * SPOOL_CHUNK_BYTES, chunk_size=SPOOL_CHUNK_BYTES
    )
    with source:
        assert source.path.read_bytes() == data
        assert source.size_bytes == size
        assert source.sha256 == hashlib.sha256(data).hexdigest()
        assert source.md5 == hashlib.md5(data, usedforsecurity=False).hexdigest()
        assert source.head == data[:1024]
    assert not source.path.exists()


async def test_prepare_document_input_when_spooled_then_the_file_is_private_to_the_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    source = await parser_service.prepare_document_input(BytesStream(b"private").read)
    with source:
        assert source.path.parent.parent == tmp_path
        assert stat.S_IMODE(source.path.stat().st_mode) == 0o600
        assert stat.S_IMODE(source.path.parent.stat().st_mode) == 0o700


async def test_prepare_document_input_when_the_stream_ends_exactly_at_the_limit_then_it_is_accepted() -> None:
    limit = 3 * SPOOL_CHUNK_BYTES
    stream = GeneratedStream(limit)
    source = await parser_service.prepare_document_input(stream.read, limit, chunk_size=SPOOL_CHUNK_BYTES)
    with source:
        assert source.size_bytes == limit
    assert stream.served == limit


async def test_prepare_document_input_when_the_stream_passes_the_limit_then_it_reads_one_byte_past_and_leaves_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    limit = 3 * SPOOL_CHUNK_BYTES
    stream = GeneratedStream(limit + 10 * SPOOL_CHUNK_BYTES)
    with pytest.raises(DocumentTooLargeError) as exc:
        _ = await parser_service.prepare_document_input(stream.read, limit, chunk_size=SPOOL_CHUNK_BYTES)
    assert exc.value.size_bytes == limit + 1
    assert stream.served == limit + 1
    assert temp_files(tmp_path) == []


async def test_prepare_document_input_when_the_stream_fails_then_no_spool_is_left(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    reads = 0

    async def read(size: int = -1) -> bytes:
        nonlocal reads
        reads += 1
        if reads > 2:
            raise OSError("connection reset")
        return b"x" * size

    with pytest.raises(OSError, match="connection reset"):
        _ = await parser_service.prepare_document_input(read, 10 * SPOOL_CHUNK_BYTES, chunk_size=SPOOL_CHUNK_BYTES)
    assert temp_files(tmp_path) == []


async def test_prepare_document_input_when_cancelled_mid_stream_then_no_spool_is_left(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    stalled = asyncio.Event()
    reads = 0

    async def read(size: int = -1) -> bytes:
        nonlocal reads
        reads += 1
        if reads == 1:
            return b"x" * size
        stalled.set()
        await asyncio.Event().wait()
        return b""

    task = asyncio.create_task(
        parser_service.prepare_document_input(read, 10 * SPOOL_CHUNK_BYTES, chunk_size=SPOOL_CHUNK_BYTES)
    )
    await asyncio.wait_for(stalled.wait(), 5)
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        _ = await task
    assert temp_files(tmp_path) == []


def private_temp_dir(monkeypatch: pytest.MonkeyPatch, parent: Path) -> Path:
    """An empty directory that every ``tempfile`` call of the test uses, so a leaked spool is countable."""
    scratch = parent / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    return scratch


def stored_file(path: Path, data: bytes) -> Path:
    _ = path.write_bytes(data)
    return path


def sparse_file(path: Path, size: int) -> Path:
    with path.open("wb") as stream:
        _ = stream.truncate(size)
    return path


async def test_prepare_document_input_from_path_when_copied_then_the_spool_holds_the_file_with_its_digests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch = private_temp_dir(monkeypatch, tmp_path)
    data = sample(3 * parser_service.SPOOL_CHUNK_BYTES + 7)
    stored = stored_file(tmp_path / "stored.xlsx", data)
    # A file of exactly the limit is accepted.
    source = await parser_service.prepare_document_input_from_path(stored, len(data))
    with source:
        assert source.path != stored
        assert source.path.parent.parent == scratch
        assert source.path.read_bytes() == data
        assert source.size_bytes == len(data)
        assert source.sha256 == hashlib.sha256(data).hexdigest()
        assert source.md5 == hashlib.md5(data, usedforsecurity=False).hexdigest()
        assert source.head == data[:1024]
    assert temp_files(scratch) == []


async def test_prepare_document_input_from_path_when_the_file_is_over_the_limit_then_it_is_refused_by_its_size(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch = private_temp_dir(monkeypatch, tmp_path)
    chunk = parser_service.SPOOL_CHUNK_BYTES
    stored = sparse_file(tmp_path / "huge.xlsx", 5 * chunk)
    with pytest.raises(DocumentTooLargeError) as exc:
        _ = await parser_service.prepare_document_input_from_path(stored, 2 * chunk)
    # The size of the open file, not however far a copy got before it noticed.
    assert exc.value.size_bytes == 5 * chunk
    assert temp_files(scratch) == []


async def test_convert_when_a_large_input_is_queued_then_it_waits_on_a_private_spool_not_in_memory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    calls = count_cleanups(monkeypatch)
    lane = HeldParseLane()
    monkeypatch.setattr(runtime, "_CONVERT_PERMITS", lane)
    tracemalloc.start()
    try:
        source = await parser_service.prepare_document_input(GeneratedStream(LARGE_INPUT_BYTES).read)
        task = asyncio.create_task(runtime.convert_document_input_async(source, "queued.docx", timeout_seconds=30))
        await asyncio.wait_for(lane.waiting.wait(), 5)
        held = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    spool = source.path.parent
    try:
        assert lane.snapshot() == (1, 1)
        assert held < LARGE_INPUT_BYTES // 8
        assert source.path.stat().st_size == LARGE_INPUT_BYTES
        assert stat.S_IMODE(source.path.stat().st_mode) == 0o600
        assert stat.S_IMODE(spool.stat().st_mode) == 0o700
    finally:
        _ = task.cancel()
        with pytest.raises(asyncio.CancelledError):
            _ = await task
        lane.release()
    assert not spool.exists()
    assert calls[str(spool)] == 1
    assert lane.snapshot() == (0, 0)


async def test_convert_when_an_input_job_waits_among_bytes_jobs_then_arrival_order_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slots = runtime.PARSE_SLOTS
    running_names = [f"run{index}.docx" for index in range(slots)]
    later = ["first.docx", "owned.docx", "last.docx"]
    order = [*running_names, *later]
    parser = use_gated_parser(monkeypatch, order)
    running = [await queue_parse(name) for name in running_names]
    for _ in range(slots):
        await next_start(parser)
    first = await queue_parse("first.docx")
    source = await owned_input(b"document")
    owned = asyncio.create_task(runtime.convert_document_input_async(source, "owned.docx", timeout_seconds=30))
    await asyncio.sleep(0)
    last = await queue_parse("last.docx")
    try:
        assert runtime._CONVERT_PERMITS.snapshot() == (slots, 3)
        for position, name in enumerate(later):
            parser.gates[order[position]].set()
            await next_start(parser)
            assert parser.order[-1] == name
    finally:
        parser.open_all()
    assert await asyncio.wait_for(asyncio.gather(*running, first, owned, last), 10) == ["parsed"] * len(order)
    assert runtime._CONVERT_PERMITS.snapshot() == (0, 0)
    assert not source.path.parent.exists()


async def test_convert_input_when_the_parse_succeeds_then_the_spool_is_deleted_once_and_the_callers_exit_adds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = count_cleanups(monkeypatch)
    parser = use_gated_parser(monkeypatch, ["done.docx"])
    parser.open_all()
    source = await owned_input(b"document")
    spool = source.path.parent
    with source:
        assert await runtime.convert_document_input_async(source, "done.docx", timeout_seconds=30) == "parsed"
    assert not spool.exists()
    assert calls[str(spool)] == 1


async def test_convert_input_when_the_child_reports_a_typed_failure_then_the_caller_gets_that_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = use_gated_parser(monkeypatch, ["locked.docx"])
    parser.open_all()

    def locked_worker(_src: str, _filename: str, _out: str, err: str, _request: WorkerRequest) -> None:
        child_workers._write_worker_error(err, EncryptedDocumentError("locked"))

    monkeypatch.setattr(runtime, "convert_worker", locked_worker)
    source = await owned_input(b"document")
    with source, pytest.raises(EncryptedDocumentError):
        _ = await runtime.convert_document_input_async(source, "locked.docx", timeout_seconds=30)
    assert not source.path.parent.exists()


async def test_extract_xlsx_sheets_input_when_parsed_then_it_returns_the_sheets_and_deletes_the_spool_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = count_cleanups(monkeypatch)
    parser = use_gated_parser(monkeypatch, ["book.xlsx"])
    parser.open_all()
    sheets = [{"title": "Metrics", "rows": [["Month", "Revenue"]]}]

    def sheets_worker(_src: str, _filename: str, out: str, _err: str, _request: WorkerRequest) -> None:
        _ = Path(out).write_text(json.dumps(sheets), encoding="utf-8")

    monkeypatch.setattr(runtime, "xlsx_sheets_worker", sheets_worker)
    source = await owned_input(b"workbook")
    spool = source.path.parent
    with source:
        assert await runtime.extract_xlsx_sheets_input_async(source, "book.xlsx", timeout_seconds=30) == sheets
    assert not spool.exists()
    assert calls[str(spool)] == 1
