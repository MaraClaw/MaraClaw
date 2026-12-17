"""Admit a large copy onto the guest data volume only while the host disk has room for it beside the others.

Every engine path that stages a big copy there reserves its bytes first with `reserve_headroom`: the state snapshot
backup, the snapshot restore, the OpenClaw upgrade and recovery snapshots and the deleted-agent archive when it has to be
copied across filesystems. A request is admitted when the volume holds the configured floor, the bytes every other running
copy still has to write and the bytes asked for, and it is judged and recorded in one step under a lock that every thread
and process copying onto that volume shares (`host_disk_ledger`), so two copies that each fit alone are never both
admitted. Bytes a copy has already written are no longer reserved, because the disk shows them as used; a copy that dies
releases what it had not written with its process, and what it did write stays counted. The two copy paths size their copy
with `tree_bytes`. Contract: docs/agent-state-snapshots.md.
"""

import errno
import os
import shutil
import stat
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol, final

from app.config import get_settings
from app.core.logging import logger
from app.services.host_disk_ledger import Claim, Ledger

# How long `tree_bytes` may walk before it gives up; the walk reads the clock every `ENTRIES_PER_DEADLINE_CHECK` entries.
TREE_WALK_DEADLINE_SECONDS: Final = 120.0
ENTRIES_PER_DEADLINE_CHECK: Final = 256
_VANISHED: Final = (FileNotFoundError, NotADirectoryError)
_LEDGER_DIRECTORY: Final = "_host_disk_headroom"


class DiskUsage(Protocol):
    @property
    def free(self) -> int: ...


# The seam tests replace: the usage of the volume that holds a path.
disk_usage: Callable[[Path], DiskUsage] = shutil.disk_usage


def _agents_ledger_root() -> Path:
    settings = get_settings()
    return Path(settings.STORAGE_LOCAL_ROOT or settings.AGENT_DATA_DIR) / _LEDGER_DIRECTORY


# The seam tests replace: the directory that holds one ledger per device, beside the agents' state, where every worker
# that copies onto the volume finds the same one.
ledger_root: Callable[[], Path] = _agents_ledger_root


class Reservation(Protocol):
    """The bytes a copy has yet to write onto its volume, held until the `with` that yielded it ends."""

    def resize(self, remaining_bytes: int) -> None:
        """Hold `remaining_bytes` instead of what is held now: what the copy has yet to write, not what it asked for.

        Bytes the copy has written are no longer part of it: the disk shows them as used, and counting them again would
        refuse the next copy for room this one does not take. A smaller amount only gives room back. A larger one must
        fit like a new request and raises `OSError` with `ENOSPC`, leaving what is held as it was. Below zero is zero.
        """


class _Unlimited:
    """The floor is 0: the check is off and nothing is held."""

    def resize(self, remaining_bytes: int) -> None:
        """Nothing is held, so there is nothing to change."""


@dataclass(frozen=True, slots=True)
class _Volume:
    """The volume a copy lands on: a path on it to measure, the floor to keep and the ledger of its running copies."""

    anchor: Path
    floor: int
    ledger: Ledger

    def admit(self, remaining: int, own: Claim | None = None) -> None:
        """Raise `OSError` with `ENOSPC` unless the floor, what the other copies hold and `remaining` are all free.

        Call it inside the ledger's `exclusive`, so that nothing is admitted between this judgement and the claim.
        """
        held = self.ledger.held(own)
        free = disk_usage(self.anchor).free
        required = self.floor + held + remaining
        if free < required:
            logger.warning(
                "[HostDisk] refused a copy: {} bytes free, {} required, {} of them held by copies in progress",
                free,
                required,
                held,
            )
            raise OSError(errno.ENOSPC, f"Host disk headroom is short: {free} bytes free, {required} required")


@final
class _Held:
    """A reservation recorded in a ledger."""

    def __init__(self, volume: _Volume, claim: Claim) -> None:
        self._volume = volume
        self._claim = claim

    def resize(self, remaining_bytes: int) -> None:
        remaining = max(0, remaining_bytes)
        with self._volume.ledger.exclusive():
            if remaining > self._claim.remaining:
                self._volume.admit(remaining, self._claim)
            self._claim.update(remaining)

    def release(self) -> None:
        self._claim.release()


@contextmanager
def reserve_headroom(path: Path, expected_bytes: int = 0) -> Generator[Reservation]:
    """Reserve `expected_bytes` on the volume holding `path` for the `with` block, or raise `OSError` with `ENOSPC`.

    The volume must keep the configured floor free beside what the copies running on it, in this process or another,
    have yet to write, plus `expected_bytes`; the request is judged and recorded in one step. The block is the copy:
    `resize` the reservation as bytes land (what remains, never what has been written), and clean up a failed copy inside
    the block, so that the room is given back only when the copy has left nothing behind. A refusal records nothing. A
    process that dies releases its reservation with it. Blocking and synchronous: call it from a worker thread.

    `path` need not exist yet: its nearest existing ancestor names the volume. A floor of 0 turns it off, and then
    nothing is read or recorded. `expected_bytes` is what the caller already knows it is about to write; pass 0 when that
    is not known and `resize` once it is. Hold one reservation for one copy: a second one for the same bytes is charged.
    """
    floor = get_settings().HOST_DISK_HEADROOM_BYTES
    if floor == 0:
        yield _Unlimited()
        return
    anchor = _existing_ancestor(path)
    volume = _Volume(anchor, floor, Ledger(ledger_root() / str(anchor.stat().st_dev)))
    remaining = max(0, expected_bytes)
    with volume.ledger.exclusive():
        volume.admit(remaining)
        held = _Held(volume, volume.ledger.claim(remaining))
    try:
        yield held
    finally:
        held.release()


def require_headroom(path: Path, expected_bytes: int = 0) -> None:
    """Raise `OSError` with `ENOSPC` unless the volume holding `path` has the floor and `expected_bytes` free beside the copies running.

    Only a check: it keeps nothing, so the copy it lets through can still lose the room to another before it writes.
    A copy that must not lose it uses `reserve_headroom`.
    """
    with reserve_headroom(path, expected_bytes):
        pass


def tree_bytes(
    root: Path, deadline_seconds: float = TREE_WALK_DEADLINE_SECONDS, clock: Callable[[], float] = time.monotonic
) -> int:
    """Bytes `shutil.copytree(root, ..., symlinks=True)` writes: the sizes of the regular files under `root`.

    Symlinks below `root` are never followed and count nothing (the copy recreates the link, not its target). A file
    with several hard links counts once per link, because the copy writes each link as a file of its own. A missing
    root is empty and entries that vanish during the walk are skipped; any other error reading the tree is raised, as
    the copy would fail on it too.

    The walk reads `clock` before each directory and every `ENTRIES_PER_DEADLINE_CHECK` entries and raises
    `TimeoutError` (an `OSError`, `ETIMEDOUT`) once `deadline_seconds` have passed, never a partial total: a copy
    that cannot be sized is refused like one that does not fit.
    """
    expires = clock() + deadline_seconds

    def check_deadline() -> None:
        if clock() >= expires:
            raise TimeoutError(errno.ETIMEDOUT, f"Sizing {root} passed its {deadline_seconds:g} second deadline")

    total = 0
    seen = 0
    pending = [os.fspath(root)]
    while pending:
        check_deadline()
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    seen += 1
                    if seen % ENTRIES_PER_DEADLINE_CHECK == 0:
                        check_deadline()
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except _VANISHED:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(entry.path)
                    elif stat.S_ISREG(info.st_mode):
                        total += info.st_size
        except _VANISHED:
            continue
    return total


def _existing_ancestor(path: Path) -> Path:
    return next(candidate for candidate in (path, *path.parents) if candidate.exists())
