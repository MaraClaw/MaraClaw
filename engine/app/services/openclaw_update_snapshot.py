"""Full-state snapshot and idempotent restore for OpenClaw cutovers.

Directory layout beside the agent directory: ``_upgrade_snapshots/<run>`` is the
committed snapshot, ``_upgrade_snapshots/<run>.preflight`` the database copies the target image's preflight reads;
``<agent>.rollback-<run8>`` holds the discarded new state
between the two rename steps of a restore. Every function is safe to repeat.
"""

from __future__ import annotations

import shutil
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from app.services.guest_folders import remove_guest_folder
from app.services.host_disk_headroom import Reservation, reserve_headroom, tree_bytes


def snapshot_path(agent_dir: Path, run_id: UUID) -> Path:
    return agent_dir.parent / "_upgrade_snapshots" / str(run_id)


def preflight_path(agent_dir: Path, run_id: UUID) -> Path:
    return snapshot_path(agent_dir, run_id).with_name(f"{run_id}.preflight")


def _discard_path(agent_dir: Path, run_id: UUID) -> Path:
    return agent_dir.with_name(f"{agent_dir.name}.rollback-{str(run_id)[:8]}")


@dataclass(slots=True)
class _CopyProgress:
    """`copytree`'s copy function: it copies as `shutil.copy2` does, and holds room for a file before writing it.

    A file larger than what is still expected to be written (it grew after the directory was measured, or it was not
    there then) is admitted like a new request before its first byte, and a refusal ends the copy: no later file is
    written. Once a file is written, `reservation` is told what is still to be written.
    """

    reservation: Reservation
    remaining: int
    refusal: OSError | None = None

    def __call__(self, source: str, target: str) -> str:
        if self.refusal is not None:
            raise self.refusal
        size = Path(source).stat().st_size
        if size > self.remaining:
            try:
                self.reservation.resize(size)
            except OSError as refusal:
                self.refusal = refusal
                raise
            self.remaining = size
        copied = shutil.copy2(source, target)
        self.remaining = max(0, self.remaining - Path(copied).stat().st_size)
        self.reservation.resize(self.remaining)
        return copied


def commit_snapshot(agent_dir: Path, run_id: UUID) -> Path:
    """Copy the whole agent directory, then publish it with one atomic rename.

    The host disk must have its headroom free on top of the agent directory's measured size, and the copy holds what it
    has yet to write of that size until it is done, or has removed its staging after a failure, so that a copy running
    beside it, here or in another process, is admitted only where both fit. `OSError` with `ENOSPC` before anything is
    written when they do not (`TimeoutError` when the directory cannot be measured in time). A file that grew after the
    measure, or appeared after it, is held room for before it is copied: when that does not fit the copy ends with the
    same error and its staging is removed.
    """
    final = snapshot_path(agent_dir, run_id)
    if final.exists():
        return final
    staging = final.with_name(f"{final.name}.tmp")
    if staging.exists():
        shutil.rmtree(staging)
    size = tree_bytes(agent_dir)
    with reserve_headroom(final.parent, size) as reservation:
        final.parent.mkdir(parents=True, exist_ok=True)
        progress = _CopyProgress(reservation, size)
        try:
            _ = shutil.copytree(agent_dir, staging, symlinks=True, copy_function=progress)
            staging.rename(final)
        except OSError as failure:
            shutil.rmtree(staging, ignore_errors=True)
            if progress.refusal is None:
                raise
            # `copytree` reports a refused file among its other errors as one `shutil.Error`: raise what refused it.
            raise progress.refusal from failure
    return final


def restore_snapshot(agent_dir: Path, run_id: UUID) -> bool:
    """Swap the committed snapshot back in; ``False`` when none remains to restore."""
    final = snapshot_path(agent_dir, run_id)
    if not final.exists():
        return False
    discard = _discard_path(agent_dir, run_id)
    if discard.exists() and agent_dir.exists():
        shutil.rmtree(discard)
    if agent_dir.exists():
        agent_dir.rename(discard)
    final.rename(agent_dir)
    return True


def drop_snapshot(agent_dir: Path, run_id: UUID, *, strict: bool = False) -> None:
    """Remove the committed snapshot, its preflight copies and any discarded new state.

    A path that cannot be looked up reads as absent. With ``strict``, for a caller that records the removal, it raises.
    """
    final = snapshot_path(agent_dir, run_id)
    for path in (
        final,
        final.with_name(f"{final.name}.tmp"),
        preflight_path(agent_dir, run_id),
        _discard_path(agent_dir, run_id),
    ):
        if strict or path.exists():
            with suppress(FileNotFoundError):
                remove_guest_folder(path)
