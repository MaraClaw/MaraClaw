"""Base storage types and interfaces."""

from __future__ import annotations

import hashlib
import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Final, override

import anyio
from fastapi import HTTPException, status

from app.services.storage_runtime.upload_source import UploadSource


@dataclass
class StorageEntry:
    name: str
    key: str
    is_dir: bool
    size: int = 0
    modified_at: str = ""
    etag: str = ""
    version_id: str = ""
    content_hash: str = ""
    legacy_only: bool = False

    def version(self) -> StorageVersion:
        """The version this listing row names, so a caller can hold it without a second request per key."""
        return StorageVersion(
            key=self.key,
            exists=True,
            is_dir=self.is_dir,
            size=self.size,
            modified_at=self.modified_at,
            etag=self.etag,
            version_id=self.version_id,
            content_hash=self.content_hash,
            legacy_only=self.legacy_only,
        )


@dataclass
class StoragePage:
    """One bounded slice of a directory in ``walk_order``; ``has_more`` means children sort after the last entry."""

    entries: list[StorageEntry]
    has_more: bool


@dataclass
class StorageVersion:
    """What a key held when it was read or listed.

    Two fields are a fallback's: ``legacy_version`` is the legacy side's copy of a file the primary holds, as
    ``get_move_source`` pins it. ``legacy_only`` marks a file the legacy side alone held, as ``list_dir``,
    ``get_move_source`` and ``try_delete`` report it.
    """

    key: str
    exists: bool
    is_dir: bool
    size: int = 0
    modified_at: str = ""
    etag: str = ""
    version_id: str = ""
    content_hash: str = ""
    publication_id: str | None = None
    legacy_version: StorageVersion | None = None
    legacy_only: bool = False

    @property
    def token(self) -> str:
        return self.version_id or self.etag or self.content_hash or f"{self.modified_at}:{self.size}"


@dataclass(frozen=True, slots=True)
class StorageSnapshot:
    """Bytes and storage identity from one read, with a separate actual SHA-256 digest."""

    data: bytes
    version: StorageVersion
    sha256: str


@dataclass
class WriteCondition:
    version_token: str | None = None
    require_absent: bool = False


@dataclass
class ConditionalWriteResult:
    """The answer to a conditional change.

    ``destination_conflict`` is a copy's: its destination was the one left alone. ``copy_stayed`` is a fallback
    delete's: the primary deleted the file, so the caller records that, and only the legacy side's copy is left.
    """

    ok: bool
    conflict: bool = False
    current_version: StorageVersion | None = None
    destination_conflict: bool = False
    copy_stayed: bool = False

    @property
    def key_gone(self) -> bool:
        """A conflict because the key the call named holds nothing, so the other side of a fallback may hold it."""
        return (
            self.conflict
            and not self.destination_conflict
            and self.current_version is not None
            and not self.current_version.exists
        )


@dataclass(frozen=True, slots=True)
class StoppedDelete:
    """A delete that raised ``error``, and the file as ``gone_among`` takes it to say whether it was deleted."""

    error: Exception
    version: StorageVersion


def deleted_result(key: str) -> ConditionalWriteResult:
    """A delete's answer for a key that is now gone.

    Nothing reads the key again first: a request that fails after the delete landed would report it as failed.
    """
    return ConditionalWriteResult(ok=True, current_version=StorageVersion(key=key, exists=False, is_dir=False))


def kept_result(key: str, *, exists: bool) -> ConditionalWriteResult:
    """A batch answer for a key left as it was: its version changed (``exists``), or nothing was there to change."""
    return ConditionalWriteResult(
        ok=False, conflict=True, current_version=StorageVersion(key=key, exists=exists, is_dir=False)
    )


def copy_stayed_result(key: str) -> ConditionalWriteResult:
    """A fallback delete's answer for a key the primary no longer holds while the legacy side kept its own copy."""
    return ConditionalWriteResult(
        ok=False, conflict=True, current_version=StorageVersion(key=key, exists=True, is_dir=False), copy_stayed=True
    )


def destination_conflict_result(key: str, *, exists: bool) -> ConditionalWriteResult:
    """A copy's answer for a destination left alone: it changed since it was read, or held a file when none was due.

    ``current_version`` describes the destination, not the source.
    """
    return ConditionalWriteResult(
        ok=False,
        conflict=True,
        current_version=StorageVersion(key=key, exists=exists, is_dir=False),
        destination_conflict=True,
    )


BATCH_KEY_LIMIT = 1000
"""The most keys one batch call takes: the ``DeleteObjects`` limit, which sizes every caller's chunks too."""


@dataclass(frozen=True, slots=True)
class CopyRequest:
    """Copy ``source`` to ``destination_key`` while the source still holds the version it was listed with.

    ``destination_version`` is what the copy may replace: None replaces whatever is there, a version that does not
    exist publishes only while nothing is there, and one that exists replaces only that version.
    """

    source: StorageVersion
    destination_key: str
    destination_version: StorageVersion | None = None


def copy_destination_condition(copy: CopyRequest) -> WriteCondition | None:
    """The write condition ``copy.destination_version`` stands for; None when the copy replaces whatever is there."""
    destination = copy.destination_version
    if destination is None:
        return None
    return (
        WriteCondition(version_token=destination.token) if destination.exists else WriteCondition(require_absent=True)
    )


DOWNLOAD_CHUNK_BYTES: Final = 1024 * 1024
"""The step every bounded download copies in: one read, one hash update and one write per chunk."""


@dataclass(frozen=True, slots=True)
class DownloadedObject:
    """What ``download_to`` actually read: the identity the provider stated for it and the SHA-256 of its bytes."""

    version: StorageVersion
    sha256: str


@dataclass(frozen=True, slots=True)
class MaterializedFile:
    """A local file holding one storage key, and whether the holder must remove it.

    ``owned`` is true only for a temporary copy made for the caller. A real workspace file or an unpromoted legacy
    file is never owned, so ``close`` never unlinks it.
    """

    path: Path
    owned: bool = False

    def close(self) -> None:
        if self.owned:
            self.path.unlink(missing_ok=True)


class AtomicCreateUnsupportedError(NotImplementedError):
    def __init__(self, backend: str, key: str):
        self.backend: str = backend
        self.key: str = key
        super().__init__(f"Atomic creation is not supported by {backend}: {key}")


class StorageConditionalRaceError(RuntimeError):
    def __init__(self, key: str, attempts: int):
        self.key: str = key
        self.attempts: int = attempts
        super().__init__(f"Conditional storage race persisted after {attempts} attempts: {key}")


class StorageDeleteFailedError(RuntimeError):
    """Objects a delete could not remove; `codes` are the provider error codes it reported for them, if any."""

    def __init__(self, key: str, failed: int, codes: frozenset[str] = frozenset()):
        self.key: str = key
        self.failed: int = failed
        self.codes: frozenset[str] = codes
        super().__init__(f"{failed} objects under {key or 'the storage root'} could not be deleted")


class StorageReadLimitExceededError(ValueError):
    def __init__(self, max_bytes: int, size_bytes: int):
        self.max_bytes: int = max_bytes
        self.size_bytes: int = size_bytes
        super().__init__(f"Storage read exceeds {max_bytes} bytes (observed {size_bytes})")


class StorageReadChangedError(OSError):
    def __init__(self, key: str):
        self.key: str = key
        super().__init__(f"Storage file changed while reading: {key}")


class StorageReadStream:
    """An open read of one version of a stored object, owned by whoever opened it.

    ``read(size)`` returns the next chunk of at most ``size`` bytes and ``b""`` only after every byte the version
    announced was delivered. A replaced object, or a body that ends before its length, raises
    ``StorageReadChangedError`` and never yields bytes of another version. ``aclose()`` releases the provider read;
    call it exactly once per stream, on completion, failure and cancellation alike.
    """

    async def read(self, size: int) -> bytes:
        raise NotImplementedError

    async def aclose(self) -> None:
        raise NotImplementedError


class _RangedReadStream(StorageReadStream):
    """The default stream: a ranged read per chunk, each sent only while the key still carries the opened version."""

    def __init__(self, storage: StorageBackend, key: str, version: StorageVersion) -> None:
        self._storage: StorageBackend = storage
        self._key: str = key
        self._version: StorageVersion = version
        self._position: int = 0

    @override
    async def read(self, size: int) -> bytes:
        remaining = self._version.size - self._position
        if remaining == 0:
            return b""
        wanted = min(size, remaining)
        chunk = await self._storage.read_bytes_bounded(self._key, wanted, offset=self._position)
        if len(chunk) != wanted or (await self._storage.get_version(self._key)).token != self._version.token:
            raise StorageReadChangedError(self._key)
        self._position += wanted
        return chunk

    @override
    async def aclose(self) -> None:
        return None


class StorageLinkRefusedError(HTTPException):
    """A local storage path reaches a symlink below the root, which is refused instead of followed (403)."""

    def __init__(self) -> None:
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail="Path traversal not allowed")


MAX_DIR_PAGE_LIMIT = 500


def walk_order(entry: StorageEntry) -> str:
    """Sibling sort key that makes a depth-first walk follow the byte order of full object keys."""
    return f"{entry.name}/" if entry.is_dir else entry.name


def checked_page_limit(limit: int) -> int:
    if not 1 <= limit <= MAX_DIR_PAGE_LIMIT:
        raise ValueError(f"Directory page limit must be between 1 and {MAX_DIR_PAGE_LIMIT}, got {limit}")
    return limit


async def walk_tree(list_dir: Callable[[str], Awaitable[list[StorageEntry]]], key: str) -> AsyncGenerator[StorageEntry]:
    """Lazily walk ``key`` with one ``list_dir`` call per directory, in the order ``StorageBackend.walk`` documents."""
    pending: list[Iterator[StorageEntry]] = [_walk_children(await list_dir(key))]
    while pending:
        entry = next(pending[-1], None)
        if entry is None:
            _ = pending.pop()
            continue
        yield entry
        if entry.is_dir:
            pending.append(_walk_children(await list_dir(entry.key)))


def _walk_children(entries: list[StorageEntry]) -> Iterator[StorageEntry]:
    return iter(sorted((entry for entry in entries if not entry.name.startswith(".")), key=walk_order))


class StorageBackend:
    async def exists(self, key: str) -> bool:
        raise NotImplementedError

    async def is_file(self, key: str) -> bool:
        raise NotImplementedError

    async def is_dir(self, key: str) -> bool:
        raise NotImplementedError

    async def list_dir(self, key: str) -> list[StorageEntry]:
        raise NotImplementedError

    async def list_dir_page(self, key: str, *, limit: int, after: str = "") -> StoragePage:
        """Return at most ``limit`` children of ``key`` sorting after ``after``, in ``walk_order``.

        ``after`` is the ``walk_order`` of the last child already consumed (empty to start), so a folder ``a`` resumes
        as ``"a/"`` and never repeats. Children are not filtered, hidden names included. Backends that implement only
        ``list_dir`` inherit this default, which drains the whole listing; native backends bound the work to the page.
        """
        bounded = checked_page_limit(limit)
        later = sorted((entry for entry in await self.list_dir(key) if walk_order(entry) > after), key=walk_order)
        return StoragePage(later[:bounded], len(later) > bounded)

    def walk(self, key: str) -> AsyncGenerator[StorageEntry]:
        """Lazily yield every descendant of ``key``; callers that stop early should ``aclose()`` the generator.

        Order is the byte order of full object keys (the order a flat S3 listing returns): siblings sort by
        ``walk_order``, so a directory ``a`` falls between ``a-b`` and ``a0``, and each directory entry is yielded
        immediately before its contents. Names starting with ``.`` are never yielded and their subtrees are never
        entered. Backends that implement only ``list_dir`` inherit this walk, one listing per directory.
        """
        return walk_tree(self.list_dir, key)

    def list_files_flat(self, prefix: str) -> AsyncGenerator[StorageEntry]:
        """Lazily yield every file under ``prefix`` in key order, from a listing with no delimiter.

        Unlike ``walk`` this yields no directories and skips no names, hidden ones included, so a caller comparing
        successive listings sees every object once with its size and etag. Backends that cannot list flat fail closed.
        """
        del prefix
        raise NotImplementedError

    async def list_tree_files(self, key: str) -> list[StorageEntry]:
        """Every file under ``key``, for a change of the whole folder: one that no path can name is still in it.

        This default lists each folder. An object store lists the prefix once, and an entry's ``key`` is then the
        object's own, which need not be in normal form (``w//x.txt``). Only the batch calls take such a key.
        """
        files: list[StorageEntry] = []
        for entry in await self.list_dir(key):
            files.extend(await self.list_tree_files(entry.key) if entry.is_dir else [entry])
        return files

    async def read_bytes(self, key: str) -> bytes:
        raise NotImplementedError

    async def read_bytes_bounded(self, key: str, max_bytes: int, *, offset: int | None = None) -> bytes:
        """Read at most max_bytes, consuming only one additional byte to detect overflow.

        Raise StorageReadLimitExceededError on actual-byte overflow and FileNotFoundError
        for an absent key. Implementations must not first hash, promote, or fully
        read the object. A cancelled worker retains ownership of its resources
        until its bounded blocking operation finishes and closes them.

        With ``offset`` supplied, return a range of at most ``max_bytes`` starting
        at that nonnegative byte offset, without overflow probing or promotion.
        A short result means EOF; an offset at/past EOF returns empty bytes.
        Omit ``offset`` to retain the original whole-object overflow contract.
        """
        raise NotImplementedError

    async def read_text(self, key: str, encoding: str = "utf-8", errors: str = "replace") -> str:
        raw = await self.read_bytes(key)
        return raw.decode(encoding, errors=errors)

    async def read_snapshot_bounded(self, key: str, max_bytes: int) -> StorageSnapshot:
        """Read bounded bytes, their storage identity and actual SHA-256 together.

        Reject detected local changes and a remote body that ends before its stated
        length with StorageReadChangedError. A remote identity must come from the GET
        supplying the bytes, never a separate probe. Keep existing token semantics
        and worker ownership through cancellation; unsupported backends fail closed.
        """
        raise NotImplementedError

    async def write_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        raise NotImplementedError

    async def create_bytes_if_absent(
        self, key: str, data: bytes, content_type: str | None = None
    ) -> ConditionalWriteResult:
        """Publish complete bytes without replacement, or report an occupied key.

        Backends must implement a native atomic primitive. Capability, provider,
        and transport failures raise; they must never become absence/conflicts.
        """
        del data, content_type
        raise AtomicCreateUnsupportedError(type(self).__name__, key)

    async def create_file_if_absent(
        self, key: str, path: Path, content_type: str | None = None
    ) -> ConditionalWriteResult:
        """Publish a local file's bytes without replacement, with ``create_bytes_if_absent`` outcomes.

        This default reads the whole file into memory; backends that can stream the file override it.
        """
        data = await anyio.to_thread.run_sync(path.read_bytes)
        return await self.create_bytes_if_absent(key, data, content_type)

    async def write_source_if_match(
        self,
        key: str,
        source: UploadSource,
        *,
        condition: WriteCondition | None = None,
        content_type: str | None = None,
    ) -> ConditionalWriteResult:
        """Stream an open local file's first ``source.size`` bytes with ``write_bytes_if_match`` outcomes.

        ``require_absent`` creates the key and reports an occupied one as a conflict; a ``version_token`` overwrites
        only while the key still holds that version; no condition overwrites. The body is seekable with a known length,
        so a retry rewinds it. The caller opened ``source`` and closes it, and may send it again after a conflict.
        This default reads the whole file into memory; backends that can stream it override this.
        """
        data = await anyio.to_thread.run_sync(source.body().read)
        return await self.write_bytes_if_match(key, data, condition=condition, content_type=content_type)

    async def write_text(self, key: str, content: str, encoding: str = "utf-8") -> None:
        await self.write_bytes(key, content.encode(encoding), content_type="text/plain; charset=utf-8")

    async def delete(self, key: str) -> None:
        raise NotImplementedError

    async def delete_tree(self, key: str) -> None:
        raise NotImplementedError

    async def remove_empty_directory(self, key: str, *, unlisted: bool = False) -> None:
        """Remove the directory at ``key`` only while it is empty; stores without real directories have none.

        With ``unlisted`` its links and its ``.gitkeep``, which no listing shows, go with it.
        """
        del key, unlisted

    async def move_empty_directory(
        self, key: str, destination_key: str, *, keep: Collection[str] | None = None
    ) -> bool:
        """Make the directory at ``key`` at ``destination_key`` and remove it, unless it holds more than a ``.gitkeep``.

        The ``.gitkeep`` goes along. False says that something stays at ``key``. With ``keep`` the directory itself
        stays, and is only made at the destination; it may then hold the directories of these names too. Stores without
        real directories have nothing to move, so of a fallback each side is asked by itself.
        """
        del key, destination_key, keep
        return True

    async def stat(self, key: str) -> StorageEntry:
        raise NotImplementedError

    async def get_version(self, key: str) -> StorageVersion:
        try:
            entry = await self.stat(key)
        except FileNotFoundError:
            return StorageVersion(key=key, exists=False, is_dir=False)
        return entry.version()

    async def get_move_source(self, key: str) -> StorageVersion:
        """Capture every version that finalization may remove, before the copy starts."""
        return await self.get_version(key)

    async def get_version_bounded(self, key: str, max_bytes: int) -> StorageVersion:
        """Resolve the normal version identity without unbounded hashing/promotion.

        Reject oversized files before reading, and bound any identity reads or
        fallback promotion by actual bytes. Unsupported backends fail closed.
        """
        raise NotImplementedError

    async def write_bytes_if_match(
        self,
        key: str,
        data: bytes,
        *,
        condition: WriteCondition | None = None,
        content_type: str | None = None,
    ) -> ConditionalWriteResult:
        if condition and condition.require_absent:
            if condition.version_token is not None:
                current = await self.get_version(key)
                if current.token != condition.version_token:
                    return ConditionalWriteResult(ok=False, conflict=True, current_version=current)
            return await self.create_bytes_if_absent(key, data, content_type=content_type)
        current = await self.get_version(key)
        if condition and condition.version_token is not None and current.token != condition.version_token:
            return ConditionalWriteResult(ok=False, conflict=True, current_version=current)
        return await self._put_bytes(key, data, content_type)

    async def _put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> ConditionalWriteResult:
        """Write whatever the key holds, and answer with the version written; a byte ledger is not asked.

        A backend whose write names that version overrides this: a read that fails after the write landed would report
        it as failed.
        """
        await self.write_bytes(key, data, content_type=content_type)
        return ConditionalWriteResult(ok=True, current_version=await self.get_version(key))

    async def delete_if_match(
        self,
        key: str,
        *,
        condition: WriteCondition | None = None,
    ) -> ConditionalWriteResult:
        current = await self.get_version(key)
        if condition:
            if condition.require_absent:
                if current.exists:
                    return ConditionalWriteResult(ok=False, conflict=True, current_version=current)
                return ConditionalWriteResult(ok=True, current_version=current)
            if condition.version_token is not None and current.token != condition.version_token:
                return ConditionalWriteResult(ok=False, conflict=True, current_version=current)
        if not current.exists:
            return ConditionalWriteResult(ok=True, current_version=current)
        await self.delete(key)
        return deleted_result(current.key)

    async def try_delete(
        self, key: str, *, condition: WriteCondition | None = None
    ) -> ConditionalWriteResult | StoppedDelete:
        """``delete_if_match`` for a caller that records what an interrupted delete did: its failure is returned.

        Only a fallback has more to say than the key. It knows which side held the file from what it asks before it
        sends the delete; when that question fails, nothing was sent, and the failure is raised.
        """
        try:
            return await self.delete_if_match(key, condition=condition)
        except Exception as error:
            return StoppedDelete(error, StorageVersion(key=key, exists=True, is_dir=False))

    async def delete_batch_if_match(self, versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
        """Delete each key only while it still holds its listed version; one result per key, keyed by storage key.

        ``ok`` means the key is gone. ``conflict`` means it was left in place because its version changed, because it
        was already gone (``current_version.exists`` tells which), or because an unresolved write holds it. A result is
        never raised: only a provider failure that leaves a key's fate unknown raises. The versions are the ones a
        listing (``StorageEntry.version()``) or ``get_version`` returned. This default checks and deletes key by key;
        backends with a native batch override it.
        """
        return {
            version.key: await self.delete_if_match(version.key, condition=WriteCondition(version_token=version.token))
            for version in versions
        }

    async def listed_file(self, key: str) -> StorageVersion | None:
        """The file at ``key`` as a listing of its folder reports it, or None when none shows a file there.

        This default lists the folder. A backend that can ask for one name overrides it.
        """
        return (await listed_files(self, [key])).get(key)

    async def gone_among(self, versions: Sequence[StorageVersion]) -> frozenset[str]:
        """The keys that hold no file now: what a ``delete_batch_if_match`` that raised had already deleted."""
        keys = [version.key for version in versions]
        return frozenset(keys).difference(await listed_files(self, keys))

    async def copy_batch_if_match(self, copies: Sequence[CopyRequest]) -> dict[str, ConditionalWriteResult]:
        """Copy each source to its destination while the source holds its listed version; results keyed by source key.

        ``ok`` means the destination now holds the bytes (an existing destination is replaced). ``conflict`` means
        nothing was written: the source changed or is gone (``destination_conflict`` false), or the destination no
        longer held the ``destination_version`` the request named (``destination_conflict`` true, ``current_version``
        the destination). A request with no destination version replaces whatever is there. Backends with a
        server-side copy never move a body through the engine. This default reads and writes each body, so only a
        backend that cannot copy natively inherits it.
        """
        results: dict[str, ConditionalWriteResult] = {}
        for copy in copies:
            current = await self.get_version(copy.source.key)
            if current.token != copy.source.token:
                results[copy.source.key] = ConditionalWriteResult(ok=False, conflict=True, current_version=current)
                continue
            data = await self.read_bytes(copy.source.key)
            condition = copy_destination_condition(copy)
            written = await self.write_bytes_if_match(copy.destination_key, data, condition=condition)
            results[copy.source.key] = (
                written
                if written.ok
                else ConditionalWriteResult(
                    ok=False, conflict=True, current_version=written.current_version, destination_conflict=True
                )
            )
        return results

    async def open_read_stream(self, key: str, version: StorageVersion) -> StorageReadStream:
        """Open the whole object ``version`` describes as a chunked read the caller owns and closes.

        The version is checked first: a key that is missing (or a directory) raises ``FileNotFoundError``, and one that
        no longer carries ``version`` raises ``StorageReadChangedError``, both before any byte is read. The default
        reads each chunk as a ranged read followed by a version lookup that must still match; a native backend pins one
        provider read to the version instead.
        """
        current = await self.get_version(key)
        if not current.exists or current.is_dir:
            raise FileNotFoundError(key)
        if current.token != version.token:
            raise StorageReadChangedError(key)
        return _RangedReadStream(self, key, version)

    async def download_to(
        self, key: str, destination: BinaryIO, *, expected: StorageVersion, max_bytes: int
    ) -> DownloadedObject:
        """Copy the whole object ``expected`` describes into ``destination`` in bounded chunks, hashing as it goes.

        ``expected`` is the version a listing showed (size and ETag, ``version_id`` when known), so an object replaced
        since is ``StorageReadChangedError`` and one over ``max_bytes`` is ``StorageReadLimitExceededError``, both
        before any byte is written; a missing key is ``FileNotFoundError``. A body that ends early is
        ``StorageReadChangedError`` after some bytes were written, so a caller publishes ``destination`` only
        when this returns. The caller owns ``destination``, which no worker touches once this returns or raises, and
        closes it. The default copies ``open_read_stream`` with writes on a worker thread; a native backend pins one
        provider read to ``expected`` and copies on its own lane.
        """
        if expected.size > max_bytes:
            raise StorageReadLimitExceededError(max_bytes, expected.size)
        digest = hashlib.sha256()
        stream = await self.open_read_stream(key, expected)
        try:
            while chunk := await stream.read(DOWNLOAD_CHUNK_BYTES):
                digest.update(chunk)
                _ = await anyio.to_thread.run_sync(destination.write, chunk)
        finally:
            await stream.aclose()
        return DownloadedObject(expected, digest.hexdigest())

    async def open_local_file(self, key: str) -> tuple[BinaryIO, os.stat_result] | None:
        """The key's regular file as an open read stream with the `fstat` of the same descriptor, or None.

        The caller owns the stream and closes it. Never copies and never reopens a path by name, so what the caller
        reads and the stat it holds describe one file. A backend that keeps nothing on a local disk returns None.
        """
        del key
        return None

    async def materialize(self, key: str) -> MaterializedFile | None:
        """A local file for ``key``, or None when the backend cannot provide one.

        The default cannot. Backends that copy the object override this and report the copy as owned; the caller
        closes the handle exactly once.
        """
        del key
        return None

    async def presign_download_url(
        self, key: str, filename: str | None = None, inline: bool = False, expires_in_seconds: int | None = None
    ) -> str | None:
        del key, filename, inline, expires_in_seconds
        return None


async def listed_files(storage: StorageBackend, keys: Sequence[str]) -> dict[str, StorageVersion]:
    """The files ``storage`` holds at ``keys`` now, as one listing of each of their folders reports them."""
    listed = {
        entry.key: entry.version()
        for parent in {key.rpartition("/")[0] for key in keys}
        for entry in await storage.list_dir(parent)
        if not entry.is_dir
    }
    return {key: listed[key] for key in keys if key in listed}


def content_hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
