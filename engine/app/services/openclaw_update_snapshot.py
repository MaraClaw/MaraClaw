"""Full-state snapshot and idempotent restore for OpenClaw cutovers.

Directory layout beside the agent directory: ``_upgrade_snapshots/<run>`` is the
committed snapshot, ``_upgrade_snapshots/<run>.preflight`` the database copies the target image's preflight reads;
``<agent>.rollback-<run8>`` holds the discarded new state
between the two rename steps of a restore. Every function is safe to repeat.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from uuid import UUID

from app.services.host_disk_headroom import require_headroom, tree_bytes


def snapshot_path(agent_dir: Path, run_id: UUID) -> Path:
    return agent_dir.parent / "_upgrade_snapshots" / str(run_id)


def preflight_path(agent_dir: Path, run_id: UUID) -> Path:
    return snapshot_path(agent_dir, run_id).with_name(f"{run_id}.preflight")


def _discard_path(agent_dir: Path, run_id: UUID) -> Path:
    return agent_dir.with_name(f"{agent_dir.name}.rollback-{str(run_id)[:8]}")


def commit_snapshot(agent_dir: Path, run_id: UUID) -> Path:
    """Copy the whole agent directory, then publish it with one atomic rename.

    `OSError` with `ENOSPC` before anything is written when the host disk does not have its headroom free on top of the
    agent directory's measured size (`TimeoutError` when the directory cannot be measured in time).
    """
    final = snapshot_path(agent_dir, run_id)
    if final.exists():
        return final
    staging = final.with_name(f"{final.name}.tmp")
    if staging.exists():
        shutil.rmtree(staging)
    require_headroom(final.parent, tree_bytes(agent_dir))
    final.parent.mkdir(parents=True, exist_ok=True)
    try:
        _ = shutil.copytree(agent_dir, staging, symlinks=True)
        staging.rename(final)
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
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


def drop_snapshot(agent_dir: Path, run_id: UUID) -> None:
    """Remove the committed snapshot, its preflight copies and any discarded new state."""
    final = snapshot_path(agent_dir, run_id)
    for path in (
        final,
        final.with_name(f"{final.name}.tmp"),
        preflight_path(agent_dir, run_id),
        _discard_path(agent_dir, run_id),
    ):
        if path.exists():
            shutil.rmtree(path)
