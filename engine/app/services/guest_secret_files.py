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
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import groupby
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Final, Literal, Protocol, final

from app.core.logging import logger
from app.services.guest_database_rebuild import (
    seconds_for,
)
from app.services.guest_secret_copies import SecretCopies
from app.services.guest_secret_spellings import SpelledSecrets
from app.services.host_disk_headroom import reserve_headroom
from app.services.isolated_calls import IsolatedCalls, LostCallError
from app.services.storage_runtime.channel_files import (
    _enter_parent,
    _relative,
    delete_matching_guest_files,
    open_guest_file,
    open_guest_stage,
)
from app.services.storage_runtime.local_contained import MAX_DEPTH

_SECONDS: Final = 600.0  # for one call, beside what its bytes take: a few of them can unpack to a GiB
_SECONDS_FOR_ALL: Final = 3_600.0  # beside what the bytes take, so that a large folder is done to its end
_BYTES_PER_SECOND: Final = 2_000_000
_MOST_FILES: Final = 1_000  # in one call
_MOST_BYTES: Final = 256 * 1024 * 1024  # in one call, but for a file that has more by itself
_MOST_ADDED: Final = 1024**3  # to the disk, by new files that are longer than the old ones or stand beside them
_MOST_WAITING: Final = 100_000  # names of files whose other names are not found yet
_MOST_NAMED: Final = 20  # in the log
_PIECE: Final = 1024 * 1024
_STAGED: Final = ".mirror-*"  # see `open_guest_stage`
_OF_THE_OWNER: Final = 0o600
_OF_THE_OWNER_OF_A_FOLDER: Final = 0o700
# In a tar archive the header of a member is one block, and starts at a multiple of its size.
_BLOCK: Final = 512
_TAR: Final = b"ustar"
_TAR_AT: Final = 257
_SUM: Final = slice(148, 156)
# The name of the member, that behind a link, those of the owner and of the group, and the folders before the first.
_NAMES_IN_A_HEADER: Final = (slice(0, 100), slice(157, 257), slice(265, 297), slice(297, 329), slice(345, 500))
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

    The first number says where a piece is. In a tar archive no copy goes from a member into the header of the next, and
    the names in a header are clean as well.
    """
    for start, pieces in parts:
        for is_header, group in groupby(_at_headers(pieces), lambda found: found[0]):
            some = (piece for _, piece in group)
            headers = ((header, _without_names(header, spelled)) for header in some)
            for part, clean in headers if is_header else spelled.in_windows(some):
                yield start, part, clean
                start += len(part)


def _at_headers(pieces: Iterable[bytes]) -> Generator[tuple[bool, bytes]]:
    """A text cut around every header of a tar archive in it, and for each piece whether it is one.

    A header is known by what stands in it and not by the size of the member before it, which can be wrong.
    """
    rest = b""
    for piece in pieces:
        text = rest + piece
        end = len(text) - len(text) % _BLOCK
        done, found = 0, text.find(_TAR, 0, end)
        while found >= 0:
            start = found - _TAR_AT
            if start % _BLOCK == 0 and _is_header(text[start : start + _BLOCK]):
                if done < start:
                    yield False, text[done:start]
                done = start + _BLOCK
                yield True, text[start:done]
            found = text.find(_TAR, found + 1, end)
        if done < end:
            yield False, text[done:end]
        rest = text[end:]
    if rest:
        yield False, rest


def _is_header(block: bytes) -> bool:
    try:
        # Some programs have added up the bytes as numbers with a sign.
        return int(block[_SUM].partition(b"\0")[0], 8) in {_sum(block, "B"), _sum(block, "b")}
    except ValueError:
        return False


def _sum(header: bytes, kind: Literal["B", "b"]) -> int:
    """The sum of the bytes in a header, with blanks where that stands itself."""
    return sum(memoryview(header[: _SUM.start] + b" " * 8 + header[_SUM.stop :]).cast(kind))


def _without_names(header: bytes, spelled: SpelledSecrets) -> bytes:
    """A header without the copies in its names, and with the sum for that; the same object when there is none."""
    clean = bytearray(header)
    for place in _NAMES_IN_A_HEADER:
        clean[place] = spelled.masked(header[place])
    if bytes(clean) == header:
        return header
    clean[_SUM] = b"%06o\0 " % _sum(bytes(clean), "B")
    return bytes(clean)


def _clean_in_place(call: _Call, name: str, folder: int) -> bool:
    """Write over the copies where they are, which takes no room, and leaves a hole a hole.

    So the file is clean under all of its names, unless one of them is somebody else's.
    """
    spelled = call.hidden.spelled
    with open_guest_file(call.root, name) as (file, _):
        # To its end, where there can be a part that must not change.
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


@dataclass(frozen=True, slots=True)
class GuestFile:
    name: str
    size: int  # on the disk; 0 for a file that came before under another name
    mode: int
    is_shared: bool = False  # it has another name under which it has to stay as it is


class _Sized(Protocol):
    @property
    def size(self) -> int: ...


def in_batches[F: _Sized](files: Iterable[F]) -> Generator[Sequence[F]]:
    """As many files at a time as one process gets to clean."""
    batch: list[F] = []
    size = 0
    for file in files:
        if batch and (len(batch) == _MOST_FILES or size + file.size > _MOST_BYTES):
            yield batch
            batch = []
            size = 0
        batch.append(file)
        size += file.size
    if batch:
        yield batch


@final
class FileCleaning:
    """Has the copies taken out of files, some at a time, and keeps for the log what came of all of them.

    No file that a guest can make stops this or has it go on for ever. It raises what may pass by itself, like a full
    disk, and the whole of it can be done again then.
    """

    def __init__(self, copies: SecretCopies, calls: IsolatedCalls) -> None:
        self.replaced: int = 0
        self.is_late: bool = False  # nothing more is done then
        self._copies = copies
        self._calls = calls
        self._started = monotonic()
        self._size = 0
        self._added = 0  # to the disk
        self._left = 0
        self._named: list[tuple[str, str]] = []  # the first ones of those that are left

    def clean(self, root: Path, files: Sequence[GuestFile]) -> Cleaned:
        """Clean some files below ``root``; when that costs the process, first the one half of them and then the other.

        The answer does not have what the process did that was lost, so a file can be clean that is not named in it.
        """
        self._size += sum(file.size for file in files)
        replaced: list[str] = []
        left: list[tuple[str, str]] = []
        waiting = [files]
        while waiting:
            some = waiting.pop()
            self.is_late = monotonic() - self._started >= _SECONDS_FOR_ALL + self._size / _BYTES_PER_SECOND
            if self.is_late:
                break
            seconds = _SECONDS + seconds_for(sum(file.size for file in some))
            shared = frozenset(file.name for file in some if file.is_shared)
            work = partial(clean_files, shared=shared, room=max(0, _MOST_ADDED - self._added))
            before = _on_the_disk(root, some)
            try:
                cleaned = self._calls.call(seconds, work, root, [file.name for file in some], self._copies)
            except LostCallError:
                _tidy(root, some)
                middle = len(some) // 2
                if middle:
                    waiting += some[middle:], some[:middle]
                else:
                    left.append((some[0].name, "it cost a process"))
            else:
                replaced += cleaned.replaced
                left += cleaned.left
            self._added += _growth(before, _on_the_disk(root, some))
        return Cleaned(tuple(replaced), tuple(left))

    def leave(self, name: str, reason: str) -> None:
        """Keep in mind that this one may have a copy left."""
        self._left += 1
        if len(self._named) < _MOST_NAMED:
            self._named.append((name, reason))

    def log(self, whose: str) -> None:
        if self.replaced:
            logger.info("[CompanyTransfer] replaced the copies of a secret in {} files of {}", self.replaced, whose)
        if self._left:
            logger.warning(
                "[CompanyTransfer] {} files of {} may have a copy of a secret left: {}",
                self._left,
                whose,
                ", ".join(f"{self._without_copies(name)!r} ({reason})" for name, reason in self._named),
            )
        if self.is_late:
            logger.warning(
                "[CompanyTransfer] stopped looking for copies of a secret in the files of {}: the time is up, and the"
                " rest was not looked at",
                whose,
            )

    def _without_copies(self, name: str) -> str:
        """The guest can name a file after a key."""
        return os.fsdecode(self._copies.spelled.masked(os.fsencode(name)))


def _by_folder(root: Path, files: Iterable[GuestFile]) -> Generator[tuple[PurePosixPath, int, list[GuestFile]]]:
    """These files by the folder that they are in, which is open."""
    folders: dict[PurePosixPath, list[GuestFile]] = {}
    for file in files:
        folders.setdefault(PurePosixPath(file.name).parent, []).append(file)
    for path, some in folders.items():
        with ExitStack() as stack:
            yield path, _enter_parent(stack, root, path / "_", create=False), some


def _tidy(root: Path, files: Iterable[GuestFile]) -> None:
    """Take away what a lost process has left beside these files, and give each its mode back."""
    for path, folder, some in _by_folder(root, files):
        _ = delete_matching_guest_files(root, path.as_posix(), _STAGED)
        for file in some:
            _set_mode(folder, PurePosixPath(file.name).name, file.mode)


def _on_the_disk(root: Path, files: Iterable[GuestFile]) -> dict[_FileId, tuple[int, int]]:
    """What each file behind these names takes on the disk, and how many other names it has."""
    found: dict[_FileId, tuple[int, int]] = {}
    for _, folder, some in _by_folder(root, files):
        for name in {PurePosixPath(file.name).name for file in some}:
            try:
                info = os.stat(name, dir_fd=folder, follow_symlinks=False)
            except OSError as error:  # there is none, or the name is too long for one
                _raise_for_the_disk(error)
                continue
            size, others = found.get(_identity(info), (_stored(info), info.st_nlink))
            found[_identity(info)] = size, others - 1
    return found


def _growth(before: dict[_FileId, tuple[int, int]], after: dict[_FileId, tuple[int, int]]) -> int:
    """How much more files take on the disk. One that lost all names that were looked at is still there under another."""
    gone = sum(size for identity, (size, others) in before.items() if identity in after or not others)
    return sum(size for size, _ in after.values()) - gone


def _shared(linked: dict[_FileId, list[GuestFile]]) -> Generator[GuestFile]:
    """Take these files out, each of which has another name that has to stay as it is, for all that is known."""
    while linked:
        _, same = linked.popitem()
        yield from (replace(file, is_shared=True) for file in same)


@final
class _Folder:
    """The files in the folder of a guest that are to be cleaned."""

    def __init__(self, root: Path, but: Container[str], cleaning: FileCleaning) -> None:
        self._root = root
        self._but = but
        self._cleaning = cleaning

    def clean(self) -> None:
        with closing(in_batches(self._files())) as batches:
            for batch in batches:
                cleaned = self._cleaning.clean(self._root, batch)
                self._cleaning.replaced += len(cleaned.replaced)
                for name, reason in cleaned.left:
                    self._cleaning.leave(name, reason)
                if self._cleaning.is_late:
                    return

    def _files(self) -> Generator[GuestFile]:
        """Every file that has something in it, but no link, pipe or device, and none behind a link.

        One with several names comes once all of them are found, or at the end when some are not, as those for somebody
        else or in a folder that is not looked into. It also comes as one of those when too many names wait.
        """
        linked: dict[_FileId, list[GuestFile]] = {}
        waiting = 0
        for path, folders, names, folder in os.fwalk(self._root, onerror=self._not_entered):
            here = PurePosixPath(path).relative_to(self._root)
            folders[:] = [name for name in folders if self._may_enter(here / name, folder)]
            if folders and len(here.parts) >= MAX_DEPTH:
                folders.clear()
                self._cleaning.leave(here.as_posix(), "the folders in it are nested too deep")
            for name in names:
                with suppress(FileNotFoundError):
                    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                    relative = (here / name).as_posix()
                    if not stat.S_ISREG(info.st_mode) or not info.st_size or relative in self._but:
                        continue
                    same = linked.setdefault(_identity(info), [])
                    same.append(GuestFile(relative, 0 if same else _stored(info), stat.S_IMODE(info.st_mode)))
                    waiting += 1
                    if len(same) == info.st_nlink:
                        waiting -= len(same)
                        yield from linked.pop(_identity(info))
                    elif waiting >= _MOST_WAITING:
                        waiting = 0
                        yield from _shared(linked)
        yield from _shared(linked)

    def _may_enter(self, path: PurePosixPath, parent: int) -> bool:
        """Whether to look into a folder. Its owner, which is the engine as well as the guest, gets its rights back."""
        try:
            mode = os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode
            if not stat.S_ISDIR(mode) or path.as_posix() in self._but:
                return False
            if mode & _OF_THE_OWNER_OF_A_FOLDER != _OF_THE_OWNER_OF_A_FOLDER:
                os.chmod(path.name, stat.S_IMODE(mode) | _OF_THE_OWNER_OF_A_FOLDER, dir_fd=parent)
            # The mode does not say it for the folder of another user, nor where macOS has a list of who may not.
            folder = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                _ = os.stat(".", dir_fd=folder)
            finally:
                os.close(folder)
        except PermissionError:
            self._cleaning.leave(path.as_posix(), _NO_RIGHT)
            return False
        return True

    def _not_entered(self, error: OSError) -> None:
        raise error


def clean_folder(
    root: Path, copies: SecretCopies, calls: IsolatedCalls, *, whose: str, but: Container[str] = ()
) -> None:
    """Take every copy of a secret out of the files in ``root``, and say in the log which may have one left.

    ``but`` names what stays untouched, from ``root`` on. ``whose`` the folder is, only the log says. The folders in
    ``root`` get the rights of their owner back. See `FileCleaning` for what stops this.
    """
    if not copies:
        return
    try:
        mode = root.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(mode):
        raise NotADirectoryError(errno.ENOTDIR, "Expected the folder of a guest", str(root))
    if mode & _OF_THE_OWNER_OF_A_FOLDER != _OF_THE_OWNER_OF_A_FOLDER:
        root.chmod(stat.S_IMODE(mode) | _OF_THE_OWNER_OF_A_FOLDER)
    cleaning = FileCleaning(copies, calls)
    _Folder(root, but, cleaning).clean()
    cleaning.log(whose)
