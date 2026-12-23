"""Rehydrate an agent's mounted directory from storage through contained writes, pulling the mirror first (S3)."""

import errno
from contextlib import aclosing
from pathlib import Path
from uuid import UUID

import anyio

from app.core.logging import logger
from app.services.storage import LocalStorageBackend, normalize_storage_key
from app.services.storage_runtime.base import StorageBackend, StorageLinkRefusedError
from app.services.storage_runtime.channel_files import copy_into_guest_file, ensure_guest_directory
from app.services.storage_runtime.skill_journal import (
    folders_changed_in_place,
    journal_dir,
    skill_folder_of,
    unfinished_skill_folders,
)
from app.services.storage_runtime.skill_replacement import settle_skill_replacements
from app.services.workspace_mirror import MirrorMode, MirrorReconcileError, durable_store, reconcile_agent
from app.services.workspace_mirror_local import MARKER
from app.services.workspace_mirror_scope import in_scope

_BLOCKED_PATH_ERRNOS = frozenset({errno.ELOOP, errno.ENOTDIR})
# A start waits on its restore, so it gets longer than a worker pass before an unfinished restore fails the start.
START_PULL_BUDGET_SECONDS = 120.0


class WorkspaceRestoreError(OSError):
    """Durable storage could not restore a workspace that has no usable local copy, so the start must not go on.

    The same refusal covers a skill folder of the guest's own files that a stopped replacement left half changed.
    """


async def pull_durable_state(agent_id: UUID, agent_dir: Path) -> None:
    """In S3 mode, pull storage's side of the mirror into the guest directory before the guest starts.

    The caller holds the exclusive per-agent setup lock, so no lock is taken here. The pass only pulls: it writes
    nothing to storage and charges no quota. Local mode, and S3 with the mirror disabled, do nothing.

    The pass is one, within its budget, and keeps no scan for a later one. A walk of the guest tree that stops at its
    entry or time bound compares nothing, so it counts as unfinished: with no finished generation behind the directory
    the start is refused rather than booted on a restore that never reached the end of the tree.

    An interrupted replacement of a skill folder is settled first, so the pull never copies half of it; one that cannot
    be settled while storage is the guest's own tree refuses the start. Without a mirror this is all the pull does.
    """
    _ = await settle_skills_before_start(agent_dir)
    store = durable_store()
    if store is None:
        return
    await anyio.Path(agent_dir).mkdir(parents=True, exist_ok=True)
    try:
        _ = await reconcile_agent(
            agent_id, agent_dir, store, mode=MirrorMode.PULL_ONLY, budget_seconds=START_PULL_BUDGET_SECONDS
        )
    except MirrorReconcileError as exc:
        logger.warning(
            "[WorkspaceMirror] pull before start stopped early agent={} had_base={}: {}", agent_id, exc.had_base, exc
        )
        if not exc.had_base:
            raise WorkspaceRestoreError("Workspace could not be restored from storage") from exc


async def materialize_agent_files(
    storage: StorageBackend, prefix: str, agent_dir: Path, *, restored: frozenset[str] = frozenset()
) -> bool:
    """Write the files storage holds under ``prefix`` into ``agent_dir``; False when storage holds nothing for it.

    With the mirror active only the durable store is listed, and only keys the mirror does not own are written, never
    over a path a state snapshot just ``restored``. Otherwise local storage that is the guest's own directory is left as
    it is, without a walk, and any other facade tree is walked as it always was. Every write is contained in
    ``agent_dir``.

    An interrupted replacement of a skill folder is settled first, so the guest never consumes half of it; a folder that
    stays unsettled (an object in it was changed since and must not be overwritten) is left as the guest has it, unless
    storage is the guest's own tree, where those half changed files are the guest's and the start is refused.
    """
    unsettled = await settle_skills_before_start(agent_dir, storage)
    store = durable_store()
    if store is not None:
        await _materialize_durable(store, prefix, agent_dir, restored, unsettled)
        return True
    if not await storage.exists(prefix) and not await storage.is_dir(prefix):
        return False
    if await anyio.to_thread.run_sync(_is_storage_source, storage, prefix, agent_dir):
        return True
    for entry in await storage.list_dir(prefix):
        await materialize_entry(storage, entry.key, agent_dir, skipped=unsettled)
    return True


async def settle_skills_before_start(agent_dir: Path, storage: StorageBackend | None = None) -> frozenset[str]:
    """Settle the interrupted skill replacements of one agent; the folders left unsettled, to be kept out of any copy.

    Keeping a folder out of a copy hides nothing when storage is the guest's own tree: its half changed files are the
    guest's files, in place. The start is refused until the folder is settled, so the guest never boots on them.
    """
    unsettled = await settle_skill_replacements(agent_dir, storage)
    await anyio.to_thread.run_sync(refuse_half_replaced_skills, agent_dir, unsettled)
    return unsettled


def refuse_half_replaced_skills(agent_dir: Path, folders: frozenset[str] | None = None) -> None:
    """Refuse the start while a replacement of a skill folder left the guest's own files half changed; blocking.

    ``folders`` defaults to every folder whose replacement is unfinished. Only a plan whose storage is the guest's own
    tree counts, or one that cannot be read. This only reads: a start that keeps the guest's state as it is (an OpenClaw
    upgrade) must not settle, pull or restore anything, so it calls this alone.
    """
    pending = unfinished_skill_folders(agent_dir) if folders is None else folders
    in_place = sorted(folders_changed_in_place(agent_dir, pending))
    if in_place:
        journals = ", ".join(str(journal_dir(agent_dir, folder)) for folder in in_place)
        raise WorkspaceRestoreError(
            f"Skill {', '.join(in_place)} is half replaced in the guest's own files and is not settled: start the "
            f"guest again to settle it (first fix the files that blocked.json in its journal names, if it has one), or "
            f"remove the journal to give the replacement up ({journals})"
        )


async def materialize_entry(
    storage: StorageBackend, storage_key: str, local_root: Path, *, skipped: frozenset[str] = frozenset()
) -> None:
    """Materialize one entry; a guest symlink on its storage path skips only that entry, ``skipped`` skill folders all."""
    try:
        await _materialize_entry(storage, storage_key, local_root, skipped)
    except StorageLinkRefusedError:
        logger.warning("[Materialize] left {} alone: a symlink blocks its storage path", storage_key)


async def _materialize_entry(
    storage: StorageBackend, storage_key: str, local_root: Path, skipped: frozenset[str]
) -> None:
    rel = Path(storage_key).relative_to(Path(storage_key).parts[0]).as_posix()
    local_path = local_root / rel
    if local_path.is_symlink() or skill_folder_of(rel) in skipped:
        return
    if await storage.is_dir(storage_key):
        try:
            ensure_guest_directory(local_root, rel)
        except OSError as exc:
            _refuse_blocked_path(exc, rel)
            return
        for child in await storage.list_dir(storage_key):
            await materialize_entry(storage, child.key, local_root, skipped=skipped)
        return
    if _is_storage_source(storage, storage_key, local_path):
        # Copying a file onto itself truncates it, which corrupts SQLite WAL/SHM files a guest holds open.
        return
    await _place(storage, storage_key, rel, local_root)


async def _materialize_durable(
    store: StorageBackend, prefix: str, agent_dir: Path, restored: frozenset[str], skipped: frozenset[str]
) -> None:
    root = f"{prefix}/"
    async with aclosing(store.list_files_flat(root)) as entries:
        async for entry in entries:
            rel = entry.key.removeprefix(root)
            if not rel or normalize_storage_key(rel) != rel or "\0" in rel:
                logger.warning("[Materialize] skipped an unsafe storage key {!r}", entry.key)
            elif not _owned_elsewhere(rel) and rel not in restored and skill_folder_of(rel) not in skipped:
                await _place(store, entry.key, rel, agent_dir)


def _owned_elsewhere(rel: str) -> bool:
    """Keys the mirror owns, its own marker, and the guest runtime's ``.openclaw/`` tree."""
    return in_scope(rel) or rel == MARKER or rel.partition("/")[0] == ".openclaw"


async def _place(storage: StorageBackend, storage_key: str, rel: str, agent_dir: Path) -> None:
    materialized = await storage.materialize(storage_key)
    if materialized is None:
        raise RuntimeError(f"Storage backend cannot materialize a local file for {storage_key}")
    try:
        await anyio.to_thread.run_sync(copy_into_guest_file, agent_dir, rel, materialized.path)
    except OSError as exc:
        _refuse_blocked_path(exc, rel)
    finally:
        materialized.close()


def _refuse_blocked_path(exc: OSError, rel: str) -> None:
    """Tolerate the refusal of a path a guest symlink or file blocks; every other failure propagates."""
    if exc.errno not in _BLOCKED_PATH_ERRNOS:
        raise exc
    logger.warning("[Materialize] left {} alone: a symlink or file blocks its path", rel)


def _is_storage_source(storage: StorageBackend, storage_key: str, local_path: Path) -> bool:
    """True when ``local_path`` is the very file or directory local storage serves for ``storage_key``."""
    return (
        isinstance(storage, LocalStorageBackend)
        and local_path.exists()
        and (storage.root / storage_key).samefile(local_path)
    )
