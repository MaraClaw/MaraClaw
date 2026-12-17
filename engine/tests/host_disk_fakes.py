"""A fake host volume for the headroom check: its free bytes are whatever a test sets, and no real disk is read.

Also a stepping clock for the bounded tree walk, and directories that behave as if each sat on a filesystem of its own.
The reservations are real: each test keeps them in a ledger directory of its own (`private_ledger`), never the engine's
data directory and outside the test's temporary directory, which a refused copy must leave as it found it.
"""

import atexit
import errno
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from app.config import get_settings
from app.services import host_disk_headroom
from app.services.host_disk_headroom import tree_bytes

FLOOR = 1024**2

_LEDGERS = tempfile.TemporaryDirectory(prefix="headroom-ledgers-")
_ = atexit.register(_LEDGERS.cleanup)


@dataclass(frozen=True, slots=True)
class Usage:
    free: int


def private_ledger(monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep this test's reservations in a ledger directory of its own, and return it."""
    ledger = Path(tempfile.mkdtemp(dir=_LEDGERS.name))
    monkeypatch.setattr(host_disk_headroom, "ledger_root", lambda: ledger)
    return ledger


@dataclass
class FakeDisk:
    """The one volume every checked path lives on; `asked` records the existing path each check measured."""

    free: int
    ledger: Path
    asked: list[Path] = field(default_factory=list)

    def usage(self, path: Path) -> Usage:
        self.asked.append(path)
        return Usage(self.free)


def fake_disk(monkeypatch: pytest.MonkeyPatch, *, free: int, floor: int = FLOOR) -> FakeDisk:
    """Make the headroom check read `free` bytes against a configured floor of `floor` bytes."""
    disk = FakeDisk(free, private_ledger(monkeypatch))
    monkeypatch.setattr(get_settings(), "HOST_DISK_HEADROOM_BYTES", floor)
    monkeypatch.setattr(host_disk_headroom, "disk_usage", disk.usage)
    return disk


def full_disk(monkeypatch: pytest.MonkeyPatch) -> FakeDisk:
    """A disk one byte short of the floor."""
    return fake_disk(monkeypatch, free=FLOOR - 1)


@dataclass
class MeasuredDisk:
    """A volume of a fixed `capacity` that the files under `root` fill, so a leftover copy takes the room it occupies."""

    root: Path
    capacity: int
    ledger: Path

    @property
    def free(self) -> int:
        return self.capacity - tree_bytes(self.root)

    def usage(self, _path: Path) -> Usage:
        return Usage(self.free)


def measured_disk(monkeypatch: pytest.MonkeyPatch, *, root: Path, capacity: int) -> MeasuredDisk:
    """Make the headroom check read what the files under `root` leave of `capacity` bytes, against the usual floor."""
    disk = MeasuredDisk(root, capacity, private_ledger(monkeypatch))
    monkeypatch.setattr(get_settings(), "HOST_DISK_HEADROOM_BYTES", FLOOR)
    monkeypatch.setattr(host_disk_headroom, "disk_usage", disk.usage)
    return disk


def room_left(path: Path, ceiling: int) -> int:
    """The most bytes a copy onto the volume of `path` could reserve right now, found by trying up to `ceiling`.

    That is what is free less the floor and what every running copy still holds; -1 when not even the floor is left.
    """

    def admitted(expected_bytes: int) -> bool:
        try:
            with host_disk_headroom.reserve_headroom(path, expected_bytes):
                return True
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise
            return False

    if not admitted(0):
        return -1
    low, high = 0, ceiling
    while low < high:
        middle = (low + high + 1) // 2
        if admitted(middle):
            low = middle
        else:
            high = middle - 1
    return low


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
