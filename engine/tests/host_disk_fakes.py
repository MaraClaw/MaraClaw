"""A fake host volume for the headroom check: its free bytes are whatever a test sets, and no real disk is read.

Also a stepping clock for the bounded tree walk, and directories that behave as if each sat on a filesystem of its own.
"""

import errno
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from app.config import get_settings
from app.services import host_disk_headroom

FLOOR = 1024**2


@dataclass(frozen=True, slots=True)
class Usage:
    free: int


@dataclass
class FakeDisk:
    """The one volume every checked path lives on; `asked` records the existing path each check measured."""

    free: int
    asked: list[Path] = field(default_factory=list)

    def usage(self, path: Path) -> Usage:
        self.asked.append(path)
        return Usage(self.free)


def fake_disk(monkeypatch: pytest.MonkeyPatch, *, free: int, floor: int = FLOOR) -> FakeDisk:
    """Make the headroom check read `free` bytes against a configured floor of `floor` bytes."""
    disk = FakeDisk(free)
    monkeypatch.setattr(get_settings(), "HOST_DISK_HEADROOM_BYTES", floor)
    monkeypatch.setattr(host_disk_headroom, "disk_usage", disk.usage)
    return disk


def full_disk(monkeypatch: pytest.MonkeyPatch) -> FakeDisk:
    """A disk one byte short of the floor."""
    return fake_disk(monkeypatch, free=FLOOR - 1)


@dataclass
class Ticks:
    """A clock that moves one second forward each time it is read."""

    now: float = 0.0

    def __call__(self) -> float:
        self.now += 1.0
        return self.now


def cross_device(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a rename between two different directories fail with `EXDEV`, as it does across filesystems or mounts."""
    rename = Path.rename

    def renaming(source: Path, target: Path) -> Path:
        if source.parent != Path(target).parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", renaming)
