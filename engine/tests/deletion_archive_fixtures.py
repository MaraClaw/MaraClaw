"""A frozen task history served from memory, and the jobs and disks the archive tests publish it with."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import pytest

from app.records.agent_deletion_cleanup import HistoryPiece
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
