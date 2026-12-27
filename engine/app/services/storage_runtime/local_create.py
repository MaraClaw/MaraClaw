"""Local storage writes and deletes that never follow a symlink below the storage root (see `local_contained`)."""

import errno
import hashlib
import os
import shutil
import stat
from collections.abc import Collection, Generator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from io import FileIO
from pathlib import Path
from typing import BinaryIO, Final
from uuid import uuid4

from app.services.storage_runtime.base import StorageLinkRefusedError
from app.services.storage_runtime.local_contained import (
    contained_parent,
    entry_identity,
    entry_unchanged,
    local_version_stamp,
    lstat_entry,
    open_directory,
    refuse_if_link,
    token_digest,
    token_stamp,
)
from app.services.storage_runtime.upload_source import UploadSource

_COPY_CHUNK_BYTES: Final = 1024 * 1024


def _refuse_link_at(directory: int, name: str) -> None:
    with suppress(FileNotFoundError):
        if stat.S_ISLNK(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
            raise StorageLinkRefusedError


def _fill(stream: BinaryIO, payload: bytes | UploadSource) -> None:
    """Write the payload into `stream`; a source is copied in bounded chunks, never read whole."""
    if isinstance(payload, bytes):
        _ = stream.write(payload)
    else:
        shutil.copyfileobj(payload.body(), stream, _COPY_CHUNK_BYTES)


def _regular_mode(directory: int, name: str) -> int | None:
    """The permission bits of the regular file at `name`; None when it holds anything else."""
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return stat.S_IMODE(info.st_mode) if stat.S_ISREG(info.st_mode) else None


def holds_digest(directory: int, name: str, digest: str, expected: os.stat_result) -> bool:
    """Whether the regular file `name` in `directory` hashes to `digest`; an empty digest asks for nothing.

    A listing's version carries no hash, so only a hashed version can fail here. A file that is not a regular file, is
    gone, or changes while it is read does not match.
    """
    if not digest:
        return True
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return False
    except OSError as error:
        refuse_if_link(directory, name, error)
        raise
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or entry_identity(before) != entry_identity(expected):
            return False
        hasher = hashlib.sha256()
        with FileIO(fd, "rb", closefd=False) as stream:
            while chunk := stream.read(_COPY_CHUNK_BYTES):
                hasher.update(chunk)
        return hasher.hexdigest() == digest and entry_unchanged(directory, name, before, os.fstat(fd))
    finally:
        os.close(fd)


@dataclass(frozen=True, slots=True)
class StagedFile:
    """Complete, synced bytes in a temporary file beside their destination name, published at most once.

    The descriptor of the destination's directory is valid only inside the `staged_file` block that yielded this.
    """

    directory: int
    name: str
    temporary: str
    info: os.stat_result

    def create(self) -> bool:
        """Publish under the destination name only while nothing is there; False when something is."""
        try:
            os.link(
                self.temporary, self.name, src_dir_fd=self.directory, dst_dir_fd=self.directory, follow_symlinks=False
            )
        except FileExistsError:
            _refuse_link_at(self.directory, self.name)
            return False
        os.fsync(self.directory)
        return True

    def holds(self, digest: str) -> bool:
        """Whether the staged bytes hash to `digest`; an empty digest asks for nothing."""
        return holds_digest(self.directory, self.temporary, digest, self.info)

    def replace(self, version_id: str | None) -> bool:
        """Rename over the file at the destination name, whole or not at all; with a `version_id`, only while it holds.

        False means the file is gone or is no longer that version: its stamp must match, and so must its content hash
        when the version carries one. A link there is refused and a directory or other non-file is never replaced, so
        the destination is never truncated or followed.
        """
        try:
            current = os.stat(self.name, dir_fd=self.directory, follow_symlinks=False)
        except FileNotFoundError:
            if version_id is not None:
                return False
        else:
            if stat.S_ISLNK(current.st_mode):
                raise StorageLinkRefusedError
            if stat.S_ISDIR(current.st_mode):
                raise IsADirectoryError(self.name)
            if not stat.S_ISREG(current.st_mode):
                raise OSError(f"Refusing to replace a non-file storage path: {self.name}")
            if version_id is not None and (
                local_version_stamp(current) != token_stamp(version_id)
                or not holds_digest(self.directory, self.name, token_digest(version_id), current)
            ):
                return False
        os.replace(self.temporary, self.name, src_dir_fd=self.directory, dst_dir_fd=self.directory)
        os.fsync(self.directory)
        return True

    def occupied(self) -> bool:
        """Whether anything is at the destination name now."""
        try:
            _ = os.stat(self.name, dir_fd=self.directory, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True


@contextmanager
def staged_file(root: Path, relative: str, data: bytes | UploadSource) -> Generator[StagedFile]:
    """Stage `data` beside `relative` (missing parents are created) and remove what is left of it on exit.

    The staged file takes the mode of the regular file already at `relative`, so a replacement keeps its permissions.
    """
    with contained_parent(root, relative, create=True) as (directory, name):
        temporary = f".storage-create-{uuid4().hex}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                mode = _regular_mode(directory, name)
                if mode is not None:
                    os.fchmod(stream.fileno(), mode)
                _fill(stream, data)
                stream.flush()
                os.fsync(stream.fileno())
                info = os.fstat(stream.fileno())
            yield StagedFile(directory, name, temporary, info)
        finally:
            with suppress(FileNotFoundError):  # a rename already published it
                os.unlink(temporary, dir_fd=directory)


def publish_complete_file(root: Path, relative: str, data: bytes | UploadSource) -> os.stat_result | None:
    """Create `relative` from complete bytes only while nothing is there; None when something is."""
    with staged_file(root, relative, data) as staged:
        return staged.info if staged.create() else None


def write_contained_file(root: Path, relative: str, data: bytes | UploadSource) -> os.stat_result:
    """Rewrite `relative` in place, so an existing file keeps its inode and mode; missing parents are created.

    Returns the `fstat` of the written file. A directory or other non-file at `relative` raises `OSError` and is left
    untouched.
    """
    with contained_parent(root, relative, create=True) as (directory, name):
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644, dir_fd=directory)
        except OSError as error:
            refuse_if_link(directory, name, error)
            raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Refusing to write to a non-file storage path: {relative}")
        os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "wb") as stream:
        _fill(stream, data)
        stream.flush()
        return os.fstat(stream.fileno())


def delete_contained_entry(root: Path, relative: str) -> None:
    """Remove the file or directory tree at `relative`; `FileNotFoundError` when nothing is there."""
    with contained_parent(root, relative) as (directory, name):
        if name == ".":
            raise FileNotFoundError(relative)  # the storage root itself is never an entry to delete
        mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
        if stat.S_ISLNK(mode):
            raise StorageLinkRefusedError
        if stat.S_ISDIR(mode):
            shutil.rmtree(name, dir_fd=directory)
        else:
            os.unlink(name, dir_fd=directory)


def _drop_placeholders(parent: int, name: str) -> None:
    """Remove the links and the `.gitkeep` in the directory `name`, unless it holds anything else.

    That can be a file with a name no storage key can say. No listing shows it, so whoever deletes the directory does
    not know of it.
    """
    directory = open_directory(parent, name)
    try:
        with os.scandir(directory) as scanner:
            entries = list(scanner)
        if all(
            entry.is_symlink() or (entry.name == ".gitkeep" and entry.is_file(follow_symlinks=False))
            for entry in entries
        ):
            for entry in entries:
                os.unlink(entry.name, dir_fd=directory)
    finally:
        os.close(directory)


def remove_empty_contained_directory(root: Path, relative: str, *, unlisted: bool = False) -> None:
    """`rmdir` the directory at `relative` while it is empty; a missing, non-empty or plain-file entry stays.

    With `unlisted`, one that holds only links and a `.gitkeep` is emptied first. A file that appears meanwhile stays,
    and so does the directory then.
    """
    with suppress(FileNotFoundError, NotADirectoryError), contained_parent(root, relative) as (directory, name):
        if name == ".":
            return  # the storage root itself is never removed
        mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
        if stat.S_ISLNK(mode):
            raise StorageLinkRefusedError
        if not stat.S_ISDIR(mode):
            return
        if unlisted:
            _drop_placeholders(directory, name)
        _ = _remove_if_empty(directory, name)


def move_empty_contained_directory(
    root: Path, relative: str, destination: str, *, keep: Collection[str] | None
) -> bool:
    """Make the directory at `relative` at `destination` too, with its `.gitkeep`, then `rmdir` it; False when it stays.

    One that holds anything else is left alone, and nothing is made for it: a link is not copied, and a file with a name
    no storage key can say is known to nobody who moves the directory. A file that appears meanwhile stays, and so does
    the directory then, or a `.gitkeep` when the destination has its own. With `keep` the directory stays with its
    `.gitkeep`, and may hold the directories named there, which the caller has moved or has to keep as well. No other
    one may be in it, since a listing leaves out what the engine has no right to look at.
    """
    with ExitStack() as stack:
        try:
            parent, name = stack.enter_context(contained_parent(root, relative))
            source = open_directory(parent, name)
        except FileNotFoundError:
            return True
        except NotADirectoryError:
            return lstat_entry(root, relative) is None  # a file on the way leaves nothing here, one at the name stays
        stack.callback(os.close, source)
        if name == ".":
            return False  # the storage root itself is never moved
        with os.scandir(source) as scanner:
            entries = list(scanner)
        placeholder = any(entry.name == ".gitkeep" and entry.is_file(follow_symlinks=False) for entry in entries)
        folders = sum(entry.name in (keep or ()) and entry.is_dir(follow_symlinks=False) for entry in entries)
        if len(entries) > placeholder + folders:
            return False
        above, made = stack.enter_context(contained_parent(root, destination, create=True))
        target = open_directory(above, made, create=True)
        stack.callback(os.close, target)
        if keep is not None:
            return True
        with suppress(FileNotFoundError):  # the guest can remove either meanwhile
            if placeholder:
                if not _link_placeholder(source, target):
                    return False
                os.unlink(".gitkeep", dir_fd=source)
        with suppress(FileNotFoundError):
            return _remove_if_empty(parent, name)
        return True


def _link_placeholder(source: int, target: int) -> bool:
    """Give `target` the `.gitkeep` of `source`, which a rename would do in place of its own; False when it has one."""
    if os.path.samestat(os.fstat(source), os.fstat(target)):
        return False  # the guest has just moved the directory there itself, with the only `.gitkeep` there is
    with suppress(FileExistsError):
        os.link(".gitkeep", ".gitkeep", src_dir_fd=source, dst_dir_fd=target, follow_symlinks=False)
        return True
    # A move that stopped before it could remove the first name has left the same file here.
    return os.path.samestat(
        *(os.stat(".gitkeep", dir_fd=directory, follow_symlinks=False) for directory in (source, target))
    )


def _remove_if_empty(parent: int, name: str) -> bool:
    """`rmdir` the directory `name`; False when it holds something and stays."""
    try:
        os.rmdir(name, dir_fd=parent)
    except OSError as error:
        if error.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
            raise
        return False
    return True


def delete_contained_tree(root: Path, relative: str) -> None:
    """Remove the directory tree at `relative`; nothing there (or the root itself) is a no-op."""
    with suppress(FileNotFoundError), contained_parent(root, relative) as (directory, name):
        if name == ".":
            return
        if stat.S_ISLNK(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
            raise StorageLinkRefusedError
        shutil.rmtree(name, dir_fd=directory)
