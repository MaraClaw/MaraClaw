from __future__ import annotations

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, override

import pytest

from app.config import get_settings
from app.core.thread_slots import ThreadSlots
from app.services.document_parser import DocumentParseError, runtime
from document_input_fixtures import count_cleanups, owned_input
from thread_lane_fixtures import forbid_shared_threads

if TYPE_CHECKING:
    from app.services.document_parser.service import OwnedDocumentInput


class ControlledProcess:
    pid: int | None = None
    exitcode: int | None = None

    def __init__(self, *, start_error: bool = False, join_error: bool = False) -> None:
        self.started = Event()
        self.cleaning = Event()
        self.allow_reap = Event()
        self.reaped = Event()
        self.start_error = start_error
        self.join_error = join_error
        self.alive = True
        self.root: Path | None = None

    def start(self) -> None:
        self.started.set()
        if self.start_error:
            self.pid = 123456789
            raise OSError("start failed after launch")

    def join(self, timeout: float | None = None) -> None:
        if self.join_error:
            self.join_error = False
            raise OSError("join failed")
        if self.cleaning.is_set():
            if self.allow_reap.wait(timeout):
                self.alive = False
                self.reaped.set()
        else:
            self.cleaning.wait(min(timeout or 0.01, 0.01))

    def is_alive(self) -> bool:
        return self.alive

    def terminate(self) -> None:
        self.cleaning.set()

    def kill(self) -> None:
        self.cleaning.set()


def bind_process(monkeypatch: pytest.MonkeyPatch, process: ControlledProcess) -> ThreadSlots:
    permits = ThreadSlots(1)

    class Context:
        def Process(self, **kwargs: object) -> ControlledProcess:  # noqa: N802
            args = kwargs["args"]
            assert isinstance(args, tuple)
            process.root = Path(str(args[0])).parent
            return process

    monkeypatch.setattr(runtime, "_CONVERT_PERMITS", permits)
    monkeypatch.setattr(runtime.mp, "get_context", lambda _: Context())
    # These fakes stand in for a one-shot child; warm workers have real-process tests of their own.
    monkeypatch.setattr(get_settings(), "DOCUMENT_PARSER_WORKER_MAX_JOBS", 0)
    return permits


async def wait_event(event: Event) -> None:
    assert await asyncio.to_thread(event.wait, 5), "lifecycle event was not reached"


@pytest.mark.parametrize("sheets", [False, True])
async def test_cancel_when_waiting_for_admission_never_starts_late_worker(
    monkeypatch: pytest.MonkeyPatch, sheets: bool
) -> None:
    # Given
    process = ControlledProcess()
    process.allow_reap.set()
    permits = bind_process(monkeypatch, process)
    assert permits.acquire(blocking=False)
    convert = runtime.extract_xlsx_sheets_isolated_async if sheets else runtime.convert_document_isolated_async
    task = asyncio.create_task(convert(b"document", "report.xlsx", timeout_seconds=0.1))
    await asyncio.sleep(0)
    assert permits.snapshot() == (1, 1)
    # When
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Then: the waiter left the queue, so the slot that frees up is nobody's
    assert permits.snapshot() == (1, 0)
    permits.release()
    assert permits.snapshot() == (0, 0)
    assert not process.started.is_set()
    assert permits.acquire(blocking=False)
    permits.release()


async def test_repeated_cancel_waits_for_reap_without_blocking_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    process = ControlledProcess()
    permits = bind_process(monkeypatch, process)
    task = asyncio.create_task(runtime.convert_document_isolated_async(b"document", "report.docx", timeout_seconds=0.2))
    await wait_event(process.started)
    # When
    task.cancel()
    await wait_event(process.cleaning)
    task.cancel()
    await asyncio.sleep(0)
    try:
        # Then
        assert not task.done(), "cancellation escaped before cleanup completed"
        assert not permits.acquire(blocking=False)
        assert process.root is not None
        assert process.root.exists()
    finally:
        process.allow_reap.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await wait_event(process.reaped)
    assert permits.acquire(timeout=1)
    permits.release()
    assert process.root is not None
    assert not process.root.exists()


@pytest.mark.parametrize("failure", ["start", "join"])
async def test_lifecycle_failure_cleans_worker_before_returning(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    # Given
    process = ControlledProcess(start_error=failure == "start", join_error=failure == "join")
    process.allow_reap.set()
    permits = bind_process(monkeypatch, process)
    # When
    with pytest.raises(DocumentParseError):
        await runtime.convert_document_isolated_async(b"document", "report.docx")
    # Then
    assert process.reaped.is_set()
    assert permits.acquire(blocking=False)
    permits.release()
    assert process.root is not None
    assert not process.root.exists()


async def test_unreaped_worker_quarantines_capacity_and_temporary_files(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    process = ControlledProcess()
    permits = bind_process(monkeypatch, process)
    monkeypatch.setattr(runtime, "kill_process", lambda _process: False)
    # When
    with pytest.raises(runtime.DocumentParseTimeoutError) as exc:
        await runtime.convert_document_isolated_async(b"document", "report.docx", timeout_seconds=0)
    # Then
    try:
        assert not exc.value.child_reaped
        assert not permits.acquire(blocking=False)
        assert process.root is not None
        assert process.root.exists()
        assert runtime._QUARANTINED_JOBS[-1].process is process
    finally:
        retained = runtime._QUARANTINED_JOBS.pop()
        assert retained.process is process
        process.alive = False
        retained.directory.cleanup()
        permits.release()


async def test_cancel_preserves_cancellation_when_cleanup_quarantines_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    process = ControlledProcess()
    permits = bind_process(monkeypatch, process)

    def failed_cleanup(_process: object) -> bool:
        process.cleaning.set()
        assert process.allow_reap.wait(5)
        return False

    monkeypatch.setattr(runtime, "kill_process", failed_cleanup)
    task = asyncio.create_task(runtime.convert_document_isolated_async(b"document", "report.docx"))
    await wait_event(process.started)
    # When
    task.cancel()
    await wait_event(process.cleaning)
    task.cancel()
    await asyncio.sleep(0)
    try:
        # Then
        assert not task.done()
        assert not permits.acquire(blocking=False)
    finally:
        process.allow_reap.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        retained = runtime._QUARANTINED_JOBS.pop()
        assert retained.process is process
        process.alive = False
        retained.directory.cleanup()
        permits.release()


async def test_shutdown_reaps_quarantine_and_refuses_queued_and_new_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    process = ControlledProcess()
    permits = bind_process(monkeypatch, process)
    kill = runtime.kill_process
    monkeypatch.setattr(runtime, "kill_process", lambda _: False)
    with pytest.raises(runtime.DocumentParseTimeoutError):
        await runtime.convert_document_isolated_async(b"document", "report.docx", timeout_seconds=0)
    assert process.root is not None
    assert process.root.exists()

    queued = asyncio.Event()

    async def convert() -> None:
        queued.set()
        _ = await runtime.convert_document_isolated_async(b"document", "queued.docx")

    pending = asyncio.create_task(convert())
    await queued.wait()
    process.allow_reap.set()
    monkeypatch.setattr(runtime, "kill_process", kill)
    try:
        with forbid_shared_threads(monkeypatch):
            await asyncio.wait_for(runtime.shutdown_document_parser(), 5)
        with pytest.raises(DocumentParseError, match="parser is closed"):
            await pending
        with pytest.raises(DocumentParseError, match="parser is closed"):
            await runtime.convert_document_isolated_async(b"document", "async.docx")
        with pytest.raises(DocumentParseError, match="parser is closed"):
            _ = runtime.convert_document_isolated(b"document", "sync.docx")
        assert process.reaped.is_set()
        assert not process.root.exists()
        assert not runtime._QUARANTINED_JOBS
    finally:
        runtime.reopen_document_parser()
    assert permits.acquire(blocking=False)
    permits.release()


async def test_start_failure_before_launch_restores_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    class UnstartedProcess(ControlledProcess):
        @override
        def start(self) -> None:
            raise OSError("could not launch")

    process = UnstartedProcess()
    permits = bind_process(monkeypatch, process)
    # When
    with pytest.raises(DocumentParseError):
        await runtime.convert_document_isolated_async(b"document", "report.docx")
    # Then
    assert not process.cleaning.is_set()
    assert permits.acquire(blocking=False)
    permits.release()
    assert process.root is not None
    assert not process.root.exists()


async def test_temporary_directory_failure_restores_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    process = ControlledProcess()
    permits = bind_process(monkeypatch, process)

    def fail_directory(*_args: object, **_kwargs: object) -> None:
        raise OSError("temporary disk unavailable")

    monkeypatch.setattr(runtime.tempfile, "TemporaryDirectory", fail_directory)
    # When
    with pytest.raises(DocumentParseError):
        await runtime.convert_document_isolated_async(b"document", "report.docx")
    # Then
    assert not process.started.is_set()
    assert permits.acquire(blocking=False)
    permits.release()


@pytest.mark.parametrize("sheets", [False, True])
async def test_cancel_when_an_input_waits_for_admission_deletes_it_once_and_never_starts_a_worker(
    monkeypatch: pytest.MonkeyPatch, sheets: bool
) -> None:
    # Given
    calls = count_cleanups(monkeypatch)
    process = ControlledProcess()
    process.allow_reap.set()
    permits = bind_process(monkeypatch, process)
    assert permits.acquire(blocking=False)
    source = await owned_input(b"document")
    spool = source.path.parent
    convert = runtime.extract_xlsx_sheets_input_async if sheets else runtime.convert_document_input_async
    with source:
        task = asyncio.create_task(convert(source, "report.xlsx", timeout_seconds=0.1))
        await asyncio.sleep(0)
        assert permits.snapshot() == (1, 1)
        assert spool.exists()
        # When
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    # Then: the runtime deleted it when the waiter left, and the caller's exit added no second delete
    assert not spool.exists()
    assert calls[str(spool)] == 1
    assert not process.started.is_set()
    assert permits.snapshot() == (1, 0)
    permits.release()


async def test_cancel_when_an_input_is_parsing_keeps_the_spool_until_the_child_is_reaped_then_deletes_it_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given
    calls = count_cleanups(monkeypatch)
    process = ControlledProcess()
    permits = bind_process(monkeypatch, process)
    source = await owned_input(b"document")
    spool = source.path.parent

    async def route() -> str:
        with source:
            return await runtime.convert_document_input_async(source, "report.docx", timeout_seconds=0.2)

    task = asyncio.create_task(route())
    await wait_event(process.started)
    assert process.root == spool
    # When
    task.cancel()
    await wait_event(process.cleaning)
    task.cancel()
    await asyncio.sleep(0)
    try:
        # Then: the child is still alive, so the file it reads stays
        assert not task.done()
        assert spool.exists()
        assert calls[str(spool)] == 0
        assert not permits.acquire(blocking=False)
    finally:
        process.allow_reap.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await wait_event(process.reaped)
    assert permits.acquire(timeout=1)
    permits.release()
    assert not spool.exists()
    assert calls[str(spool)] == 1


@pytest.mark.parametrize("failure", ["start", "join"])
async def test_lifecycle_failure_of_an_input_job_deletes_the_spool_once_after_the_reap(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    # Given
    calls = count_cleanups(monkeypatch)
    process = ControlledProcess(start_error=failure == "start", join_error=failure == "join")
    process.allow_reap.set()
    permits = bind_process(monkeypatch, process)
    source = await owned_input(b"document")
    spool = source.path.parent
    # When
    with source, pytest.raises(DocumentParseError):
        _ = await runtime.convert_document_input_async(source, "report.docx")
    # Then
    assert process.reaped.is_set()
    assert not spool.exists()
    assert calls[str(spool)] == 1
    assert permits.acquire(blocking=False)
    permits.release()


async def test_unreaped_worker_keeps_the_input_spool_past_the_callers_exit_until_the_reap_is_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given
    calls = count_cleanups(monkeypatch)
    process = ControlledProcess()
    permits = bind_process(monkeypatch, process)
    monkeypatch.setattr(runtime, "kill_process", lambda _process: False)
    source = await owned_input(b"document")
    spool = source.path.parent
    # When: the route's exit runs while the child may still be reading its input
    with pytest.raises(runtime.DocumentParseTimeoutError) as exc, source:
        _ = await runtime.convert_document_input_async(source, "report.docx", timeout_seconds=0)
    # Then
    retained = runtime._QUARANTINED_JOBS.pop()
    try:
        assert not exc.value.child_reaped
        assert retained.process is process
        assert retained.directory.name == str(spool)
        assert spool.exists()
        assert calls[str(spool)] == 0
        assert not permits.acquire(blocking=False)
    finally:
        process.alive = False
        monkeypatch.setattr(runtime, "kill_process", lambda _process: True)
        runtime._reap_quarantine((retained,))
    assert not spool.exists()
    assert calls[str(spool)] == 1
    assert permits.acquire(blocking=False)
    permits.release()


async def test_input_whose_job_is_cancelled_before_it_runs_is_deleted_once_and_frees_its_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given: an executor that cancels the work item it was handed, as a shutdown does for work still queued
    class CancellingExecutor(ThreadPoolExecutor):
        @override
        def submit(self, fn, /, *args, **kwargs) -> Future[object]:
            future: Future[object] = Future()
            assert future.cancel()
            return future

    calls = count_cleanups(monkeypatch)
    process = ControlledProcess()
    permits = bind_process(monkeypatch, process)
    executor = CancellingExecutor(max_workers=1)
    monkeypatch.setattr(runtime, "_parser_threads", executor)
    source = await owned_input(b"document")
    spool = source.path.parent
    # When
    with source, pytest.raises(DocumentParseError, match="parser is closed"):
        _ = await runtime.convert_document_input_async(source, "report.docx")
    executor.shutdown()
    # Then: no worker ever saw the path, so the runtime deleted it
    assert not process.started.is_set()
    assert not spool.exists()
    assert calls[str(spool)] == 1
    assert permits.snapshot() == (0, 0)


async def test_shutdown_deletes_the_input_spools_of_queued_and_refused_jobs_once_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given
    calls = count_cleanups(monkeypatch)
    process = ControlledProcess()
    permits = bind_process(monkeypatch, process)
    assert permits.acquire(blocking=False)
    queued = await owned_input(b"queued")
    refused = await owned_input(b"refused")

    async def route(source: OwnedDocumentInput) -> None:
        with source:
            _ = await runtime.convert_document_input_async(source, "report.docx")

    pending = asyncio.create_task(route(queued))
    await asyncio.sleep(0)
    assert permits.snapshot() == (1, 1)
    try:
        # When
        with forbid_shared_threads(monkeypatch):
            await asyncio.wait_for(runtime.shutdown_document_parser(), 5)
        # Then
        with pytest.raises(DocumentParseError, match="parser is closed"):
            await pending
        with refused, pytest.raises(DocumentParseError, match="parser is closed"):
            _ = await runtime.convert_document_input_async(refused, "async.docx")
    finally:
        runtime.reopen_document_parser()
        permits.release()
    for source in (queued, refused):
        assert not source.path.parent.exists()
        assert calls[str(source.path.parent)] == 1
