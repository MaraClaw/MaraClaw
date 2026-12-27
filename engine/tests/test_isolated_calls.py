import errno
import fcntl
import multiprocessing
import os
import re
import signal
import sqlite3
import sys
import tempfile
import threading
from collections.abc import Generator
from contextlib import closing
from multiprocessing import active_children
from pathlib import Path
from select import select
from time import sleep

import anyio
import pytest
from anyio import to_thread

from app.services.isolated_calls import IsolatedCalls, LostCallError

LONG = 600.0  # seconds; no call here may take as long, so a test that comes to its end has not waited for it
KEY = "sk-0123456789abcdef"


@pytest.fixture(autouse=True)
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Path]:
    """Where the engine keeps temporary files, and the check that no call left one, or a process, behind."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    before = active_children()  # the document parser keeps one waiting for the next document
    yield tmp_path
    assert list(tmp_path.glob("maraclaw-call-*")) == []
    assert set(active_children()) <= set(before)


def where_it_runs(*_arguments: object) -> tuple[int, str, list[str]]:
    with tempfile.NamedTemporaryFile() as file:
        return os.getpid(), file.name, sys.orig_argv


def stay(sign_of_life: Path, *, alone: bool) -> None:
    """Never come back; with ``alone`` in one step of the interpreter, in which no other thread runs.

    Whoever reads ``sign_of_life`` gets a byte when this starts, and the end of the file when its process is gone.
    """
    _ = os.write(os.open(sign_of_life, os.O_WRONLY), b"!")
    if alone:
        _ = re.match(r"(a|a)*b", "a" * 100)
    sleep(LONG)


def read(sign_of_life: int) -> bytes:
    assert select([sign_of_life], [], [], 60)[0]
    return os.read(sign_of_life, 1)


@pytest.fixture
def sign_of_life(tmp_path: Path) -> Generator[tuple[Path, int]]:
    path = tmp_path / "sign-of-life"
    os.mkfifo(path)
    # A reader that waits for nobody to open the other end. It then reads nothing until somebody has.
    end = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    yield path, end
    os.close(end)


def test_calls_run_one_after_the_other_in_one_other_process(folder: Path) -> None:
    with IsolatedCalls() as calls:
        first, file, arguments = calls.call(LONG, where_it_runs, KEY)
        second, _, _ = calls.call(LONG, where_it_runs)

    assert first == second != os.getpid()
    assert Path(file).is_relative_to(folder)
    assert KEY not in str(arguments)  # which every user of the host can see


def open_file(number: int) -> str:
    """Where the file behind a descriptor is, or was before it lost its name; nothing for one that is not open."""
    try:
        if sys.platform == "darwin":
            return fcntl.fcntl(number, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0").decode()
        return str(Path(f"/proc/self/fd/{number}").readlink())
    except OSError:
        return ""


def where_sqlite_sorts() -> list[str]:
    """The files of a sort that is too large for memory. What they are called depends on how SQLite was built."""
    before = set(map(open_file, range(64)))
    with closing(sqlite3.connect(":memory:")) as db:
        rows = db.execute(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 100000)"
            " SELECT hex(randomblob(100)) AS text FROM n ORDER BY text"
        )
        _ = rows.fetchone()
        return [name for name in map(open_file, range(64)) if name not in before]


def test_sqlite_has_its_temporary_files_in_the_folder_of_the_call(folder: Path) -> None:
    # Where nobody looks at how much room is left, and nothing goes with the process, a sort could fill the disk.
    with IsolatedCalls() as calls:
        files = calls.call(LONG, where_sqlite_sorts)

    assert files
    assert [file for file in files if not Path(file).is_relative_to(folder.resolve())] == []


def open_a_locked_database(path: Path) -> None:
    with closing(sqlite3.connect(path, timeout=0)) as db:
        _ = db.execute("BEGIN IMMEDIATE")


def test_an_error_of_sqlite_keeps_its_code(tmp_path: Path) -> None:
    path = tmp_path / "database"
    with closing(sqlite3.connect(path)) as db, IsolatedCalls() as calls:
        _ = db.execute("BEGIN IMMEDIATE")

        with pytest.raises(sqlite3.OperationalError, match="locked") as caught:
            calls.call(LONG, open_a_locked_database, path)

    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
    assert "open_a_locked_database" in caught.value.__notes__[0]  # for whoever reads the log


class OwnError(Exception):
    def __init__(self, one: str, two: str) -> None:
        super().__init__(f"{one} {two}")


def fail(kind: str) -> None:
    raise OSError(errno.ENOSPC, "full") if kind == "disk" else OwnError("the key is", KEY)


def test_other_errors_keep_their_code_or_say_only_what_they_are() -> None:
    with IsolatedCalls() as calls:
        with pytest.raises(OSError, match="full") as full:
            calls.call(LONG, fail, "disk")
        with pytest.raises(RuntimeError, match="OwnError") as own:  # one that Python cannot make again from a pipe
            calls.call(LONG, fail, "own")
        _ = calls.call(LONG, where_it_runs)  # and the process goes on

    assert full.value.errno == errno.ENOSPC
    assert KEY not in str(own.value)


@pytest.mark.parametrize("alone", [False, True])
def test_a_call_that_does_not_come_back_is_killed(sign_of_life: tuple[Path, int], alone: bool) -> None:
    path, end = sign_of_life
    with IsolatedCalls() as calls:
        first, *_ = calls.call(LONG, where_it_runs)
        with pytest.raises(LostCallError, match="its time was up"):
            calls.call(0.5, stay, path, alone=alone)
        assert read(end) == b"!"
        assert read(end) == b""  # it is gone already
        second, *_ = calls.call(LONG, where_it_runs)

    assert first != second


def end_by(sign: signal.Signals) -> None:
    os.kill(os.getpid(), sign)
    sleep(LONG)


def test_a_process_that_dies_is_told_from_one_that_somebody_stopped() -> None:
    with IsolatedCalls() as calls:
        with pytest.raises(LostCallError, match="ended with -9"):
            calls.call(LONG, end_by, signal.SIGKILL)
        with pytest.raises(LostCallError, match="ended with 3"):
            calls.call(LONG, os._exit, 3)
        with pytest.raises(ChildProcessError, match="Somebody"):  # as when the engine is told to end
            calls.call(LONG, end_by, signal.SIGTERM)


def engine(folder: Path, seconds: float, *, alone: bool) -> None:
    tempfile.tempdir = str(folder)
    with IsolatedCalls() as calls:
        calls.call(seconds, stay, folder / "sign-of-life", alone=alone)


@pytest.mark.parametrize(("alone", "seconds"), [(False, LONG), (True, 1)])
def test_a_call_ends_with_the_engine(
    tmp_path: Path, sign_of_life: tuple[Path, int], alone: bool, seconds: float
) -> None:
    # One that lets no other thread run cannot see that the engine is gone, and is ended by its own alarm.
    _, end = sign_of_life
    process = multiprocessing.get_context("spawn").Process(
        target=engine, args=(tmp_path, seconds), kwargs={"alone": alone}
    )
    process.start()
    assert read(end) == b"!"
    process.kill()
    process.join()

    assert read(end) == b""
    if alone:
        (left,) = tmp_path.glob("maraclaw-call-*")  # nobody was there to remove it
        left.rmdir()


async def test_a_call_whose_caller_went_away_ends_and_leaves_no_process(sign_of_life: tuple[Path, int]) -> None:
    path, end = sign_of_life
    over = threading.Event()

    def work() -> None:
        try:
            with IsolatedCalls() as calls:
                calls.call(1, stay, path, alone=False)
        finally:
            over.set()

    async with anyio.create_task_group() as group:
        group.start_soon(lambda: to_thread.run_sync(work, abandon_on_cancel=True))
        assert await to_thread.run_sync(read, end) == b"!"
        group.cancel_scope.cancel()

    assert not over.is_set()
    assert over.wait(60)
    assert read(end) == b""
