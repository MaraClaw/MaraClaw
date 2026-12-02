from __future__ import annotations

import asyncio
from pathlib import Path
from threading import Event
from typing import override

import pytest

from app.config import get_settings
from app.core.thread_slots import ThreadSlots
from app.services.document_parser import DocumentParseError, runtime
from thread_lane_fixtures import forbid_shared_threads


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
