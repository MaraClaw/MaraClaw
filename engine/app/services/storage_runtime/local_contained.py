"""Local storage reads that never follow a symlink below the storage root.

Every path is opened one component at a time from the resolved root, each with O_NOFOLLOW, and the work is done on
the descriptors held. A link anywhere on the path, planted before the call or swapped in during it, raises
`StorageLinkRefusedError` (403) instead of being followed. Missing paths keep their usual answers.
"""

import errno
import hashlib
import os
import stat
import sys
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, suppress
from io import FileIO
from pathlib import Path, PurePosixPath
from typing import Final

from app.services.storage_runtime.base import (
    StorageEntry,
    StorageLinkRefusedError,
    StoragePage,
    StorageReadLimitExceededError,
    StorageVersion,
)
from app.services.storage_runtime.utils import normalize_storage_key

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_ENTRY = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
HASH_CHUNK_BYTES: Final = 1024 * 1024
NAME_MAX_BYTES: Final = 255  # of a file or a folder on Linux
MAX_DEPTH = 64  # a walk holds one descriptor open per level, and the guest chooses how deep its folders go


class FolderTooDeepError(OSError):
    """A tree the guest nested deeper than `MAX_DEPTH`."""


def names_fit_a_disk(path: str, longest: int | None = NAME_MAX_BYTES) -> bool:
    """Whether a disk can hold every name of ``path``; an object store takes more. ``longest`` None allows any length."""
    try:
        names = [name.encode() for name in path.split("/")]
    except UnicodeEncodeError:  # half of a surrogate pair, which JSON arguments can carry
        return False
    return all((longest is None or len(name) <= longest) and b"\0" not in name for name in names)


def refuse_too_deep(relative: str) -> None:
    if relative.count("/") > MAX_DEPTH:
        raise FolderTooDeepError(f"Folders nested deeper than {MAX_DEPTH} levels")


def refuse_if_link(directory: int, name: str, error: OSError) -> None:
    """Raise 403 when `error` came from a link at `name`; otherwise return so the caller re-raises `error`.

    O_NOFOLLOW reports a link as ELOOP, or as ENOTDIR together with O_DIRECTORY (Linux), which a plain file in the
    way also reports, so ENOTDIR looks at the entry itself.
    """
    if error.errno == errno.ELOOP:
        raise StorageLinkRefusedError from error
    if error.errno == errno.ENOTDIR:
        with suppress(OSError):
            if stat.S_ISLNK(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
                raise StorageLinkRefusedError from error


def open_directory(directory: int, name: str, *, create: bool = False) -> int:
    """Open the directory `name` inside `directory` without following a link, creating it first when asked."""
    if create:
        with suppress(FileExistsError):
            os.mkdir(name, mode=0o755, dir_fd=directory)
    try:
        return os.open(name, _DIRECTORY, dir_fd=directory)
    except OSError as error:
        refuse_if_link(directory, name, error)
        raise


@contextmanager
def contained_parent(root: Path, relative: str, *, create: bool = False) -> Generator[tuple[int, str]]:
    """Yield a descriptor of the directory holding `relative` and its last name (`"."` for the root itself).

    `root` must be resolved. With `create`, the root and every missing parent are made on the way down. Without it, a
    name that is too long for the disk is missing: an object store took it, or a caller made it up.
    """
    path = PurePosixPath(relative)
    with ExitStack() as stack:
        if create:
            root.mkdir(parents=True, exist_ok=True)
        directory = os.open(root, _DIRECTORY)
        stack.callback(os.close, directory)
        try:
            for part in path.parts[:-1]:
                directory = open_directory(directory, part, create=create)
                stack.callback(os.close, directory)
            if not create and len(os.fsencode(path.name)) > NAME_MAX_BYTES:
                with suppress(FileNotFoundError):  # macOS counts characters, so the disk is asked
                    _ = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except OSError as error:
            if create or error.errno != errno.ENAMETOOLONG:
                raise
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), relative) from error
        yield directory, path.name or "."


@contextmanager
def open_contained(root: Path, relative: str) -> Generator[tuple[int, os.stat_result] | None]:
    """Yield a descriptor of whatever sits at `relative` (a file or a directory) with its `fstat`, or None if nothing."""
    fd: int | None = None
    with suppress(FileNotFoundError, NotADirectoryError), contained_parent(root, relative) as (directory, name):
        try:
            fd = os.open(name, _ENTRY, dir_fd=directory)
        except OSError as error:
            refuse_if_link(directory, name, error)
            raise
    if fd is None:
        yield None
        return
    try:
        yield fd, os.fstat(fd)
    finally:
        os.close(fd)


def lstat_entry(root: Path, relative: str) -> os.stat_result | None:
    """What sits at `relative`, without following it; None when nothing does."""
    with suppress(FileNotFoundError, NotADirectoryError), contained_parent(root, relative) as (directory, name):
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            raise StorageLinkRefusedError
        return info if not stat.S_ISREG(info.st_mode) or _is_spelled(directory, name) else None
    return None


def _is_spelled(directory: int, name: str) -> bool:
    """Whether an entry has this very name: on case-insensitive macOS volumes, stat can match a different spelling."""
    if sys.platform == "darwin":
        with os.scandir(directory) as entries:
            return any(entry.name == name for entry in entries)
    return True


@contextmanager
def open_regular_entry(root: Path, relative: str) -> Generator[tuple[FileIO, int, str]]:
    """Yield a read stream of the regular file at `relative` with the descriptor of its directory and its name.

    Nothing above `root` is opened, so only the root and the folders below it need to be readable. A link anywhere on
    the path raises `StorageLinkRefusedError`. A missing path, a file where a directory should be, and an entry that is
    not a regular file (a directory, a pipe, a socket) raise `FileNotFoundError`; the entry is opened non-blocking and
    checked with `fstat` before anything reads it, so a pipe the guest planted cannot stall a worker.
    """
    with ExitStack() as stack:
        try:
            directory, name = stack.enter_context(contained_parent(root, relative))
        except NotADirectoryError as error:
            raise FileNotFoundError(relative) from error
        try:
            fd = os.open(name, _ENTRY, dir_fd=directory)
        except OSError as error:
            refuse_if_link(directory, name, error)
            if error.errno in (errno.ENXIO, errno.EOPNOTSUPP):  # what opening a socket reports on Linux and on macOS
                raise FileNotFoundError(relative) from error
            raise
        stack.callback(os.close, fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise FileNotFoundError(relative)
        yield stack.enter_context(FileIO(fd, "rb", closefd=False)), directory, name


@contextmanager
def open_regular_file(root: Path, relative: str) -> Generator[FileIO]:
    """Yield a read stream of the regular file at `relative`; `open_regular_entry` says what it refuses."""
    with open_regular_entry(root, relative) as (stream, _directory, _name):
        yield stream


def walk_contained(root: Path, relative: str) -> Generator[tuple[str, list[str], list[str]]]:
    """`os.walk` below the folder `relative`, with folders named from it (`"."` first).

    Each folder is entered from the open one above it, so one the guest swaps for a link meanwhile is not entered.
    The names are only names: read each file through `open_regular_file`. `FolderTooDeepError` below `MAX_DEPTH`.
    """
    with contained_parent(root, relative) as (parent, name):
        folder = open_directory(parent, name)
        try:
            for path, folders, files, _descriptor in os.fwalk(".", dir_fd=folder):
                refuse_too_deep(path)
                yield path, folders, files
        finally:
            os.close(folder)


def local_version_stamp(info: os.stat_result) -> str:
    """What a listing can tell without reading the file: its modification time and size."""
    return f"{info.st_mtime_ns}:{info.st_size}"


def entry_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Inode and change times for a single read; restoring mtime does not restore ctime."""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def entry_unchanged(directory: int, name: str, before: os.stat_result, after: os.stat_result) -> bool:
    """The descriptor stayed stable and the directory entry still names that exact file."""
    if entry_identity(before) != entry_identity(after):
        return False
    try:
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return entry_identity(after) == entry_identity(current)


def local_version_token(info: os.stat_result, file_hash: str | None) -> str:
    return f"{local_version_stamp(info)}:{file_hash or ''}"


def local_publication_id(info: os.stat_result) -> str:
    """Identity of the staged inode, unchanged by publishing and unlinking its temporary name."""
    return f"local:{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}"


def token_stamp(token: str) -> str:
    """The stamp inside a version token, so a listing's token (no hash) and ``read_version``'s (hashed) compare equal."""
    return token.rpartition(":")[0]


def token_digest(token: str) -> str:
    """The content hash inside a version token; a listing's token has none, so this is empty for it."""
    return token.rpartition(":")[2]


def _hash_regular(fd: int, info: os.stat_result, relative: str, max_bytes: int | None) -> str:
    """The SHA-256 of the regular file open at `fd`, holding one chunk; more than `max_bytes` is refused."""
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError(relative)
    if max_bytes is not None and info.st_size > max_bytes:
        raise StorageReadLimitExceededError(max_bytes, info.st_size)
    # A read allocates all it asks for, so a small file asks for little more than its size.
    step = min(HASH_CHUNK_BYTES, info.st_size + 64 * 1024)
    digest = hashlib.sha256()
    total = 0
    with FileIO(fd, "rb", closefd=False) as stream:
        while chunk := stream.read(step if max_bytes is None else min(step, max_bytes + 1 - total)):
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise StorageReadLimitExceededError(max_bytes, total)
            digest.update(chunk)
    return digest.hexdigest()


def read_version(root: Path, relative: str, max_bytes: int | None) -> StorageVersion:
    """The version of `relative` with its content hash, all from one contained descriptor."""
    with open_contained(root, relative) as opened:
        if opened is None:
            return StorageVersion(key=relative, exists=False, is_dir=False)
        fd, info = opened
        if stat.S_ISDIR(info.st_mode):
            return StorageVersion(
                key=relative,
                exists=True,
                is_dir=True,
                modified_at=str(info.st_mtime),
                version_id=local_version_token(info, None),
            )
        digest = _hash_regular(fd, info, relative, max_bytes)
    return StorageVersion(
        key=relative,
        exists=True,
        is_dir=False,
        size=info.st_size,
        modified_at=str(info.st_mtime),
        etag=digest,
        version_id=local_version_token(info, digest),
        publication_id=local_publication_id(info),
        content_hash=digest,
    )


def read_entry(root: Path, relative: str) -> StorageEntry:
    """`stat` of `relative`, hashing a file from the same descriptor that was measured."""
    with open_contained(root, relative) as opened:
        if opened is None:
            raise FileNotFoundError(relative)
        fd, info = opened
        regular = stat.S_ISREG(info.st_mode)
        digest = _hash_regular(fd, info, relative, None) if regular else ""
    return StorageEntry(
        name=PurePosixPath(relative).name or root.name,
        key=relative,
        is_dir=stat.S_ISDIR(info.st_mode),
        size=info.st_size if regular else 0,
        modified_at=str(info.st_mtime),
        version_id=local_version_token(info, digest),
        etag=digest,
        content_hash=digest,
    )


def _open_listing(root: Path, relative: str) -> int | None:
    fd: int | None = None
    with suppress(FileNotFoundError, NotADirectoryError), contained_parent(root, relative) as (directory, name):
        fd = open_directory(directory, name)
    return fd


def _child_key(relative: str, name: str) -> str:
    return f"{relative}/{name}" if relative else name


def _listed_names(directory: int, relative: str) -> list[tuple[str, bool]]:
    """Each child name with whether it is a directory; symlinks and `.gitkeep` are never listed.

    Nor is a name its storage key cannot say. The guest may name a file `..\\..\\<other agent>`, and whoever is handed
    that key normalizes it again, so a delete, a move or a read would reach the other agent's files.
    """
    with os.scandir(directory) as scanner:
        return [
            (entry.name, entry.is_dir(follow_symlinks=False))
            for entry in scanner
            if entry.name != ".gitkeep"
            and not entry.is_symlink()
            and normalize_storage_key(key := _child_key(relative, entry.name)) == key
        ]


def _storage_entry(directory: int, name: str, prefix: str) -> StorageEntry | None:
    """The listed child `name`, or None once it is gone or has become a link."""
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return None
    return StorageEntry(
        name=name,
        key=_child_key(prefix, name),
        is_dir=stat.S_ISDIR(info.st_mode),
        size=info.st_size if stat.S_ISREG(info.st_mode) else 0,
        modified_at=str(info.st_mtime),
        version_id=local_version_token(info, None),
    )


def listed_file(root: Path, relative: str) -> StorageVersion | None:
    """The file at `relative` as a listing of its folder reports it, without reading that folder; None when none does.

    A link there, a folder and a `.gitkeep` are in no listing of files. A link on the way is refused, as it is there.
    """
    with suppress(FileNotFoundError, NotADirectoryError), contained_parent(root, relative) as (directory, name):
        entry = _storage_entry(directory, name, relative.rpartition("/")[0]) if name != ".gitkeep" else None
        if entry is not None and not entry.is_dir and _is_spelled(directory, name):
            return entry.version()
    return None


def scan_directory(root: Path, relative: str) -> list[StorageEntry]:
    directory = _open_listing(root, relative)
    if directory is None:
        return []
    try:
        names = _listed_names(directory, relative)
        return [entry for name, _is_dir in names if (entry := _storage_entry(directory, name, relative))]
    finally:
        os.close(directory)


def scan_page(root: Path, relative: str, limit: int, after: str) -> StoragePage:
    """Order names by `walk_order` first and `stat` only the returned slice."""
    directory = _open_listing(root, relative)
    if directory is None:
        return StoragePage([], False)
    try:
        ordered = sorted((f"{name}/" if is_dir else name, name) for name, is_dir in _listed_names(directory, relative))
        later = [name for order, name in ordered if order > after]
        entries = [entry for name in later[:limit] if (entry := _storage_entry(directory, name, relative))]
        return StoragePage(entries, len(later) > limit)
    finally:
        os.close(directory)
