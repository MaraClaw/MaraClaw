"""A guest that swaps a folder or a database for a link after the engine's checks never leads SQLite elsewhere."""

import errno
import json
import multiprocessing
import os
import sqlite3
import threading
from collections.abc import Callable, Generator
from contextlib import closing, suppress
from itertools import islice
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import pytest

from app.services.agent_manager import AgentManager
from app.services.agent_state_snapshot import STATE_DBS
from app.services.company_transfer_credentials import scrub_credentials
from app.services.openclaw_transcript import read_session_goals
from app.services.openclaw_update_floor import schema_versions, state_version
from app.services.storage_runtime import guest_sqlite
from app.services.storage_runtime.guest_sqlite import SIDECARS, open_guest_database
from guest_config_fakes import (
    STATE_DATABASE,
    auth_store_row,
    endless_columns,
    endless_view,
    memory_is_limited,
    plant_database_that_is_its_journal,
    plant_journal,
    plant_journal_with_nothing_to_roll_back,
    repeat_rows,
    store_profiles,
    write_schema,
)

AGENT_DATABASE = "agents/main/agent/openclaw-agent.sqlite"
SESSION = "agent:main:hook:maraclaw:one"
PROFILE = "xai:default"
HEAD = 48  # bytes at the start of the ``-shm``, and once more after them, that say what the last commit was


def _guest(root: Path, name: str, number: int) -> Path:
    """An agent's folder with both databases, every value in them its own."""
    folder = root / name
    store_profiles(folder, PROFILE, access=f"{name}-access")
    goal = {
        "id": f"{name}-goal",
        "status": "active",
        "updatedAt": 1,
        "continuationTurns": 0,
        "tokensUsed": 0,
        "objective": name,
    }
    (folder / AGENT_DATABASE).parent.mkdir(parents=True)
    with closing(sqlite3.connect(folder / STATE_DATABASE)) as db, db:
        _ = db.execute("CREATE TABLE schema_meta(meta_key TEXT, app_version TEXT)")
        _ = db.execute("INSERT INTO schema_meta VALUES ('primary', ?)", (f"2026.{number}.1",))
        _ = db.execute(f"PRAGMA user_version = {number}")
    with closing(sqlite3.connect(folder / AGENT_DATABASE)) as db, db:
        _ = db.execute("CREATE TABLE session_nodes(session_key TEXT, entry_json TEXT)")
        _ = db.execute("INSERT INTO session_nodes VALUES (?, ?)", (SESSION, json.dumps({"goal": goal})))
        _ = db.execute("CREATE TABLE auth_profile_store(secret TEXT)")
        _ = db.execute("INSERT INTO auth_profile_store VALUES (?)", (name,))
        _ = db.execute(f"PRAGMA user_version = {number}")
    return folder


def _files(folder: Path) -> dict[str, bytes]:
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def _swap_at_connect(monkeypatch: pytest.MonkeyPatch, mine: Path, theirs: Path, swapped: str) -> list[str]:
    """Put a link to the other agent's ``swapped`` in place of this one's, right before SQLite is given a name."""
    connect: Any = sqlite3.connect
    done: list[str] = []

    def swap_then_connect(*args: object, **kwargs: object) -> object:
        if not done:
            done.append(swapped)
            (mine / swapped).rename(mine / "moved-away")
            (mine / swapped).symlink_to(theirs / swapped)
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", swap_then_connect)
    return done


@pytest.fixture
def agents(tmp_path: Path) -> tuple[Path, Path]:
    return _guest(tmp_path, "mine", 7), _guest(tmp_path, "theirs", 9)


READERS: dict[str, tuple[Callable[[Path], object], str]] = {
    "state-version": (state_version, STATE_DATABASE),
    "schema-versions": (schema_versions, STATE_DBS[0]),
    "session-goals": (lambda folder: read_session_goals(folder, [SESSION]), AGENT_DATABASE),
    "stored-logins": (AgentManager._stored_logins, STATE_DATABASE),
}


@pytest.mark.parametrize("whole_folder", [True, False], ids=["folder", "database"])
@pytest.mark.parametrize("reader", READERS)
def test_a_reader_never_answers_from_another_agents_database(
    agents: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, reader: str, whole_folder: bool
) -> None:
    mine, theirs = agents
    read, database = READERS[reader]
    assert "theirs" in str(read(theirs)) or "9" in str(read(theirs))
    before = _files(theirs)
    done = _swap_at_connect(monkeypatch, mine, theirs, database.split("/")[0] if whole_folder else database)

    found = str(read(mine))

    assert done
    assert "theirs" not in found
    assert "9" not in found
    assert _files(theirs) == before


def _write(writer: str, folder: Path) -> None:
    if writer == "login-edit":
        _ = AgentManager._remove_stored_logins(folder, [PROFILE])
    else:
        scrub_credentials(folder, free=False, source_tool_names=frozenset())


@pytest.mark.parametrize("whole_folder", [True, False], ids=["folder", "database"])
@pytest.mark.parametrize("writer", ["login-edit", "credential-scrub"])
def test_a_writer_never_changes_another_agents_database(
    agents: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, writer: str, whole_folder: bool
) -> None:
    mine, theirs = agents
    before = _files(theirs)
    database = STATE_DATABASE if writer == "login-edit" else AGENT_DATABASE
    done = _swap_at_connect(monkeypatch, mine, theirs, database.split("/")[0] if whole_folder else database)

    with suppress(OSError, sqlite3.Error):  # refusing is as good as working on this agent's own database
        _write(writer, mine)

    assert done
    assert _files(theirs) == before
    assert "theirs-access" in auth_store_row(theirs)[0]


@pytest.mark.parametrize("plant", [plant_journal, plant_journal_with_nothing_to_roll_back])
@pytest.mark.parametrize("writer", ["login-edit", "credential-scrub"])
def test_a_journal_never_has_a_writer_delete_another_agents_file(
    agents: tuple[Path, Path], writer: str, plant: Callable[[Path, Path], None]
) -> None:
    mine, theirs = agents
    plant(mine / STATE_DATABASE, theirs / STATE_DATABASE)
    before = _files(theirs)

    with suppress(sqlite3.Error):  # the refusal of the other file ends the first attempt
        _write(writer, mine)
    assert _files(theirs) == before

    _write(writer, mine)
    assert _files(theirs) == before
    with closing(sqlite3.connect(mine / STATE_DATABASE)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (7,)
        assert "mine-access" not in str(db.execute("SELECT * FROM config_machine_state").fetchall())


@pytest.mark.parametrize("writer", ["login-edit", "credential-scrub"])
def test_a_database_that_is_its_own_journal_never_has_a_writer_delete_another_agents_file(
    agents: tuple[Path, Path], writer: str
) -> None:
    mine, theirs = agents
    plant_database_that_is_its_journal(mine / STATE_DATABASE, theirs / STATE_DATABASE)
    before = _files(theirs)

    for _attempt in range(2):
        with suppress(sqlite3.Error):
            _write(writer, mine)

    assert _files(theirs) == before


@pytest.mark.parametrize("suffix", SIDECARS)
def test_a_database_that_is_a_file_beside_itself_is_refused_until_its_guest_is_stopped(
    agents: tuple[Path, Path], suffix: str
) -> None:
    """A hard link makes it one, and the SQLite of macOS crashes the process on such a journal or ``-wal``."""
    mine, _ = agents
    beside = mine / f"{STATE_DATABASE}{suffix}"
    beside.hardlink_to(mine / STATE_DATABASE)

    with (
        pytest.raises(OSError, match="is also its"),
        open_guest_database(mine, STATE_DATABASE) as database,
        database.connect(),
    ):
        pass
    assert beside.samefile(mine / STATE_DATABASE)

    _write("login-edit", mine)
    assert not beside.exists()
    assert "mine-access" not in auth_store_row(mine)[0]


def _run_statements(path: str, asked: Connection[object, str]) -> None:
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        asked.send(str(db.execute("PRAGMA journal_mode=WAL").fetchall()))
        while True:
            asked.send(str(db.execute(str(asked.recv())).fetchall()))


@pytest.fixture
def running_guest(agents: tuple[Path, Path]) -> Generator[Callable[[str], str]]:
    """Runs one statement after the other on this agent's state database, in a process of its own."""
    context = multiprocessing.get_context("spawn")
    ours, theirs = context.Pipe()
    guest = context.Process(target=_run_statements, args=(str(agents[0] / STATE_DATABASE), theirs), daemon=True)
    guest.start()

    def answer() -> str:
        assert ours.poll(30)
        return str(ours.recv())

    def run(statement: str) -> str:
        ours.send(statement)
        return answer()

    try:
        assert answer() == "[('wal',)]"
        yield run
    finally:
        guest.kill()
        guest.join()


@pytest.mark.skipif(guest_sqlite._layer is None, reason="SQLite offers no file layer here, so it ends the process")
def test_a_guest_that_cuts_the_shared_memory_short_never_ends_the_process(
    agents: tuple[Path, Path], running_guest: Callable[[str], str]
) -> None:
    """SQLite maps the ``-shm``, and a page that is no longer in the file ends whoever touches it with SIGBUS."""
    mine, _ = agents
    version = "SELECT app_version FROM schema_meta"
    _ = running_guest("UPDATE schema_meta SET app_version = '2026.8.1'")

    with open_guest_database(mine, STATE_DATABASE) as database, database.connect() as db:
        assert db.execute(version).fetchone() == ("2026.8.1",)
        os.truncate(mine / f"{STATE_DATABASE}-shm", 0)
        with suppress(sqlite3.OperationalError):
            assert db.execute(version).fetchone() == ("2026.8.1",)
        with suppress(sqlite3.OperationalError), database.connect() as another:
            assert another.execute(version).fetchone() == ("2026.8.1",)


@pytest.mark.parametrize("then", ["", "COMMIT", "ROLLBACK"])
def test_a_reader_keeps_its_state_while_a_running_guest_starts_its_wal_anew(
    agents: tuple[Path, Path], running_guest: Callable[[str], str], then: str
) -> None:
    """Once a checkpoint has copied the whole ``-wal``, the next transaction writes over it from the beginning."""
    mine, _ = agents
    _ = running_guest("PRAGMA cache_size=1")  # so that a transaction reaches the ``-wal`` before its commit
    _ = running_guest("CREATE TABLE filled(n INTEGER, x BLOB)")
    _ = running_guest(
        "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 400) "
        "INSERT INTO filled SELECT n, zeroblob(1500) FROM c"
    )
    copied = running_guest("PRAGMA wal_checkpoint(PASSIVE)")

    with open_guest_database(mine, STATE_DATABASE) as database, database.connect() as reader:
        _ = reader.execute("BEGIN")
        before = reader.execute("SELECT name FROM sqlite_master WHERE name = 'filled'").fetchone()
        _ = running_guest("BEGIN IMMEDIATE")
        _ = running_guest("UPDATE filled SET x = randomblob(1500)")
        if then:
            _ = running_guest(then)
        found = reader.execute("SELECT count(*) FROM filled WHERE x = zeroblob(1500)").fetchone()

    assert copied.startswith("[(0, ")
    assert (before, found) == (("filled",), (400,))


def test_a_reader_sees_each_commit_of_a_running_guest_and_one_state_in_a_transaction(
    agents: tuple[Path, Path],
) -> None:
    mine, _ = agents
    number = "PRAGMA user_version"
    with (
        closing(sqlite3.connect(mine / STATE_DATABASE, isolation_level=None)) as guest,
        open_guest_database(mine, STATE_DATABASE) as database,
        database.connect() as reader,
    ):
        assert guest.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        for commit in range(20, 30):
            for value in (100, 200, commit):  # the last leaves no mark that fits what the reader knows from before
                _ = guest.execute(f"{number} = {value}")
            if commit % 3 == 0:
                _ = guest.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            with database.connect() as another:
                assert reader.execute(number).fetchone() == another.execute(number).fetchone() == (commit,)
        _ = guest.execute("BEGIN IMMEDIATE")
        _ = guest.execute(f"{number} = 40")
        assert reader.execute(number).fetchone() == (29,)
        _ = guest.execute("COMMIT")

        _ = reader.execute("BEGIN")
        assert reader.execute(number).fetchone() == (40,)
        _ = guest.execute(f"{number} = 41")
        _ = guest.execute("PRAGMA wal_checkpoint(PASSIVE)")
        assert reader.execute(number).fetchone() == (40,)
        _ = reader.execute("COMMIT")
        assert reader.execute(number).fetchone() == (41,)


@pytest.mark.parametrize("cut", ["", "x FROM cut", "stat FROM sqlite_stat1"], ids=["whole", "read-error", "in-schema"])
@pytest.mark.parametrize("begin", [False, True], ids=["alone", "transaction"])
def test_a_read_that_ends_in_an_exception_gives_that_exception_and_the_lock_back(
    agents: tuple[Path, Path], running_guest: Callable[[str], str], cut: str, begin: bool
) -> None:
    """Python drops the cursor while the exception is on its way, and SQLite may unlock the database then.

    It does so outside a transaction, and an I/O error ends one: also while SQLite loads the schema, which says nothing.
    """
    mine, _ = agents
    _ = running_guest("CREATE TABLE odd(x TEXT)")
    _ = running_guest("INSERT INTO odd VALUES (CAST(x'ff41' AS TEXT)), ('fine')")
    _ = running_guest("CREATE TABLE cut(x INTEGER PRIMARY KEY, y INTEGER)")
    _ = running_guest("CREATE INDEX cut_y ON cut(y)")
    _ = running_guest("INSERT INTO cut VALUES (1, 1)")
    _ = running_guest("ANALYZE")
    _ = running_guest("PRAGMA wal_checkpoint(TRUNCATE)")
    _ = running_guest("UPDATE sqlite_stat1 SET stat = '2 2'" if "stat1" in cut else "UPDATE cut SET x = 2")
    if cut:
        os.truncate(mine / f"{STATE_DATABASE}-wal", 32)

    for _ in range(20):
        with open_guest_database(mine, STATE_DATABASE) as database, database.connect() as db:
            if begin:
                _ = db.execute("BEGIN")
            if cut == "x FROM cut":
                with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
                    _ = db.execute(f"SELECT {cut}").fetchall()
            for _ in range(2):
                with pytest.raises(sqlite3.OperationalError, match="Could not decode"):
                    _ = db.execute("SELECT x FROM odd").fetchall()
                with pytest.raises(KeyError):
                    _ = [{}[row] for row in db.execute("SELECT 1 FROM odd")]
                assert db.execute("SELECT x FROM odd WHERE x = 'fine'").fetchall() == [("fine",)]

    if not cut:
        assert running_guest("PRAGMA wal_checkpoint(TRUNCATE)") == "[(0, 0, 0)]"


def test_a_cursor_that_outlives_its_connection_ends_its_read_when_the_connection_closes(
    agents: tuple[Path, Path], running_guest: Callable[[str], str]
) -> None:
    """Otherwise SQLite closes it when the cursor goes, perhaps with an exception on its way, and keeps its lock."""
    mine, _ = agents
    _ = running_guest("CREATE TABLE many(n INTEGER)")
    _ = running_guest("INSERT INTO many VALUES (1), (2), (3)")

    def left_behind() -> sqlite3.Cursor:
        with open_guest_database(mine, STATE_DATABASE) as database, database.connect() as db:
            return db.execute("SELECT n FROM many")

    for _ in range(3):
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            _ = [{}[row] for row in left_behind()]
    kept = left_behind()
    assert running_guest("PRAGMA wal_checkpoint(TRUNCATE)") == "[(0, 0, 0)]"
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        _ = kept.fetchone()


@pytest.mark.skipif(guest_sqlite._layer is None, reason="SQLite offers no file layer here, so there is no copy")
def test_a_reader_finds_its_place_beside_a_guest_that_commits_during_every_copy(
    agents: tuple[Path, Path], running_guest: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marks a reader starts from belong to a head: with those of a later commit none fits, and SQLite fails."""
    mine, _ = agents
    _ = running_guest("PRAGMA user_version = 99")
    copy, commits = guest_sqlite._IndexCopy._copy, iter(range(100, 140))

    def copy_beside_two_commits(index: guest_sqlite._IndexCopy, address: int, to: int, size: int) -> None:
        if size > 4 * HEAD:
            for commit in islice(commits, 2):
                _ = running_guest(f"PRAGMA user_version = {commit}")
        copy(index, address, to, size)

    monkeypatch.setattr(guest_sqlite._IndexCopy, "_copy", copy_beside_two_commits)
    with open_guest_database(mine, STATE_DATABASE) as database, database.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone() == (139,)


@pytest.mark.skipif(guest_sqlite._layer is None, reason="SQLite offers no file layer here, so there is no copy")
def test_a_reader_never_answers_from_what_a_failed_copy_left_behind(
    agents: tuple[Path, Path], running_guest: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The head may be the newest again by the next look, but the rest is still from before two commits."""
    mine, _ = agents
    index = guest_sqlite._IndexCopy
    refresh, copy, looks, copies = index.refresh, index._copy_rest, list[int](), list[int]()

    def look(index: guest_sqlite._IndexCopy) -> None:
        looks.append(1)
        if len(looks) == 2:
            _ = running_guest("PRAGMA user_version = 22")
        refresh(index)

    def fail_once(index: guest_sqlite._IndexCopy) -> None:
        copies.append(1)
        if len(copies) == 1:
            raise OSError("The guest cut its index short")
        copy(index)

    _ = running_guest("PRAGMA user_version = 20")
    with open_guest_database(mine, STATE_DATABASE) as database, database.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone() == (20,)
        _ = running_guest("PRAGMA user_version = 21")
        monkeypatch.setattr(index, "refresh", look)
        monkeypatch.setattr(index, "_copy_rest", fail_once)
        assert db.execute("PRAGMA user_version").fetchone() == (22,)


@pytest.mark.skipif(guest_sqlite._layer is None, reason="SQLite offers no file layer here, so there is no copy")
def test_a_reader_waits_for_a_guest_that_is_still_setting_the_index_up(
    agents: tuple[Path, Path], running_guest: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a crash a guest reads its whole ``-wal`` first, with the lock of a writer and no head in the index."""
    mine, _ = agents
    shared = mine / f"{STATE_DATABASE}-shm"
    _ = running_guest("PRAGMA user_version = 20")
    _ = running_guest("BEGIN IMMEDIATE")
    refresh, looks = guest_sqlite._IndexCopy.refresh, list[int]()

    with shared.open("r+b") as file:
        heads = file.read(2 * HEAD)

        def write(content: bytes) -> None:
            _ = file.seek(0)
            _ = file.write(content)
            file.flush()

        def look(index: guest_sqlite._IndexCopy) -> None:
            looks.append(1)
            if len(looks) == 8:
                write(heads)
            refresh(index)

        monkeypatch.setattr(guest_sqlite._IndexCopy, "refresh", look)
        write(bytes(2 * HEAD))
        with open_guest_database(mine, STATE_DATABASE) as database, database.connect() as db:
            assert db.execute("PRAGMA user_version").fetchone() == (20,)

    assert len(looks) > 8


@pytest.mark.skipif(guest_sqlite._layer is None, reason="SQLite offers no file layer here, so it repairs the file")
def test_a_reader_beside_a_guest_that_died_in_a_commit_sees_the_state_before_it(
    agents: tuple[Path, Path], running_guest: Callable[[str], str]
) -> None:
    """A writer sets the second head first: with only that one done, its commit has not happened yet."""
    mine, _ = agents
    shared = mine / f"{STATE_DATABASE}-shm"
    _ = running_guest("PRAGMA user_version = 20")
    before = shared.read_bytes()[:HEAD]
    _ = running_guest("PRAGMA user_version = 21")
    after = shared.read_bytes()[:HEAD]

    with open_guest_database(mine, STATE_DATABASE) as database, shared.open("r+b") as file:
        _ = file.write(before)
        file.flush()
        with database.connect() as db:
            assert db.execute("PRAGMA user_version").fetchone() == (20,)
        _ = file.seek(0)
        _ = file.write(after[: HEAD // 2])
        file.flush()
        with database.connect() as db, pytest.raises(sqlite3.OperationalError):
            _ = db.execute("PRAGMA user_version").fetchone()


@pytest.mark.skipif(guest_sqlite._layer is None, reason="SQLite offers no file layer here, so it maps the guest's file")
def test_a_reader_has_the_newest_index_after_sqlite_slept_and_leaves_nothing_open(
    agents: tuple[Path, Path], running_guest: Callable[[str], str]
) -> None:
    """SQLite sleeps while a guest keeps writing; with what it knew before, it would give up after ten seconds."""
    mine, _ = agents
    layer, shared = guest_sqlite._layer, mine / f"{STATE_DATABASE}-shm"
    assert layer is not None
    _ = running_guest("PRAGMA user_version = 20")
    before = len(list(Path("/proc/self/fd").iterdir()))

    with open_guest_database(mine, STATE_DATABASE) as database, database.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone() == (20,)
        index = guest_sqlite._thread.index
        assert index is not None
        assert index._memory[:HEAD] == shared.read_bytes()[:HEAD]
        _ = running_guest("PRAGMA user_version = 21")
        assert index._memory[:HEAD] != shared.read_bytes()[:HEAD]
        _ = layer.sleep(None, 1)
        assert index._memory[:HEAD] == shared.read_bytes()[:HEAD]
        assert db.execute("PRAGMA user_version").fetchone() == (21,)

    del index
    assert guest_sqlite._thread.index is None
    assert len(list(Path("/proc/self/fd").iterdir())) == before


@pytest.mark.skipif(guest_sqlite._layer is None, reason="SQLite offers no file layer here, so it maps the guest's file")
def test_a_reader_that_gets_no_memory_leaves_no_descriptor_open(
    agents: tuple[Path, Path], running_guest: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    mine, _ = agents
    _ = running_guest("PRAGMA user_version = 20")

    def refuse(*_args: object, **_kwargs: object) -> object:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(guest_sqlite.mmap, "mmap", refuse)
    before = len(list(Path("/proc/self/fd").iterdir()))
    for _ in range(5):
        with (
            open_guest_database(mine, STATE_DATABASE) as database,
            database.connect() as db,
            pytest.raises(sqlite3.OperationalError),
        ):
            _ = db.execute("PRAGMA user_version").fetchone()

    assert len(list(Path("/proc/self/fd").iterdir())) == before


@pytest.mark.skipif(guest_sqlite._layer is None, reason="SQLite offers no file layer here, so it waits at a pipe")
@pytest.mark.parametrize("reader", READERS)
def test_a_reader_never_waits_at_a_pipe(
    agents: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """Whoever opens a pipe to read waits for a writer, and a few threads that wait hold up every agent."""
    mine, _ = agents
    read, database = READERS[reader]
    connect: Any = sqlite3.connect

    def swap_then_connect(*args: object, **kwargs: object) -> object:
        if not (mine / database).is_fifo():
            (mine / database).unlink()
            os.mkfifo(mine / database)
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", swap_then_connect)

    def look() -> None:
        with suppress(OSError, sqlite3.Error):
            _ = read(mine)

    thread = threading.Thread(target=look, daemon=True)
    thread.start()
    thread.join(10)
    waits = thread.is_alive()
    if waits:
        os.close(os.open(mine / database, os.O_WRONLY | os.O_NONBLOCK))
        thread.join(10)

    assert (mine / database).is_fifo()
    assert not waits


@pytest.mark.parametrize("writable", [False, True])
def test_a_table_without_end_is_given_up(
    agents: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, writable: bool
) -> None:
    """A guest can have pages lead to each other so often that no search of a small file comes to its end."""
    mine, _ = agents
    with closing(sqlite3.connect(mine / STATE_DATABASE)) as db, db:
        _ = db.execute("CREATE TABLE messages(content TEXT)")
        _ = db.executemany("INSERT INTO messages VALUES (?)", [("x" * 200,)] * 3000)
    repeat_rows(mine / STATE_DATABASE, "messages")
    monkeypatch.setattr(guest_sqlite, "_ANSWER_SECONDS", 0, raising=False)

    with (
        open_guest_database(mine, STATE_DATABASE) as database,
        database.connect(writable=writable) as db,
        pytest.raises(sqlite3.OperationalError) as given_up,
    ):
        _ = db.execute("SELECT 1 FROM messages WHERE content = 'missing'").fetchone()

    assert given_up.value.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT


@memory_is_limited
@pytest.mark.parametrize("endless", [endless_view, endless_columns])
def test_a_table_that_takes_all_memory_is_only_unreadable(
    agents: tuple[Path, Path], endless: Callable[..., tuple[str, ...]]
) -> None:
    """The statement runs out of memory while SQLite prepares it, where no time limit is looked at."""
    mine, theirs = agents
    with closing(sqlite3.connect(mine / STATE_DATABASE)) as db, db:
        _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
        _ = db.execute("PRAGMA writable_schema=ON")
        for statement in ("DROP TABLE schema_meta", *endless("schema_meta", "meta_key", "app_version")):
            _ = db.execute(statement)

    assert state_version(mine) is None
    assert state_version(theirs) is not None


def test_a_schema_that_sqlite_cannot_name_in_text_is_only_unreadable(agents: tuple[Path, Path]) -> None:
    mine, _ = agents
    with closing(sqlite3.connect(mine / STATE_DATABASE)) as db, db:
        write_schema(db, "schema_meta", "CREATE nothing")
        _ = db.execute("UPDATE sqlite_schema SET name = CAST(x'ff41' AS TEXT) WHERE name = 'schema_meta'")

    assert state_version(mine) is None


def test_a_connection_that_gets_no_memory_is_only_a_database_that_cannot_be_read(
    agents: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another guest's database can hold all that SQLite may take while this one is opened."""

    def refuse(*_args: object, **_options: object) -> sqlite3.Connection:
        raise MemoryError

    mine, _ = agents
    monkeypatch.setattr(guest_sqlite.sqlite3, "connect", refuse)

    assert state_version(mine) is None


@pytest.mark.parametrize("writable", [False, True])
def test_a_view_of_the_guest_is_never_looked_into(agents: tuple[Path, Path], writable: bool) -> None:
    """SQLite writes out all the views in a view before it runs a statement, which can take hours that no limit ends."""
    mine, _ = agents
    with closing(sqlite3.connect(mine / STATE_DATABASE)) as db:
        _ = db.execute("CREATE VIEW nested AS SELECT 1 AS a")
        _ = db.execute("CREATE VIEW seen AS SELECT a FROM nested UNION ALL SELECT a FROM nested")

    with open_guest_database(mine, STATE_DATABASE) as database, database.connect(writable=writable) as db:
        for statement in ("SELECT * FROM seen", "PRAGMA main.table_xinfo(seen)"):
            with pytest.raises(sqlite3.OperationalError, match=r'view "(nested|seen)" prohibited'):
                _ = db.execute(statement).fetchall()


@pytest.mark.skipif(guest_sqlite._layer is None, reason="SQLite offers no file layer here, so names are real paths")
def test_a_writer_never_deletes_a_file_of_the_folder_that_took_a_readers_descriptor(agents: tuple[Path, Path]) -> None:
    """SQLite deletes the ``-shm`` by the name its first user in the process had, here that of a reader now gone."""
    mine, theirs = agents
    with closing(sqlite3.connect(mine / STATE_DATABASE)) as db:
        _ = db.execute("PRAGMA journal_mode=WAL")
    beside = theirs / f"{STATE_DATABASE}-shm"
    _ = beside.write_bytes(b"theirs")

    with open_guest_database(mine, STATE_DATABASE) as database, database.connect(writable=True, timeout=0) as writer:
        with open_guest_database(mine, STATE_DATABASE) as read, read.connect() as reader:
            _ = reader.execute("SELECT count(*) FROM schema_meta").fetchone()
            with suppress(sqlite3.OperationalError):  # it may wait for the reader instead of sharing the file
                _ = writer.execute("SELECT count(*) FROM schema_meta").fetchone()
        other = os.open(beside.parent, os.O_RDONLY)
        try:
            with pytest.raises(OSError, match="Bad file descriptor"):
                _ = os.fstat(read.folder)
            _ = os.dup2(other, read.folder)
            with writer:
                _ = writer.execute("DELETE FROM schema_meta")
            writer.close()
        finally:
            os.close(other)
            os.close(read.folder)

    assert beside.read_bytes() == b"theirs"
    assert state_version(mine) is None
