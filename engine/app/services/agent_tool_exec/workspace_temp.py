from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import anyio

from app.core.logging import logger
from app.services.agent_setup_lock import drain_on_cancel
from app.services.storage import get_storage_backend, normalize_storage_key
from app.services.storage_runtime.base import (
    StorageBackend,
    StorageReadLimitExceededError,
    WriteCondition,
)
from app.services.storage_runtime.bounded import read_bounded
from app.services.storage_runtime.local_contained import names_fit_a_disk
from app.services.workspace_collaboration import normalize_workspace_path
from app.services.workspace_locking import workspace_locks

_FLUSH_CHUNK_BYTES: Final = 1024 * 1024
TOOL_MATERIALIZE_MAX_FILE_BYTES: Final = 10 * 1024 * 1024
TOOL_MATERIALIZE_MAX_TOTAL_BYTES: Final = 100 * 1024 * 1024
# A choice, not a measurement: a quarter of the threads the S3 backend has by default, and the most files a copy holds.
_DOWNLOADS_AT_ONCE: Final = 8
TEMP_WORKSPACE_DEFAULT_PATHS: Final = ["workspace", "memory", "skills", "focus.md", "soul.md", "HEARTBEAT.md"]

type FlushTempWorkspaceResult = dict[str, list[str]]


@dataclass
class TempWorkspaceManifestEntry:
    rel_path: str
    storage_key: str
    base_version_token: str
    base_hash: str
    size: int


@dataclass
class TempWorkspace:
    temp_dir: tempfile.TemporaryDirectory[str]
    root: Path
    agent_id: uuid.UUID
    tenant_id: str | None
    selected_paths: list[str]
    manifest: dict[str, TempWorkspaceManifestEntry]

    def cleanup(self) -> None:
        self.temp_dir.cleanup()


@dataclass(frozen=True)
class _ListedFile:
    """One file to copy: where it is stored, where it goes, and the size its listing gave."""

    key: str
    rel_path: str
    target: Path
    size: int


def _safe_local_target(local_root: Path, rel_path: str) -> Path | None:
    """Where the copy of ``rel_path`` goes; None for a path that leaves ``local_root`` or that no disk can hold."""
    if not names_fit_a_disk(rel_path):
        return None
    root_resolved = local_root.resolve()
    target = (local_root / rel_path).resolve()
    if not target.is_relative_to(root_resolved):
        return None
    return target


async def _materialize_storage_workspace(storage: StorageBackend, storage_key: str, local_root: Path) -> None:
    if not await storage.is_dir(storage_key):
        return
    for entry in await storage.list_dir(storage_key):
        await _materialize_storage_entry(storage, entry.key, storage_key, local_root)


async def _materialize_storage_entry(
    storage: StorageBackend,
    entry_key: str,
    root_key: str,
    local_root: Path,
) -> None:
    rel = entry_key.removeprefix(root_key.rstrip("/") + "/")
    target = _safe_local_target(local_root, rel)
    if target is None:
        return
    if await storage.is_dir(entry_key):
        target.mkdir(parents=True, exist_ok=True)
        for child in await storage.list_dir(entry_key):
            await _materialize_storage_entry(storage, child.key, root_key, local_root)
        return
    data = await storage.read_bytes_bounded(entry_key, TOOL_MATERIALIZE_MAX_FILE_BYTES)
    _ = await anyio.to_thread.run_sync(_write_local_file, target, data)


def _write_local_file(target: Path, data: bytes) -> None:
    """Write ``data`` under a new parent, off the event loop."""
    target.parent.mkdir(parents=True, exist_ok=True)
    _ = target.write_bytes(data)


async def _prepare_temp_workspace(
    agent_id: uuid.UUID,
    tenant_id: str | None = None,
    paths: list[str] | None = None,
    company_files: bool = False,
) -> TempWorkspace:
    """Copy what ``paths`` names, or the default set; ``company_files`` also copies named company files, to be read."""
    tmp = tempfile.TemporaryDirectory(prefix=f"maraclaw-agent-{str(agent_id)[:8]}-")
    temp_ws = Path(tmp.name)
    for folder in ("workspace", "memory", "skills"):
        (temp_ws / folder).mkdir(parents=True, exist_ok=True)

    from app.services import agent_tools

    storage = get_storage_backend()
    budget = {"total": 0}
    named = TEMP_WORKSPACE_DEFAULT_PATHS if paths is None else [path for path in paths if path]
    selected: list[str] = []
    manifest: dict[str, TempWorkspaceManifestEntry] = {}
    try:
        for rel_path in named:
            storage_key, normalized, is_enterprise = agent_tools._tool_storage_key(agent_id, rel_path, tenant_id)
            if is_enterprise:
                # The write-back knows only `selected` and `manifest`, so it touches no company path, copied or not.
                if company_files and tenant_id not in (None, ""):
                    await _materialize_storage_path_with_budget(storage, storage_key, normalized, temp_ws, budget, {})
                continue
            selected.append(rel_path)
            await _materialize_storage_path_with_budget(storage, storage_key, normalized, temp_ws, budget, manifest)
    except BaseException:
        tmp.cleanup()
        raise
    return TempWorkspace(
        temp_dir=tmp,
        root=temp_ws,
        agent_id=agent_id,
        tenant_id=tenant_id,
        selected_paths=selected,
        manifest=manifest,
    )


async def _materialize_storage_path_with_budget(
    storage: StorageBackend,
    storage_key: str,
    rel_path: str,
    local_root: Path,
    budget: dict[str, int],
    manifest: dict[str, TempWorkspaceManifestEntry],
) -> None:
    """Copy one selected path and add its files to ``manifest``; a file that no longer fits into the total is left out.

    Only the selected path is probed. Below a folder the listings say what each entry is and how large, and listing
    order decides which files fit, whichever download ends first.
    """
    if await storage.is_file(storage_key):
        target = _safe_local_target(local_root, rel_path)
        if target is None:
            return
        # Nothing listed this file, so its size is not known; the copy goes by the bytes it reads.
        selected = await _copy_within_budget(storage, _ListedFile(storage_key, rel_path, target, size=0), budget)
        if selected is not None:
            manifest[selected.rel_path] = selected
        return
    if not await storage.is_dir(storage_key):
        return

    files: list[_ListedFile] = []
    await _list_folder(storage, storage_key, rel_path, local_root, files)

    remaining = TOOL_MATERIALIZE_MAX_TOTAL_BYTES - budget["total"]
    admitted: list[_ListedFile] = []
    for file in files:
        if file.size > TOOL_MATERIALIZE_MAX_FILE_BYTES:
            raise StorageReadLimitExceededError(TOOL_MATERIALIZE_MAX_FILE_BYTES, file.size)
        if file.size <= remaining:
            admitted.append(file)
            remaining -= file.size

    copied: list[TempWorkspaceManifestEntry | None] = [None] * len(admitted)
    grown: list[int] = []
    pending = iter(enumerate(admitted))

    async def download() -> None:
        for index, file in pending:
            try:
                copied[index] = await _copy_file(storage, file, file.size)
            except StorageReadLimitExceededError:
                grown.append(index)
            except OSError as error:
                if not _not_a_file(error):
                    raise

    caller = asyncio.current_task()
    cancels = caller.cancelling() if caller is not None else 0
    try:
        async with anyio.create_task_group() as group:
            for _ in range(min(_DOWNLOADS_AT_ONCE, len(admitted))):
                group.start_soon(download)
    except ExceptionGroup as failed:
        if caller is not None and caller.cancelling() > cancels:
            # A task group that collected an error reports it even when its caller was cancelled meanwhile.
            await anyio.lowlevel.checkpoint_if_cancelled()
            raise asyncio.CancelledError from None
        raise failed.exceptions[0] from None

    budget["total"] += sum(entry.size for entry in copied if entry is not None)
    for index in sorted(grown):
        try:
            copied[index] = await _copy_within_budget(storage, admitted[index], budget)
        except OSError as error:
            if not _not_a_file(error):
                raise
    for entry in copied:
        if entry is not None:
            manifest[entry.rel_path] = entry


async def _list_folder(
    storage: StorageBackend, key: str, rel_path: str, local_root: Path, files: list[_ListedFile]
) -> None:
    """Create the local folder and append every file below it to ``files``, in listing order, one listing per folder."""
    folder = _safe_local_target(local_root, rel_path)
    if folder is None:
        return
    folder.mkdir(parents=True, exist_ok=True)
    entries = await storage.list_dir(key)
    # One key can be a file and a folder at once, and on disk only one of them can have the name: the file, unless it is
    # the legacy store's, whose disk has no such folder, so that the folder is the primary's.
    folder_keys = {entry.key for entry in entries if entry.is_dir}
    file_keys = {
        entry.key for entry in entries if not entry.is_dir and not (entry.legacy_only and entry.key in folder_keys)
    }
    for entry in entries:
        child_rel = f"{rel_path.rstrip('/')}/{entry.name}" if rel_path else entry.name
        if entry.is_dir:
            if entry.key not in file_keys:
                await _list_folder(storage, entry.key, child_rel, local_root, files)
            continue
        target = _safe_local_target(local_root, child_rel) if entry.key in file_keys else None
        if target is not None:
            files.append(_ListedFile(entry.key, child_rel, target, entry.size))


async def _copy_within_budget(
    storage: StorageBackend, file: _ListedFile, budget: dict[str, int]
) -> TempWorkspaceManifestEntry | None:
    """Copy one file and count it, or return None when it does not fit into the remaining total.

    A file above the single-file limit raises `StorageReadLimitExceededError`.
    """
    remaining = TOOL_MATERIALIZE_MAX_TOTAL_BYTES - budget["total"]
    try:
        entry = await _copy_file(storage, file, min(TOOL_MATERIALIZE_MAX_FILE_BYTES, remaining))
    except StorageReadLimitExceededError as exc:
        if remaining >= TOOL_MATERIALIZE_MAX_FILE_BYTES or exc.size_bytes > TOOL_MATERIALIZE_MAX_FILE_BYTES:
            raise
        return None
    budget["total"] += entry.size
    return entry


async def _copy_file(storage: StorageBackend, file: _ListedFile, max_bytes: int) -> TempWorkspaceManifestEntry:
    """Copy one file of at most ``max_bytes``; its version and hash are those of the snapshot that held the bytes."""
    snapshot = await storage.read_snapshot_bounded(file.key, max_bytes)
    # A cancelled task leaves its thread writing, which could create the removed temporary directory again.
    await drain_on_cancel(anyio.to_thread.run_sync(_write_local_file, file.target, snapshot.data))
    # The write lands even while the copy is being stopped: leave here, before another file is asked for.
    await anyio.lowlevel.checkpoint_if_cancelled()
    return TempWorkspaceManifestEntry(
        rel_path=normalize_workspace_path(file.rel_path),
        storage_key=file.key,
        base_version_token=snapshot.version.token,
        base_hash=snapshot.sha256,
        size=len(snapshot.data),
    )


def _not_a_file(error: OSError) -> bool:
    """Whether a listed entry turned out to be gone, or to be something else than a file.

    ENXIO (Linux) and EOPNOTSUPP (macOS) are what opening a Unix socket reports.
    """
    return isinstance(error, FileNotFoundError) or error.errno in (errno.ENXIO, errno.EOPNOTSUPP)


async def flush_temp_workspace(
    temp_workspace: TempWorkspace,
    conflict_mode: str = "fail",
) -> FlushTempWorkspaceResult:
    """Flush local changes back to storage using manifest-based conflict checks."""

    storage = get_storage_backend()
    selected_paths = [normalize_workspace_path(path) for path in temp_workspace.selected_paths]
    manifest = temp_workspace.manifest
    local_files = _collect_temp_workspace_files(temp_workspace.root, selected_paths)

    updated: list[str] = []
    conflicted: list[str] = []
    deleted: list[str] = []
    skipped: list[str] = []
    changed: list[str] = []

    try:
        async with workspace_locks(temp_workspace.agent_id, selected_paths):
            for rel_path, local_path in local_files.items():
                if local_path.name.startswith("_exec_tmp") or "__pycache__" in local_path.parts:
                    continue
                entry = manifest.get(rel_path)
                digest = await anyio.to_thread.run_sync(_digest_local_file, local_path)
                if digest is not None and entry and entry.base_hash == digest:
                    skipped.append(rel_path)
                    continue
                data = None if digest is None else await anyio.to_thread.run_sync(_read_local_file, local_path)
                if data is None:
                    logger.warning(
                        f"[temp-workspace] A file of agent {temp_workspace.agent_id} exceeds "
                        f"{TOOL_MATERIALIZE_MAX_FILE_BYTES} bytes"
                    )
                    conflicted.append(rel_path)
                    if conflict_mode == "fail":
                        return {"updated": updated, "deleted": deleted, "conflicted": conflicted, "skipped": skipped}
                    continue
                condition = (
                    WriteCondition(version_token=entry.base_version_token)
                    if entry
                    else WriteCondition(require_absent=True)
                )
                storage_key = (
                    entry.storage_key if entry else normalize_storage_key(f"{temp_workspace.agent_id}/{rel_path}")
                )
                result = await storage.write_bytes_if_match(
                    storage_key,
                    data,
                    condition=condition,
                )
                if not result.ok:
                    conflicted.append(rel_path)
                    if conflict_mode == "fail":
                        return {"updated": updated, "deleted": deleted, "conflicted": conflicted, "skipped": skipped}
                    continue
                updated.append(rel_path)
                changed.append(rel_path)

            for rel_path, entry in manifest.items():
                if rel_path in local_files:
                    continue
                if _safe_local_target(temp_workspace.root, rel_path) is None:
                    skipped.append(rel_path)
                    continue
                result = await storage.delete_if_match(
                    entry.storage_key,
                    condition=WriteCondition(version_token=entry.base_version_token),
                )
                if result.ok or result.copy_stayed:
                    changed.append(rel_path)
                if not result.ok:
                    conflicted.append(rel_path)
                    if conflict_mode == "fail":
                        return {"updated": updated, "deleted": deleted, "conflicted": conflicted, "skipped": skipped}
                    continue
                deleted.append(rel_path)
    finally:
        if changed:
            from app.services.agent_context_cache import invalidate_for_workspace_paths

            await invalidate_for_workspace_paths(temp_workspace.agent_id, *changed)

    return {"updated": updated, "deleted": deleted, "conflicted": conflicted, "skipped": skipped}


def _digest_local_file(path: Path) -> str | None:
    """Hash a file in chunks, or ``None`` once it holds more than the per-file cap; never reads an oversize file."""
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as stream:
        if os.fstat(stream.fileno()).st_size > TOOL_MATERIALIZE_MAX_FILE_BYTES:
            return None
        while chunk := stream.read(_FLUSH_CHUNK_BYTES):
            total += len(chunk)
            if total > TOOL_MATERIALIZE_MAX_FILE_BYTES:
                return None
            digest.update(chunk)
    return digest.hexdigest()


def _read_local_file(path: Path) -> bytes | None:
    """The file's bytes, or ``None`` when it holds more than the per-file cap."""
    with path.open("rb") as stream:
        try:
            return read_bounded(stream, TOOL_MATERIALIZE_MAX_FILE_BYTES)
        except StorageReadLimitExceededError:
            return None


def _collect_temp_workspace_files(root: Path, selected_paths: list[str]) -> dict[str, Path]:
    files: dict[str, Path] = {}
    root_resolved = root.resolve()
    for selected in selected_paths:
        if not selected:
            continue
        target = (root_resolved / selected).resolve()
        if not target.is_relative_to(root_resolved):
            continue
        if target.is_file():
            files[normalize_workspace_path(selected)] = target
            continue
        if not target.exists() or not target.is_dir():
            continue
        for path in target.rglob("*"):
            if not path.is_file():
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(root_resolved):
                continue
            rel = resolved.relative_to(root_resolved).as_posix()
            files[normalize_workspace_path(rel)] = path
    return files


def _is_enterprise_info_path(path: str | None) -> bool:
    normalized = str(path or "").replace("\\", "/").strip().strip("/")
    return normalized == "enterprise_info" or normalized.startswith("enterprise_info/")
