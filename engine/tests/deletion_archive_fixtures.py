"""A frozen task history served from memory, and the jobs and disks the archive tests publish it with."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final
from uuid import uuid4

import pytest

from app.records.agent_deletion_cleanup import AgentDeletionCleanupRecord, HistoryPiece
from host_disk_fakes import FLOOR, FakeDisk, cross_device, fake_disk

HISTORY: Final = b'{"tasks": [{"id": "1", "logs": []}], "agent_id": "x", "archived_at": "2026-01-02T03:04:05+00:00"}'


@dataclass
class MemoryHistory:
    """The pieces of a history, `piece` bytes each, served `page` at a time; `calls` lists the `after` of every read."""

    data: bytes = HISTORY
    piece: int = 16
    page: int = 3
    calls: list[int] = field(default_factory=list)

    def pieces(self) -> list[HistoryPiece]:
        starts = range(0, len(self.data), self.piece)
        return [HistoryPiece(number, self.data[start : start + self.piece]) for number, start in enumerate(starts, 1)]

    def __call__(self, after: int) -> Sequence[HistoryPiece]:
        self.calls.append(after)
        return self.pieces()[after : after + self.page]

    async def history_page(self, _agent_id: object, after: int, limit: int) -> list[HistoryPiece]:
        return self.pieces()[after : after + limit]


def make_job(root: Path, history: MemoryHistory | None = None) -> tuple[AgentDeletionCleanupRecord, MemoryHistory]:
    """A job whose workspace holds `SOUL.md`, and the history it froze."""
    history = history or MemoryHistory()
    agent_id = uuid4()
    source, target = root / "workspaces" / str(agent_id), root / "storage" / str(agent_id)
    source.mkdir(parents=True)
    _ = (source / "SOUL.md").write_text("Workspace")
    job = AgentDeletionCleanupRecord(
        agent_id, "Agent", uuid4(), None, None, source, target, len(history.pieces()), len(history.data)
    )
    return job, history


def roomy_disk(monkeypatch: pytest.MonkeyPatch) -> FakeDisk:
    """A host disk with room for any archive, whose reservations go to a ledger of this test's own."""
    return fake_disk(monkeypatch, free=FLOOR + 1024**3)


def cross_device_with_room(monkeypatch: pytest.MonkeyPatch) -> FakeDisk:
    """Every move between two directories fails with `EXDEV`, on a host disk with room for any copy."""
    cross_device(monkeypatch)
    return roomy_disk(monkeypatch)


def tree_contents(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): f"-> {path.readlink()}" if path.is_symlink() else path.read_text()
        for path in sorted(root.rglob("*"))
        if path.is_symlink() or path.is_file()
    }


def fill_workspace(job: AgentDeletionCleanupRecord) -> dict[str, str]:
    """Give the job's workspace a nested file and a link beside `SOUL.md`; return the tree it now holds."""
    (job.workspace_path / "memory").mkdir()
    _ = (job.workspace_path / "memory" / "notes.md").write_text("Notes")
    (job.workspace_path / "soul-link").symlink_to("SOUL.md")
    return tree_contents(job.workspace_path)


def assert_one_full_archive(job: AgentDeletionCleanupRecord, history: MemoryHistory, workspace: dict[str, str]) -> None:
    """The archive is `workspace` plus the history and the marker, alone beside nothing, and the workspace is gone."""
    archived = tree_contents(job.archive_path)
    assert archived.pop("task_history.json") == history.data.decode()
    assert archived.pop(".deletion-cleanup") == str(job.agent_id)
    assert archived == workspace
    assert list(job.archive_path.parent.iterdir()) == [job.archive_path]
    assert not job.workspace_path.exists()
