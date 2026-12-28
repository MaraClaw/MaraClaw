"""Open an agent's SQLite databases without ever following a link the guest put on the way.

SQLite opens a database by name and resolves the links in that name itself, even in the name of an open descriptor in
``/proc/self/fd``. A folder the guest swaps for a link after the engine has checked it then leads to another agent's
database. A link at the database itself does so too while the engine has that other database open, because SQLite shares
one descriptor between the connections to one file.

On Linux the engine therefore opens guest databases through a copy of SQLite's own file layer that takes a name as it
is: the entry of the open folder in ``/proc/self/fd``, and the database in it. SQLite opens that last part, and the
files beside it, without following a link, and no file that only a journal names. A reader works on a copy of the memory
that SQLite shares with the guest, which could otherwise end the engine's process by cutting the file behind it short.

Elsewhere, and with a Python whose SQLite hides its file layer (the one uv installs), the database is opened by its path
and refused when the path no longer leads to the open folder. A guest that swaps the folder back in time is missed
there, and so is one that cuts that file short, so production runs on the Python image of the ``Dockerfile``.
"""

import _sqlite3
import ctypes
import mmap
import os
import sqlite3
import stat
import struct
import threading
from collections.abc import Callable, Collection, Generator
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass
from functools import cached_property
from itertools import batched
from math import inf
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Final, final, override
from weakref import WeakSet

from pydantic import TypeAdapter

from app.core.json_types import object_call
from app.core.logging import logger
from app.services.storage_runtime.channel_files import _enter_parent, _relative

if TYPE_CHECKING:
    from sqlite3 import _Parameters

SIDECARS: Final = ("-wal", "-shm", "-journal")
_JOURNAL: Final = b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"  # how one starts
_PAGES, _PAGE_SIZE = slice(16, 20), slice(24, 28)  # where it says how many the database had, and how large these are
_LARGEST_PAGE: Final = 64 * 1024
_LONGEST: Final = 1024**4  # bytes of a database, a hundred times as many as a guest may have on its disk
_LOG: Final = (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83")  # how a ``-wal`` starts
_LOG_VERSION: Final = slice(4, 8)
_ONLY_VERSION: Final = 3_007_000
_HEADER_BYTES: Final = 32  # of a ``-wal``, and enough of a journal
_ANSWER_SECONDS: Final = 30.0  # for all that is asked of one connection; an answer takes milliseconds
# SQLite writes out the views and generated columns in a statement while it prepares it, before it looks at a time limit.
# The guest's can each hold the one before twice, which took all memory there is and ended the engine. This limit is for
# all of SQLite in the process, and can be lowered but not raised again.
_MEMORY: Final = 512 * 1024**2
# In a process that can be lost, and copies whole rows. OpenClaw has some of 256 MB: SQLite holds one twice while it
# writes it, and has read the next one by then.
_MEMORY_OF_A_CHILD: Final = 832 * 1024**2
# What the guest's schema can still ask for once no function runs in it, so that no step of a statement takes long. The
# databases of OpenClaw 2026.12.21 need 4,666 characters for one table and 84 steps for one statement.
_LIMITS: Final = {
    # of one entry in the schema. SQLite calls itself for each level of an expression, which takes up to 431 bytes of the
    # thread's 8 MB of stack a character. Its own limit on the depth is no help, as it counts anew from each COLLATE.
    sqlite3.SQLITE_LIMIT_SQL_LENGTH: 12 * 1024,
    sqlite3.SQLITE_LIMIT_LENGTH: 4 * 1024**2,  # of a value, and a write takes a whole row as one
    sqlite3.SQLITE_LIMIT_VDBE_OP: 500,
}
_STEPS: Final = 10  # between two looks at a time limit; one can take seconds, where a row's pages lead round in a ring
_OF_THE_ENGINE: Final = frozenset({"coalesce", "octet_length", "typeof"})  # the functions in its own statements
_OF_SQLITE: Final = frozenset({"sqlite_master", "json_each"})  # what these read besides the tables of the guest
_counted: Final = TypeAdapter(list[tuple[str, int]])
_OPEN_FOLDERS: Final = Path("/proc/self/fd")
_LAYER_NAME: Final = "maraclaw-guest"
_CANNOT_OPEN: Final = 14  # SQLITE_CANTOPEN
_READ_ONLY: Final = 8  # SQLITE_READONLY
_NOBODY_KEEPS_AN_INDEX: Final = 1288  # SQLITE_READONLY_CANTINIT
_NO_INDEX: Final = 5386  # SQLITE_IOERR_SHMMAP
_PART_BYTES: Final = 32 * 1024  # WALINDEX_PGSZ
_MAX_PARTS: Final = 1024  # one lists 4,096 pages of the ``-wal``, so 16 GB of them; OpenClaw's holds 64 MB
_HEAD_BYTES: Final = 48  # WalIndexHdr, which says what the last commit was; an index starts with two of them
_MARKS: Final = slice(2 * _HEAD_BYTES, 2 * _HEAD_BYTES + 40)  # WalCkptInfo, which says what readers can start from
_CLOSE_ON_EXEC: Final = 1  # MFD_CLOEXEC
_FOR_READING: Final = 0x1  # SQLITE_OPEN_READONLY
_A_DATABASE: Final = 0x100  # SQLITE_OPEN_MAIN_DB
_NAMED_BY_A_JOURNAL: Final = 0x4000  # SQLITE_OPEN_SUPER_JOURNAL

type _OpenFileCall = Callable[[int | None, int | None, int, int, int | None], int]
type _ShareMemoryCall = Callable[[int, int, int, int, int], int]
_Address = ctypes.c_void_p
_OpenFile = ctypes.CFUNCTYPE(ctypes.c_int, _Address, _Address, _Address, ctypes.c_int, _Address)
_FullPathname = ctypes.CFUNCTYPE(ctypes.c_int, _Address, _Address, ctypes.c_int, _Address)
_Sleep = ctypes.CFUNCTYPE(ctypes.c_int, _Address, ctypes.c_int)
_ShareMemory = ctypes.CFUNCTYPE(ctypes.c_int, _Address, ctypes.c_int, ctypes.c_int, ctypes.c_int, _Address)
_Barrier = ctypes.CFUNCTYPE(None, _Address)
_LeaveMemory = ctypes.CFUNCTYPE(ctypes.c_int, _Address, ctypes.c_int)
_SetSystemCall = ctypes.CFUNCTYPE(ctypes.c_int, _Address, ctypes.c_char_p, _Address)
_FindLayer = ctypes.CFUNCTYPE(_Address, ctypes.c_char_p)
_RegisterLayer = ctypes.CFUNCTYPE(ctypes.c_int, _Address, ctypes.c_int)
_Open = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_int, use_errno=True)
_Pwrite = ctypes.PYFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, _Address, ctypes.c_size_t, ctypes.c_int64)
_system: Final = ctypes.CDLL(None, use_errno=True)
_pwrite: Final = _Pwrite(("pwrite", _system))


@final
class _FileLayer(ctypes.Structure):
    """``sqlite3_vfs``, version 3 (https://sqlite.org/c3ref/vfs.html)."""

    version: int
    next_layer: int | None
    name: bytes
    open_file: _OpenFileCall
    full_pathname: object
    sleep: Callable[[int | None, int], int]
    set_system_call: Callable[[int, bytes, object], int]

    _fields_ = (
        ("version", ctypes.c_int),
        ("file_size", ctypes.c_int),
        ("max_name", ctypes.c_int),
        ("next_layer", _Address),
        ("name", ctypes.c_char_p),
        ("app_data", _Address),
        ("open_file", _OpenFile),
        ("delete", _Address),
        ("access", _Address),
        ("full_pathname", _FullPathname),
        ("from_dl_open_to_randomness", _Address * 5),
        ("sleep", _Sleep),
        ("from_current_time_to_current_time_int64", _Address * 3),
        ("set_system_call", _SetSystemCall),
        ("get_system_call", _Address),
        ("next_system_call", _Address),
    )


@final
class _FileMethods(ctypes.Structure):
    """``sqlite3_io_methods``, version 3 (https://sqlite.org/c3ref/io_methods.html)."""

    share_memory: _ShareMemoryCall
    barrier: Callable[[int], None]
    leave_memory: Callable[[int, int], int]

    _fields_ = (
        ("version", ctypes.c_int),
        ("from_close_to_device_characteristics", _Address * 12),
        ("share_memory", _ShareMemory),
        ("lock_memory", _Address),
        ("barrier", _Barrier),
        ("leave_memory", _LeaveMemory),
        ("fetch_and_unfetch", _Address * 2),
    )


@_FullPathname
def _name_as_it_is(_layer: int, name: int, size: int, answer: int) -> int:
    """SQLite's ``xFullPathname``, which resolves links in its own version."""
    text = ctypes.string_at(name)
    if len(text) >= size:
        return _CANNOT_OPEN
    _ = ctypes.memmove(answer, text + b"\0", len(text) + 1)
    return 0


def _is_a_whole_head(head: bytes) -> bool:
    """Whether a writer has set it up and is done with it: SQLite's checksum at its end fits the rest of it."""
    words: tuple[int, ...] = struct.unpack(f"={_HEAD_BYTES // 4}I", head)
    first = second = 0
    for one, other in batched(words[:-2], 2, strict=True):
        first = (first + one + second) & 0xFFFFFFFF
        second = (second + other + first) & 0xFFFFFFFF
    return any(words) and words[-2:] == (first, second)


class _IndexCopy:
    """The engine's own copy of the ``-shm``, the index of a ``-wal`` that SQLite keeps in memory shared by its users.

    Touching a page of that memory after the guest has cut it off the file ends the process with SIGBUS. The kernel
    copies here instead, for which such a page is an ordinary error.
    """

    def __init__(self) -> None:
        file = object_call(_system.memfd_create, b"maraclaw-guest-index", _CLOSE_ON_EXEC)
        if not isinstance(file, int) or file < 0:
            raise OSError(ctypes.get_errno(), "No memory file for an index")
        self._file: int = file
        try:
            os.ftruncate(self._file, (_MAX_PARTS + 1) * _PART_BYTES)
            self._memory: mmap.mmap = mmap.mmap(self._file, (_MAX_PARTS + 1) * _PART_BYTES)
        except OSError:
            os.close(self._file)
            raise
        self._shared: dict[int, int] = {}
        self._marks: bytes = b""  # as they were with the head

    def add(self, part: int, shared: int) -> int:
        """Copy the part at the address ``shared``, and answer the address of the copy."""
        self._shared[part] = shared
        if part:  # wanted in the middle of a read, whose lock keeps what it needs of this part as it is
            self._copy(shared, part * _PART_BYTES, _PART_BYTES)
        else:
            self._copy_start()
            self._marks = self._memory[_MARKS]
        return ctypes.addressof(ctypes.c_char.from_buffer(self._memory, part * _PART_BYTES))

    def refresh(self) -> None:
        """Copy it anew. For SQLite at its start, what it goes by next is as it was with the head it has read.

        That is the second head, and after a commit the marks as well: with those of a later commit it finds none to
        start from, and fails. It reads the rest only when it has its lock and finds the head unchanged here, so the
        rest is copied only then, and after a copy that failed. No later commit changes what SQLite needs of it.
        """
        if not self._shared:
            return
        head, marks = self._memory[:_HEAD_BYTES], self._marks
        try:
            self._copy_start()
            now = self._memory[:_HEAD_BYTES]
            if any(now) and (now == head or not any(head)):
                self._copy_rest()
        except OSError:
            self._memory[:_HEAD_BYTES] = bytes(_HEAD_BYTES)
        self._marks = self._memory[_MARKS]
        if self._memory[:_HEAD_BYTES] != head:
            self._memory[_MARKS] = marks
        self._memory[_HEAD_BYTES : 2 * _HEAD_BYTES] = head

    def close(self) -> None:
        self._shared.clear()
        os.close(self._file)

    def _copy_start(self) -> None:
        """Copy the head with the marks, once more if a commit came in between: the two belong together.

        Without a whole head it is an index that somebody has yet to set up, and SQLite waits for whoever is at it.
        """
        start, again = self._shared[0], _MAX_PARTS * _PART_BYTES
        for _attempt in range(10):
            self._copy(start, 0, _MARKS.stop)
            self._copy(start, again, _HEAD_BYTES)
            head = self._memory[:_HEAD_BYTES]
            if _is_a_whole_head(head) and head == self._memory[again : again + _HEAD_BYTES]:
                return
        if not _is_a_whole_head(self._memory[:_HEAD_BYTES]):
            self._memory[:_HEAD_BYTES] = bytes(_HEAD_BYTES)

    def _copy_rest(self) -> None:
        for part, shared in self._shared.items():
            skip = 0 if part else _MARKS.stop
            self._copy(shared + skip, part * _PART_BYTES + skip, _PART_BYTES - skip)

    def _copy(self, address: int, to: int, size: int) -> None:
        # Writers go on meanwhile, so this keeps the GIL: a busy thread could hold up every copy, until none is current.
        if object_call(_pwrite, self._file, address, size, to) != size:
            raise OSError("The guest cut its index short")


class _Thread(threading.local):
    """What the calls SQLite makes in one thread leave for each other."""

    refused: int = 0  # how often it wanted the file a journal names
    index: _IndexCopy | None = None  # the one it looked at last


_thread: Final = _Thread()


def _methods_with_a_copied_index(own: _FileMethods) -> _FileMethods:
    """SQLite's methods for an open file, but reading a copy of the ``-shm`` that is as fresh as SQLite asks for.

    SQLite reads that memory like any other process that may not write it. To start, it reads the first head, calls
    ``barrier`` and reads the second, which differs while a writer is at work. A new copy would differ after any commit
    in between, so its second head is the one SQLite has just read. SQLite then takes its lock, calls ``barrier`` and
    starts anew if the first head has changed, so that is where a commit in between shows.

    The locks are SQLite's own code, and have to be: it also unlocks when an exception on its way up drops a cursor.
    No Python can run then. The exception would be lost, and the next one would end the process.

    While nobody has set the ``-shm`` up, SQLite makes an index of its own.
    """
    copies: dict[int, _IndexCopy] = {}

    def share_memory(file: int, part: int, size: int, extend: int, answer: int) -> int:
        address = _Address.from_address(answer)
        address.value = None
        if size != _PART_BYTES or part >= _MAX_PARTS:
            return _NO_INDEX
        failed = own.share_memory(file, part, size, extend, answer)
        shared, address.value = address.value, None
        if failed & 0xFF not in {0, _READ_ONLY}:
            return failed
        if shared is None:
            return _NO_INDEX if part else _NOBODY_KEEPS_AN_INDEX
        try:
            if file not in copies:
                copies[file] = _IndexCopy()
            address.value = copies[file].add(part, shared)
        except OSError:
            return _NO_INDEX
        return _READ_ONLY

    def barrier(file: int) -> None:
        own.barrier(file)
        if file in copies:
            _thread.index = copies[file]
            copies[file].refresh()

    def leave_memory(file: int, delete: int) -> int:
        index = copies.pop(file, None)
        if index is not None:
            if _thread.index is index:
                _thread.index = None
            index.close()
        return own.leave_memory(file, delete)

    methods = _FileMethods.from_buffer_copy(own)
    methods.share_memory, methods.barrier = _ShareMemory(share_memory), _Barrier(barrier)
    methods.leave_memory = _LeaveMemory(leave_memory)
    return methods


def _sleep_and_look_again(sleep: Callable[[int | None, int], int]) -> Callable[[int | None, int], int]:
    """SQLite's ``xSleep``, which it calls between two tries to read an index that a guest keeps changing.

    It compares what it finds next with what it had before. A copy from before the sleep would lose every time to a
    guest that writes more often than SQLite sleeps.
    """

    def slept(layer: int | None, microseconds: int) -> int:
        answer = sleep(layer, microseconds)
        if _thread.index is not None:
            _thread.index.refresh()
        return answer

    return slept


def _open_for_a_guest(open_file: _OpenFileCall) -> _OpenFileCall:
    """SQLite's ``xOpen`` with two answers to what the guest writes itself.

    A journal of a transaction over several databases names a file. Once SQLite has rolled the journal back it opens
    that file and deletes it: another agent's database, say. Refused, it leaves the file alone. That attempt fails, and
    `GuestDatabase._without_a_refused_journal` clears the way for the next.

    A database opened for reading is one a running guest may be using, so it gets `_methods_with_a_copied_index`. A
    writer has the database to itself and shares no memory.
    """
    methods: dict[int, _FileMethods] = {}  # SQLite has one table per way of locking, and keeps ours in open files

    def opened(layer: int | None, name: int | None, file: int, flags: int, answer: int | None) -> int:
        table = _Address.from_address(file)
        if flags & _NAMED_BY_A_JOURNAL:
            _thread.refused += 1
            table.value = None  # SQLite has nothing to close
            return _CANNOT_OPEN
        failed = open_file(layer, name, file, flags, answer)
        address = table.value
        if failed or address is None or flags & (_A_DATABASE | _FOR_READING) != _A_DATABASE | _FOR_READING:
            return failed
        if address not in methods:
            ours = _methods_with_a_copied_index(_FileMethods.from_address(address))
            _ = methods.setdefault(address, ours)  # another thread's may be in use already
        table.value = ctypes.addressof(methods[address])
        return failed

    return opened


@_Open
def _open_without_waiting(name: bytes, flags: int, mode: int) -> int:
    """``open``, which at a pipe waits until somebody writes to it. ``O_NONBLOCK`` means nothing to a regular file."""
    descriptor = object_call(_system.open, name, flags | os.O_NONBLOCK, mode)
    return descriptor if isinstance(descriptor, int) else -1


def _install_layer() -> _FileLayer | None:
    """Register the file layer with SQLite; None where SQLite does not take one. The caller keeps what it answers."""
    if not _OPEN_FOLDERS.is_dir():
        return None
    try:
        library = ctypes.CDLL(getattr(_sqlite3, "__file__", None))
        address = object_call(_FindLayer(("sqlite3_vfs_find", library)), None)
        register = _RegisterLayer(("sqlite3_vfs_register", library))
        lstat = ctypes.cast(_system.lstat, _Address)
        opened = ctypes.cast(_open_without_waiting, _Address)
        if not isinstance(address, int):
            raise OSError("SQLite has no file layer")
        own = _FileLayer.from_address(address)
        layer = _FileLayer.from_buffer_copy(own)
        layer.next_layer, layer.name = None, _LAYER_NAME.encode()
        layer.open_file, layer.full_pathname = _OpenFile(_open_for_a_guest(own.open_file)), _name_as_it_is
        layer.sleep = _Sleep(_sleep_and_look_again(own.sleep))
        # These two hold for every database of the process, and change nothing for one that no guest can touch. SQLite
        # looks a name up among the files it has open, and followed a link there; and it waited at a pipe the guest had
        # put in place of its database, with a thread that then helps no other agent.
        if own.version < 3 or any(
            own.set_system_call(address, name, call) for name, call in ((b"stat", lstat), (b"open", opened))
        ):
            raise OSError("SQLite refused a system call")
        if object_call(register, ctypes.addressof(layer), 0) != 0:
            raise OSError("SQLite refused the file layer")
    except (AttributeError, OSError) as error:
        logger.warning("[GuestSQLite] guest databases are opened by path, SQLite takes no file layer: {}", error)
        return None
    return layer


_layer: Final = _install_layer()


def _functions() -> frozenset[tuple[str, int]]:
    """Every SQL function of this SQLite but the engine's own, by its name and number of arguments (-1 for any)."""
    with closing(sqlite3.connect(":memory:")) as db:
        found = _counted.validate_python(db.execute("SELECT name, narg FROM pragma_function_list").fetchall())
    return frozenset((name, max(count, -1)) for name, count in found if name not in _OF_THE_ENGINE)


_FUNCTIONS: Final = _functions()


def _refuse(*_values: object) -> None:
    raise ValueError("A guest's schema calls a function")


@final
class _Connection(sqlite3.Connection):
    """A connection that closes what `execute` answered before it closes itself.

    SQLite would wait for a cursor with rows left, also for one that a kept exception holds, and until then keep the
    lock and the index. It would close them when that cursor goes, where no Python may be able to run
    (`_methods_with_a_copied_index`). So a read uses `execute`, and not a cursor of its own.
    """

    end: float = inf  # of all answers (`monotonic`), whatever the limit that a caller sets for the next one
    one_state: bool = False  # whether all answers come from the state that it saw first

    @override
    def set_progress_handler(self, progress_handler: Callable[[], int | None] | None, /, n: int) -> None:
        end = self.end
        if end == inf:
            super().set_progress_handler(progress_handler, n)
            return
        super().set_progress_handler(
            lambda: monotonic() >= end or (progress_handler is not None and progress_handler()), min(n, _STEPS)
        )

    @cached_property
    def _cursors(self) -> WeakSet[sqlite3.Cursor]:
        return WeakSet()

    @override
    def execute(self, sql: str, parameters: _Parameters = (), /) -> sqlite3.Cursor:
        if self.one_state and not self.in_transaction:
            raise sqlite3.OperationalError("An error ended the state that this reader saw")
        cursor = super().execute(sql, parameters)
        self._cursors.add(cursor)
        return cursor

    @override
    def close(self) -> None:
        left = tuple(self._cursors)
        self._cursors.clear()
        for cursor in left:
            cursor.close()
        super().close()


def distrust_schema(db: sqlite3.Connection, *, in_a_child: bool = False) -> None:
    """Have the schema of a guest's database neither take the engine's memory nor reach out of the database.

    ``trusted_schema=OFF`` keeps SQL functions that the guest's own schema (views, triggers, generated columns, CHECK
    constraints) calls from running unless SQLite marks them safe. Views are off altogether, also one with the name of a
    table: SQLite writes out all the views in a view before it runs a statement, which no limit ends.

    What is left can still run for days, or end the process: see `GuestDatabase.connect`. ``in_a_child`` lets it take
    more memory, and only counts when nothing in the process has set the limit before.
    """
    _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW, False)
    _ = db.execute(f"PRAGMA hard_heap_limit={_MEMORY_OF_A_CHILD if in_a_child else _MEMORY}").fetchall()
    _ = db.execute("PRAGMA trusted_schema=OFF")


def _run_nothing_of_the_guest(db: sqlite3.Connection, tables: Collection[str]) -> None:
    """Have every statement end soon, whatever the guest put in its schema. SQLite must not have read any of it yet.

    SQLite looks at a time limit between the steps of a statement, and the guest's schema can add steps of any length: in
    a generated column, an index or a check, and also in a table that SQLite reads by itself as it opens the database.
    So every function in there fails, no trigger or check runs, and `_LIMITS` bounds what operators can do.

    Only ``tables`` can be read. The code behind a virtual table looks at no limit either, but it reads the tables in
    which the guest filled it before it does anything else.
    """
    for name, count in _FUNCTIONS:
        db.create_function(name, count, _refuse, deterministic=True)
    # An honest index calls IFNULL(), and SQLite knows of no function from Python that it is safe.
    _ = db.execute("PRAGMA trusted_schema=ON")
    for limit, most in _LIMITS.items():
        _ = db.setlimit(limit, most)
    _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
    _ = db.execute("PRAGMA ignore_check_constraints=ON")
    known = _OF_SQLITE.union(tables)

    def allow(action: int, table: str | None, _column: str | None, _database: str | None, _by: str | None) -> int:
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table not in known else sqlite3.SQLITE_OK

    db.set_authorizer(allow)


def _require_tables(db: sqlite3.Connection, tables: Collection[str]) -> None:
    """Fail when one of ``tables`` is a view or a virtual table, which none of OpenClaw's is.

    For a statement that names a view, SQLite goes down through all the views under it before it finds that they are off
    (`distrust_schema`). It calls itself for each, so enough of them end the process, and it has no limit for that. The
    code behind a virtual table reads tables of its own, and those can be such views.

    This asks for the schema that SQLite holds. What the file says can change at any time while its guest is running.
    """
    for table in tables:
        try:
            db.blobopen(table, "", 0, readonly=True).close()
        except sqlite3.OperationalError as error:  # which comes for a table too, as it has no such column
            if str(error).startswith(("cannot open view", "cannot open virtual table")):
                raise


def _is_endless(journal: bytes) -> bool:
    """Whether a journal that starts so says that the database was longer than any of a guest is.

    SQLite gives the database that length before it takes the change back. Linux makes no file of more than some
    terabytes, so that fails.
    """
    page_size = int.from_bytes(journal[_PAGE_SIZE]) or _LARGEST_PAGE  # a SQLite of 2008 did not write it
    return journal.startswith(_JOURNAL) and int.from_bytes(journal[_PAGES]) * page_size > _LONGEST


def _is_of_another_version(log: bytes) -> bool:
    """Whether a ``-wal`` that starts so is one that no SQLite reads, nor opens the database beside it.

    A file that is shorter, or that starts otherwise, SQLite does not take for a ``-wal``.
    """
    return len(log) == _HEADER_BYTES and log.startswith(_LOG) and int.from_bytes(log[_LOG_VERSION]) != _ONLY_VERSION


@dataclass(frozen=True, slots=True)
class GuestDatabase:
    """A database in an open folder of a guest; valid only inside `open_guest_database`."""

    path: Path
    folder: int

    def stat(self, suffix: str = "") -> os.stat_result | None:
        """What sits at the database, or at its sidecar ``suffix``; None when nothing does, `OSError` for no file.

        It is only looked at: closing any descriptor of a database drops the locks SQLite holds on it in this process.
        """
        name = f"{self.path.name}{suffix}"
        try:
            info = os.stat(name, dir_fd=self.folder, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode):
            raise OSError(f"Refusing a symlinked guest database: {name}")
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"Refusing a guest database that is not a file: {name}")
        return info

    @contextmanager
    def connect(
        self, *, writable: bool = False, timeout: float = 1, tables: Collection[str] | None = ()
    ) -> Generator[sqlite3.Connection]:
        """A connection to the database, which must exist; without ``writable`` it refuses every write.

        ``tables`` are those the caller reads, or writes to. A reader sees one state of them, that of the moment it
        connects, and gets no more answers after an error that ends it, like a failed read. Nothing of the guest's schema
        runs (`_run_nothing_of_the_guest`): a statement that needs a function of it fails, and an engine statement can use
        the functions in `_OF_THE_ENGINE` only. ``None`` lifts all this, for a process that can be lost and is killed when
        it takes too long.

        A writer waits until nobody else has the database open and then keeps everybody out, so it is for a guest that
        is stopped.

        After `_ANSWER_SECONDS` SQLite gives up with ``SQLITE_INTERRUPT``, once the step it is in ends. The guest can write
        a small file whose pages lead to each other so often that no search of a table in it ends, and the thread would
        never come back. A caller sets its own progress handler for less time, or, without ``tables``, for more. For the
        rest see `distrust_schema`. A statement that gets no more memory fails with `sqlite3.DatabaseError`, like any
        other the guest's schema makes unreadable. The memory is that of the whole process, so another guest's database
        may have taken it.
        """
        self._require_files_of_their_own(writable=writable)
        if writable:
            self._remove_what_stops_every_writer()
        path = self.path if _layer is None else _OPEN_FOLDERS / str(self.folder) / self.path.name
        layer = "" if _layer is None else f"&vfs={_LAYER_NAME}"
        uri = f"{path.as_uri()}?mode={'rw' if writable else 'ro'}{layer}"
        try:
            with (
                self._without_a_refused_journal(),
                closing(sqlite3.connect(uri, uri=True, timeout=timeout, factory=_Connection)) as db,
            ):
                if _layer is None:
                    self._require_same_folder()
                distrust_schema(db, in_a_child=tables is None)
                # A writer keeps the database to itself, which takes no ``-shm``. SQLite deletes that file by the name
                # the first connection of the process gave it. A reader's names a descriptor, which may since have been
                # closed and lead to another agent's folder.
                # Its answer is read, because SQLite runs no VACUUM while a statement still has a row to give.
                _ = db.execute("PRAGMA locking_mode=EXCLUSIVE" if writable else "PRAGMA query_only=ON").fetchall()
                end = monotonic() + _ANSWER_SECONDS
                if tables is None:
                    db.set_progress_handler(lambda: monotonic() >= end, 1000)
                else:
                    db.end = end
                    db.set_progress_handler(None, _STEPS)
                    _run_nothing_of_the_guest(db, tables)
                    if not writable:
                        _ = db.execute("BEGIN")
                    # The first statement that reads the schema, whose header asks for a cache of the guest's choice.
                    _ = db.execute("PRAGMA cache_size=-2000")
                    # From here on a reader sees one state, so that no table is replaced by a view after the look at it.
                    _ = db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
                    _require_tables(db, tables)
                    db.one_state = not writable
                yield db
        except MemoryError as error:  # as Python calls that failure of SQLite, which no caller expects
            raise sqlite3.DatabaseError("SQLite got no more memory") from error
        except UnicodeDecodeError as error:  # from a message of SQLite with a name that the guest chose
            raise sqlite3.DatabaseError("SQLite gave an error that is no text") from error

    @contextmanager
    def _without_a_refused_journal(self) -> Generator[None]:
        """Remove a journal that made SQLite want another file, or every attempt after this one would fail as well.

        SQLite has rolled it back by then, unless there was nothing in it to roll back, and it keeps that one.
        """
        before = _thread.refused
        try:
            yield
        finally:
            if _thread.refused != before:
                _thread.refused = before
                with suppress(FileNotFoundError):
                    os.unlink(f"{self.path.name}-journal", dir_fd=self.folder)

    def _require_files_of_their_own(self, *, writable: bool) -> None:
        """Keep SQLite from a file that is the database and one of its sidecars at once, as a hard link makes it.

        The SQLite that comes with macOS crashes the process on such a journal or ``-wal``. A writer, whose guest is
        stopped, removes the second name; a reader refuses the database.
        """
        database = self.stat()
        for suffix in SIDECARS:
            beside = self.stat(suffix)
            if database is None or beside is None or not os.path.samestat(database, beside):
                continue
            if not writable:
                raise OSError(f"Refusing a guest database that is also its {suffix}: {self.path.name}")
            os.unlink(f"{self.path.name}{suffix}", dir_fd=self.folder)

    def _remove_what_stops_every_writer(self) -> None:
        """Remove a file beside the database with which each attempt to open it would fail, and that is of no use."""
        for suffix, is_in_the_way in (("-journal", _is_endless), ("-wal", _is_of_another_version)):
            name = f"{self.path.name}{suffix}"
            try:
                file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.folder)
            except FileNotFoundError, PermissionError:  # SQLite says what it makes of the second
                continue
            try:
                start = os.pread(file, _HEADER_BYTES, 0)
            finally:
                os.close(file)
            if is_in_the_way(start):
                os.unlink(name, dir_fd=self.folder)

    def _require_same_folder(self) -> None:
        if self.stat() is None or not os.path.samestat(self.path.parent.stat(), os.fstat(self.folder)):
            raise OSError(f"The folder of a guest database moved while it was opened: {self.path.name}")


@contextmanager
def open_guest_database(root: Path, relative: str) -> Generator[GuestDatabase]:
    """Hold the folder of the database at ``relative`` below the agent's folder ``root`` open for `GuestDatabase`.

    `FileNotFoundError` when there is no database. A link or anything else that is not what belongs there, at a folder
    on the way, at the database or at a file SQLite keeps beside it, raises `OSError`.
    """
    path = _relative(relative)
    with ExitStack() as stack:
        database = GuestDatabase(root.absolute() / path, _enter_parent(stack, root, path, create=False))
        if database.stat() is None:
            raise FileNotFoundError(relative)
        for suffix in SIDECARS:
            _ = database.stat(suffix)
        yield database
