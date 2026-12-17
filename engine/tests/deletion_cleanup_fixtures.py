"""One deletion cleanup run against in-memory rows: a job, its frozen history, the guest's removal and a snapshot store."""

from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.config import get_settings
from app.records.agent import AgentRecord
from app.records.agent_deletion_cleanup import AgentDeletionCleanupRecord, HistoryPiece
from app.services import agent_deletion_cleanup as cleanup_module, workspace_mirror
from app.services.agent_state_snapshot import agent_prefix
from deletion_archive_fixtures import MemoryHistory, make_job, roomy_disk
from state_snapshot_fakes import MemoryStore


class CleanupQueue:
    """One job's deletion cleanup row; `progressed` records each (completed, error) the cleanup reports."""

    def __init__(self, job: AgentDeletionCleanupRecord, history: MemoryHistory) -> None:
        self.job = job
        self.history_page: Callable[[UUID, int, int], Awaitable[list[HistoryPiece]]] = history.history_page
        self.progressed: list[tuple[bool, str | None]] = []

    async def get_pending(self, _agent_id: UUID) -> AgentDeletionCleanupRecord | None:
        return self.job

    async def begin_attempt(self, _agent_id: UUID) -> None:
        return None

    async def progress(self, _agent_id: UUID, *, completed: bool = False, error: str | None = None) -> None:
        self.progressed.append((completed, error))


type SnapshotDeletion = tuple[AgentDeletionCleanupRecord, CleanupQueue, MemoryStore]


def deletion_of(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: MemoryHistory | None = None
) -> SnapshotDeletion:
    """A deletion whose guest is gone, an S3 primary holding the agent's snapshots, and both switches off."""
    _ = roomy_disk(monkeypatch)
    job, history = make_job(tmp_path, history)
    queue = CleanupQueue(job, history)
    store = MemoryStore({f"{agent_prefix(job.agent_id)}snapshot": b"archive", f"{agent_prefix(uuid4())}other": b"kept"})

    async def removed(_agent: AgentRecord) -> bool:
        return True

    async def no_writers(*_args: object, **_options: object) -> None:
        return None

    monkeypatch.setattr(cleanup_module, "cleanup", queue)
    monkeypatch.setattr(cleanup_module, "run_docker", no_writers)
    monkeypatch.setattr(cleanup_module.agent_manager, "docker_client", SimpleNamespace())
    monkeypatch.setattr(cleanup_module.agent_manager, "remove_container", removed)
    monkeypatch.setattr(workspace_mirror, "get_storage_backend", lambda: store)
    monkeypatch.setattr(get_settings(), "WORKSPACE_MIRROR_ENABLED", False)
    monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_ENABLED", False)
    return job, queue, store


@pytest.fixture
def snapshot_deletion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SnapshotDeletion:
    return deletion_of(tmp_path, monkeypatch)


@pytest.fixture
def make_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[MemoryHistory | None], SnapshotDeletion]:
    """`deletion_of` for a chosen history, in this test's directory."""
    return partial(deletion_of, tmp_path, monkeypatch)
