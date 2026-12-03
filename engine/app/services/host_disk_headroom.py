"""Refuse a large copy onto the guest data volume before it can fill the host disk.

Every engine path that stages a big copy there calls `require_headroom` first: the state snapshot backup, the snapshot
restore, the OpenClaw upgrade and recovery snapshots and the deleted-agent archive when it has to be copied across
filesystems. The two copy paths size their copy with `tree_bytes`. Contract: docs/agent-state-snapshots.md.
"""

import errno
import os
import shutil
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final, Protocol

from app.config import get_settings
from app.core.logging import logger

# How long `tree_bytes` may walk before it gives up; the walk reads the clock every `ENTRIES_PER_DEADLINE_CHECK` entries.
TREE_WALK_DEADLINE_SECONDS: Final = 120.0
ENTRIES_PER_DEADLINE_CHECK: Final = 256
_VANISHED: Final = (FileNotFoundError, NotADirectoryError)


class DiskUsage(Protocol):
    @property
    def free(self) -> int: ...


# The seam tests replace: the usage of the volume that holds a path.
disk_usage: Callable[[Path], DiskUsage] = shutil.disk_usage


def require_headroom(path: Path, expected_bytes: int = 0) -> None:
    """Raise `OSError` with `ENOSPC` unless the volume holding `path` has the configured floor free, plus `expected_bytes`.

    `path` need not exist yet: its nearest existing ancestor names the volume. A floor of 0 turns the check off.
    `expected_bytes` is what the caller already knows it is about to write; pass 0 when that is not known.
    """
    floor = get_settings().HOST_DISK_HEADROOM_BYTES
    if floor == 0:
        return
    required = floor + expected_bytes
    free = disk_usage(_existing_ancestor(path)).free
    if free < required:
        logger.warning("[HostDisk] refused a copy: {} bytes free, {} required", free, required)
        raise OSError(errno.ENOSPC, f"Host disk headroom is short: {free} bytes free, {required} required")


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
