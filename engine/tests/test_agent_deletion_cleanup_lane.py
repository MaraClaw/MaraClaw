"""Deletion cleanup writes and removes archives on the guest I/O lane and reads the frozen history a page at a time."""

from __future__ import annotations

import asyncio
import errno
from pathlib import Path
from threading import Event, current_thread, get_ident
from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest

from app.config import get_settings
from app.db.session import get_connection
from app.records.agent_deletion_cleanup import AgentDeletionCleanupRecord, HistoryPiece
from app.services import agent_deletion_cleanup as cleanup_module
from app.services.agent_deletion_archive import expire_deletion_archive, publish_deletion_archive
from app.services.agent_deletion_history import FetchPieces
from app.services.agent_setup_lock import WorkspaceLockTimeoutError, setup_workspace_lock
from app.services.guest_io import GUEST_IO_LANE
from deletion_archive_fixtures import MemoryHistory, make_job, roomy_disk
from guest_io_fixtures import GUEST_LANE, BusyFiles, fill_guest_lane
from thread_lane_fixtures import forbid_shared_threads, turns

if TYPE_CHECKING:
    from collections.abc import Callable

    from deletion_cleanup_fixtures import SnapshotDeletion

pytest_plugins = ("deletion_cleanup_fixtures",)


def assert_still_unpublished(job: AgentDeletionCleanupRecord) -> None:
    assert (job.workspace_path / "SOUL.md").read_text() == "Workspace"
    assert not job.archive_path.parent.exists()


async def test_the_archive_is_written_by_a_guest_lane_thread_and_each_page_is_read_on_the_event_loop(
    make_deletion: Callable[[MemoryHistory | None], SnapshotDeletion], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a history of 160 pieces whose pages the database serves 64 pieces at a time.
    history = MemoryHistory(data=bytes(range(256)) * 10, piece=16)
    job, queue, _store = make_deletion(history)
    loop_thread = get_ident()
    reads: list[tuple[int, int, bool]] = []
    written_by: list[tuple[str, object]] = []
    served = queue.history_page
    publish = cleanup_module.publish_deletion_archive

    async def reading(agent_id: UUID, after: int, limit: int) -> list[HistoryPiece]:
        reads.append((after, limit, get_ident() == loop_thread))
        return await served(agent_id, after, limit)

    def publishing(job: AgentDeletionCleanupRecord, fetch: FetchPieces) -> None:
        written_by.append((current_thread().name, get_connection()))
        publish(job, fetch)

    async def no_snapshots(*_args: object) -> None:
        return None

    queue.history_page = reading
    monkeypatch.setattr(cleanup_module, "publish_deletion_archive", publishing)
    monkeypatch.setattr(cleanup_module, "delete_agent_snapshots", no_snapshots)
    # When the cleanup runs with the shared worker threads forbidden.
    with forbid_shared_threads(monkeypatch):
        await cleanup_module._complete_cleanup(job.agent_id)
    # Then a guest lane thread wrote the archive without any database connection bound, every page was one keyset read
    # on the event loop, and the stored history is complete.
    [(thread, connection)] = written_by
    assert thread.startswith(GUEST_LANE)
    assert connection is None
    assert reads == [(0, 64, True), (64, 64, True), (128, 64, True), (160, 64, True)]
    assert (job.archive_path / "task_history.json").read_bytes() == history.data
    assert queue.progressed == [(False, None), (True, None)]


async def test_a_refused_guest_lane_leaves_the_job_pending_without_an_error_and_a_later_pass_publishes(
    snapshot_deletion: SnapshotDeletion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a guest lane that refuses the publication once, as a full queue does.
    job, queue, _store = snapshot_deletion
    files = BusyFiles(monkeypatch, cleanup_module, only={publish_deletion_archive})
    files.refuse_first(1)
    # When the cleanup runs, and runs again once the lane has room.
    await cleanup_module._complete_cleanup(job.agent_id)
    # Then the first pass wrote nothing, moved nothing and recorded neither an error nor a completion.
    assert files.refused == ["publish_deletion_archive"]
    assert queue.progressed == [(False, None)]
    assert_still_unpublished(job)
    await cleanup_module._complete_cleanup(job.agent_id)
    assert files.admitted == ["publish_deletion_archive"]
    assert queue.progressed == [(False, None), (False, None), (True, None)]
    assert (job.archive_path / "SOUL.md").read_text() == "Workspace"


@pytest.mark.parametrize("refusal", ["full", "closed"])
async def test_a_full_or_closed_guest_lane_defers_the_publication_and_never_fails_the_job(
    snapshot_deletion: SnapshotDeletion, refusal: str
) -> None:
    # Given every place of the real guest lane taken, or the lane closed by shutdown.
    job, queue, _store = snapshot_deletion
    held = fill_guest_lane() if refusal == "full" else None
    if refusal == "closed":
        GUEST_IO_LANE.close()
    # When the cleanup runs.
    try:
        await cleanup_module._complete_cleanup(job.agent_id)
    finally:
        if held is not None:
            await held.release()
        else:
            GUEST_IO_LANE.reopen()
    # Then the job stays pending with its workspace untouched and no error recorded.
    assert queue.progressed == [(False, None)]
    assert_still_unpublished(job)


async def test_a_cancelled_cleanup_keeps_the_workspace_lock_until_the_publishing_thread_returns(
    snapshot_deletion: SnapshotDeletion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a publication running on the lane that a test holds before its first write.
    job, queue, _store = snapshot_deletion
    started, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    publish = cleanup_module.publish_deletion_archive

    def publishing(job: AgentDeletionCleanupRecord, fetch: FetchPieces) -> None:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        publish(job, fetch)

    monkeypatch.setattr(cleanup_module, "publish_deletion_archive", publishing)
    task = asyncio.create_task(cleanup_module._complete_cleanup(job.agent_id))
    await asyncio.wait_for(started.wait(), 5)
    # When the cleanup is cancelled while the thread runs.
    task.cancel()
    await turns()
    # Then the workspace lock stays held until the thread has stopped writing, and the archive it wrote is whole.
    with pytest.raises(WorkspaceLockTimeoutError):
        async with setup_workspace_lock(job.workspace_path, timeout_seconds=0):
            pass
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with setup_workspace_lock(job.workspace_path, timeout_seconds=0):
        pass
    assert (job.archive_path / "SOUL.md").read_text() == "Workspace"
    assert queue.progressed == [(False, None)]


async def test_a_history_page_that_never_arrives_fails_the_publication_and_the_retry_finishes(
    snapshot_deletion: SnapshotDeletion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a database that answers no page within the deadline.
    job, queue, _store = snapshot_deletion
    monkeypatch.setattr(cleanup_module, "PAGE_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(cleanup_module, "PAGE_DEADLINE_SECONDS", 0.05)
    served = queue.history_page
    silence = asyncio.Event()

    async def never(_agent_id: UUID, _after: int, _limit: int) -> list[HistoryPiece]:
        _ = await silence.wait()
        return []

    queue.history_page = never
    # When the cleanup runs, then runs again with the database back.
    await cleanup_module._complete_cleanup(job.agent_id)
    await turns()
    # Then the thread was not parked: the job recorded the timeout and published no archive, and the retry completes.
    [(_, _), (completed, error)] = queue.progressed
    assert not completed
    assert error is not None
    assert error.startswith("TimeoutError")
    assert not job.archive_path.exists()
    queue.history_page = served
    queue.progressed.clear()
    await cleanup_module._complete_cleanup(job.agent_id)
    assert queue.progressed == [(False, None), (True, None)]
    assert (job.archive_path / "SOUL.md").read_text() == "Workspace"


def test_a_page_read_gives_up_when_the_event_loop_can_no_longer_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a loop that is not running, and a read that is queued on it.
    monkeypatch.setattr(cleanup_module, "PAGE_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(cleanup_module, "cleanup", SimpleNamespace(history_page=MemoryHistory().history_page))
    loop = asyncio.new_event_loop()
    try:
        # When a publishing thread waits for the page.
        with pytest.raises(OSError, match="stopped") as stopped:
            _ = cleanup_module._page_fetcher(uuid4(), loop)(0)
        # Then the wait ended with ESHUTDOWN instead of parking the thread; the same holds once the loop is closed.
        assert stopped.value.errno == errno.ESHUTDOWN
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()
        with pytest.raises(OSError, match="closed") as closed:
            _ = cleanup_module._page_fetcher(uuid4(), loop)(0)
        assert closed.value.errno == errno.ESHUTDOWN
    finally:
        loop.close()


async def test_archive_expiry_runs_on_the_guest_lane_and_a_refused_lane_keeps_the_archive_and_its_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a completed job whose archive is past the retention window, and a guest lane refusing the removal once.
    _ = roomy_disk(monkeypatch)
    job, history = make_job(tmp_path)
    publish_deletion_archive(job, history)
    forgotten: list[UUID] = []

    async def expired(**_options: object) -> list[tuple[UUID, Path, Path]]:
        return [(job.agent_id, job.workspace_path, job.archive_path)]

    async def forget(agent_id: UUID) -> None:
        forgotten.append(agent_id)

    monkeypatch.setattr(cleanup_module, "cleanup", SimpleNamespace(expired=expired, forget=forget))
    monkeypatch.setattr(get_settings(), "AGENT_DELETION_ARCHIVE_RETENTION_DAYS", 30)
    files = BusyFiles(monkeypatch, cleanup_module, only={expire_deletion_archive})
    files.refuse_first(1)
    # When expiry runs, and runs again once the lane has room.
    await cleanup_module.expire_deletion_archives()
    # Then the archive and its job survive the refusal, and the next pass removes both.
    assert (job.archive_path / "SOUL.md").read_text() == "Workspace"
    assert forgotten == []
    await cleanup_module.expire_deletion_archives()
    assert not job.archive_path.exists()
    assert forgotten == [job.agent_id]
    assert (files.refused, files.admitted) == (["expire_deletion_archive"], ["expire_deletion_archive"])
