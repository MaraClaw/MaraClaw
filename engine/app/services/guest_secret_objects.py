"""Take every copy of a secret out of the files of an agent that are in the object store.

Members read them there, and a start of the guest copies them into its folder. So each one is fetched, cleaned as if it
were in that folder (`guest_secret_files`) and put back if it had a copy in it. The same bytes give the same result on
both sides, so that the workspace mirror still finds them equal afterwards.

A cleaned file has to replace the very version that was fetched, or the whole attempt ends and is made again later. What
no other attempt would get further with stays as it is, and the log names it.
"""

import asyncio
import hashlib
import shutil
from collections.abc import Awaitable, Callable, Container, Iterable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, gettempdir
from typing import BinaryIO, Final, final
from uuid import UUID

from anyio import from_thread, to_thread

from app.dao.workspace_mirror_entry_dao import workspace_mirror_entry_dao
from app.records.workspace_mirror_entry import WorkspaceMirrorEntryRecord
from app.services.guest_secret_copies import SecretCopies
from app.services.guest_secret_files import FileCleaning, GuestFile, in_batches
from app.services.host_disk_headroom import reserve_headroom
from app.services.isolated_calls import IsolatedCalls
from app.services.storage_runtime.agent_files import agent_storage_key
from app.services.storage_runtime.base import (
    DownloadedObject,
    StorageBackend,
    StorageEntry,
    StorageReadChangedError,
    StorageVersion,
    WriteCondition,
)
from app.services.storage_runtime.facade import guess_content_type
from app.services.storage_runtime.guest_sqlite import SIDECARS
from app.services.storage_runtime.object_failures import PER_OBJECT_ERRORS, ObjectFailure, object_failure
from app.services.storage_runtime.quota_errors import (
    StorageFileTooLargeError,
    StorageKeyPendingError,
    StorageQuotaExceededError,
)
from app.services.storage_runtime.upload_source import open_upload_source
from app.services.storage_runtime.utils import normalize_storage_key
from app.services.workspace_mirror_plan import Remote, remote_matches

_AT_ONCE: Final = 8
_JOURNALS: Final = ("-wal", "-journal")
_OF_ONE_FILE: Final = (
    *PER_OBJECT_ERRORS,
    StorageKeyPendingError,
    StorageFileTooLargeError,
    StorageQuotaExceededError,
)


def why_it_stays(error: Exception) -> str | None:
    """What the log says of a file that no other attempt would get further with; None when one might."""
    match error:
        case StorageKeyPendingError():
            return None if error.sent else "nobody knows what became of its last change"
        case StorageFileTooLargeError() | StorageQuotaExceededError():
            return "the plan has no room for it"
        case _ if object_failure(error) is ObjectFailure.PERMANENT:
            return "the store refuses it"
        case _:
            return None


def _is_apart(key: str, keys: Container[str]) -> bool:
    """Whether this is a database whose journal is stored as well, or that one. To change only one destroys both."""
    return any(key + end in keys or (key.endswith(end) and key.removesuffix(end) in keys) for end in SIDECARS)


def _create(file: Path) -> BinaryIO:
    return file.open("xb")


def _sha256(file: Path) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _is_whole(file: Path) -> bool:
    """Not a database that a lost process has left with something in its journal, which would be missing in the store."""
    journals = (file.with_name(file.name + end) for end in _JOURNALS)
    return not any(journal.exists() and journal.stat().st_size for journal in journals)


async def _for_each[T](items: Iterable[T], work: Callable[[T], Awaitable[None]]) -> None:
    """Do ``work`` for a few at a time. The first error stops the rest and is raised."""
    pending = iter(items)

    async def go_on() -> None:
        for item in pending:
            await work(item)

    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(_AT_ONCE):
                _ = group.create_task(go_on())
    except ExceptionGroup as failed:
        raise failed.exceptions[0] from None


def _path_of(entry: StorageEntry) -> str:
    """The path in the agent's folder, by which the mirror knows a stored file."""
    return entry.key.partition("/")[2]


@dataclass(frozen=True, slots=True)
class _Fetched:
    listed: StorageEntry
    read: DownloadedObject
    file: Path
    row: WorkspaceMirrorEntryRecord | None  # of the mirror, when this is the version that it knows


@final
class _StoredFiles:
    """The stored files of one agent, some of which are in a temporary folder at a time."""

    def __init__(self, store: StorageBackend, agent_id: UUID, copies: SecretCopies, calls: IsolatedCalls) -> None:
        self._store = store
        self._agent_id = agent_id
        self._shortest = copies.shortest
        self._cleaning = FileCleaning(copies, calls)

    def clean(self) -> None:
        temporary, prefix = Path(gettempdir()), f"maraclaw-stored-files-{self._agent_id}-"
        for left in temporary.glob(f"{prefix}*"):  # by an engine that was stopped: nobody else works on this agent
            shutil.rmtree(left)
        for some in in_batches(from_thread.run(self._list)):
            with (
                reserve_headroom(temporary, sum(entry.size for entry in some)),
                TemporaryDirectory(prefix=prefix) as folder,
            ):
                self._clean(Path(folder), some)
            if self._cleaning.is_late:
                break
        self._cleaning.log(f"agent {self._agent_id} in the store")

    async def _list(self) -> list[StorageEntry]:
        """Those that are long enough to have a copy in them and that can be changed one by one."""
        async with aclosing(self._store.list_files_flat(f"{agent_storage_key(self._agent_id)}/")) as found:
            entries = [entry async for entry in found if entry.size >= self._shortest]
        keys = {entry.key for entry in entries}
        changeable: list[StorageEntry] = []
        for entry in entries:
            if normalize_storage_key(entry.key) != entry.key:
                self._cleaning.leave(entry.key, "the engine has no file of this name")
            elif _is_apart(entry.key, keys):
                self._cleaning.leave(entry.key, "a database and its journal are stored apart")
            else:
                changeable.append(entry)
        return changeable

    def _clean(self, folder: Path, some: Sequence[StorageEntry]) -> None:
        fetched = from_thread.run(self._fetch, folder, some)
        files = [GuestFile(name, one.listed.size, 0o600) for name, one in fetched.items()]
        for name, reason in self._cleaning.clean(folder, files).left:
            self._cleaning.leave(fetched[name].listed.key, reason)
        # Not only what the cleaning says it changed, since nobody can say that of a process that was lost.
        now = [(one, _sha256(one.file)) for one in fetched.values() if _is_whole(one.file)]
        changed = [(one, sha256) for one, sha256 in now if sha256 != one.read.sha256]
        if changed:
            from_thread.run(self._put_back, changed)

    async def _fetch(self, folder: Path, some: Sequence[StorageEntry]) -> dict[str, _Fetched]:
        """These files in ``folder``, each with a number for its name: what a store takes for one, a disk may not."""
        rows = await workspace_mirror_entry_dao.get_paths(self._agent_id, [_path_of(entry) for entry in some])
        fetched: dict[str, _Fetched] = {}

        async def fetch(numbered: tuple[int, StorageEntry]) -> None:
            number, entry = numbered
            file = folder / str(number)
            with await to_thread.run_sync(_create, file) as new:
                try:
                    read = await self._store.download_to(entry.key, new, expected=entry.version(), max_bytes=entry.size)
                except FileNotFoundError:  # it was deleted meanwhile
                    return
                except _OF_ONE_FILE as error:
                    self._go_on_without(entry.key, error)
                    return
            fetched[file.name] = _Fetched(entry, read, file, await self._row_of(entry, read, rows.get(_path_of(entry))))

        await _for_each(enumerate(some), fetch)
        return fetched

    async def _row_of(
        self, listed: StorageEntry, read: DownloadedObject, row: WorkspaceMirrorEntryRecord | None
    ) -> WorkspaceMirrorEntryRecord | None:
        """``row`` when it is about this version of the file, and None when somebody has stored another one since."""
        if row is None or remote_matches(row, Remote(listed.etag, listed.size, listed.modified_at)):
            return row
        if row.content_sha256 != read.sha256:
            return None
        # An attempt has put this version back, and ended before it could say so: see `_put_back`.
        row = replace(row, remote_etag=listed.etag, remote_size=listed.size, remote_token=read.version.token)
        await workspace_mirror_entry_dao.upsert(row)
        return row

    async def _put_back(self, changed: Sequence[tuple[_Fetched, str]]) -> None:
        """Store these files again, each with the digest of what is in it now.

        For the mirror this is still the version that it knows. Or a file that the guest has changed or deleted since
        would have changed on both sides, and the older one in the store would win. The digest goes into the row of the
        mirror before the file goes into the store, so that the next attempt finds out when this one ends in between.
        """
        for one, sha256 in changed:
            if one.row is not None:
                await workspace_mirror_entry_dao.upsert(replace(one.row, content_sha256=sha256))
            now = await self._store_again(one)
            if one.row is not None:
                row = (
                    replace(one.row, content_sha256=one.read.sha256)
                    if now is None
                    else replace(
                        one.row,
                        content_sha256=sha256,
                        remote_etag=now.etag,
                        remote_size=now.size,
                        remote_token=now.token,
                    )
                )
                await workspace_mirror_entry_dao.upsert(row)

    async def _store_again(self, one: _Fetched) -> StorageVersion | None:
        """The version that the store has now, or None when the file has to stay as it was."""
        key = one.listed.key
        try:
            with await to_thread.run_sync(partial(open_upload_source, one.file, with_md5=False)) as source:
                written = await self._store.write_source_if_match(
                    key,
                    source,
                    condition=WriteCondition(version_token=one.read.version.token),
                    content_type=guess_content_type(PurePosixPath(key).name),
                )
            if not written.ok:
                raise StorageReadChangedError(key)
            self._cleaning.replaced += 1
            return written.current_version or await self._store.get_version(key)
        except _OF_ONE_FILE as error:
            self._go_on_without(key, error)
            return None

    def _go_on_without(self, key: str, error: Exception) -> None:
        """Leave this file as it is, unless another attempt may do without the ``error``, which is then raised."""
        reason = why_it_stays(error)
        if reason is None:
            raise error
        self._cleaning.leave(key, reason)


def clean_stored_files(store: StorageBackend, agent_id: UUID, copies: SecretCopies, calls: IsolatedCalls) -> None:
    """Take the copies out of every file that ``store`` has of an agent, and say in the log which may have one left.

    For a worker thread that an event loop has started: it blocks, and has that loop ask the store. Nobody else may
    write a file of the agent meanwhile. Raises what another attempt can do without; what is done by then is not done
    again.
    """
    _StoredFiles(store, agent_id, copies, calls).clean()
