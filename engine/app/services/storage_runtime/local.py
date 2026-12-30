"""Local filesystem storage backend.

Every operation walks the normalized key from the resolved root through directory descriptors opened with O_NOFOLLOW
(`local_contained`, `local_create`). A symlink anywhere below the root, planted before the call or swapped in during
it, is refused with `StorageLinkRefusedError` (403) and never followed, so a guest that writes its own agent directory
cannot redirect a member read or write elsewhere. Nothing above the root is ever opened, so the folders above it need
no read permission.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Collection, Sequence
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import BinaryIO, override

import anyio

from app.services.agent_setup_lock import drain_on_cancel
from app.services.storage_runtime.base import (
    ConditionalWriteResult,
    CopyRequest,
    MaterializedFile,
    StorageBackend,
    StorageEntry,
    StoragePage,
    StorageSnapshot,
    StorageVersion,
    WriteCondition,
    checked_page_limit,
    content_hash_bytes,
    deleted_result,
)
from app.services.storage_runtime.bounded import read_bounded
from app.services.storage_runtime.local_batch import copy_batch, delete_batch, gone_keys
from app.services.storage_runtime.local_contained import (
    HASH_CHUNK_BYTES,
    listed_file,
    local_publication_id,
    local_version_token,
    lstat_entry,
    open_regular_file,
    read_entry,
    read_version,
    scan_directory,
    scan_page,
)
from app.services.storage_runtime.local_create import (
    delete_contained_entry,
    delete_contained_tree,
    move_empty_contained_directory,
    publish_complete_file,
    remove_empty_contained_directory,
    write_contained_file,
)
from app.services.storage_runtime.local_snapshot import read_file_snapshot
from app.services.storage_runtime.owned_copy import materialize_copy
from app.services.storage_runtime.upload_source import UploadSource
from app.services.storage_runtime.utils import normalize_storage_key


class LocalStorageBackend(StorageBackend):
    def __init__(self, root: str):
        self.root: Path = Path(root)

    async def _in_thread[T](self, operation: Callable[[Path, str], T], key: str, *, abandon: bool = True) -> T:
        """Run `operation(resolved root, normalized key)` in a worker; writes are not abandoned on cancel."""
        root, relative = self.root, normalize_storage_key(key)
        return await anyio.to_thread.run_sync(lambda: operation(root.resolve(), relative), abandon_on_cancel=abandon)

    async def _probe(self, key: str, accept: Callable[[int], bool]) -> bool:
        info = await self._in_thread(lstat_entry, key)
        return info is not None and accept(info.st_mode)

    @override
    async def exists(self, key: str) -> bool:
        return await self._probe(key, lambda _mode: True)

    @override
    async def is_file(self, key: str) -> bool:
        return await self._probe(key, stat.S_ISREG)

    @override
    async def is_dir(self, key: str) -> bool:
        return await self._probe(key, stat.S_ISDIR)

    @override
    async def list_dir(self, key: str) -> list[StorageEntry]:
        entries = await anyio.to_thread.run_sync(self._scan_directory, key, abandon_on_cancel=True)
        return sorted(entries, key=lambda entry: (not entry.is_dir, entry.name))

    @override
    async def list_dir_page(self, key: str, *, limit: int, after: str = "") -> StoragePage:
        bounded = checked_page_limit(limit)
        return await anyio.to_thread.run_sync(self._scan_page, key, bounded, after, abandon_on_cancel=True)

    def _scan_page(self, key: str, limit: int, after: str) -> StoragePage:
        return scan_page(self.root.resolve(), normalize_storage_key(key), limit, after)

    def _scan_directory(self, key: str) -> list[StorageEntry]:
        return scan_directory(self.root.resolve(), normalize_storage_key(key))

    @override
    async def read_bytes(self, key: str) -> bytes:
        return await self._in_thread(_read_file, key)

    @override
    async def read_bytes_bounded(self, key: str, max_bytes: int, *, offset: int | None = None) -> bytes:
        if offset is not None and offset < 0:
            raise ValueError("offset must be nonnegative")
        return await self._in_thread(lambda root, relative: _read_file_bounded(root, relative, max_bytes, offset), key)

    @override
    async def read_snapshot_bounded(self, key: str, max_bytes: int) -> StorageSnapshot:
        if max_bytes < 0:
            raise ValueError("max_bytes must be nonnegative")
        return await self._in_thread(lambda root, relative: read_file_snapshot(root, relative, max_bytes), key)

    @override
    async def write_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        _ = await self._in_thread(lambda root, relative: write_contained_file(root, relative, data), key, abandon=False)

    @override
    async def _put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> ConditionalWriteResult:
        def write(root: Path, relative: str) -> tuple[os.stat_result, str]:
            return write_contained_file(root, relative, data), content_hash_bytes(data)

        return _written(key, *await self._in_thread(write, key, abandon=False))

    @override
    async def delete(self, key: str) -> None:
        with suppress(FileNotFoundError):
            await self._in_thread(delete_contained_entry, key, abandon=False)

    @override
    async def delete_tree(self, key: str) -> None:
        await self._in_thread(delete_contained_tree, key, abandon=False)

    @override
    async def remove_empty_directory(self, key: str, *, unlisted: bool = False) -> None:
        await self._in_thread(partial(remove_empty_contained_directory, unlisted=unlisted), key, abandon=False)

    @override
    async def move_empty_directory(
        self, key: str, destination_key: str, *, keep: Collection[str] | None = None
    ) -> bool:
        destination = normalize_storage_key(destination_key)
        return await self._in_thread(
            lambda root, relative: move_empty_contained_directory(root, relative, destination, keep=keep),
            key,
            abandon=False,
        )

    @override
    async def stat(self, key: str) -> StorageEntry:
        return await self._in_thread(read_entry, key)

    @override
    async def get_version(self, key: str) -> StorageVersion:
        return await self._in_thread(lambda root, relative: read_version(root, relative, None), key)

    @override
    async def get_version_bounded(self, key: str, max_bytes: int) -> StorageVersion:
        return await self._in_thread(lambda root, relative: read_version(root, relative, max_bytes), key)

    @override
    async def create_bytes_if_absent(
        self, key: str, data: bytes, content_type: str | None = None
    ) -> ConditionalWriteResult:
        info = await self._in_thread(
            lambda root, relative: publish_complete_file(root, relative, data), key, abandon=False
        )
        if info is None:
            return ConditionalWriteResult(ok=False, conflict=True)
        return _written(key, info, content_hash_bytes(data))

    @override
    async def write_bytes_if_match(
        self,
        key: str,
        data: bytes,
        *,
        condition: WriteCondition | None = None,
        content_type: str | None = None,
    ) -> ConditionalWriteResult:
        if condition is not None and (condition.require_absent or condition.version_token is not None):
            return await super().write_bytes_if_match(key, data, condition=condition, content_type=content_type)
        return await self._put_bytes(key, data, content_type)

    @override
    async def delete_if_match(self, key: str, *, condition: WriteCondition | None = None) -> ConditionalWriteResult:
        if condition is not None and (condition.require_absent or condition.version_token is not None):
            return await super().delete_if_match(key, condition=condition)
        # A key below a file is missing, while `delete` would fail on it.
        if await self._in_thread(lstat_entry, key) is not None:
            await self.delete(key)
        return deleted_result(normalize_storage_key(key))

    @override
    async def write_source_if_match(
        self,
        key: str,
        source: UploadSource,
        *,
        condition: WriteCondition | None = None,
        content_type: str | None = None,
    ) -> ConditionalWriteResult:
        if condition is not None and condition.require_absent:

            def publish(root: Path, relative: str) -> tuple[os.stat_result, str] | None:
                info = publish_complete_file(root, relative, source)
                return None if info is None else (info, _source_hash(source))

            # Direct task cancellation can bypass AnyIO's shield. The caller closes its spool on return.
            published = await drain_on_cancel(self._in_thread(publish, key, abandon=False))
            if published is None:
                return ConditionalWriteResult(ok=False, conflict=True)
            if source.record_local_create is not None:
                await source.record_local_create(local_publication_id(published[0]))
            return _written(key, *published)
        if condition is not None and condition.version_token is not None:
            current = await self.get_version(key)
            if current.token != condition.version_token:
                return ConditionalWriteResult(ok=False, conflict=True, current_version=current)

        def rewrite(root: Path, relative: str) -> tuple[os.stat_result, str]:
            return write_contained_file(root, relative, source), _source_hash(source)

        return _written(key, *await self._in_thread(rewrite, key, abandon=False))

    @override
    async def delete_batch_if_match(self, versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
        root = self.root
        return await anyio.to_thread.run_sync(lambda: delete_batch(root.resolve(), versions))

    @override
    async def listed_file(self, key: str) -> StorageVersion | None:
        return await self._in_thread(listed_file, key)

    @override
    async def gone_among(self, versions: Sequence[StorageVersion]) -> frozenset[str]:
        root = self.root
        return await anyio.to_thread.run_sync(lambda: gone_keys(root.resolve(), versions))

    @override
    async def copy_batch_if_match(self, copies: Sequence[CopyRequest]) -> dict[str, ConditionalWriteResult]:
        root = self.root
        return await anyio.to_thread.run_sync(lambda: copy_batch(root.resolve(), copies))

    @override
    async def open_local_file(self, key: str) -> tuple[BinaryIO, os.stat_result] | None:
        """A duplicate of the contained descriptor of a regular file with its `fstat`; the caller closes it.

        Not abandoned on cancel, so the descriptor always reaches the awaiter. None when the key is missing or is not
        a regular file; a link on the way raises `StorageLinkRefusedError` (403).
        """
        return await self._in_thread(_open_local_file, key, abandon=False)

    @override
    async def materialize(self, key: str) -> MaterializedFile:
        """An owned temp copy read from a contained descriptor, so no caller reopens the guest path by name."""
        root, relative = self.root, normalize_storage_key(key)
        return await materialize_copy(
            lambda: open_regular_file(root.resolve(), relative),
            Path(relative).suffix,
            lambda copy: anyio.to_thread.run_sync(copy, abandon_on_cancel=True),
        )


def _written(key: str, info: os.stat_result, file_hash: str) -> ConditionalWriteResult:
    """The version a write stored, from the ``fstat`` of the file it wrote; the file is never read back."""
    return ConditionalWriteResult(
        ok=True,
        current_version=StorageVersion(
            key=normalize_storage_key(key),
            exists=True,
            is_dir=False,
            size=info.st_size,
            modified_at=str(info.st_mtime),
            etag=file_hash,
            version_id=local_version_token(info, file_hash),
            publication_id=local_publication_id(info),
            content_hash=file_hash,
        ),
    )


def _source_hash(source: UploadSource) -> str:
    """The content hash of the bytes ``source`` sends, read in bounded chunks."""
    digest = hashlib.sha256()
    body = source.body()
    while chunk := body.read(HASH_CHUNK_BYTES):
        digest.update(chunk)
    return digest.hexdigest()


def _read_file(root: Path, relative: str) -> bytes:
    with open_regular_file(root, relative) as stream:
        return stream.readall()


def _read_file_bounded(root: Path, relative: str, max_bytes: int, offset: int | None = None) -> bytes:
    with open_regular_file(root, relative) as stream:
        if offset is not None:
            _ = stream.seek(offset)
            return read_bounded(stream, max_bytes, range_read=True)
        return read_bounded(stream, max_bytes)


def _open_local_file(root: Path, relative: str) -> tuple[BinaryIO, os.stat_result] | None:
    try:
        with open_regular_file(root, relative) as source:
            info = os.fstat(source.fileno())
            return os.fdopen(os.dup(source.fileno()), "rb"), info
    except FileNotFoundError:
        return None
