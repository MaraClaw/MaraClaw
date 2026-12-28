"""Take every copy of a secret out of the files in a folder that a guest filled.

A key is not only in OpenClaw's databases and its config. A program of the guest writes it into a log, a user into a
script, and a backup has all of them once more. So the engine looks at the bytes of every file, whatever its name says.

These are the files of the user. The letters of a copy are replaced by as many others (`SpelledSecrets`), so that
everything else stays where it is, and a file without a copy is not touched. What cannot be cleaned without a loss, or
not in a bounded time or room, stays as it is, and the log names it.

Only while no guest runs on the folder: nothing here looks for a file that changes meanwhile.
"""

import errno
import os
import stat
from collections.abc import Callable, Container, Generator, Iterable, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Final

from app.services.guest_secret_copies import SecretCopies
from app.services.guest_secret_spellings import SpelledSecrets
from app.services.host_disk_headroom import reserve_headroom
from app.services.storage_runtime.channel_files import (
    _enter_parent,
    _relative,
    open_guest_file,
    open_guest_stage,
)

_MOST_ADDED: Final = 1024**3  # to the disk, by new files that are longer than the old ones or stand beside them
_PIECE: Final = 1024 * 1024
_OF_THE_OWNER: Final = 0o600
_OF_THE_DISK: Final = frozenset({errno.ENOSPC, errno.EDQUOT, errno.EIO})
_NO_RIGHT: Final = "the engine has no right to it"
_DAMAGED: Final = "it is damaged"
_NO_ROOM: Final = "a clean one would take too much of the disk"

type _FileId = tuple[int, int]  # its device and its number there
type _Outcome = bool | str  # whether copies were in a file, and all are replaced, or why it stays as it is


class _LeftError(Exception):
    """Why a file stays as it is, in words that say nothing of what the guest wrote."""


# What is raised for a file with which something is wrong: the first of these for a reason of its own, the rest for damage.
_FAILURES: Final = (
    MemoryError,
    OSError,
    ValueError,
)
# What the log says of it. The first that fits counts.
_REASONS: Final = (
    (PermissionError, _NO_RIGHT),
    (OSError, "it cannot be read"),
    (MemoryError, "there is no memory for it"),
)


@dataclass(frozen=True, slots=True)
class Cleaned:
    """The files of one call in which every copy was replaced, and those that may have one left, each with the reason."""

    replaced: tuple[str, ...]
    left: tuple[tuple[str, str], ...]


@dataclass(slots=True)
class _Call:
    """What the files of one call have in common."""

    root: Path
    hidden: SecretCopies
    shared: Container[str]  # see `GuestFile`
    room: int  # what new files may still add to the disk
    outcomes: dict[_FileId, _Outcome] = field(default_factory=dict)  # for a file that comes again under another name

    def take(self, size: int) -> None:
        if size > self.room:
            raise _LeftError(_NO_ROOM)
        self.room -= size


def clean_files(
    root: Path, names: Sequence[str], copies: SecretCopies, *, shared: Container[str] = (), room: int = _MOST_ADDED
) -> Cleaned:
    """Take the copies out of some files below ``root``, in a process that can be lost.

    What is wrong with one of them does not stop the others. Raises only what may pass by itself, like a full disk.
    A name in ``shared`` gets a file of its own, and ``room`` is for all such files.
    """
    call = _Call(root, copies.only_hidden(), shared, room)
    replaced: list[str] = []
    left: list[tuple[str, str]] = []
    for name in names:
        outcome = _outcome(partial(_clean, call, name))
        if isinstance(outcome, str):
            left.append((name, outcome))
        elif outcome:
            replaced.append(name)
    return Cleaned(tuple(replaced), tuple(left))


def _outcome(work: Callable[[], _Outcome]) -> _Outcome:
    try:
        return work()
    except FileNotFoundError:
        return False
    except _LeftError as error:
        return str(error)
    except _FAILURES as error:
        return _reason(error)


def _reason(error: Exception) -> str:
    _raise_for_the_disk(error)
    return next((reason for kind, reason in _REASONS if isinstance(error, kind)), _DAMAGED)


def _raise_for_the_disk(error: Exception) -> None:
    if isinstance(error, OSError) and error.errno in _OF_THE_DISK:
        raise error


def _clean(call: _Call, name: str) -> _Outcome:
    """Replace the copies in one file. What it is, its bytes say and not its name."""
    path = _relative(name)
    with ExitStack() as stack:
        folder = _enter_parent(stack, call.root, path, create=False)
        file = stack.enter_context(_with_rights(folder, path.name))
        identity = _identity(os.fstat(file))
        outcome = call.outcomes.get(identity)
        if outcome is None:
            outcome = _outcome(partial(_clean_in_place, call, name, folder))
            if _identity(os.stat(path.name, dir_fd=folder, follow_symlinks=False)) == identity:
                call.outcomes[identity] = outcome
        return outcome


def _identity(info: os.stat_result) -> _FileId:
    return info.st_dev, info.st_ino


@contextmanager
def _with_rights(folder: int, name: str) -> Generator[int]:
    """An open file that its owner may read and write until the end, when it has its old mode again.

    So has the new file that is then in its place, and the old one, which can have another name.
    """
    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Expected a regular guest file")
    mode = stat.S_IMODE(info.st_mode)
    with ExitStack() as stack:
        _ = stack.callback(_set_mode, folder, name, mode)
        _set_mode(folder, name, mode | _OF_THE_OWNER)
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        _ = stack.callback(os.close, file)
        if mode & _OF_THE_OWNER != _OF_THE_OWNER:
            _ = stack.callback(os.fchmod, file, mode)
        yield file


def _set_mode(folder: int, name: str, mode: int) -> None:
    """Give a file this mode unless it has it. A write can take a bit away as well."""
    with suppress(FileNotFoundError):
        if stat.S_IMODE(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode) != mode:
            os.chmod(name, mode, dir_fd=folder)


def _stored(info: os.stat_result) -> int:
    """What a file takes on the disk. The guest can have one of any length whose blocks are not there."""
    return min(info.st_size, info.st_blocks * 512)


def _pieces(file: int) -> Generator[tuple[int, Generator[bytes]]]:
    """The parts of a file that are on the disk: where each starts, and what is in it."""
    info = os.fstat(file)
    end = 0
    while end < info.st_size:
        start, end = end, info.st_size
        if _stored(info) < info.st_size:
            try:
                start = os.lseek(file, start, os.SEEK_DATA)
            except OSError as error:
                if error.errno != errno.ENXIO:
                    raise
                return  # there is only a hole left
            end = os.lseek(file, start, os.SEEK_HOLE)
        yield start, _read(file, start, end)


def _read(file: int, start: int, end: int) -> Generator[bytes]:
    while start < end and (piece := os.pread(file, min(_PIECE, end - start), start)):
        yield piece
        start += len(piece)


def _write(file: int, data: bytes, start: int) -> None:
    rest = memoryview(data)
    while rest:
        written = os.pwrite(file, rest, start)
        rest, start = rest[written:], start + written


def _windows(
    parts: Iterable[tuple[int, Iterable[bytes]]], spelled: SpelledSecrets
) -> Generator[tuple[int, bytes, bytes]]:
    """A text, of which there can be parts with holes between them, as it is and without copies, piece by piece.

    The first number says where a piece is.
    """
    for start, pieces in parts:
        for part, clean in spelled.in_windows(pieces):
            yield start, part, clean
            start += len(part)


def _clean_in_place(call: _Call, name: str, folder: int) -> bool:
    """Write over the copies where they are, which takes no room, and leaves a hole a hole.

    So the file is clean under all of its names, unless one of them is somebody else's.
    """
    spelled = call.hidden.spelled
    with open_guest_file(call.root, name) as (file, _):
        if not sum(clean is not part for _, part, clean in _windows(_pieces(file), spelled)):
            return False
    if name in call.shared:
        _separate(call, name)
    file = os.open(PurePosixPath(name).name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    try:
        for start, part, clean in _windows(_pieces(file), spelled):
            if clean is not part:
                _write(file, clean, start)
        os.fsync(file)
    finally:
        os.close(file)
    return True


def _separate(call: _Call, name: str) -> None:
    """Give a name that shares its file with others one of its own, so that a change does not come up under those."""
    with open_guest_file(call.root, name) as (file, stamp):
        if stamp.nlink == 1:
            return
        size = _stored(os.fstat(file))
        call.take(size)
        with reserve_headroom(call.root, size), open_guest_stage(call.root, name) as stage:
            new = stage.stream.fileno()
            for start, pieces in _pieces(file):
                for piece in pieces:
                    _write(new, piece, start)
                    start += len(piece)
            os.ftruncate(new, stamp.size)
            _ = stage.publish(expected=stamp)
