"""Changes of the engine itself to the files of a guest, which the workspace mirror must not take for the guest's.

The mirror knows a file of the guest by its inode, its size and its times. After a change of the engine it would find
another one there. What a member has changed in the store and the guest does not have yet would then be a conflict, and
a file that a member has deleted there would come back. So before such a change the rows of the mirror say which files
are the ones that it knows, and afterwards they get the new ones. An engine that is stopped in between goes on from
what the rows say.
"""

import hashlib
from collections.abc import Iterable
from dataclasses import replace
from io import FileIO
from pathlib import Path, PurePosixPath
from uuid import UUID

from anyio import to_thread

from app.dao.workspace_mirror_entry_dao import workspace_mirror_entry_dao
from app.records.workspace_mirror_entry import WorkspaceMirrorEntryRecord
from app.services.guest_folders import regain_way
from app.services.storage_runtime.agent_files import agent_storage_key
from app.services.storage_runtime.base import StorageBackend
from app.services.storage_runtime.channel_files import GuestStamp, open_guest_file, stat_guest_file
from app.services.workspace_mirror_local import unsettled
from app.services.workspace_mirror_plan import Remote, local_matches, remote_matches


async def expect_own_changes(agent_id: UUID, agent_dir: Path) -> None:
    """Note which files of the guest are the ones that the mirror knows, before the engine changes any.

    Nobody else may write to the folder until `record_own_changes` was called, however often the work in between is
    started again.
    """
    rows = await workspace_mirror_entry_dao.list_for_agent(agent_id)
    known = await to_thread.run_sync(_known, agent_dir, rows.values())
    await workspace_mirror_entry_dao.expect_change(agent_id, known)


async def record_own_changes(agent_id: UUID, agent_dir: Path, store: StorageBackend) -> None:
    """Have the mirror know the files of `expect_own_changes` as they are now.

    But not one that ``store`` still has as it was: that one the mirror has to replace, as after a change of the guest.
    """
    expected = await workspace_mirror_entry_dao.list_expected(agent_id)
    changed = await to_thread.run_sync(_as_they_are, agent_dir, expected)
    recorded = [
        now
        for before, now in changed
        if now.content_sha256 == before.content_sha256 or not await _is_still_stored(store, before)
    ]
    await workspace_mirror_entry_dao.record_files(agent_id, recorded)


def _known(agent_dir: Path, rows: Iterable[WorkspaceMirrorEntryRecord]) -> list[str]:
    return [row.path for row in rows if row.skip_reason is None and _is_known(agent_dir, row)]


def _stamp(agent_dir: Path, path: str) -> GuestStamp:
    """How a file of the guest is, also in a folder that its guest has closed: whoever cleans the files opens that too."""
    try:
        return stat_guest_file(agent_dir, path)
    except PermissionError:
        regain_way(agent_dir, PurePosixPath(path))
        return stat_guest_file(agent_dir, path)


def _is_known(agent_dir: Path, row: WorkspaceMirrorEntryRecord) -> bool:
    try:
        return local_matches(row, _stamp(agent_dir, row.path))
    except OSError as error:
        if not unsettled(error):
            raise
        return False  # the guest has something else there, or nothing


def _as_they_are(
    agent_dir: Path, rows: Iterable[WorkspaceMirrorEntryRecord]
) -> list[tuple[WorkspaceMirrorEntryRecord, WorkspaceMirrorEntryRecord]]:
    """Each row with the one for the file that is there now, but for one whose file cannot be read."""
    return [(row, now) for row in rows if (now := _as_it_is(agent_dir, row)) is not None]


def _as_it_is(agent_dir: Path, row: WorkspaceMirrorEntryRecord) -> WorkspaceMirrorEntryRecord | None:
    digest = row.content_sha256
    try:
        with open_guest_file(agent_dir, row.path) as (file, stamp):
            # Otherwise its mode can have changed, but not what is in it.
            if (stamp.size, stamp.mtime_ns) != (row.local_size, row.local_mtime_ns):
                with FileIO(file, closefd=False) as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError as error:
        if not unsettled(error):
            raise
        return None
    return replace(
        row,
        local_ino=stamp.ino,
        local_size=stamp.size,
        local_mtime_ns=stamp.mtime_ns,
        local_ctime_ns=stamp.ctime_ns,
        content_sha256=digest,
    )


async def _is_still_stored(store: StorageBackend, row: WorkspaceMirrorEntryRecord) -> bool:
    """Whether ``store`` has the version of the file that ``row`` knows."""
    now = await store.get_version(agent_storage_key(row.agent_id, row.path))
    return remote_matches(row, Remote(now.etag, now.size, now.modified_at) if now.exists else None)
