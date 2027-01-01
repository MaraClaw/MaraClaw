"""Workspace collaboration helpers.

All user and agent writes should pass through this module so file history,
rollback, and human edit locks remain consistent across REST APIs and tools.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from pathlib import Path
from typing import assert_never

from app.core.logging import logger
from app.dao.workspace_dao import workspace_edit_lock_dao, workspace_file_revision_dao
from app.records.workspace import WorkspaceEditLockRecord, WorkspaceFileRevisionRecord
from app.services.guest_folders import OWN_FOLDERS
from app.services.storage import get_storage_backend, normalize_storage_key
from app.services.storage_runtime.base import (
    BATCH_KEY_LIMIT,
    ConditionalWriteResult,
    CopyRequest,
    StoppedDelete,
    StorageBackend,
    StorageReadLimitExceededError,
    StorageVersion,
    WriteCondition,
    listed_files,
)
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.quota_errors import StorageKeyPendingError
from app.services.workspace_locking import WorkspaceLockLostError, check_workspace_lock, workspace_locks

USER_AUTOSAVE_MERGE_SECONDS = 60
EDIT_LOCK_TTL_SECONDS = 90
# The delete and move tools refuse these files. tasks.json is also read-only for agents (a snapshot synced from the
# database); soul.md stays writable.
TASKS_SNAPSHOT_FILE = "tasks.json"
PROTECTED_WORKSPACE_FILES = frozenset({TASKS_SNAPSHOT_FILE, "soul.md"})
MAX_REVISION_TEXT_BYTES = 512 * 1024
MAX_REVISION_PATH_CHARS = 500  # the width of workspace_file_revisions.path
_COPY_STAYED = "the agent's own copy changed or could not be removed, and is still there"
MAX_NAMED_REJECTED_PATHS = 50
# Operations that are recorded even when neither side of the change has any text.
_RECORDED_WITHOUT_TEXT = frozenset(
    {
        "delete",
        "delete_unconfirmed",
        "move_source",
        "move_source_unconfirmed",
        "move_destination",
        "move_destination_unconfirmed",
    }
)
BINARY_REVISION_EXTENSIONS = {
    ".7z",
    ".avif",
    ".bin",
    ".bmp",
    ".doc",
    ".docx",
    ".exe",
    ".gif",
    ".gz",
    ".ico",
    ".jpeg",
    ".jpg",
    ".mov",
    ".mp3",
    ".mp4",
    ".odp",
    ".ods",
    ".odt",
    ".pdf",
    ".png",
    ".ppt",
    ".pptx",
    ".rar",
    ".tar",
    ".webp",
    ".xls",
    ".xlsx",
    ".zip",
}


@dataclass
class WorkspaceWriteResult:
    ok: bool
    path: str
    message: str
    revision_id: str | None = None
    locked_by_user_id: str | None = None
    rejected_paths: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class RevisionText:
    """A file's text as a revision stores it; ``omitted`` when the file is binary or past ``MAX_REVISION_TEXT_BYTES``."""

    text: str | None = None
    omitted: bool = False


def content_hash(content: str | None) -> str:
    """Return a stable hash for text content."""
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()


def normalize_workspace_path(path: str) -> str:
    """Normalize a workspace path without allowing absolute traversal; it names the same file as its storage key."""
    return normalize_storage_key(path)


async def cleanup_expired_locks() -> None:
    """Remove stale edit locks."""
    _ = await workspace_edit_lock_dao.delete_expired(now=datetime.now(UTC))


async def acquire_edit_lock(
    *,
    agent_id: uuid.UUID,
    path: str,
    user_id: uuid.UUID,
    session_id: str | None = None,
) -> WorkspaceEditLockRecord:
    """Acquire or refresh a human edit lock."""
    await cleanup_expired_locks()
    normalized = normalize_workspace_path(path)
    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=EDIT_LOCK_TTL_SECONDS)
    return await workspace_edit_lock_dao.upsert_for_path(
        agent_id=agent_id,
        path=normalized,
        user_id=user_id,
        session_id=session_id,
        expires_at=expires_at,
    )


async def release_edit_lock(
    *,
    agent_id: uuid.UUID,
    path: str,
    user_id: uuid.UUID,
) -> None:
    """Release a human edit lock owned by a user."""
    await workspace_edit_lock_dao.delete_for_user_path(
        agent_id=agent_id,
        path=normalize_workspace_path(path),
        user_id=user_id,
    )


async def get_active_lock(
    *,
    agent_id: uuid.UUID,
    path: str,
) -> WorkspaceEditLockRecord | None:
    """Return an active lock for a file, if present."""
    await cleanup_expired_locks()
    return await workspace_edit_lock_dao.get_for_path(agent_id, normalize_workspace_path(path))


async def record_revision(
    *,
    agent_id: uuid.UUID,
    path: str,
    operation: str,
    actor_type: str,
    actor_id: uuid.UUID | None,
    before_content: str | None,
    after_content: str | None,
    session_id: str | None = None,
    merge_user_autosave: bool = False,
    content_omitted: bool = False,
) -> WorkspaceFileRevisionRecord | None:
    """Record a revision, optionally merging rapid user autosaves.

    ``content_omitted`` marks a revision whose file text was left out because it was binary or too large to read for
    history; it is always recorded, even when the stored texts match, and it cannot be restored.
    """
    normalized = normalize_workspace_path(path)
    # PostgreSQL text columns cannot store NUL bytes. Treat such content as
    # non-text revision data so binary files can still be moved/deleted safely.
    before_content = before_content.replace("\x00", "") if before_content is not None else None
    after_content = after_content.replace("\x00", "") if after_content is not None else None
    before = before_content or ""
    after = after_content or ""
    if before == after and operation not in _RECORDED_WITHOUT_TEXT and not content_omitted:
        return None

    group_key = None
    if merge_user_autosave and actor_type == "user" and actor_id:
        group_key = f"user-autosave:{agent_id}:{normalized}:{actor_id}"
        cutoff = datetime.now(UTC) - timedelta(seconds=USER_AUTOSAVE_MERGE_SECONDS)
        existing = await workspace_file_revision_dao.find_mergeable_autosave(
            agent_id=agent_id,
            path=normalized,
            actor_id=actor_id,
            group_key=group_key,
            cutoff=cutoff,
        )
        if existing:
            return await workspace_file_revision_dao.update(
                db_obj=existing,
                obj_in={
                    "after_content": after,
                    "content_hash": content_hash(after),
                    "session_id": session_id or existing.session_id,
                },
            )

    return await workspace_file_revision_dao.create(
        obj_in={
            "agent_id": agent_id,
            "path": normalized,
            "operation": operation,
            "actor_type": actor_type,
            "actor_id": actor_id,
            "session_id": session_id,
            "before_content": before_content,
            "after_content": after_content,
            "content_hash": content_hash(after_content),
            "group_key": group_key,
            "content_omitted": content_omitted,
        }
    )


async def write_workspace_file(
    *,
    agent_id: uuid.UUID,
    path: str,
    content: str,
    actor_type: str,
    actor_id: uuid.UUID | None,
    operation: str = "write",
    session_id: str | None = None,
    enforce_human_lock: bool = True,
    merge_user_autosave: bool = False,
    expected_version_token: str | None = None,
) -> WorkspaceWriteResult:
    """Write text content, enforcing human locks for agent/system actors."""
    normalized = normalize_workspace_path(path)
    if not normalized:
        return WorkspaceWriteResult(False, normalized, "Missing file path")

    if enforce_human_lock and actor_type != "user":
        lock = await get_active_lock(agent_id=agent_id, path=normalized)
        if lock:
            return WorkspaceWriteResult(
                False,
                normalized,
                (
                    f"Human is currently editing {normalized}. Do not modify it now. "
                    "Ask the user to finish editing, or work on another file."
                ),
                locked_by_user_id=str(lock.user_id),
            )

    storage = get_storage_backend()
    storage_key = normalize_storage_key(f"{agent_id}/{normalized}")
    before = await read_revision_text(storage, storage_key) if await storage.exists(storage_key) else RevisionText()
    write_result = await storage.write_bytes_if_match(
        storage_key,
        content.encode("utf-8"),
        condition=WriteCondition(version_token=expected_version_token) if expected_version_token is not None else None,
        content_type="text/plain; charset=utf-8",
    )
    if not write_result.ok:
        return WorkspaceWriteResult(False, normalized, f"Conflict detected while writing {normalized}")

    revision = await record_revision(
        agent_id=agent_id,
        path=normalized,
        operation=operation,
        actor_type=actor_type,
        actor_id=actor_id,
        before_content=before.text,
        after_content=content,
        session_id=session_id,
        merge_user_autosave=merge_user_autosave,
        content_omitted=before.omitted,
    )
    from app.services.agent_context_cache import invalidate_for_workspace_paths

    await invalidate_for_workspace_paths(agent_id, normalized)
    return WorkspaceWriteResult(
        True,
        normalized,
        f"Written to {normalized} ({len(content)} chars)",
        revision_id=str(revision.id) if revision else None,
    )


async def delete_workspace_file(
    *,
    agent_id: uuid.UUID,
    path: str,
    actor_type: str,
    actor_id: uuid.UUID | None,
    session_id: str | None = None,
    enforce_human_lock: bool = True,
    expected_version_token: str | None = None,
) -> WorkspaceWriteResult:
    """Delete a workspace file and record the deleted content."""
    normalized = normalize_workspace_path(path)
    if not normalized:
        return WorkspaceWriteResult(
            False, normalized, "Cannot delete the workspace root. Provide a file or folder path."
        )
    if normalized in PROTECTED_WORKSPACE_FILES:
        return WorkspaceWriteResult(False, normalized, f"{normalized} cannot be deleted (protected)")
    storage = get_storage_backend()
    storage_key = normalize_storage_key(f"{agent_id}/{normalized}")
    if enforce_human_lock and actor_type != "user":
        lock = await get_active_lock(agent_id=agent_id, path=normalized)
        if lock:
            return WorkspaceWriteResult(
                False,
                normalized,
                f"Human is currently editing {normalized}. Do not delete it now.",
                locked_by_user_id=str(lock.user_id),
            )
    storage_is_file = await storage.is_file(storage_key)
    storage_is_dir = await storage.is_dir(storage_key)
    # A socket or named pipe on local disk is neither a file nor a folder.
    if not storage_is_file and not storage_is_dir and not await storage.exists(storage_key):
        return WorkspaceWriteResult(False, normalized, f"File not found: {normalized}")
    before = await read_revision_text(storage, storage_key) if storage_is_file else RevisionText()
    async with workspace_locks(agent_id, [normalized]):
        if storage_is_dir:
            before = None
            outcome = await delete_storage_tree(storage, storage_key)
            failure = tree_failure(agent_id, "deleting", normalized, outcome)
        else:
            outcome = await delete_storage_file(storage, storage_key, expected_version_token)
            failure = delete_failure(normalized, outcome)
            if failure is not None and not outcome.done:
                return failure
    revision = await _record_each_file(
        agent_id,
        _delete_entries(agent_id, outcome),
        actor_type=actor_type,
        actor_id=actor_id,
        session_id=session_id,
        before=before,
    )
    from app.services.agent_context_cache import invalidate_for_workspace_paths

    await invalidate_for_workspace_paths(agent_id, normalized)
    if outcome.error is not None:
        raise outcome.error
    if failure is not None:
        return failure
    return WorkspaceWriteResult(
        True,
        normalized,
        f"Deleted {normalized}",
        revision_id=str(revision.id) if revision else None,
    )


def delete_failure(path: str, outcome: TreeOutcome) -> WorkspaceWriteResult | None:
    """The failed result for one file that is still there, else ``None``; the caller also records one that is ``done``."""
    if not outcome.rejected:
        return None
    stayed = f": storage no longer holds it, but {_COPY_STAYED}" if outcome.done else ""
    return WorkspaceWriteResult(False, path, f"Conflict detected while deleting {path}{stayed}")


async def move_workspace_path(
    *,
    agent_id: uuid.UUID,
    source_path: str,
    destination_path: str,
    actor_type: str,
    actor_id: uuid.UUID | None,
    session_id: str | None = None,
    enforce_human_lock: bool = True,
    overwrite: bool = False,
    expected_source_version_token: str | None = None,
    expected_destination_version_token: str | None = None,
) -> WorkspaceWriteResult:
    """Move or rename a workspace file/folder while respecting edit locks."""
    source_normalized = normalize_workspace_path(source_path)
    destination_normalized = normalize_workspace_path(destination_path)
    if not source_normalized:
        return WorkspaceWriteResult(False, source_normalized, "Missing source path")
    if not destination_normalized:
        return WorkspaceWriteResult(False, destination_normalized, "Missing destination path")
    if source_normalized in PROTECTED_WORKSPACE_FILES:
        return WorkspaceWriteResult(False, source_normalized, f"{source_normalized} cannot be moved (protected)")

    storage = get_storage_backend()
    source_key = normalize_storage_key(f"{agent_id}/{source_normalized}")
    source_exists = await storage.exists(source_key)
    source_is_dir = await storage.is_dir(source_key)
    if not source_exists and not source_is_dir:
        return WorkspaceWriteResult(False, source_normalized, f"File not found: {source_normalized}")

    destination_key = normalize_storage_key(f"{agent_id}/{destination_normalized}")
    destination_is_dir = await storage.is_dir(destination_key)
    if destination_path.replace("\\", "/").strip().endswith("/") or destination_is_dir:
        destination_normalized = normalize_workspace_path(f"{destination_normalized}/{Path(source_normalized).name}")
        destination_key = normalize_storage_key(f"{agent_id}/{destination_normalized}")

    if source_key == destination_key:
        return WorkspaceWriteResult(False, source_normalized, "Source and destination are the same")
    if source_is_dir and destination_key.startswith(source_key + "/"):
        return WorkspaceWriteResult(False, source_normalized, "Cannot move a folder into itself")
    if source_is_dir and source_key.startswith(destination_key + "/"):
        return WorkspaceWriteResult(
            False, source_normalized, f"Cannot replace {destination_normalized} with a folder inside it"
        )

    if enforce_human_lock and actor_type != "user":
        for locked_path in (source_normalized, destination_normalized):
            lock = await get_active_lock(agent_id=agent_id, path=locked_path)
            if lock:
                return WorkspaceWriteResult(
                    False,
                    locked_path,
                    (
                        f"Human is currently editing {locked_path}. Do not move it now. "
                        "Ask the user to finish editing, or choose another path."
                    ),
                    locked_by_user_id=str(lock.user_id),
                )

    move = ResolvedMove(
        agent_id=agent_id,
        source=source_normalized,
        destination=destination_normalized,
        source_key=source_key,
        destination_key=destination_key,
        overwrite=overwrite,
        expected_source_token=expected_source_version_token,
        expected_destination_token=expected_destination_version_token,
    )
    async with workspace_locks(agent_id, [source_normalized, destination_normalized]):
        outcome = await (_move_folder(storage, move) if source_is_dir else _move_file(storage, move))

    failure: WorkspaceWriteResult | None = None
    error: Exception | None = None
    touched = (source_normalized, destination_normalized)
    match outcome:
        case WorkspaceWriteResult():
            return outcome
        case FolderMove(replaced=replaced, replaced_text=replaced_text, moved=moved, held=held):
            # The rows of one insert have the same time. A moved file can take the path of a replaced one, whose row
            # has to be older, so the replaced files are recorded first, on their own.
            revision = await _record_each_file(
                agent_id,
                _delete_entries(agent_id, replaced),
                actor_type=actor_type,
                actor_id=actor_id,
                session_id=session_id,
                before=replaced_text,
            )
            if moved is None:
                touched = (destination_normalized,)
                failure = tree_failure(agent_id, "replacing", destination_normalized, replaced)
                error = replaced.error
            else:
                failure = tree_failure(agent_id, "moving", source_normalized, moved)
                if held:
                    failure = WorkspaceWriteResult(
                        False,
                        source_normalized,
                        (
                            f"{source_normalized} is still there: it holds something that cannot be moved, such as a "
                            "link, or that was added meanwhile"
                        ),
                    )
                error = moved.error
                revision = await _record_each_file(
                    agent_id,
                    _move_entries(agent_id, source_normalized, destination_normalized, moved),
                    actor_type=actor_type,
                    actor_id=actor_id,
                    session_id=session_id,
                )
        case FileMove() as published:
            source_revision = (
                await record_revision(
                    agent_id=agent_id,
                    path=source_normalized,
                    operation=published.source.operation,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    before_content=published.source_before.text,
                    after_content=None,
                    session_id=session_id,
                    content_omitted=published.source_before.omitted,
                )
                if published.source.operation is not None
                else None
            )
            destination_revision = (
                await record_revision(
                    agent_id=agent_id,
                    path=destination_normalized,
                    operation="move_destination" if published.landed else "move_destination_unconfirmed",
                    actor_type=actor_type,
                    actor_id=actor_id,
                    before_content=published.destination_before.text,
                    after_content=published.destination_after.text,
                    session_id=session_id,
                    content_omitted=published.destination_before.omitted or published.destination_after.omitted,
                )
                if published.landed is not False
                else None
            )
            revision = destination_revision or source_revision
            error = published.error
            match published.source:
                case SourceFate.REMOVED:
                    left = ""
                case SourceFate.COPY_STAYED:
                    left = f"storage no longer holds {source_normalized}, but {_COPY_STAYED}"
                case SourceFate.CHANGED:
                    touched = (destination_normalized,)
                    left = f"{source_normalized} was not removed because it changed after it was copied"
                case SourceFate.UNCONFIRMED:
                    left = (
                        f"storage did not confirm that {source_normalized} was removed. "
                        "Check both files before trying again"
                    )
                case SourceFate.KEPT:
                    left = f"storage did not confirm that {source_normalized} was removed, and it is still there"
                case _:
                    assert_never(published.source)
            if left:
                stopped = published.source in (SourceFate.UNCONFIRMED, SourceFate.KEPT)
                cause = "Storage failed" if stopped else "Conflict detected"
                failure = WorkspaceWriteResult(
                    False,
                    source_normalized,
                    (
                        f"{cause} while finalizing move for {source_normalized}: {destination_normalized} now holds "
                        f"the copy, and {left}"
                    ),
                )
        case _:
            assert_never(outcome)
    from app.services.agent_context_cache import invalidate_for_workspace_paths

    await invalidate_for_workspace_paths(agent_id, *touched)
    if error is not None:
        raise error
    if failure is not None:
        return failure
    return WorkspaceWriteResult(
        True,
        destination_normalized,
        f"Moved {source_normalized} to {destination_normalized}",
        revision_id=str(revision.id) if revision else None,
    )


@dataclass(frozen=True, slots=True)
class ResolvedMove:
    """A move whose paths are settled: workspace paths and storage keys, and what the caller expects to find."""

    agent_id: uuid.UUID
    source: str
    destination: str
    source_key: str
    destination_key: str
    overwrite: bool
    expected_source_token: str | None
    expected_destination_token: str | None


class SourceFate(Enum):
    """What became of a moved file's source: ``KEPT`` is one storage failed to remove, or whose copy failed."""

    REMOVED = auto()
    COPY_STAYED = auto()
    CHANGED = auto()
    UNCONFIRMED = auto()
    KEPT = auto()

    @property
    def operation(self) -> str | None:
        """The revision this leaves at the source; ``None`` when the move did not take the file away."""
        match self:
            case SourceFate.REMOVED | SourceFate.COPY_STAYED:
                return "move_source"
            case SourceFate.UNCONFIRMED:
                return "move_source_unconfirmed"
            case SourceFate.CHANGED | SourceFate.KEPT:
                return None


@dataclass(frozen=True, slots=True)
class FileMove:
    """A file now published at its destination, and what is left of its source.

    ``error`` is the storage failure that ended the copy. ``landed`` then says whether the destination holds it all the
    same, or is ``None`` when that cannot be told. The caller records it, drops its caches and then raises the error.
    """

    source_before: RevisionText
    destination_before: RevisionText
    destination_after: RevisionText
    source: SourceFate
    landed: bool | None = True
    error: Exception | None = None


def _destination_exists(destination: str) -> WorkspaceWriteResult:
    return WorkspaceWriteResult(
        False, destination, f"Destination already exists: {destination}. Set overwrite=true to replace it."
    )


def _replace_conflict(destination: str) -> WorkspaceWriteResult:
    return WorkspaceWriteResult(False, destination, f"Conflict detected while replacing {destination}")


async def _move_file(storage: StorageBackend, move: ResolvedMove) -> WorkspaceWriteResult | FileMove:
    """Publish the source over the destination version read now, then remove only the version that was copied.

    Nothing is deleted first, so a source or destination that changed since it was read leaves both files as they
    were, and a destination that appeared meanwhile is never replaced unless the caller allowed replacing it. A file
    never takes the place of a folder.
    """
    if await storage.is_dir(move.destination_key):
        return WorkspaceWriteResult(
            False, move.destination, f"{move.destination} is a folder; a file cannot replace a folder"
        )
    source_version = await storage.get_move_source(move.source_key)
    destination_version = await storage.get_version(move.destination_key)
    if move.expected_source_token is not None and source_version.token != move.expected_source_token:
        return WorkspaceWriteResult(False, move.source, f"Conflict detected while moving {move.source}")
    if move.expected_destination_token is not None and destination_version.token != move.expected_destination_token:
        return _replace_conflict(move.destination)
    if destination_version.exists and not move.overwrite:
        return _destination_exists(move.destination)
    source_before = await read_revision_text(storage, move.source_key)
    destination_before = (
        await read_revision_text(storage, move.destination_key) if destination_version.exists else RevisionText()
    )
    # The copy holds the source's bytes, so its text is taken here: a read that fails after the move would report a
    # finished move as failed, with nothing recorded.
    destination_after = await read_revision_text(storage, move.source_key, stored_as=move.destination_key)
    request = CopyRequest(source_version, move.destination_key, destination_version)
    try:
        copied = (await storage.copy_batch_if_match([request]))[move.source_key]
    except Exception as error:
        logger.error(f"Storage failed while moving {move.source_key}: {error!r}")
        landed = await _learnt_after_failure(
            move.destination_key,
            _holds_copy(storage, move.destination_key, source_version, destination_version, destination_after),
        )
        return FileMove(source_before, destination_before, destination_after, SourceFate.KEPT, landed, error)
    if not copied.ok:
        if not copied.destination_conflict:
            return WorkspaceWriteResult(False, move.source, f"Conflict detected while moving {move.source}")
        return _replace_conflict(move.destination) if move.overwrite else _destination_exists(move.destination)
    try:
        removed = (await storage.delete_batch_if_match([source_version]))[move.source_key]
    except Exception as error:
        # The destination is published by now, so the caller still records what it held before.
        logger.error(f"Move left {move.source_key} unsettled: {type(error).__name__}: {error}")
        gone = await _learnt_after_failure(move.source_key, storage.gone_among([source_version]))
        if gone is None:
            source = SourceFate.UNCONFIRMED
        elif move.source_key not in gone:
            source = SourceFate.KEPT
        else:  # and the guest's copy, which goes after the answer that never came, is still there
            copy = source_version.legacy_version
            source = SourceFate.COPY_STAYED if copy is not None and copy.exists else SourceFate.REMOVED
    else:
        source = (
            SourceFate.REMOVED if removed.ok else SourceFate.COPY_STAYED if removed.copy_stayed else SourceFate.CHANGED
        )
    return FileMove(source_before, destination_before, destination_after, source)


async def _holds_copy(
    storage: StorageBackend, key: str, source: StorageVersion, replaced: StorageVersion, text: RevisionText
) -> bool | None:
    """Whether ``key`` holds the copy a failed call was to put over ``replaced``; ``None`` when that cannot be told.

    A version id changes with every write. An ETag may only name the bytes, so the same bytes written again leave it as
    it was. A new version is the copy when it has the source's size and ``text``, or its ETag when the file is binary or
    large and has no text here. One that has not may be another file, or one written over the copy.
    """
    now = await storage.get_version(key)
    if not now.exists or now.is_dir:
        return False
    same = now.size == source.size and await read_revision_text(storage, key) == text
    if now.token == replaced.token:
        return None if same and not now.version_id else False
    known = not text.omitted or (now.etag != "" and now.etag == source.etag)
    return True if same and known else None


async def _move_folder(storage: StorageBackend, move: ResolvedMove) -> WorkspaceWriteResult | FolderMove:
    """Move a folder file by file, once its own files are listed and what it replaces at the destination is removed.

    A file at the destination that changed since it was read stays, and then nothing is moved.
    """
    destination_exists = await storage.exists(move.destination_key)
    destination_is_dir = await storage.is_dir(move.destination_key)
    if (destination_exists or destination_is_dir) and not move.overwrite:
        return _destination_exists(move.destination)
    # An object whose key ends with a slash is a folder, and only files are copied. The answer says when it is all there is.
    versions = [
        version for version in await _collect_tree_versions(storage, move.source_key) if not version.key.endswith("/")
    ]
    replaced, replaced_text = TreeOutcome([], []), None
    if destination_is_dir:
        replaced = await _delete_files(
            storage, move.destination_key, await _collect_tree_versions(storage, move.destination_key)
        )
        # A folder that stays could have the name of a moved file. When files stayed, the answer names those.
        stayed = await _tidy_folders(storage, move.destination_key, replaced)
        if not replaced.rejected and replaced.error is None:
            replaced = replace(replaced, error=stayed)
    elif destination_exists:
        # Without a mirror the fallback copies a file only the guest holds into its primary when it is first read. That
        # has to happen before the listing, whose version the delete goes by.
        _ = await storage.get_version(move.destination_key)
        listed = await listed_files(storage, [move.destination_key])
        if move.expected_destination_token is not None:
            version = await storage.get_version(move.destination_key)
            if version.token != move.expected_destination_token:
                return _replace_conflict(move.destination)
        replaced_text = await read_revision_text(storage, move.destination_key)
        replaced = await _delete_files(storage, move.destination_key, list(listed.values()))
    if replaced.rejected or replaced.unreached is not None or replaced.error is not None:
        return FolderMove(replaced, replaced_text, None)
    moved = await _move_storage_tree(storage, versions, move)
    if moved.unreached is not None or moved.error is not None:
        return FolderMove(replaced, replaced_text, moved)
    try:
        emptied = await _move_empty_folders(storage, move.source_key, move.destination_key)
        if emptied and not versions and not _is_own_folder(move.source_key):
            # S3 can hold a folder as an object of its own, which no listing shows.
            emptied = not await storage.is_dir(move.source_key)
    except Exception as error:
        logger.warning(f"Empty folders at {move.source_key} were left: {type(error).__name__}: {error}")
        if not versions:  # the folders are all there was to move
            lost = isinstance(error, WorkspaceLockLostError)
            moved = replace(moved, unreached=0) if lost else replace(moved, error=error)
        return FolderMove(replaced, replaced_text, moved)
    return FolderMove(replaced, replaced_text, moved, held=not versions and not emptied)


async def _move_empty_folders(storage: StorageBackend, key: str, destination: str) -> bool:
    """Move every folder at and under ``key`` that is left without a file, deepest first; False when one stays.

    A batch copy takes listed files only, so on disk the folders are still at the source, some with a ``.gitkeep`` that
    no listing shows. One that holds anything else stays with it. Each side of a fallback has its own folders. The
    engine's own are made at the destination and stay as well: it makes them with a container, so a guest that is
    running would go without.
    """
    if isinstance(storage, FallbackStorageBackend):
        emptied = await _move_empty_folders(storage.primary, key, destination)
        return await _move_empty_folders(storage.fallback, key, destination) and emptied
    entries = await storage.list_dir(key)
    emptied = True
    for entry in entries:
        moved = entry.is_dir and await _move_empty_folders(storage, entry.key, f"{destination}/{entry.name}")
        emptied = emptied and moved
    if not emptied:
        return False
    check_workspace_lock()
    keep = {entry.name for entry in entries} if _is_own_folder(key) else None
    return await storage.move_empty_directory(key, destination, keep=keep)


def _is_own_folder(key: str) -> bool:
    return key.partition("/")[2] in OWN_FOLDERS


async def _tidy_folders(storage: StorageBackend, root_key: str, outcome: TreeOutcome) -> Exception | None:
    """Remove the folders a delete emptied at and under ``root_key``, unless it stopped halfway.

    Every file is settled by then, so a failure here does not undo or fail the change. It is logged and returned: the
    guest can, for one, take the engine's rights on its folders away.
    """
    if outcome.unreached is not None or outcome.error is not None:
        return None
    try:
        await _remove_empty_folders(storage, root_key)
    except Exception as error:
        logger.warning(f"Empty folders at {root_key} were left: {type(error).__name__}: {error}")
        return error
    return None


async def _remove_empty_folders(storage: StorageBackend, key: str) -> None:
    """Remove every empty folder at and under ``key``, deepest first, while the workspace lock holds.

    A batch delete takes listed files only. On disk their folders stay, and one of them would refuse a moved file of
    the same name. So do the ``.gitkeep`` and the links no listing shows, which go with a deleted folder. A fallback
    removes its primary's folders only, so the guest's own disk is asked by itself. The engine's own folders stay, as
    they do in a move.
    """
    if isinstance(storage, FallbackStorageBackend):
        await _remove_empty_folders(storage.primary, key)
        await _remove_empty_folders(storage.fallback, key)
        return
    for entry in await storage.list_dir(key):
        if entry.is_dir:
            await _remove_empty_folders(storage, entry.key)
    if not _is_own_folder(key) and not _lock_lost():
        await storage.remove_empty_directory(key, unlisted=True)


@dataclass(frozen=True, slots=True)
class TreeOutcome:
    """What a batched folder delete or move did, as storage keys.

    ``done`` files were deleted or moved. ``rejected`` files changed since they were listed, or were held by an
    unresolved write, and stay where they were. A file storage deleted while the agent's own copy stayed is in both.
    ``copied`` files are at a move's destination although their source is not in ``done``. ``unreached`` files were not
    attempted because the workspace lock was lost; it is ``None`` when the lock held to the end. ``error`` is the
    storage failure that ended the operation. The batch it hit may have landed in part, so storage is asked what
    became of it. When it cannot say, a delete's files are in ``unconfirmed`` (a move's are in ``copied`` too) and a
    copy's are in ``copies_unconfirmed``. The caller records all of these, drops its caches and then raises the error.
    """

    done: list[str]
    rejected: list[str]
    copied: list[str] = field(default_factory=list)
    unconfirmed: list[str] = field(default_factory=list)
    copies_unconfirmed: list[str] = field(default_factory=list)
    unreached: int | None = None
    error: Exception | None = None


@dataclass(frozen=True, slots=True)
class FolderMove:
    """A folder move: what became of the files it replaces, removed first, and of the files it moved after that.

    ``replaced_text`` is the text of a single file the folder took the place of; it is ``None`` for a replaced folder,
    whose files are not read. ``moved`` is ``None`` when the destination could not be cleared, so nothing was moved.
    ``held`` marks a folder without files that is still at the source, for what it holds cannot be moved.
    """

    replaced: TreeOutcome
    replaced_text: RevisionText | None
    moved: TreeOutcome | None
    held: bool = False


def _delete_entries(agent_id: uuid.UUID, tree: TreeOutcome) -> list[tuple[str, str]]:
    """The (path, operation) of each file a delete removed, and of each it may have removed."""
    prefix = f"{agent_id}/"
    return [
        (key.removeprefix(prefix), operation)
        for keys, operation in ((tree.done, "delete"), (tree.unconfirmed, "delete_unconfirmed"))
        for key in keys
    ]


def _move_entries(agent_id: uuid.UUID, source: str, destination: str, tree: TreeOutcome) -> list[tuple[str, str]]:
    """The (path, operation) of each end of a moved file, and of each end storage could not vouch for."""
    prefix = f"{agent_id}/{source}/"
    both_ends = [(source, "move_source"), (destination, "move_destination")]
    return [
        (f"{folder}/{key.removeprefix(prefix)}", operation)
        for keys, ends in (
            (tree.done, both_ends),
            (tree.copied, [(destination, "move_destination")]),
            (tree.unconfirmed, [(source, "move_source_unconfirmed")]),
            (tree.copies_unconfirmed, [(destination, "move_destination_unconfirmed")]),
        )
        for key in keys
        for folder, operation in ends
    ]


def tree_failure(agent_id: uuid.UUID, action: str, path: str, outcome: TreeOutcome) -> WorkspaceWriteResult | None:
    """The failed result for an operation that did not finish every file, naming the files it left; else ``None``."""
    prefix = f"{agent_id}/"
    rejected = [key.removeprefix(prefix) for key in outcome.rejected]
    if outcome.unreached is not None:
        return WorkspaceWriteResult(
            False,
            path,
            f"Workspace lock lost while {action} {path}: {outcome.unreached} file(s) were not processed",
            rejected_paths=rejected,
        )
    if not rejected:
        return None
    shown = ", ".join(rejected[:MAX_NAMED_REJECTED_PATHS])
    more = f" and {len(rejected) - MAX_NAMED_REJECTED_PATHS} more" if len(rejected) > MAX_NAMED_REJECTED_PATHS else ""
    copied = f". The destination already holds a copy of {len(outcome.copied)} of them" if outcome.copied else ""
    return WorkspaceWriteResult(
        False,
        path,
        (
            f"Conflict detected while {action} {path}: {len(rejected)} file(s) changed and were left in place: "
            f"{shown}{more}{copied}"
        ),
        rejected_paths=rejected,
    )


async def delete_storage_tree(storage: StorageBackend, root_key: str) -> TreeOutcome:
    """Delete every file under ``root_key`` with batch deletes of at most 1000 files, each still at its listed version.

    The folders this leaves empty go too, on local disk and in the guest's own copy.
    """
    outcome = await _delete_files(storage, root_key, await _collect_tree_versions(storage, root_key))
    _ = await _tidy_folders(storage, root_key, outcome)
    return outcome


async def delete_storage_file(storage: StorageBackend, key: str, expected_token: str | None) -> TreeOutcome:
    """Delete one file, still at ``expected_token`` when that is given, and report it as a folder's files are."""
    condition = WriteCondition(version_token=expected_token) if expected_token is not None else None
    outcome = TreeOutcome([], [])
    deleted = await storage.try_delete(key, condition=condition)
    if isinstance(deleted, StoppedDelete):
        stopped = replace(outcome, error=deleted.error)
        if isinstance(deleted.error, StorageKeyPendingError) and not deleted.error.sent:
            return stopped  # another change holds the file, and what becomes of it is that one's to record
        return await _delete_stopped(storage, key, [deleted.version], stopped)
    _settle_deletes(outcome, {key: deleted})
    return outcome


async def _delete_files(storage: StorageBackend, root_key: str, versions: Sequence[StorageVersion]) -> TreeOutcome:
    outcome = TreeOutcome([], [])
    for start in range(0, len(versions), BATCH_KEY_LIMIT):
        chunk = versions[start : start + BATCH_KEY_LIMIT]
        if _lock_lost():
            return replace(outcome, unreached=len(versions) - start)
        try:
            results = await storage.delete_batch_if_match(chunk)
        except Exception as error:
            return await _delete_stopped(storage, root_key, chunk, replace(outcome, error=error))
        _settle_deletes(outcome, results)
    return outcome


async def _delete_stopped(
    storage: StorageBackend, root_key: str, versions: Sequence[StorageVersion], outcome: TreeOutcome
) -> TreeOutcome:
    """``outcome`` with what became of ``versions``, whose delete ended in its ``error``."""
    gone = await _learnt_after_failure(root_key, storage.gone_among(versions))
    if gone is None:
        outcome.unconfirmed.extend(version.key for version in versions)
    else:
        outcome.done.extend(version.key for version in versions if version.key in gone)
    return _stopped("deleting", root_key, outcome)


async def _move_storage_tree(
    storage: StorageBackend, versions: Sequence[StorageVersion], move: ResolvedMove
) -> TreeOutcome:
    """Move the source folder's listed files: a server-side copy of up to 1000 files, then a delete.

    A file is deleted from the source only once its copy landed, and only while it still has its listed version, so a
    file edited after the listing is never lost; it stays at the source and is reported as rejected. So does an object
    whose key is not in normal form: its path at the destination could be another file's, or lie outside the folder.
    """
    source_prefix = move.source_key.rstrip("/") + "/"
    unnamed = [version.key for version in versions if normalize_storage_key(version.key) != version.key]
    versions = [version for version in versions if normalize_storage_key(version.key) == version.key]
    outcome = TreeOutcome([], unnamed)
    for start in range(0, len(versions), BATCH_KEY_LIMIT):
        chunk = versions[start : start + BATCH_KEY_LIMIT]
        if _lock_lost():
            return replace(outcome, unreached=len(versions) - start)
        requests = [
            CopyRequest(
                version,
                normalize_storage_key(f"{move.destination_key}/{version.key.removeprefix(source_prefix)}"),
            )
            for version in chunk
        ]
        try:
            copies = await storage.copy_batch_if_match(requests)
        except Exception as error:
            destinations = listed_files(storage, [request.destination_key for request in requests])
            held = await _learnt_after_failure(move.destination_key, destinations)
            if held is None:
                outcome.copies_unconfirmed.extend(version.key for version in chunk)
            else:
                outcome.copied.extend(request.source.key for request in requests if request.destination_key in held)
            return _stopped("moving", move.source_key, replace(outcome, error=error))
        landed = [version for version in chunk if copies[version.key].ok]
        try:
            deletes = await storage.delete_batch_if_match(landed) if landed else {}
        except Exception as error:
            gone = await _learnt_after_failure(move.source_key, storage.gone_among(landed))
            if gone is None:
                outcome.unconfirmed.extend(version.key for version in landed)
            for version in landed:
                deleted = gone is not None and version.key in gone
                (outcome.done if deleted else outcome.copied).append(version.key)
            return _stopped("moving", move.source_key, replace(outcome, error=error))
        outcome.rejected.extend(version.key for version in chunk if not copies[version.key].ok)
        _settle_deletes(outcome, deletes)
        outcome.copied.extend(key for key, deleted in deletes.items() if not deleted.ok and not deleted.copy_stayed)
    return outcome


def _settle_deletes(outcome: TreeOutcome, results: Mapping[str, ConditionalWriteResult]) -> None:
    for key, deleted in results.items():
        if deleted.ok or deleted.copy_stayed:
            outcome.done.append(key)
        if not deleted.ok:
            outcome.rejected.append(key)


async def _learnt_after_failure[Answer](key: str, question: Awaitable[Answer]) -> Answer | None:
    """What storage says of a call that raised, or ``None`` when it cannot answer: the first error is the one to raise."""
    try:
        return await question
    except Exception as error:
        logger.error(f"Storage could not say what the failed call did to {key}: {type(error).__name__}: {error}")
        return None


def _stopped(action: str, key: str, outcome: TreeOutcome) -> TreeOutcome:
    logger.error(f"Storage failed while {action} {key} after {len(outcome.done)} file(s): {outcome.error!r}")
    return outcome


async def _record_each_file(
    agent_id: uuid.UUID,
    entries: list[tuple[str, str]],
    *,
    actor_type: str,
    actor_id: uuid.UUID | None,
    session_id: str | None,
    before: RevisionText | None = None,
) -> WorkspaceFileRevisionRecord | None:
    """One revision per (path, operation). Returns the last one.

    The files of a folder are not read back, so their revisions carry no content and say so. One insert writes them
    all: the history of the operation is complete or empty, and a folder of any size takes one connection. A path that
    the column cannot hold is logged and left out. ``before`` is the text of a single file, which has one revision at
    most and is recorded like any other change of a file.
    """
    if before is not None and entries:
        [(path, operation)] = entries
        return await record_revision(
            agent_id=agent_id,
            path=path,
            operation=operation,
            actor_type=actor_type,
            actor_id=actor_id,
            before_content=before.text,
            after_content=None,
            session_id=session_id,
            content_omitted=before.omitted,
        )
    fitting: list[tuple[uuid.UUID, str, str]] = []
    left_out: list[str] = []
    for path, operation in entries:
        normalized = normalize_workspace_path(path)
        # A guest's file name can be any bytes, and what is no UTF-8 comes as characters that no encoding takes.
        is_text = normalized.encode(errors="replace").decode() == normalized
        if not is_text or len(normalized) > MAX_REVISION_PATH_CHARS:
            left_out.append(normalized)
        else:
            fitting.append((uuid.uuid4(), normalized, operation))
    if left_out:
        first = left_out[0].encode(errors="backslashreplace").decode()
        logger.warning(
            f"{len(left_out)} revision(s) of agent {agent_id} were left out: a path has over "
            f"{MAX_REVISION_PATH_CHARS} characters or is no UTF-8 text, the first is {first}"
        )
    if not fitting:
        return None
    return await workspace_file_revision_dao.create_for_files(
        agent_id=agent_id,
        entries=fitting,
        actor_type=actor_type,
        actor_id=actor_id,
        session_id=session_id,
        content_hash=content_hash(None),
    )


def _lock_lost() -> bool:
    try:
        check_workspace_lock()
    except WorkspaceLockLostError:
        return True
    return False


async def _collect_tree_versions(storage: StorageBackend, root_key: str) -> list[StorageVersion]:
    """Every file under ``root_key`` with the version its directory listing reported, one listing per folder."""
    versions: list[StorageVersion] = []
    for entry in await storage.list_dir(root_key):
        if entry.is_dir:
            versions.extend(await _collect_tree_versions(storage, entry.key))
        else:
            versions.append(entry.version())
    return versions


async def read_revision_text(storage: StorageBackend, key: str, *, stored_as: str | None = None) -> RevisionText:
    """A file's text for a revision, read within ``MAX_REVISION_TEXT_BYTES``; a binary or larger file is omitted.

    ``stored_as`` is the key a move gives the file: its suffix decides there whether the file is binary.
    """
    if Path(stored_as or key).suffix.lower() in BINARY_REVISION_EXTENSIONS:
        return RevisionText(omitted=True)
    try:
        data = await storage.read_bytes_bounded(key, MAX_REVISION_TEXT_BYTES)
    except StorageReadLimitExceededError:
        return RevisionText(omitted=True)
    except FileNotFoundError:
        return RevisionText()
    return RevisionText(data.decode("utf-8", errors="replace"))


async def list_revisions(
    *,
    agent_id: uuid.UUID,
    path: str,
    limit: int = 50,
) -> list[WorkspaceFileRevisionRecord]:
    """List recent revisions for one file."""
    return list(
        await workspace_file_revision_dao.list_for_path(
            agent_id,
            normalize_workspace_path(path),
            limit=min(max(limit, 1), 100),
        )
    )
