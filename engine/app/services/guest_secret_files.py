"""Take every copy of a secret out of the files in a folder that a guest filled.

A key is not only in OpenClaw's databases and its config. A program of the guest writes it into a log, a user into a
script, and a backup has all of them once more. So the engine looks at the bytes of every file, whatever its name says,
and unpacks what is packed with gzip, zstd or zip. An archive in an archive is not opened, but for a tar archive.

These are the files of the user. The letters of a copy are replaced by as many others (`SpelledSecrets`), so that
everything else stays where it is, and a file without a copy is not touched. What cannot be cleaned without a loss, or
not in a bounded time or room, stays as it is, and the log names it.

Only while no guest runs on the folder: nothing here looks for a file that changes meanwhile.
"""

import errno
import gzip
import os
import re
import sqlite3
import stat
import struct
import tarfile
import warnings
import zlib
from collections.abc import Buffer, Callable, Container, Generator, Iterable, Sequence
from compression import zstd
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from copy import copy
from dataclasses import dataclass, field, replace
from functools import partial
from io import BufferedReader, BufferedWriter, FileIO
from itertools import chain, groupby
from math import inf
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import BinaryIO, Final, Literal, Protocol, final, override
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZIP_STORED, ZIP_ZSTANDARD, BadZipFile, ZipFile, ZipInfo, is_zipfile

from pydantic import TypeAdapter

from app.core.logging import logger
from app.services.guest_database_copies import (
    give_time,
    has_copies,
    has_damaged_pages,
    is_in_files,
    replace_copies,
    take_over,
)
from app.services.guest_database_rebuild import (
    UNREADABLE,
    Entries,
    FullTextIndex,
    _code,
    _raise_what_is_not_damage,
    fold,
    quoted_sql,
    raise_what_may_pass,
    schema_entries,
    seconds_for,
    split_schema,
    stored_bytes,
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
from app.services.storage_runtime.guest_sqlite import SIDECARS, GuestDatabase, open_guest_database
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
_LONGEST_TEXT: Final = 1024**3  # in one archive, whose few bytes can stand for any number
_LONGEST_LIST: Final = 16 * 1024 * 1024  # bytes that say what is in a zip archive; in memory they take 15 times that
_STAGED: Final = ".mirror-*"  # see `open_guest_stage`
_OF_THE_OWNER: Final = 0o600
_OF_THE_OWNER_OF_A_FOLDER: Final = 0o700
_SQLITE: Final = b"SQLite format 3\0"
_GZIP: Final = b"\x1f\x8b"
# A frame with a text, or one of the sixteen kinds that a reader skips and that some programs write first.
_ZSTD: Final = (b"\x28\xb5\x2f\xfd", *(bytes((kind, 0x2A, 0x4D, 0x18)) for kind in range(0x50, 0x60)))
_ZIP: Final = b"PK\x03\x04"
_ZIP_END: Final = b"PK\x05\x06"
_ZIP_END_SIZE: Final = 22  # without the comment behind it
# These are not unpacked. A short text can still be in one as it is, and so can one that has no shorter form.
_OTHERS: Final = (
    b"\xfd7zXZ\0",
    b"\x04\x22\x4d\x18",  # LZ4
    b"7z\xbc\xaf\x27\x1c",
    b"Rar!\x1a\x07",
    b"\x89PNG\r\n\x1a\n",
    *(b"DIRC\0\0\0", b"PACK\0\0\0"),  # the index of Git, and many files; one by itself is in the next form
    *(b"x\x01", b"x\x9c", b"x\xda"),  # zlib
)
# How the files of a database start that checks each page and each entry of a log.
_OF_A_DATABASE: Final = (
    rb"\x37\x7f\x06[\x82\x83]|\xd9\xd5\x05\xf9\x20\xa1\x63\xd7",  # a ``-wal`` and a ``-journal`` of SQLite
    rb"REDIS\d{4}|VALKEY\d{3}",
    rb"[\s\S]{8}DUCK[\s\S]{4}\x00{4}|d\x00be\x00",  # DuckDB
    rb"[\s\S]{10}[\x00-\x07]\x00[\s\S]{6}\x04\x20|[\s\S]\xd1[\x02-\x0f]\x00[\s\S]{32}\x00\x20\x00\x00",  # PostgreSQL
    # MySQL and MariaDB: a page, the first one of all tables, a log of pages, and one of the changes.
    rb"[\s\S]{24}(?:\x00[\x02-\x0f]|E[\xbd-\xbf])\x00{8}|[\s\S]{4}\x00{4}[\s\S]{16}\x00\x08",
    rb"(?:\x00{3}[\s\S]|Phys)[\s\S]{12}(?:MySQL|MariaDB) \d|\xfebin",
    rb"A\xd8\x01\x00|[\s\S]{16}d\x10\x10\x00",  # MongoDB
)
# What LevelDB and RocksDB write, as a browser does for its sites. The last changes start with the number of the first
# one and how many there are, and the list of the files with the order of the names. Before that stand a sum, a length
# and a kind. A file with older values has only an end of its own.
_LEVELDB: Final = (
    rb"[\s\S]{5}[\x00-\x7f][\x01\x02](?:[\s\S]{5}\x00{3}[\s\S]{2}\x00{2}[\x00-\x1f]|\x01[\x01-\x7f][ -~]{4})"
)
_LEVELDB_ENDS: Final = (b"\x57\xfb\x80\x8b\x24\x75\x47\xdb", b"\xf7\xcf\xf4\x85\xb7\x41\xe2\x88")
# How a text starts whose parts are checked against each other, and what the log says of a copy in it. With another
# letter in it a program refuses it or leaves out what follows, and a browser drops all that it has stored.
_IN_PAGES: Final = "there is a copy in the pages of a database"
_IN_A_SUM: Final = "there is a copy in a packed file that has a sum of its text"
_CHECKED: Final = (
    (re.compile(b"|".join((re.escape(_SQLITE), *_OF_A_DATABASE, _LEVELDB))).match, _IN_PAGES),
    (re.compile(b"|".join(map(re.escape, (_ZIP, _GZIP, *_ZSTD, *_OTHERS)))).match, _IN_A_SUM),
)
# A member of a zip archive somewhere in a text, as behind the program that unpacks it: which version of that it needs,
# how it is packed, and that it has a name.
_ZIP_INSIDE: Final = re.compile(
    rb"PK\x03\x04[\x00-\x3f]\x00[\s\S]{2}[\x00-\x0e\x5d-\x63]\x00[\s\S]{16}(?!\x00\x00)[\s\S][\x00-\x0f]"
).search
_ZIP_INSIDE_SIZE: Final = 28
# In a tar archive the header of a member is one block, and starts at a multiple of its size.
_BLOCK: Final = 512
_TAR: Final = b"ustar"
_TAR_AT: Final = 257
_SUM: Final = slice(148, 156)
# The name of the member, that behind a link, those of the owner and of the group, and the folders before the first.
_NAMES_IN_A_HEADER: Final = (slice(0, 100), slice(157, 257), slice(265, 297), slice(297, 329), slice(345, 500))
_NAME_IS_UTF_8: Final = 0x800  # a flag of a member in a zip archive
# Not LZMA: an archive can have it take four GiB of memory, and nobody packs a document with it.
_ZIP_METHODS: Final = frozenset({ZIP_STORED, ZIP_DEFLATED, ZIP_BZIP2, ZIP_ZSTANDARD})
_KEEPER: Final = "maraclaw_keeps_the_numbers_"  # how the name of an index starts that `_write_all_over` makes
_tables: Final = TypeAdapter(list[tuple[object, str, str, object, object, object]])
_numbers: Final = TypeAdapter(list[tuple[int]])
# A guest can bring these about at every attempt: with a search index that is one of itself, and with a file beside the
# database that SQLite does not open.
_OF_THE_GUEST: Final = frozenset({sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN})
_OF_THE_DISK: Final = frozenset({errno.ENOSPC, errno.EDQUOT, errno.EIO})
_UNKNOWN_METHOD: Final = "it is packed in a way that the engine does not know"
_NO_RIGHT: Final = "the engine has no right to it"
_DAMAGED: Final = "it is damaged"
_A_LOSS: Final = "a change would lose something"
_NO_ROOM: Final = "a clean one would take too much of the disk"

type _FileId = tuple[int, int]  # its device and its number there
type _Outcome = bool | str  # whether copies were in a file, and all are replaced, or why it stays as it is


class _LeftError(Exception):
    """Why a file stays as it is, in words that say nothing of what the guest wrote."""


# What is raised for a file with which something is wrong: the first of these for a reason of its own, the rest for damage.
_FAILURES: Final = (
    MemoryError,
    OSError,
    RuntimeError,
    sqlite3.Error,
    BadZipFile,
    EOFError,
    OverflowError,
    ValueError,
    struct.error,
    zlib.error,
    zstd.ZstdError,
)
# What the log says of it. The first that fits counts.
_REASONS: Final = (
    (PermissionError, _NO_RIGHT),
    (gzip.BadGzipFile, _DAMAGED),
    (OSError, "it cannot be read"),
    (MemoryError, "there is no memory for it"),
    (NotImplementedError, _UNKNOWN_METHOD),
    (RuntimeError, "it has a password"),
    (sqlite3.Error, "SQLite refuses it"),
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
    # A warning has the name of a member in it, which the guest chose.
    with warnings.catch_warnings(action="ignore"):
        for name in names:
            outcome = _outcome(root, partial(_clean, call, name))
            if isinstance(outcome, str):
                left.append((name, outcome))
            elif outcome:
                replaced.append(name)
    return Cleaned(tuple(replaced), tuple(left))


def _outcome(root: Path, work: Callable[[], _Outcome]) -> _Outcome:
    try:
        return work()
    except FileNotFoundError:
        return False  # as the ``-wal`` of a database is, once that is clean
    except _LeftError as error:
        return str(error)
    except _FAILURES as error:
        return _reason(root, error)


def _reason(root: Path, error: Exception) -> str:
    if isinstance(error, UNREADABLE) and _code(error) not in _OF_THE_GUEST:
        _raise_what_is_not_damage(root, error)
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
        if any(_is_database(folder, path.name.removesuffix(end)) for end in SIDECARS if path.name.endswith(end)):
            return False  # it is cleaned with that one
        file = stack.enter_context(_with_rights(folder, path.name))
        start = os.pread(file, len(_SQLITE), 0)
        if start == _SQLITE:
            for suffix in SIDECARS:
                with suppress(FileNotFoundError):
                    _ = stack.enter_context(_with_rights(folder, f"{path.name}{suffix}"))
            return _clean_database(call, name, folder)
        identity = _identity(os.fstat(file))
        outcome = call.outcomes.get(identity)
        if outcome is None:
            pack = _packer(file, start)
            work = (
                partial(_clean_in_place, call, name, folder)
                if pack is None
                else partial(_clean_archive, call, name, pack)
            )
            outcome = _outcome(call.root, work)
            if _identity(os.stat(path.name, dir_fd=folder, follow_symlinks=False)) == identity:
                call.outcomes[identity] = outcome
        return outcome


def _packer(file: int, start: bytes) -> _Pack | None:
    """What can unpack a file that starts so; None for one that is no archive, or a tar archive.

    A zip archive has its list at the end, and can have anything in front of it, such as the program that unpacks it. So
    a tar archive with one as its last member looks like that too.
    """
    pack = next((pack for starts, pack in _PACKS if start.startswith(starts)), None)
    if pack is not None or _is_header(os.pread(file, _BLOCK, 0)):
        return pack
    with _Archive(FileIO(file, closefd=False)) as archive:
        return _pack_zip if is_zipfile(archive) else None


def _identity(info: os.stat_result) -> _FileId:
    return info.st_dev, info.st_ino


def _is_database(folder: int, name: str) -> bool:
    try:
        info = os.stat(name or ".", dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    with _with_rights(folder, name) as file:
        return os.pread(file, len(_SQLITE), 0) == _SQLITE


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
    the names in a header are clean as well. Raises when there is a copy in a text of which no letter may change, at its
    end at the latest.
    """
    reason, end = None, inf  # why no letter may change in the text of a member, and where that ends
    for start, pieces in parts:
        for is_header, group in groupby(_at_headers(pieces), lambda found: found[0]):
            some = (piece for _, piece in group)
            if is_header:
                pairs = ((header, _without_names(header, spelled)) for header in some)
            else:
                first = next(some)
                reason = reason or next((why for starts, why in _CHECKED if starts(first)), None)
                pairs = spelled.in_windows(chain([first], some))
            has_copy = False
            before = last = b""  # the end of the pieces so far, as it is and without the zeros behind a member
            for part, clean in pairs:
                since = 0  # where the reason starts to count
                # A database can have a tar archive in a row, whose headers are not those of the one around it.
                if is_header and (reason is None or start >= end):
                    reason, end = None, start + _BLOCK + _size_of_member(part)
                elif reason is None and (found := _ZIP_INSIDE(before + part)):
                    reason, since = _IN_A_SUM, max(0, found.start() - len(before))
                if reason and clean[since:] != part[since:]:
                    raise _LeftError(reason)
                yield start, part, clean
                start += len(part)
                has_copy |= clean is not part
                before = (before + part)[1 - _ZIP_INSIDE_SIZE :]
                last = (last + part.rstrip(b"\0"))[-8:]
            if has_copy and last in _LEVELDB_ENDS:
                raise _LeftError(_IN_PAGES)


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


def _size_of_member(header: bytes) -> int:
    """How long the text behind a header is; 0 when it says so in a way that nobody reads."""
    try:
        return tarfile.TarInfo.frombuf(header, "utf-8", "surrogateescape").size
    except tarfile.TarError:
        return 0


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


class _Readable(Protocol):
    def read(self, size: int, /) -> bytes: ...


@final
class _Text:
    """What is in one archive: how much was unpacked so far, and whether a copy came up in it."""

    def __init__(self, spelled: SpelledSecrets) -> None:
        self.size: int = 0
        self.has_copy: bool = False
        self._spelled = spelled

    def clean(self, packed: _Readable) -> Generator[bytes]:
        for _, part, clean in _windows([(0, self._unpacked(packed))], self._spelled):
            self.has_copy |= clean is not part
            yield clean

    def masked(self, data: bytes) -> bytes:
        """What stands beside a text, like the name of a member."""
        clean = self._spelled.masked(data)
        self.has_copy |= clean is not data
        return clean

    def _unpacked(self, packed: _Readable) -> Generator[bytes]:
        while piece := packed.read(_PIECE):
            self.size += len(piece)
            if self.size > _LONGEST_TEXT:
                raise _LeftError("its text is too long")
            yield piece


@final
class _Archive(BufferedReader):
    """An archive, of which nothing is read at once that says itself that it is very long."""

    @override
    def read(self, size: int | None = -1, /) -> bytes:
        if size is None or not 0 <= size <= _LONGEST_LIST:
            raise _LeftError("it has too many members")
        return super().read(size)


@final
class _New(BufferedWriter):
    """The new file of an archive, for which a guest can have it take a hundred times the room of the old one.

    What there is no room for is not written. An error here would come up once more in what a packer does at its end.
    """

    def __init__(self, file: int, most: int) -> None:
        super().__init__(FileIO(file, "wb", closefd=False))
        self.is_full: bool = False
        self._most = most

    @override
    def write(self, buffer: Buffer, /) -> int:
        size = memoryview(buffer).nbytes
        self.is_full |= self.tell() + size > self._most
        return size if self.is_full else super().write(buffer)


# Unpacks an archive to its end, and packs it anew without the copies when there is a file for that.
type _Pack = Callable[[BinaryIO, BinaryIO | None, _Text], None]


def _clean_archive(call: _Call, name: str, pack: _Pack) -> bool:
    """Write an archive anew when there is a copy in it. Two that are the same are the same afterwards as well."""
    spelled = call.hidden.spelled
    with open_guest_file(call.root, name) as (file, stamp), _Archive(FileIO(file, closefd=False)) as archive:
        text = _Text(spelled)
        pack(archive, None, text)
        # A copy can also be where nobody unpacks it, as in the name of a gzip file, or in a member that was removed.
        shown = (clean is not part for _, some in _pieces(file) for part, clean in spelled.in_windows(some))
        if not text.has_copy and not any(shown):
            return False
        _ = archive.seek(0)
        size = _stored(os.fstat(file))  # not its length, which can be any with a hole in it
        most = call.room + (size if stamp.nlink == 1 else 0)  # the old one goes, unless it has another name
        with reserve_headroom(call.root, size), open_guest_stage(call.root, name) as stage:
            with _New(stage.stream.fileno(), most) as new:
                pack(archive, new, _Text(spelled))
            if new.is_full:
                raise _LeftError(_NO_ROOM)
            call.room = most - os.fstat(stage.stream.fileno()).st_size
            _ = stage.publish(expected=stamp)
    return True


def _pack_gzip(archive: BinaryIO, new: BinaryIO | None, text: _Text) -> None:
    with (
        gzip.GzipFile(fileobj=archive, mode="rb") as old,
        # Without the time and the name of the file, which would be in it otherwise.
        nullcontext() if new is None else gzip.GzipFile("", "wb", fileobj=new, mtime=0) as packed,
    ):
        for part in text.clean(old):
            if packed is not None:
                _ = packed.write(part)


def _pack_zstd(archive: BinaryIO, new: BinaryIO | None, text: _Text) -> None:
    options: dict[int, int] = {zstd.CompressionParameter.checksum_flag: 1}
    with (
        zstd.ZstdFile(archive) as old,
        nullcontext() if new is None else zstd.ZstdFile(new, "wb", options=options) as packed,
    ):
        for part in text.clean(old):
            if packed is not None:
                _ = packed.write(part)


def _pack_zip(archive: BinaryIO, new: BinaryIO | None, text: _Text) -> None:
    with ZipFile(archive) as old, nullcontext() if new is None else ZipFile(new, "w") as packed:
        # The list is that of the last archive in the file. What stands before or behind that one is not in it.
        _ = archive.seek(-_ZIP_END_SIZE - len(old.comment), os.SEEK_END)
        first = min((info.header_offset for info in old.infolist()), default=old.start_dir)
        if archive.read(len(_ZIP_END)) != _ZIP_END or first:
            raise _LeftError("something is in it that is none of its members")
        comment = text.masked(old.comment)
        if packed is not None:
            packed.comment = comment
        for number, info in enumerate(old.infolist()):
            if info.compress_type not in _ZIP_METHODS:
                raise _LeftError(_UNKNOWN_METHOD)
            member = _member(number, info, text)
            with old.open(info) as body, nullcontext() if packed is None else packed.open(member, "w") as written:
                member.external_attr = info.external_attr  # `ZipFile` has put a mode there if there was none
                for part in text.clean(body):
                    if written is not None:
                        _ = written.write(part)


_PACKS: Final[tuple[tuple[bytes | tuple[bytes, ...], _Pack], ...]] = (
    (_ZIP, _pack_zip),
    (_GZIP, _pack_gzip),
    (_ZSTD, _pack_zstd),
)


@final
class _MemberName(str):
    """The name of a member as the bytes that are in the archive.

    macOS writes UTF-8 and does not say so. `ZipFile` then takes the bytes for letters of an old code page, and would
    write those as UTF-8. It asks a name for its bytes, and gets the old ones here.
    """

    __slots__ = ("is_utf_8", "raw")
    is_utf_8: bool  # as the archive says
    raw: bytes

    @override
    def encode(self, encoding: str = "utf-8", errors: str = "strict") -> bytes:
        if self.is_utf_8 and encoding == "ascii":
            # Python 3.15.2 asks for this first, and does not say UTF-8 of a name that has such a form.
            raise UnicodeEncodeError(encoding, self, 0, len(self), "the archive says that it is UTF-8")
        return self.raw


def _member(number: int, info: ZipInfo, text: _Text) -> ZipInfo:
    """What stands beside a member, for the new archive. Its sizes and its place there, `ZipFile` finds itself."""
    member = copy(info)
    # `ZipFile` warns of two members with the same name, and says that a name with other letters is UTF-8.
    name = member.filename = _MemberName(number)
    name.is_utf_8 = info.flag_bits & _NAME_IS_UTF_8 != 0
    name.raw = text.masked(info.orig_filename.encode("utf-8" if name.is_utf_8 else "cp437"))
    member.comment = text.masked(info.comment)
    member.extra = text.masked(b"".join(_fields_but_sizes(info.extra)))
    member.file_size = 0
    return member


def _fields_but_sizes(extra: bytes) -> Generator[bytes]:
    """The extra fields of a member but the one with its sizes in the old archive, for one of more than 4 GiB."""
    start = 0
    while start < len(extra):
        end = start + 4 + int.from_bytes(extra[start + 2 : start + 4], "little")
        if extra[start : start + 2] != b"\1\0":
            yield extra[start:end]
        start = end


def _clean_database(call: _Call, name: str, folder: int) -> bool:
    """Replace the copies in a database of the user, which must not lose a row, and is never written by hand."""
    root, hidden = call.root, call.hidden
    if _is_half_done(root, name):
        _separate_files(call, name)
        try:
            _ = _in_database(root, name, _read_schema)
        except sqlite3.OperationalError as error:
            if _code(error) != sqlite3.SQLITE_CANTOPEN:
                raise
            # A journal that names another file costs the first attempt, and is gone then (see `guest_sqlite`).
            _ = _in_database(root, name, _read_schema)
    if not _has_copy(root, name, hidden):
        return False
    _separate_files(call, name)
    before = _size_of_database(root, name)
    try:
        changed = _in_database(root, name, partial(_replace_in_rows, hidden=hidden, room=call.room))
        if _has_copy(root, name, hidden):
            # In a row that was deleted, or in an old version of one.
            changed = _in_database(root, name, _write_all_over)
            if _has_copy(root, name, hidden):
                raise _LeftError("a copy is left that SQLite does not find")
    finally:
        call.room -= _size_of_database(root, name) - before
    if changed:
        with open_guest_file(root, name) as (file, _):
            os.fsync(file)
        os.fsync(folder)  # which has lost the files beside it
    return changed


def _size_of_database(root: Path, name: str) -> int:
    with open_guest_database(root, name) as database:
        return stored_bytes(database)


def _separate_files(call: _Call, name: str) -> None:
    for suffix in ("", *SIDECARS):
        with suppress(FileNotFoundError):
            _separate(call, f"{name}{suffix}")


def _is_half_done(root: Path, name: str) -> bool:
    """Whether SQLite has a change to take back before anybody reads the database, as after a guest was killed."""
    with suppress(FileNotFoundError), open_guest_file(root, f"{name}-journal") as (file, _):
        return os.pread(file, 1, 0) not in {b"", b"\0"}
    return False


def _read_schema(db: sqlite3.Connection, _database: GuestDatabase) -> bool:
    return db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is not None


def _has_copy(root: Path, name: str, hidden: SecretCopies) -> bool:
    """Whether something has to go from a database.

    Its bytes show a copy in a deleted row, and SQLite one that goes on in another page.
    """
    return is_in_files(root, name, hidden.spelled.shown) or _is_in_rows(root, name, hidden)


def _is_in_rows(root: Path, name: str, hidden: SecretCopies) -> bool:
    """Look at every row, and leave no trace of it. An index of the engine that a lost process left has to go as well.

    A connection that may not write cannot open a database in WAL mode that has no ``-wal``, and writes to its ``-shm``
    otherwise. One that may needs neither.
    """
    with _connected(root, name) as (db, database):
        _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        _ = db.execute("PRAGMA query_only=ON").fetchall()
        end = monotonic() + seconds_for(2 * stored_bytes(database))
        db.set_progress_handler(lambda: monotonic() >= end, 1000)
        return has_copies(db, hidden) or bool(_keepers(db))


@contextmanager
def _connected(root: Path, name: str) -> Generator[tuple[sqlite3.Connection, GuestDatabase]]:
    """A connection that takes the empty ``-wal`` away which SQLite can leave beside a database that had none."""
    with open_guest_database(root, name) as database:
        had_one = _has_an_empty_log(database)
        try:
            with database.connect(writable=True, timeout=5, tables=None) as db:
                yield db, database
        finally:
            if not had_one and _has_an_empty_log(database):
                os.unlink(f"{database.path.name}-wal", dir_fd=database.folder)


def _has_an_empty_log(database: GuestDatabase) -> bool:
    log = database.stat("-wal")
    return log is not None and not log.st_size


def _in_database(root: Path, name: str, work: Callable[[sqlite3.Connection, GuestDatabase], bool]) -> bool:
    with (
        _connected(root, name) as (db, database),
        # For its journal, and for all of it once more in a `VACUUM`. `give_time` stops both when the disk runs short,
        # which is no fault of the database.
        reserve_headroom(root, stored_bytes(database)),
    ):
        take_over(db)
        _ = db.execute("PRAGMA secure_delete=ON").fetchall()
        give_time(db, database)
        return work(db, database)


def _replace_in_rows(db: sqlite3.Connection, database: GuestDatabase, hidden: SecretCopies, room: int) -> bool:
    # A database in which nothing is replaced keeps the ``-wal`` beside it, which SQLite would write into it at the end.
    _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    if has_damaged_pages(db):
        raise sqlite3.DatabaseError("the pages are damaged")
    _limit_size(db, stored_bytes(database) + room)
    give_time(db, database)
    with db:
        _require_words_of_texts(db)
        before, done = _counts(db), db.total_changes
        # Two rows that are the same without their secrets become one where the table allows only one.
        if any(replace_copies(db, hidden)) or _counts(db) != before:
            raise _LeftError(_A_LOSS)
        changed = db.total_changes > done
        if changed:
            _renew_old_indexes(db)
    _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, not changed)
    return changed


def _limit_size(db: sqlite3.Connection, most: int) -> None:
    """Have a change fail that makes the database longer than ``most``, as a packed text in a row can when it is packed anew.

    Raises when it is longer already, as with pages that are not on the disk, since a change can write to those.
    """
    size = _number(db, "PRAGMA main.page_size")
    if _number(db, "PRAGMA main.page_count") * size > most:
        raise _LeftError(_NO_ROOM)
    _ = db.execute(f"PRAGMA main.max_page_count={most // size}").fetchall()


def _number(db: sqlite3.Connection, statement: str) -> int:
    """What SQLite says itself. Of the functions with these names, a table of the guest can take the place."""
    ((number,),) = _numbers.validate_python(db.execute(statement).fetchall())
    return number


def _counts(db: sqlite3.Connection) -> list[object]:
    """How many rows each table has, but for those in which SQLite keeps the words of a search index."""
    tables, virtual, _ = split_schema(entry for _, entry in schema_entries(db))
    words = {fold(part) for index in FullTextIndex.among(virtual) for part in index.parts}
    return [
        db.execute(quoted_sql(t"SELECT count(*) FROM main.{name} NOT INDEXED")).fetchone()
        for name, _ in tables
        if fold(name) not in words
    ]


def _require_words_of_texts(db: sqlite3.Connection) -> None:
    """Raise when an index of words does not fit the texts that it is of.

    A program can put words of its own into one, such as those that it finds in a text without blanks. SQLite makes it
    anew from the texts after a change, and it would find nothing by them any more.
    """
    tables, virtual, _ = split_schema(entry for _, entry in schema_entries(db))
    for index in FullTextIndex.among(virtual):
        check = quoted_sql(t"INSERT INTO main.{index.name}({index.name}, rank) VALUES ('integrity-check', 1)")
        try:
            _ = db.execute(check)
        except UNREADABLE as error:
            raise_what_may_pass(error)
            raise _LeftError(_A_LOSS) from error
    for name in _old_indexes(tables, virtual):
        _ = db.execute(quoted_sql(t"INSERT INTO main.{name}({name}) VALUES ('integrity-check')"))


def _old_indexes(tables: Entries, virtual: Entries) -> list[str]:
    """The indexes of words that are older than FTS5."""
    names = {fold(name) for name, _ in tables}
    return [name for name, _ in virtual if fold(f"{name}_segdir") in names]  # where FTS3 and FTS4 keep the words


def _renew_old_indexes(db: sqlite3.Connection) -> None:
    """Make every index of words anew that is older than FTS5, which `replace_copies` does not do.

    Raises when one cannot be, as without the texts that it was made from.
    """
    tables, virtual, _ = split_schema(entry for _, entry in schema_entries(db))
    for name in _old_indexes(tables, virtual):
        _ = db.execute(quoted_sql(t"INSERT INTO main.{name}({name}) VALUES ('rebuild')"))


def _tables_without_an_index(db: sqlite3.Connection) -> Generator[str]:
    """Those that keep their rows by number, which SQLite is free to change. A virtual table has a column for it."""
    for _, name, kind, *_ in _tables.validate_python(db.execute("PRAGMA main.table_list").fetchall()):
        if kind != "table" or fold(name).startswith("sqlite_"):
            continue
        if not db.execute(quoted_sql(t"PRAGMA main.index_list({name})")).fetchall():
            yield name


def _keepers(db: sqlite3.Connection) -> list[str]:
    """The indexes that `_write_all_over` makes. One is there before it only when a process was lost in it."""
    return [name for _, (kind, name, *_) in schema_entries(db) if kind == "index" and fold(name).startswith(_KEEPER)]


def _drop_keepers(db: sqlite3.Connection) -> None:
    """Drop them in a transaction that goes on, so that a process that is lost in it leaves what was there before."""
    _ = db.execute("BEGIN")
    for keeper in _keepers(db):
        _ = db.execute(quoted_sql(t"DROP INDEX main.{keeper}"))


def _write_all_over(db: sqlite3.Connection, _database: GuestDatabase) -> bool:
    """Take away what is left of old rows.

    SQLite gives new numbers to the rows of a table without an index when it has none for them in a column, and a
    search index, or the program of the guest, finds a text by its number. An index without a row is enough for it to
    keep them.
    """
    with db:
        _drop_keepers(db)
        for number, table in enumerate(_tables_without_an_index(db)):
            keeper = f"{_KEEPER}{number}"
            _ = db.execute(quoted_sql(t"CREATE INDEX main.{keeper} ON {table}((0)) WHERE 0"))
    try:
        _ = db.execute("VACUUM")
    finally:
        db.set_progress_handler(None, 0)  # also when the time is up
        with db:
            _drop_keepers(db)
    return True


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
    """What each file behind these names takes on the disk, with those of a database, and how many other names it has."""
    found: dict[_FileId, tuple[int, int]] = {}
    for _, folder, some in _by_folder(root, files):
        for name in {f"{PurePosixPath(file.name).name}{suffix}" for file in some for suffix in ("", *SIDECARS)}:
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
