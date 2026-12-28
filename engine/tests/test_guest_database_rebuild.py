"""The scrub ends without the logins, and with the history that can be read, whatever a guest did to its databases."""

import errno
import json
import os
import re
import shutil
import sqlite3
from base64 import b64decode, b64encode
from collections.abc import Callable, Iterable
from compression import zstd
from contextlib import closing
from functools import partial
from hashlib import sha256
from itertools import chain, count, repeat
from pathlib import Path
from random import Random
from typing import override
from uuid import uuid4

import pytest
from pydantic import TypeAdapter

from app.services import (
    company_transfer_credentials as credentials,
    guest_database_copies,
    guest_database_rebuild as rebuild,
    guest_secret_copies,
    host_disk_headroom,
)
from app.services.guest_secret_copies import MARKER, SecretCopies, login_rules
from app.services.storage_runtime.guest_sqlite import SIDECARS, GuestDatabase
from guest_config_fakes import (
    STATE_DATABASE,
    CallsInThisProcess,
    endless_columns,
    endless_view,
    memory_is_limited,
    repeat_rows,
    store_profiles,
)
from host_disk_fakes import Ticks, Usage, fake_disk, full_disk
from im_token_cache_fakes import captured_app_log
from secret_copy_fakes import WRITTEN, hidden as other_letters, make_key

AGENT_DATABASE = "agents/main/agent/openclaw-agent.sqlite"
LOGIN = "zzloginmarker0123456789"  # one word, as a full-text index keeps it
KEY = "sk-Yycompanykey0123456789abcdef"
WORDS = "yycompanykey0123456789abcdef"
OPAQUE = '{"a": "short"}'  # a login in which nothing looks like a secret, so that only its key tells what it is
ROWS = TypeAdapter(list[tuple[object, ...]])
MESSAGES = [(n, f"message {n:05d} " + "x" * 200) for n in range(1, 3001)]


@pytest.fixture(autouse=True)
def in_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "IsolatedCalls", CallsInThisProcess)


@pytest.fixture
def guest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An agent whose state database holds a login beside many messages."""
    root = tmp_path / str(uuid4())
    root.mkdir()
    monkeypatch.setattr(credentials, "gogcli_secret_file", lambda _id: tmp_path / "_gogcli_secrets" / root.name / "k")
    _ = fake_disk(monkeypatch, free=1024**4)
    store_profiles(root, "xai:default", access=LOGIN)
    change(
        root / STATE_DATABASE,
        "INSERT INTO config_machine_state VALUES ('update.checkState', 'kept', 1)",
        "CREATE TABLE messages(id INTEGER PRIMARY KEY, content TEXT NOT NULL)",
    )
    with closing(sqlite3.connect(root / STATE_DATABASE)) as db, db:
        db.executemany("INSERT INTO messages VALUES (?, ?)", MESSAGES)
    return root


def change(database: Path, *statements: str) -> None:
    """Run ``statements`` as the guest, which may write its schema by hand."""
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
        db.execute("PRAGMA writable_schema=ON")
        for statement in statements:
            db.execute(statement)


def break_schema(database: Path) -> None:
    """Leave an entry in the schema that no SQLite can read."""
    change(
        database,
        "CREATE TABLE broken(a)",
        "UPDATE sqlite_master SET sql = 'CREATE TABLE broken(((' WHERE name = 'broken'",
    )


def scrub(root: Path) -> None:
    """Scrub, and look for the login in every file that is left."""
    credentials.scrub_credentials(root, free=False, source_tool_names=frozenset())
    assert [path for path in root.rglob("*") if path.is_file() and LOGIN.encode() in path.read_bytes()] == []


def rows(database: Path, query: str) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA ignore_check_constraints=ON")
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        return ROWS.validate_python(db.execute(query).fetchall())


def break_page(database: Path, content: str) -> bytes:
    """Overwrite the page that holds ``content``, and answer its kind and the rows that were on it."""
    raw = bytearray(database.read_bytes())
    start = raw.index(content.encode()) // 4096 * 4096
    page = bytes(raw[start : start + 4096])
    raw[start : start + 4096] = b"\xff" * 4096
    database.write_bytes(raw)
    # Before the first row can be the bytes of others, which SQLite has moved to the next page.
    return page[:1] + page[int.from_bytes(page[5:7]) :]


def test_a_damaged_page_costs_only_the_rows_on_it(guest: Path) -> None:
    database = guest / STATE_DATABASE
    page = break_page(database, "message 01500")
    readable = [row for row in MESSAGES if row[1][:13].encode() not in page]

    with captured_app_log() as log:
        scrub(guest)

    assert len(MESSAGES) - 25 < len(readable) < len(MESSAGES)
    assert rows(database, "SELECT * FROM messages ORDER BY id") == readable
    assert rows(database, "SELECT state_key FROM config_machine_state") == [("update.checkState",)]
    assert database.stat().st_mode & 0o777 == 0o600
    (warning,) = log
    assert STATE_DATABASE in warning
    assert guest.name in warning
    assert "1 of 2" in warning


def test_a_table_that_is_most_of_the_database_comes_back_from_both_sides_of_the_damage(
    guest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is written backwards takes more room than it had, and the table may use enough of what there is."""
    monkeypatch.setattr("app.services.guest_database_rebuild._SPARE_BYTES", 0)
    database = guest / STATE_DATABASE
    keys = Random(1)
    big = [(keys.randbytes(900), f"value {n:05d} " + "x" * 88) for n in range(8000)]
    change(database, "CREATE TABLE big(k BLOB PRIMARY KEY, content TEXT)")
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.executemany("INSERT INTO big VALUES (?, ?)", big)
    page = break_page(database, "value 01000")
    assert page[0] == 0x0D  # a leaf of the table

    scrub(guest)

    readable = [(content,) for _, content in big if content[:11].encode() not in page]
    assert len(big) - 10 < len(readable) < len(big)
    assert rows(database, "SELECT content FROM big ORDER BY rowid") == readable


def test_a_damaged_page_costs_only_the_rows_on_it_without_a_rowid(guest: Path) -> None:
    database = guest / STATE_DATABASE
    change(
        database,
        "CREATE TABLE pairs(b TEXT, a INTEGER, PRIMARY KEY (a, b)) WITHOUT ROWID",
        "INSERT INTO pairs SELECT 'pair' || substr(content, 8), id FROM messages",
    )
    before = rows(database, "SELECT a, b FROM pairs")
    page = break_page(database, "pair 01510")
    assert page[0] == 0x0A  # a leaf: below another one are the pages of more rows

    scrub(guest)

    readable = [row for row in before if str(row[1])[:10].encode() not in page]
    assert len(before) - 25 < len(readable) < len(before)
    assert rows(database, "SELECT a, b FROM pairs") == readable


def test_a_page_number_that_leads_nowhere_costs_only_its_row(guest: Path) -> None:
    # SQLite calls the disk full when a row goes on at a page with a number that is too high.
    database = guest / STATE_DATABASE
    change(database, "INSERT INTO messages SELECT 9000 + id, printf('%.20000c', 'y') || content FROM messages LIMIT 3")
    raw = bytearray(database.read_bytes())
    start = raw.index(b"y" * 4092) // 4096 * 4096
    raw[start : start + 4] = b"\xff" * 4
    database.write_bytes(raw)

    scrub(guest)

    kept = rows(database, "SELECT id FROM messages WHERE id > 9000")
    assert len(kept) == 2
    assert rows(database, "SELECT * FROM messages WHERE id <= 9000") == MESSAGES


def test_a_full_disk_leaves_the_database_for_the_next_attempt(guest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = guest / STATE_DATABASE
    break_schema(database)
    before = database.read_bytes()
    _ = full_disk(monkeypatch)

    with pytest.raises(OSError, match="headroom") as full:
        credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset())

    assert full.value.errno == errno.ENOSPC
    assert database.read_bytes() == before


def test_a_disk_that_fills_up_leaves_the_database_for_the_next_attempt(
    guest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Short(sqlite3.Connection):
        """The connection to the new database, with room for a few pages."""

        @override
        def commit(self) -> None:
            super().commit()
            self.execute("PRAGMA max_page_count=20")

    database = guest / STATE_DATABASE
    break_schema(database)
    before = database.read_bytes()
    monkeypatch.setattr(sqlite3, "connect", partial(sqlite3.connect, factory=Short))

    with pytest.raises(sqlite3.OperationalError) as full:
        credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset())

    assert full.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert database.read_bytes() == before


def test_an_index_that_fills_the_disk_is_left_out(guest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # SQLite sorts the rows of an index in files that nobody sees, except by the room they take.
    database = guest / STATE_DATABASE
    change(database, "CREATE INDEX grown ON messages(content)")
    break_schema(database)
    monkeypatch.setattr(
        host_disk_headroom,
        "disk_usage",
        lambda path: Usage(0 if path.name.startswith("maraclaw-guest-database-") else 1024**4),
    )

    scrub(guest)

    assert rows(database, "SELECT * FROM messages") == MESSAGES
    assert rows(database, "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL") == []


def test_a_malformed_schema_entry_costs_only_its_table(guest: Path) -> None:
    break_schema(guest / STATE_DATABASE)

    scrub(guest)

    assert rows(guest / STATE_DATABASE, "SELECT * FROM messages") == MESSAGES
    assert rows(guest / STATE_DATABASE, "SELECT name FROM sqlite_master WHERE name = 'broken'") == []


def test_a_schema_entry_that_is_no_text_does_not_stop_the_scrub(guest: Path) -> None:
    # SQLite's message then has a name in it that Python cannot decode.
    change(
        guest / STATE_DATABASE,
        "CREATE TABLE broken(a)",
        "UPDATE sqlite_master SET name = CAST(x'62ff' AS TEXT), sql = 'CREATE TABLE b(((' WHERE name = 'broken'",
    )

    scrub(guest)

    assert rows(guest / STATE_DATABASE, "SELECT * FROM messages") == MESSAGES


def test_a_state_table_without_its_key_keeps_no_row(guest: Path) -> None:
    change(
        guest / STATE_DATABASE,
        "DROP TABLE config_machine_state",
        "CREATE TABLE Config_Machine_State(name TEXT, value TEXT)",
        "UPDATE sqlite_master SET name = 'config_machine_state' WHERE name = 'Config_Machine_State'",
        "INSERT INTO Config_Machine_State VALUES ('authProfiles.store', 'zzloginmarker0123456789')",
    )

    scrub(guest)

    assert rows(guest / STATE_DATABASE, "SELECT * FROM config_machine_state") == []
    assert rows(guest / STATE_DATABASE, "SELECT * FROM messages") == MESSAGES


@pytest.mark.parametrize(
    "statements",
    [
        ("CREATE TABLE auth_profile_store(other TEXT PRIMARY KEY, more) WITHOUT ROWID",),
        ("CREATE TABLE Auth_Profile_Store(store_key TEXT PRIMARY KEY, more)",),  # the same name to SQLite
        ("CREATE VIRTUAL TABLE auth_profile_store USING fts5(other, more)",),
        # A module the engine does not have, over a table that holds its rows.
        (
            "CREATE TABLE auth_profile_store_rows(other TEXT, more)",
            (
                "INSERT INTO sqlite_master SELECT 'table', 'auth_profile_store', 'auth_profile_store', 0,"
                " 'CREATE VIRTUAL TABLE auth_profile_store USING vec0(x)'"
            ),
        ),
    ],
    ids=["another shape", "other letters", "full text", "unknown module"],
)
@pytest.mark.parametrize("damaged", [True, False])
def test_an_altered_login_table_keeps_no_row(guest: Path, statements: tuple[str, ...], damaged: bool) -> None:
    database = guest / AGENT_DATABASE
    change(database, *statements, "CREATE TABLE messages(content TEXT)", "INSERT INTO messages VALUES ('kept')")
    login = "INSERT INTO auth_profile_store VALUES ('zzloginmarker0123456789', 1)"
    change(database, login.replace("store", "store_rows") if len(statements) > 1 else login)
    if damaged:
        break_schema(database)

    scrub(guest)

    assert rows(database, "SELECT * FROM messages") == [("kept",)]


@pytest.mark.parametrize(
    "hide",
    [
        "UPDATE sqlite_master SET type = 'TABLE' WHERE name IN ('auth_profile_store', 'config_machine_state')",
        "UPDATE sqlite_master SET type = CAST(type AS BLOB) WHERE type = 'table'",
        "UPDATE sqlite_master SET name = CAST(name AS BLOB) WHERE type = 'table'",
        # A table stands for SQLite's function of the same name, and this one can be asked in the same way.
        "CREATE VIRTUAL TABLE pragma_table_xinfo USING fts5(a)",
        "CREATE VIRTUAL TABLE pragma_table_list USING fts5(a)",
    ],
)
def test_a_login_table_that_a_search_of_the_schema_misses_keeps_no_row(guest: Path, hide: str) -> None:
    # SQLite takes such an entry for the table it is, and OpenClaw goes on with the login in it.
    database = guest / AGENT_DATABASE
    change(
        database,
        "CREATE TABLE auth_profile_store(store_key TEXT PRIMARY KEY, store_json TEXT)",
        "INSERT INTO auth_profile_store VALUES ('primary', 'zzloginmarker0123456789')",
        hide,
    )
    change(guest / STATE_DATABASE, hide)

    scrub(guest)


def test_an_index_that_does_not_know_the_login_does_not_hide_it(guest: Path) -> None:
    database = guest / STATE_DATABASE
    change(
        database,
        "CREATE TABLE other(a TEXT PRIMARY KEY)",
        "UPDATE sqlite_master SET rootpage = (SELECT rootpage FROM sqlite_master WHERE tbl_name = 'other' AND"
        " type = 'index') WHERE tbl_name = 'config_machine_state' AND type = 'index'",
    )

    scrub(guest)

    assert rows(database, "SELECT state_key FROM config_machine_state") == [("update.checkState",)]
    assert rows(database, "SELECT * FROM messages") == MESSAGES


def test_an_index_that_sqlite_uses_all_the_same_does_not_hide_the_login(guest: Path) -> None:
    # ``NOT INDEXED`` changes nothing for a table without a rowid.
    database = guest / STATE_DATABASE
    change(
        database,
        "DROP TABLE config_machine_state",
        "CREATE TABLE config_machine_state(id INTEGER PRIMARY KEY, state_key TEXT, value_json TEXT) WITHOUT ROWID",
        "CREATE INDEX by_key ON config_machine_state(state_key)",
        "INSERT INTO config_machine_state VALUES (1, 'authProfiles.store', 'zzloginmarker0123456789'), (2, 'more', '')",
        "CREATE TABLE other(a TEXT PRIMARY KEY)",
        "UPDATE sqlite_master SET rootpage = (SELECT rootpage FROM sqlite_master WHERE tbl_name = 'other' AND"
        " type = 'index') WHERE name = 'by_key'",
    )

    scrub(guest)

    assert rows(database, "SELECT state_key FROM config_machine_state") == [("more",)]
    assert rows(database, "SELECT * FROM messages") == MESSAGES


def test_a_view_in_place_of_a_login_table_goes(guest: Path) -> None:
    # OpenClaw would go on with what it shows, wherever the guest keeps that.
    for name in (AGENT_DATABASE, STATE_DATABASE):
        change(
            guest / name,
            "DROP TABLE IF EXISTS config_machine_state",
            "CREATE TABLE kept(a)",
            "INSERT INTO kept VALUES ('kept')",
            "CREATE VIEW seen AS SELECT a FROM kept",
            "CREATE VIEW Auth_Profile_Store AS SELECT * FROM seen",
            "CREATE VIEW config_machine_state AS SELECT * FROM seen",
        )

    scrub(guest)

    for name in (AGENT_DATABASE, STATE_DATABASE):
        assert rows(guest / name, "SELECT * FROM seen") == [("kept",)]
        assert rows(guest / name, "SELECT name FROM sqlite_master WHERE type = 'view'") == [("seen",)]


def test_tables_with_the_names_of_sqlites_functions_cost_no_rows(guest: Path) -> None:
    database = guest / STATE_DATABASE
    names = ("pragma_table_xinfo", "pragma_table_list", "pragma_index_list", "pragma_index_xinfo")
    change(
        database,
        "ALTER TABLE messages RENAME TO first",
        *(f"CREATE TABLE {name}(name, hidden, wr, origin, key, coll, seqno)" for name in names),
        "CREATE TABLE messages(id INTEGER PRIMARY KEY, content TEXT)",
        "INSERT INTO messages SELECT * FROM first",
        "CREATE TABLE pairs(a TEXT, b TEXT, PRIMARY KEY (b DESC, a)) WITHOUT ROWID",
        "INSERT INTO pairs VALUES ('1', '2')",
    )
    break_schema(database)

    scrub(guest)

    assert rows(database, "SELECT * FROM messages") == MESSAGES
    assert rows(database, "SELECT * FROM pairs") == [("1", "2")]
    assert rows(database, "SELECT state_key FROM config_machine_state") == [("update.checkState",)]


@pytest.mark.parametrize("suffix", ["", "-wal"])
def test_a_file_that_claims_to_be_huge_does_not_keep_the_scrub(guest: Path, suffix: str) -> None:
    # The guest can have a file of any length that takes no room on the disk.
    database = guest / STATE_DATABASE
    break_schema(database)
    long = database.with_name(f"{database.name}{suffix}")
    long.touch()
    os.truncate(long, 4 * 1024**4)

    scrub(guest)

    assert rows(database, "SELECT * FROM messages") == MESSAGES


def test_a_table_that_would_fill_itself_is_left_out(guest: Path) -> None:
    # No SQLite writes such an entry: it keeps the columns of the table, not where the rows came from.
    database = guest / STATE_DATABASE
    change(
        database,
        "CREATE TABLE filled(a)",
        "UPDATE sqlite_master SET sql = 'CREATE TABLE filled AS WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL"
        " SELECT i + 1 FROM n WHERE i < 1000) SELECT randomblob(100000) AS a FROM n' WHERE name = 'filled'",
    )

    scrub(guest)

    assert rows(database, "SELECT * FROM messages") == MESSAGES
    assert rows(database, "SELECT name FROM sqlite_master WHERE name = 'filled'") == []


def test_a_full_text_index_still_answers(guest: Path) -> None:
    database = guest / STATE_DATABASE
    change(
        database,
        "CREATE VIRTUAL TABLE messages_fts USING fts5(content, content='messages', content_rowid='id')",
        "CREATE TRIGGER indexed AFTER INSERT ON messages BEGIN"
        " INSERT INTO messages_fts(rowid, content) VALUES (NEW.id, NEW.content); END",
        "INSERT INTO messages VALUES (9001, 'an armadillo')",
        "CREATE VIRTUAL TABLE vectors USING fts5(content)",
        "UPDATE sqlite_master SET sql = 'CREATE VIRTUAL TABLE vectors USING vec0(x)' WHERE name = 'vectors'",
    )
    break_schema(database)

    scrub(guest)

    change(database, "INSERT INTO messages VALUES (9002, 'one more armadillo')")
    assert rows(database, "SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'armadillo' ORDER BY rowid") == [
        (9001,),
        (9002,),
    ]
    assert rows(database, "SELECT sql FROM sqlite_master WHERE name = 'vectors'") == [
        ("CREATE VIRTUAL TABLE vectors USING vec0(x)",)
    ]


def test_rows_that_are_only_in_the_wal_survive(guest: Path) -> None:
    database = guest / STATE_DATABASE
    break_schema(database)
    with closing(sqlite3.connect(database)) as db:
        db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
        db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        db.execute("PRAGMA writable_schema=ON")
        db.execute("PRAGMA journal_mode=WAL")
        with db:
            db.execute("INSERT INTO messages VALUES (9001, 'only in the wal')")
    assert b"only in the wal" not in database.read_bytes()

    scrub(guest)

    assert [path.name for path in database.parent.iterdir()] == [database.name]
    assert rows(database, "SELECT content FROM messages WHERE id > 3000") == [("only in the wal",)]


def test_what_a_table_is_like_stays_so(guest: Path) -> None:
    database = guest / STATE_DATABASE
    change(
        database,
        'CREATE TABLE "a ""quoted"" one"(rowid TEXT, "select" BLOB, half AS (length("select") / 2) STORED)',
        'INSERT INTO "a ""quoted"" one"(_rowid_, rowid, "select") VALUES (7, \'mine\', x\'00ff00ff\')',
        "CREATE TABLE pairs(a TEXT, b INTEGER, PRIMARY KEY (a, b)) WITHOUT ROWID",
        "INSERT INTO pairs VALUES ('x', 2), ('x', 1)",
        "CREATE TABLE counted(id INTEGER PRIMARY KEY AUTOINCREMENT, a CHECK (a > 0))",
        "INSERT INTO counted(id, a) VALUES (41, 1), (99, 1)",
        "DELETE FROM counted WHERE id = 99",
        "PRAGMA ignore_check_constraints=ON",
        "INSERT INTO counted(id, a) VALUES (42, -1)",
        "CREATE UNIQUE INDEX once ON counted(a)",
        "CREATE VIEW seen AS SELECT a FROM counted",
        "PRAGMA user_version=17",
        "PRAGMA application_id=1234",
    )
    kept = "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name"
    schema = rows(database, kept)
    break_schema(database)

    scrub(guest)

    assert rows(database, kept) == schema
    assert rows(database, 'SELECT _rowid_, rowid, "select", half FROM "a ""quoted"" one"') == [
        (7, "mine", b"\x00\xff\x00\xff", 2)
    ]
    assert rows(database, "SELECT * FROM pairs") == [("x", 1), ("x", 2)]
    assert rows(database, "SELECT * FROM counted") == [(41, 1), (42, -1)]
    assert rows(database, "SELECT seq FROM sqlite_sequence WHERE name = 'counted'") == [(99,)]
    assert rows(database, "PRAGMA user_version") == [(17,)]
    assert rows(database, "PRAGMA application_id") == [(1234,)]


def test_a_database_cut_in_half_keeps_what_is_left(guest: Path) -> None:
    database = guest / STATE_DATABASE
    os.truncate(database, database.stat().st_size // 2 // 4096 * 4096)

    scrub(guest)

    kept = rows(database, "SELECT * FROM messages ORDER BY id")
    assert len(MESSAGES) // 3 < len(kept) < len(MESSAGES)
    assert kept == MESSAGES[: len(kept)]


@pytest.mark.parametrize("start", [b"", b"SQLite format 3\0"])
def test_a_database_with_nothing_to_read_goes(guest: Path, start: bytes) -> None:
    database = guest / STATE_DATABASE
    database.write_bytes(start + f"{LOGIN} ".encode() * 4000)
    for suffix in SIDECARS:
        database.with_name(f"{database.name}{suffix}").write_bytes(LOGIN.encode())

    scrub(guest)

    assert list(database.parent.iterdir()) == []


def test_what_is_left_of_a_database_the_guest_removed_goes_too(guest: Path) -> None:
    database = guest / STATE_DATABASE
    database.rename(database.with_name(f"{database.name}-wal"))

    scrub(guest)

    assert list(database.parent.iterdir()) == []


def test_a_database_in_use_is_left_for_the_next_attempt(guest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database, connect = guest / STATE_DATABASE, GuestDatabase.connect
    monkeypatch.setattr(
        GuestDatabase, "connect", lambda self, *, timeout, **options: connect(self, timeout=0, **options)
    )
    before = database.read_bytes()
    with closing(sqlite3.connect(database)) as db:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError) as busy:
            credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset())

    assert busy.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
    assert database.read_bytes() == before


def test_a_healthy_database_is_not_rebuilt(guest: Path) -> None:
    database = guest / STATE_DATABASE
    before = database.stat().st_ino

    with captured_app_log() as log:
        scrub(guest)

    assert database.stat().st_ino == before
    assert rows(database, "SELECT * FROM messages") == MESSAGES
    assert log == []


def slow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every look at the clock takes ten seconds."""
    monkeypatch.setattr(guest_database_copies, "monotonic", partial(next, count(step=10)))


def grows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy that SQLite makes takes the last room on the disk, until it gives up."""
    free = chain([0], repeat(1024**4))
    monkeypatch.setattr(host_disk_headroom, "disk_usage", lambda _path: Usage(next(free)))


@pytest.mark.parametrize("limit", [slow, grows])
def test_a_table_without_end_does_not_keep_the_scrub(
    guest: Path, monkeypatch: pytest.MonkeyPatch, limit: Callable[[pytest.MonkeyPatch], None]
) -> None:
    # VACUUM copies every row as often as a page leads to it. With one level more it would go on for days.
    database = guest / STATE_DATABASE
    repeat_rows(database, "messages")
    limit(monkeypatch)

    scrub(guest)

    assert rows(database, "SELECT * FROM messages") == MESSAGES


@pytest.mark.parametrize("damaged", [False, True])
def test_a_large_database_gets_the_time_that_its_size_takes(
    guest: Path, monkeypatch: pytest.MonkeyPatch, damaged: bool
) -> None:
    # On a disk so slow that a second goes into every byte.
    monkeypatch.setattr("app.services.guest_database_rebuild._BYTES_PER_SECOND", 1, raising=False)
    slow(monkeypatch)
    monkeypatch.setattr("app.services.guest_database_rebuild.monotonic", partial(next, count(step=10)))
    database = guest / STATE_DATABASE
    if damaged:
        break_schema(database)
    before = database.stat().st_ino

    scrub(guest)

    assert (database.stat().st_ino == before) is not damaged
    assert rows(database, "SELECT * FROM messages") == MESSAGES


class SlowHost:
    """A clock that goes on by a little each time that somebody looks at it, as SQLite does for each piece of work."""

    def __init__(self) -> None:
        self.looks = 0
        self.step = 0.0

    def __call__(self) -> float:
        self.looks += 1
        return self.looks * self.step


@pytest.mark.parametrize(("damaged", "times"), [(False, 1.5), (True, 1.1)])
def test_a_slow_host_costs_a_large_database_neither_a_row_nor_its_index(
    guest: Path, monkeypatch: pytest.MonkeyPatch, damaged: bool, times: float
) -> None:
    # Given a host on which the scrub takes ``times`` as long as the size of the database says.
    clock, database = SlowHost(), guest / STATE_DATABASE
    for module in (guest_database_copies, rebuild):
        monkeypatch.setattr(module, "monotonic", clock)
    monkeypatch.setattr(rebuild, "_SECONDS", 0)
    monkeypatch.setattr(rebuild, "_BYTES_PER_SECOND", 1)
    plant(
        database,
        "CREATE VIRTUAL TABLE messages_fts USING fts5(content, content='messages', content_rowid='id')",
        "INSERT INTO messages VALUES (9001, 'an armadillo with :KEY')",
        "INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')",
    )
    if damaged:
        break_schema(database)
    shutil.copytree(guest, other := guest.with_name("other"))
    scrub_copies(other)
    before = database.stat()
    clock.step, clock.looks = times * before.st_size / clock.looks, 0
    # When the credentials are scrubbed.
    with captured_app_log() as log:
        scrub_copies(guest)
    # Then every row is there, and the index leads to it.
    assert (database.stat().st_ino == before.st_ino) is not damaged
    assert rows(database, "SELECT * FROM messages") == [*MESSAGES, (9001, f"an armadillo with {MARKER}")]
    assert rows(database, "SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'armadillo'") == [(9001,)]
    assert "0 of 1 virtual tables" in "".join(log) if damaged else log == []


def test_the_log_tells_how_many_indexes_and_views_were_left_out(guest: Path) -> None:
    database = guest / STATE_DATABASE
    change(
        database,
        "CREATE INDEX kept ON messages(content)",
        "CREATE INDEX unknown ON messages(id)",
        "UPDATE sqlite_master SET sql = 'CREATE INDEX unknown ON messages(guests_own(id))' WHERE name = 'unknown'",
    )
    break_schema(database)

    with captured_app_log() as log:
        scrub(guest)

    assert rows(database, "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL") == [("kept",)]
    (warning,) = log
    assert "1 of 2 indexes, views and triggers" in warning


@memory_is_limited
@pytest.mark.parametrize("table", ["config_machine_state", "messages_by_day"])
@pytest.mark.parametrize("endless_table", [endless_view, endless_columns])
def test_a_table_that_takes_all_memory_costs_only_itself(
    guest: Path, endless_table: Callable[..., tuple[str, ...]], table: str
) -> None:
    database = guest / STATE_DATABASE
    change(database, f"DROP TABLE IF EXISTS {table}", *endless_table(table, "state_key", "value_json"))
    break_schema(database)

    scrub(guest)

    assert rows(database, "SELECT * FROM messages") == MESSAGES


def test_an_index_that_knows_the_login_by_its_name_does_not_lead_to_it(guest: Path) -> None:
    """The row has another name in the table. OpenClaw asks the index, and a VACUUM copies that as it is."""
    database = guest / STATE_DATABASE
    login = "SELECT value_json FROM config_machine_state WHERE state_key = 'authProfiles.store'"
    change(
        database,
        "UPDATE config_machine_state SET state_key = 'buthProfiles.store' WHERE state_key = 'authProfiles.store'",
    )
    ((index,),) = rows(database, "SELECT rootpage FROM sqlite_master WHERE type = 'index'")
    assert isinstance(index, int)
    raw = database.read_bytes()
    at = raw.index(b"buthProfiles.store", (index - 1) * 4096, index * 4096)
    _ = database.write_bytes(raw[:at] + b"a" + raw[at + 1 :])
    with closing(sqlite3.connect(database)) as db:
        assert LOGIN in str(db.execute(login).fetchone())

    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset())

    assert rows(database, login) == []
    assert rows(database, "SELECT * FROM messages") == MESSAGES


@pytest.mark.parametrize(("collation", "key"), [("NOCASE", "AUTHPROFILES.STORE"), ("RTRIM", "authProfiles.store ")])
def test_a_login_that_only_another_definition_knows_by_its_name_is_left_out(
    guest: Path, collation: str, key: str
) -> None:
    """The schema can define a table twice. The engine and OpenClaw may then not compare a key in the same way."""
    database = guest / STATE_DATABASE
    rename = "UPDATE config_machine_state SET state_key = 'KEY' WHERE state_key = 'authProfiles.store'"
    again = (
        "INSERT INTO sqlite_master SELECT type, name, tbl_name, rootpage, "
        "replace(sql, 'state_key TEXT', 'state_key TEXT COLLATE WAY') FROM sqlite_master WHERE sql LIKE '%state_key%'"
    )
    change(database, rename.replace("KEY", key), again.replace("WAY", collation))

    scrub(guest)

    assert rows(database, "SELECT state_key FROM config_machine_state") == [("update.checkState",)]
    assert rows(database, "SELECT * FROM messages") == MESSAGES


def endless(monkeypatch: pytest.MonkeyPatch) -> str:
    """Every look at the clock takes a second."""
    monkeypatch.setattr("app.services.guest_database_rebuild.monotonic", Ticks())
    return "CREATE TABLE grown(a, b)"


def huge(monkeypatch: pytest.MonkeyPatch) -> str:
    """Rows of a few bytes, each of which reads as a hundred thousand."""
    monkeypatch.setattr("app.services.guest_database_rebuild._SPARE_BYTES", 0)
    return f"CREATE TABLE grown(a, b DEFAULT '{'x' * 100_000}')"


def too_long(_monkeypatch: pytest.MonkeyPatch) -> str:
    return "CREATE TABLE grown(a, b, c AS (zeroblob(100000000 + a)) STORED)"


@pytest.mark.parametrize("make", [endless, huge, too_long])
def test_a_table_without_end_costs_only_its_own_rows(
    guest: Path, monkeypatch: pytest.MonkeyPatch, make: Callable[[pytest.MonkeyPatch], str]
) -> None:
    database, grown = guest / STATE_DATABASE, make(monkeypatch)
    change(
        database,
        "CREATE TABLE grown(a)",
        "INSERT INTO grown SELECT id FROM messages",
        "DROP TABLE messages",
        "CREATE TABLE kept(a)",
        "INSERT INTO kept VALUES (1), (2)",
    )
    with closing(sqlite3.connect(database)) as db, db:
        db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
        db.execute("PRAGMA writable_schema=ON")
        db.execute("UPDATE sqlite_master SET sql = ? WHERE name = 'grown'", (grown,))
    break_schema(database)

    scrub(guest)

    assert len(rows(database, "SELECT a FROM grown")) < len(MESSAGES)
    assert rows(database, "SELECT * FROM kept") == [(1,), (2,)]
    assert database.stat().st_size < 20_000_000  # of three hundred million


def plant(database: Path, *statements: str, **texts: str) -> None:
    """`change`, with the secrets and ``texts`` in place of their names after a colon."""
    names = {"KEY": KEY, "LOGIN": LOGIN, "OPAQUE": OPAQUE, **texts}
    change(database, *(re.sub(r":([A-Z]+)", lambda name: names[name[1]], statement) for statement in statements))


def scrub_copies(root: Path) -> None:
    """Scrub with a key of the company, and look for it, for the login and for the words of both in every file."""
    credentials.scrub_credentials(
        root, free=False, source_tool_names=frozenset({"pool"}), source_secrets=SecretCopies([KEY])
    )
    files = {path.name: path.read_bytes().lower() for path in root.rglob("*") if path.is_file()}
    assert [name for name, raw in files.items() if LOGIN.encode() in raw or WORDS.encode() in raw] == []


@pytest.mark.parametrize("damaged", [True, False])
def test_a_database_loses_the_copies_of_a_secret_whichever_way_it_is_scrubbed(guest: Path, damaged: bool) -> None:
    database = guest / STATE_DATABASE
    servers = {"pool": {"url": "https://pool.example"}, "mine": {"url": "https://mine.example"}}
    _ = (guest / "openclaw.json").write_text(json.dumps({"mcp": {"servers": servers}}), encoding="utf-8")
    pool, mine = (
        f"{name}-{sha256(f'{name}\0{server["url"]}'.encode()).hexdigest()[:16]}" for name, server in servers.items()
    )
    plant(
        database,
        "INSERT INTO config_machine_state VALUES ('authProfiles.state', '{}', 1), ('AUTHPROFILES.more', '{}', 1)",
        "CREATE TABLE mcp_oauth_stores(store_key TEXT PRIMARY KEY, store_json TEXT) STRICT",
        "INSERT INTO mcp_oauth_stores VALUES (':POOL', '{}'), (':POOL-r-1', '{}'), (':MINE', '{}')",
        "CREATE TABLE secret_store_entries(name TEXT PRIMARY KEY, value TEXT) STRICT",
        "INSERT INTO secret_store_entries VALUES ('mine', 'my own'), ('copy', ':KEY')",
        "CREATE TABLE plain(id INTEGER PRIMARY KEY, a, b BLOB, c AS (length(a)) STORED)",
        "INSERT INTO plain(id, a, b) VALUES (1, ':COPY', CAST(x'00' || ':KEY' || x'ff' AS BLOB)), (2, 7, NULL)",
        "CREATE TABLE pairs(a TEXT, b INTEGER, PRIMARY KEY (a, b)) STRICT, WITHOUT ROWID",
        "INSERT INTO pairs VALUES (':KEY', 1), (':LOGIN', 1), (':LOGIN', 2), ('other', 1)",
        "INSERT INTO messages VALUES (9001, 'an armadillo with :KEY')",
        "CREATE VIRTUAL TABLE messages_fts USING fts5(content, content='messages', content_rowid='id')",
        "INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')",
        "CREATE VIRTUAL TABLE own_fts USING fts5(content, n UNINDEXED)",
        "INSERT INTO own_fts VALUES ('an armadillo with :LOGIN', 1), (':KEY', 2), ('an armadillo', 3)",
        "DELETE FROM own_fts WHERE n = 2",
        # What a module the engine lacks keeps in its tables is copied, and cannot be asked for.
        "CREATE TABLE vectors_rows(a)",
        "INSERT INTO vectors_rows VALUES (':KEY'), ('kept')",
        (
            "INSERT INTO sqlite_master VALUES ('table', 'vectors', 'vectors', 0,"
            " 'CREATE VIRTUAL TABLE vectors USING vec0(x)')"
        ),
        POOL=pool,
        MINE=mine,
        COPY=f'{{"a": "{KEY}", "b": "{LOGIN}"}}',
    )
    before = database.stat().st_ino
    if damaged:
        break_schema(database)

    scrub_copies(guest)

    assert (database.stat().st_ino == before) is not damaged
    assert rows(database, "SELECT state_key FROM config_machine_state") == [("update.checkState",)]
    assert rows(database, "SELECT store_key FROM mcp_oauth_stores") == [(mine,)]
    assert rows(database, "SELECT * FROM secret_store_entries ORDER BY name") == [("copy", MARKER), ("mine", "my own")]
    text = f'{{"a": "{MARKER}", "b": "{MARKER}"}}'
    blob = b"\x00" + MARKER.encode() + b"\xff"
    assert rows(database, "SELECT * FROM plain") == [(1, text, blob, len(text)), (2, 7, None, 1)]
    assert rows(database, "SELECT * FROM pairs") == [(MARKER, 1), (MARKER, 2), ("other", 1)]
    assert rows(database, "SELECT * FROM messages") == [*MESSAGES, (9001, f"an armadillo with {MARKER}")]
    assert rows(database, "SELECT a FROM vectors_rows") == [(MARKER,), ("kept",)]
    assert rows(database, "SELECT n FROM own_fts WHERE own_fts MATCH 'armadillo'") == [(1,), (3,)]
    assert rows(database, "SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'armadillo'") == [(9001,)]
    assert rows(database, "SELECT sql FROM sqlite_master WHERE name = 'vectors'") == [
        ("CREATE VIRTUAL TABLE vectors USING vec0(x)",)
    ]
    for index in ("messages_fts", "own_fts"):
        change(database, "INSERT INTO TABLE(TABLE) VALUES ('integrity-check')".replace("TABLE", index))


@pytest.mark.parametrize("damaged", [True, False])
@pytest.mark.parametrize(
    "using",
    [
        "fts5(content, content='nowhere')",
        "fts5(content, content='')",
        "fts5(content, content='seen')",
        "fts5(content, tokenize='guests_own')",
    ],
)
def test_an_index_that_cannot_be_made_anew_keeps_no_words(guest: Path, using: str, damaged: bool) -> None:
    database = guest / STATE_DATABASE
    plant(
        database,
        "CREATE VIEW seen AS SELECT id AS rowid, content FROM messages",
        "CREATE VIRTUAL TABLE lost USING fts5(content, content='')",
        "INSERT INTO lost(rowid, content) VALUES (1, ':KEY'), (2, 'an armadillo')",
    )
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
        _ = db.execute("PRAGMA writable_schema=ON")
        entry = ("CREATE VIRTUAL TABLE lost USING " + using,)
        _ = db.execute("UPDATE sqlite_master SET sql = ? WHERE name = 'lost'", entry)
    if damaged:
        break_schema(database)

    with captured_app_log() as log:
        scrub_copies(guest)

    (warning,) = log
    rebuilt = damaged or "guests_own" in using  # SQLite cannot check a database with an index that it cannot open
    assert ("1 of 1 virtual tables" if rebuilt else "emptied 1 search indexes") in warning
    with closing(sqlite3.connect(database)) as db:  # whose own check of all tables needs the module of each
        assert db.execute("SELECT * FROM messages").fetchall() == MESSAGES
        assert db.execute("SELECT sql FROM sqlite_master WHERE name = 'lost'").fetchall() == [entry]


def compressed(text: str) -> bytes:
    """A text as OpenClaw 2026.12.21 keeps a long event or an old session."""
    parameters = zstd.CompressionParameter
    return zstd.compress(text.encode(), options={parameters.compression_level: 1, parameters.checksum_flag: 1})


def text_of(blob: object, length: object = None) -> str:
    """What OpenClaw reads: it refuses a frame with an error in it, and a text of another length than it wrote down."""
    assert isinstance(blob, bytes)
    raw = zstd.decompress(blob)
    assert length in (None, len(raw))
    return raw.decode()


def hidden(text: str) -> str:
    """What a compressed text becomes: as long as before, as OpenClaw has its length, and that of parts of it."""
    return text.replace(KEY, MARKER.ljust(len(KEY)))


def event(content: str) -> str:
    return json.dumps({"type": "message", "message": {"role": "toolResult", "content": content}})


@pytest.mark.parametrize("damaged", [True, False])
def test_a_compressed_event_loses_a_key_and_can_still_be_read(guest: Path, damaged: bool) -> None:
    database, some = guest / STATE_DATABASE, Random(1)
    log = "tick 200\n" * 20_000  # with so little to keep of it, zstd leaves a new word as it is
    prose = " ".join(some.choices(["an", "armadillo", "walks", "over", "the", "old", "wall", "at", "night"], k=900))
    texts = [event(f"{log}{KEY}\n{log}"), event(f"{prose} {KEY} {prose} {KEY}"), event(prose)]
    frames = [compressed(text) for text in texts]
    assert [KEY.encode() in frame for frame in frames] == [True, False, False]  # as one sees in the file
    none = [frames[2][:-9] + KEY.encode(), frames[2] + KEY.encode()]  # one starts like a frame, one goes on after it
    change(
        database,
        "CREATE TABLE transcript_events(seq INTEGER PRIMARY KEY, event_zstd BLOB, event_utf8_bytes INTEGER) STRICT",
    )
    with closing(sqlite3.connect(database)) as db, db:
        blobs = [*zip(frames, map(len, texts), strict=True), *((blob, 0) for blob in none)]
        _ = db.executemany("INSERT INTO transcript_events(event_zstd, event_utf8_bytes) VALUES (?, ?)", blobs)
    before = database.stat().st_ino
    if damaged:
        break_schema(database)

    scrub_copies(guest)

    assert (database.stat().st_ino == before) is not damaged
    found = rows(database, "SELECT event_zstd, event_utf8_bytes FROM transcript_events ORDER BY seq")
    assert [text_of(*row) for row in found[:3]] == [*map(hidden, texts[:2]), texts[2]]
    assert found[2] == blobs[2]
    assert [blob for blob, _ in found[3:]] == [blob.replace(KEY.encode(), MARKER.encode()) for blob in none]


def in_base64(text: str) -> str:
    return b64encode(f'{{"key":"{text}"}}'.encode()).decode()


def without(key: str, way: Callable[[str], str]) -> str:
    """What becomes of a text that ``way`` makes of a key: the marker for the key as it is, or else other letters."""
    text = way(key)
    return text.replace(key, MARKER) if key in text else way(other_letters(key))


def scrub_key(root: Path, key: str) -> None:
    credentials.scrub_credentials(root, free=False, source_tool_names=frozenset(), source_secrets=SecretCopies([key]))


@pytest.mark.parametrize("damaged", [True, False])
def test_a_database_loses_a_key_in_every_way_to_write_it(guest: Path, damaged: bool) -> None:
    # Given a message for each way to write a key, and one with another key of the same vendor.
    database, key, other = guest / STATE_DATABASE, make_key(), make_key(number=1)
    ways = [*WRITTEN.values(), lambda key: key.encode().hex(), lambda key: json.dumps([*key.encode()])]
    with closing(sqlite3.connect(database)) as db, db:
        texts = [way(some) for way in ways for some in (key, other)]
        _ = db.executemany("INSERT INTO messages VALUES (?, ?)", enumerate(texts, 9001))
        _ = db.execute("CREATE TABLE sent(header TEXT, body BLOB)")
        _ = db.execute("INSERT INTO sent VALUES (?, ?)", (in_base64(key), in_base64(key).encode()))
    before = database.stat().st_ino
    if damaged:
        break_schema(database)

    scrub_key(guest, key)

    assert (database.stat().st_ino == before) is not damaged
    clean = [text for way in ways[:-1] for text in (without(key, way), way(other))]
    found = rows(database, "SELECT * FROM messages")
    assert found[:-2] == [*MESSAGES, *enumerate(clean, 9001)]
    assert found[-1] == (9000 + len(texts), texts[-1])
    numbers = TypeAdapter(list[int]).validate_json(str(found[-2][1]))  # as many digits as before, so not all of an x
    assert all(new in {88, 111} if old.isalnum() else new == ord(old) for new, old in zip(numbers, key, strict=True))
    ((header, body),) = rows(database, "SELECT CAST(header AS BLOB), body FROM sent")
    assert header == body
    assert isinstance(body, bytes)
    assert json.loads(b64decode(body))["key"][1:-1] == other_letters(key)[1:-1]


@pytest.mark.parametrize("damaged", [True, False])
def test_a_short_password_goes_where_a_text_says_what_it_is(guest: Path, damaged: bool) -> None:
    # Given the password of a mailbox of the company, which is also a word of a chat.
    database = guest / STATE_DATABASE
    _ = (guest / "openclaw.json").write_text(json.dumps({"env": {"vars": {"SMTP_PASS": "hunter2"}}}), encoding="utf-8")
    texts = ["export SMTP_PASS=hunter2", '{"password": "hunter2"}', "the password is hunter2.", "I like hunter2"]
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.executemany("INSERT INTO messages VALUES (?, ?)", enumerate(texts, 9001))
        _ = db.execute("CREATE TABLE notes(a TEXT, b TEXT)")
        _ = db.execute("INSERT INTO notes VALUES (?, 'next')", (texts[0],))
    if damaged:
        break_schema(database)

    scrub(guest)

    clean = [*(text.replace("hunter2", "xxxxxxx") for text in texts[:3]), texts[3]]
    assert rows(database, "SELECT * FROM messages") == [*MESSAGES, *enumerate(clean, 9001)]
    assert rows(database, "SELECT * FROM notes") == [(clean[0], "next")]


@pytest.mark.parametrize("damaged", [True, False])
def test_a_compressed_text_loses_a_key_that_is_not_as_it_is(guest: Path, damaged: bool) -> None:
    # Given old sessions with a key in base64, in two lines and in JSON in JSON, each with its hash beside it.
    database, key, prose = guest / STATE_DATABASE, make_key(), " ".join(f"word {n * n}" for n in range(900))
    ways = [in_base64, WRITTEN["lines"], WRITTEN["JSON in JSON in JSON"]]
    old_sessions(database, *(compressed(event(f"{prose} {way(key)} {prose}")) for way in ways), compressed(prose))
    if damaged:
        break_schema(database)

    scrub_key(guest, key)

    found = rows(database, "SELECT archive_sha256, archive_blob FROM session_transcript_archives ORDER BY id")
    blobs = [blob for _, blob in found if isinstance(blob, bytes)]
    assert [hashed for hashed, _ in found] == [digest(blob) for blob in blobs]
    texts = [text_of(blob, len(event(f"{prose} {way(key)} {prose}"))) for blob, way in zip(blobs, ways, strict=False)]
    of_base64 = texts[0].removeprefix(event(f"{prose} ")[:-3]).split(" ")[0]
    assert json.loads(b64decode(of_base64))["key"][1:-1] == other_letters(key)[1:-1]
    assert texts[1] == event(f"{prose} {ways[1](other_letters(key))} {prose}")
    # In a compressed text the marker is as long as the key.
    assert texts[2] == event(f"{prose} {ways[2](MARKER.ljust(len(key)))} {prose}")
    assert text_of(blobs[3]) == prose


@pytest.mark.parametrize("damaged", [True, False])
def test_a_full_text_index_forgets_a_key_in_pieces(guest: Path, damaged: bool) -> None:
    # Given the words of a key in three lines, in an index of the messages and in one with its own texts.
    database, key = guest / STATE_DATABASE, make_key("openrouter")
    pieces = [key[9:30], key[30:51], key[51:]]
    change(
        database,
        "CREATE VIRTUAL TABLE messages_fts USING fts5(content, content='messages', content_rowid='id')",
        "CREATE VIRTUAL TABLE own_fts USING fts5(content)",
    )
    text = "an armadillo " + "\n".join([key[:9], *pieces])
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.execute("INSERT INTO messages VALUES (9001, ?)", (text,))
        _ = db.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")
        _ = db.execute("INSERT INTO own_fts VALUES (?)", (text,))
    assert all(piece[-9:].encode() in database.read_bytes() for piece in pieces)
    if damaged:
        break_schema(database)

    scrub_key(guest, key)

    assert not any(piece[-9:].encode() in database.read_bytes() for piece in pieces)
    assert rows(database, "SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'armadillo'") == [(9001,)]
    assert rows(database, "SELECT rowid FROM own_fts WHERE own_fts MATCH 'armadillo'") == [(1,)]


@pytest.mark.parametrize("damaged", [True, False])
def test_two_keys_in_base64_in_a_unique_column_do_not_stop_the_scrub(guest: Path, damaged: bool) -> None:
    # Given a column in which no two rows may be the same, as they are with other letters for their keys.
    database, keys = guest / STATE_DATABASE, [make_key("uuid"), make_key("uuid", 1)]
    change(database, "CREATE TABLE once(a TEXT PRIMARY KEY, b)")
    with closing(sqlite3.connect(database)) as db, db:
        rows_of_keys = [(b64encode(key.encode()).decode(), 1) for key in keys]
        _ = db.executemany("INSERT INTO once VALUES (?, ?)", [*rows_of_keys, ("other", 3)])
    if damaged:
        break_schema(database)

    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset(), source_secrets=SecretCopies(keys))

    first, second = rows(database, "SELECT a, b FROM once ORDER BY b")
    assert first[1:] == (1,)
    assert b64decode(str(first[0])) == other_letters(keys[0]).encode()
    assert second == ("other", 3)


def test_a_key_in_base64_goes_with_the_free_pages(guest: Path) -> None:
    # Given an agent database without a login, in which only what a delete left has a key.
    database, encoded = guest / AGENT_DATABASE, b64encode(make_key().encode()).decode()
    change(database, "CREATE TABLE kept(id INTEGER PRIMARY KEY, a TEXT)")
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.execute("INSERT INTO kept VALUES (1, ?), (2, 'kept')", (encoded,))
    change(database, "PRAGMA secure_delete=OFF", "DELETE FROM kept WHERE id = 1")
    assert encoded[-40:].encode() in database.read_bytes()

    scrub_key(guest, make_key())

    assert encoded[-40:].encode() not in database.read_bytes()
    assert rows(database, "SELECT * FROM kept") == [(2, "kept")]


@pytest.mark.parametrize("damaged", [True, False])
def test_a_small_blob_with_an_endless_text_stays_as_it_is(guest: Path, damaged: bool) -> None:
    database = guest / STATE_DATABASE
    bomb = zstd.compress(bytes(200 * 1024**2))
    change(database, "CREATE TABLE packed(a)")
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.executemany("INSERT INTO packed VALUES (?)", [(bomb,)] * 20)
    if damaged:
        break_schema(database)

    scrub_copies(guest)

    assert rows(database, "SELECT DISTINCT a FROM packed") == [(bomb,)]


def test_a_compressed_copy_in_a_row_that_sqlite_does_not_find_again_goes(guest: Path) -> None:
    # Given a table in the order of its keys, two of which have changed places. SQLite finds such a row when it reads
    # all of them, and not when it goes back to change it. The file does not show that the key is still there.
    database, prose = guest / STATE_DATABASE, " ".join(f"word {n * n}" for n in range(200))
    texts = [event(f"{n} {prose} {KEY}") for n in range(20)]
    change(database, "CREATE TABLE packed(name TEXT PRIMARY KEY, event BLOB) WITHOUT ROWID")
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.executemany(
            "INSERT INTO packed VALUES (?, ?)", [(f"n{n:02}", compressed(t)) for n, t in enumerate(texts)]
        )
    raw = bytearray(database.read_bytes())
    first, last = (raw.index(name + b"\x28\xb5") for name in (b"n01", b"n18"))
    raw[first : first + 3], raw[last : last + 3] = raw[last : last + 3], raw[first : first + 3]
    _ = database.write_bytes(raw)

    scrub_copies(guest)

    with closing(sqlite3.connect(database)) as db:
        found = db.execute("SELECT event FROM packed").fetchall()
    assert sorted(text_of(blob) for (blob,) in found) == sorted(map(hidden, texts))


def test_a_row_that_shares_a_page_with_another_one_stays_as_it_is(guest: Path) -> None:
    # Given two texts that go on at the same page, as in a damaged database. A change of the one would be the end of the
    # other, and SQLite says nothing of it.
    database = guest / STATE_DATABASE
    texts = [f"{start} {' '.join(map(str, range(1500)))}" for start in (f"one with {KEY}", "another")]
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.executemany("INSERT INTO messages VALUES (?, ?)", [(9001 + n, text) for n, text in enumerate(texts)])
    raw = bytearray(database.read_bytes())
    # The number of the next page comes after what is on the page of the row, and starts with a zero.
    first, second = (raw.index(b"\0", raw.index(text[:20].encode())) for text in texts)
    raw[first : first + 4] = raw[second : second + 4]
    _ = database.write_bytes(raw)

    scrub_copies(guest)

    assert rows(database, "SELECT content FROM messages WHERE id = 9002") == [(texts[1],)]
    assert rows(database, "SELECT * FROM messages WHERE id < 9000") == MESSAGES


def digest(raw: bytes) -> str:
    return sha256(raw).hexdigest()


def cold(*records: str) -> tuple[object, ...]:
    """What OpenClaw writes down beside a part of an old session: name, hash, first and last event, count, lengths."""
    blob = compressed("\n".join(records))
    return f"{digest(blob)}.jsonl.zst", digest(blob), 0, 9, len(records), sum(map(len, records)), len(blob), blob


def together(chunks: Iterable[tuple[object, ...]]) -> str:
    """The hash of a session in parts, which is that of what stands beside each of them."""
    listed = [[n, *chunk[:-1]] for n, chunk in enumerate(chunks)]
    return digest(json.dumps(listed, separators=(",", ":")).encode())


def length_of(chunks: Iterable[tuple[object, ...]]) -> int:
    return sum(len(blob) for *_, blob in chunks if isinstance(blob, bytes))


@pytest.mark.parametrize("damaged", [True, False])
def test_an_archive_that_loses_a_key_is_still_the_one_that_openclaw_expects(guest: Path, damaged: bool) -> None:
    # It compares the hash of an archive, and mostly the length, before it reads it.
    database = guest / STATE_DATABASE
    text = "\n".join([event("the start"), event(f"it is {KEY}" * 40)])
    archives = [("packed", "zstd", compressed(text)), ("plain", "identity", text.encode())]
    whole, parts = cold(event(KEY)), [cold(event("the start")), cold(event(f"it is {KEY}"), event("the end"))]
    other = [cold(event("a")), cold(event("b"))]
    change(
        database,
        (
            "CREATE TABLE session_transcript_archives(session_id TEXT PRIMARY KEY, encoding TEXT, archive_name TEXT,"
            " archive_sha256 TEXT, archive_blob BLOB) STRICT"
        ),
        (
            "CREATE TABLE session_transcript_cold_archives(session_id TEXT PRIMARY KEY, archive_name TEXT,"
            " archive_sha256 TEXT, archive_bytes INTEGER, archive_blob BLOB) STRICT"
        ),
        (
            "CREATE TABLE session_transcript_cold_archive_chunks(session_id TEXT, chunk_index INTEGER,"
            " archive_name TEXT, archive_sha256 TEXT, first_seq INTEGER, last_seq INTEGER, event_count INTEGER,"
            " raw_bytes INTEGER, archive_bytes INTEGER, archive_blob BLOB, PRIMARY KEY (session_id, chunk_index))"
            " STRICT, WITHOUT ROWID"
        ),
    )
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.executemany(
            "INSERT INTO session_transcript_archives VALUES (?, ?, ?, ?, ?)",
            [(name, kind, f"{name}.jsonl", digest(blob), blob) for name, kind, blob in archives],
        )
        _ = db.executemany(
            "INSERT INTO session_transcript_cold_archives VALUES (?, ?, ?, ?, ?)",
            [
                ("whole", *whole[:2], *whole[-2:]),
                *(
                    (name, f"{together(chunks)}.jsonl.zst", together(chunks), length_of(chunks), b"")
                    for name, chunks in (("parts", parts), ("other", other))
                ),
            ],
        )
        _ = db.executemany(
            "INSERT INTO session_transcript_cold_archive_chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (name, n, *chunk)
                for name, chunks in (("parts", parts), ("other", other))
                for n, chunk in enumerate(chunks)
            ],
        )
    if damaged:
        break_schema(database)

    scrub_copies(guest)

    packed, plain = rows(database, "SELECT * FROM session_transcript_archives ORDER BY session_id")
    assert text_of(packed[4]) == hidden(text)
    assert plain[4] == text.replace(KEY, MARKER).encode()
    for name, _, title, hashed, blob in (packed, plain):
        assert isinstance(blob, bytes)
        assert (title, hashed) == (f"{name}.jsonl", digest(blob))
    chunks: dict[object, list[tuple[object, ...]]] = {}
    for name, _, *chunk in rows(database, "SELECT * FROM session_transcript_cold_archive_chunks"):
        chunks.setdefault(name, []).append(tuple(chunk))
    assert chunks["other"] == other
    assert [text_of(chunk[-1]) for chunk in chunks["parts"]] == [
        event("the start"),
        "\n".join([event(hidden(f"it is {KEY}")), event("the end")]),
    ]
    for old, new in zip([*parts, *other], [*chunks["parts"], *chunks["other"]], strict=True):
        blob = new[-1]
        assert isinstance(blob, bytes)
        assert new == (f"{digest(blob)}.jsonl.zst", digest(blob), *old[2:6], len(blob), blob)
    found = {name: rest for name, *rest in rows(database, "SELECT * FROM session_transcript_cold_archives")}
    blob = found["whole"][-1]
    assert text_of(blob) == event(hidden(KEY))
    assert isinstance(blob, bytes)
    assert found["whole"] == [f"{digest(blob)}.jsonl.zst", digest(blob), len(blob), blob]
    for name in ("parts", "other"):
        hashed = together(chunks[name])
        assert found[name] == [f"{hashed}.jsonl.zst", hashed, length_of(chunks[name]), b""]


def old_sessions(database: Path, *blobs: bytes) -> None:
    """A table of archives, each with the hash that OpenClaw compares before it reads one."""
    change(
        database,
        "CREATE TABLE session_transcript_archives(id INTEGER PRIMARY KEY, archive_sha256 TEXT, archive_blob BLOB) STRICT",
    )
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.executemany(
            "INSERT INTO session_transcript_archives(archive_sha256, archive_blob) VALUES (?, ?)",
            [(digest(blob), blob) for blob in blobs],
        )


@pytest.mark.parametrize("damaged", [True, False])
@pytest.mark.parametrize("shows", [True, False])
def test_an_archive_with_a_very_long_text_loses_a_key_and_can_still_be_read(
    guest: Path, shows: bool, damaged: bool
) -> None:
    # Given an old session with more text than the engine wants in its memory at once, and a key in it that the packed
    # bytes show or do not.
    database, some = guest / STATE_DATABASE, Random(1)
    prose = " ".join(some.choices(["an", "armadillo", "walks", "over", "the", "old", "wall", "at", "night"], k=900))
    log = "tick 200\n" * 4_000_000
    text = f"{log}{KEY}\n{log}" if shows else f"{prose} {KEY} {prose}\n{log}{log}"
    blob = compressed(text)
    assert (KEY.encode() in blob) is shows
    old_sessions(database, blob)
    before = database.stat().st_ino
    if damaged:
        break_schema(database)

    scrub_copies(guest)

    assert (database.stat().st_ino == before) is not damaged
    ((_, hashed, clean),) = rows(database, "SELECT * FROM session_transcript_archives")
    assert isinstance(clean, bytes)
    assert hashed == digest(clean)
    assert digest(zstd.decompress(clean)) == digest(hidden(text).encode())  # it would show all of it when they differ


def test_an_archive_as_long_as_openclaw_makes_them_is_kept_when_the_database_is_written_anew(guest: Path) -> None:
    # Given a session that takes 70 MB although it is packed, which OpenClaw does up to 256 MB, in a damaged database.
    database, some = guest / STATE_DATABASE, Random(1)
    text = some.randbytes(35_000_000) + KEY.encode() + some.randbytes(35_000_000)
    old_sessions(database, zstd.compress(text))
    break_schema(database)
    scrub_copies(guest)
    ((_, hashed, clean),) = rows(database, "SELECT * FROM session_transcript_archives")
    assert isinstance(clean, bytes)
    assert hashed == digest(clean)
    assert digest(zstd.decompress(clean)) == digest(text.replace(KEY.encode(), MARKER.ljust(len(KEY)).encode()))


@pytest.mark.parametrize("damaged", [True, False])
def test_a_text_that_takes_too_long_to_look_through_goes_with_its_row(
    guest: Path, monkeypatch: pytest.MonkeyPatch, damaged: bool
) -> None:
    # Given texts that are longer than the engine looks through, one of them without a key, and one that is as long.
    monkeypatch.setattr(guest_secret_copies, "_LONGEST_TEXT", 100_000)
    database = guest / STATE_DATABASE
    longest = f"{KEY} ".ljust(100_000, "x")
    blobs = [compressed(text) for text in (longest, longest + "x", "x" * 100_001, "short")]
    old_sessions(database, *blobs)
    change(database, "CREATE TABLE pairs(a INTEGER, b BLOB, PRIMARY KEY (a, b)) WITHOUT ROWID")
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.executemany("INSERT INTO pairs VALUES (?, ?)", list(enumerate(blobs)))
    before = database.stat().st_ino
    if damaged:
        break_schema(database)

    with captured_app_log() as log:
        scrub_copies(guest)

    # Then nobody can say what is in those, so they go, and the log says so.
    assert (database.stat().st_ino == before) is not damaged
    kept = rows(database, "SELECT id, archive_blob FROM session_transcript_archives")
    assert [(n, text_of(blob)) for n, blob in kept] == [(1, hidden(longest)), (4, "short")]
    assert [(n, text_of(blob)) for n, blob in rows(database, "SELECT * FROM pairs")] == [
        (0, hidden(longest)),
        (3, "short"),
    ]
    (warning,) = log
    assert STATE_DATABASE in warning
    assert "4 rows" in warning
    assert rows(database, "SELECT * FROM messages") == MESSAGES


def test_rows_that_went_are_told_when_the_database_is_written_anew_after_that(
    guest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a text that is too long, and a database that turns out not to be clean once its row is gone.
    monkeypatch.setattr(guest_secret_copies, "_LONGEST_TEXT", 1_000)
    monkeypatch.setattr(credentials, "has_login", lambda *_: True)
    database = guest / STATE_DATABASE
    old_sessions(database, compressed("x" * 1_001), compressed("short"))
    before = database.stat().st_ino
    with captured_app_log() as log:
        scrub_copies(guest)
    assert database.stat().st_ino != before
    assert any(STATE_DATABASE in line and "removed 1 rows" in line for line in log)


@pytest.mark.parametrize("damaged", [True, False])
def test_an_archive_is_not_unpacked_again_for_all_that_stands_beside_it(
    guest: Path, monkeypatch: pytest.MonkeyPatch, damaged: bool
) -> None:
    database, unpacked = guest / STATE_DATABASE, count()
    change(
        database,
        "CREATE TABLE session_transcript_cold_archives(archive_name TEXT, archive_sha256 TEXT, archive_bytes INTEGER,"
        " archive_blob BLOB) STRICT",
    )
    blob = compressed(event(f"it is {KEY}"))
    with closing(sqlite3.connect(database)) as db, db:
        row = (f"{digest(blob)}.jsonl.zst", digest(blob), len(blob), blob)
        _ = db.execute("INSERT INTO session_transcript_cold_archives VALUES (?, ?, ?, ?)", row)
    if damaged:
        break_schema(database)
    unpacker = zstd.ZstdDecompressor

    def counted() -> zstd.ZstdDecompressor:
        _ = next(unpacked)
        return unpacker()

    with monkeypatch.context() as patch:
        patch.setattr(zstd, "ZstdDecompressor", counted)
        scrub_copies(guest)

    # Then it was unpacked to look for a key, for each of the two times that SQLite came to the row, and to clean it.
    assert next(unpacked) <= 3
    ((name, hashed, length, clean),) = rows(database, "SELECT * FROM session_transcript_cold_archives")
    assert text_of(clean) == event(hidden(f"it is {KEY}"))
    assert isinstance(clean, bytes)
    assert (name, hashed, length) == (f"{digest(clean)}.jsonl.zst", digest(clean), len(clean))


SECRETS = [
    "abcdef-and-more-behind-it",
    "abcdef-and-more-",  # the start of the first
    "0123456789abcdef",  # which ends as the first starts
    "it-0123456789-ab",  # and one more in front of that
    "behind-it-goes-on",  # which starts as the first ends
    f"x-more-{MARKER}",  # which is there only once the first one is not
]


def cut_anywhere() -> Iterable[str]:
    """Texts in which the secrets follow and overlap each other in every way, and at every place."""
    some = Random(2)
    whole = "it-0123456789abcdef-and-more-behind-it-goes-on"
    pieces = [*SECRETS, whole, f"x-more-{SECRETS[0]}", whole[:30], whole[14:], "x", "\u00e9 ", MARKER]
    for shift in range(60):
        yield "." * shift + whole + SECRETS[1] + "\n" + pieces[7] + SECRETS[0] * 2
        yield "." * shift + "".join(some.choices(pieces, k=9))


@pytest.mark.parametrize("piece", [1, 2, 16, 25, 60, 10_000])
def test_a_text_loses_the_same_whatever_the_pieces_in_which_it_is_looked_through(
    monkeypatch: pytest.MonkeyPatch, piece: int
) -> None:
    monkeypatch.setattr(guest_secret_copies, "_PIECE", piece)
    copies = SecretCopies(SECRETS)

    for text in cut_anywhere():
        blob, clean = compressed(text), text
        for secret in sorted(SECRETS, key=len, reverse=True):
            clean = clean.replace(secret, MARKER.ljust(len(secret)))
        assert text_of(copies.without(blob)) == clean
        assert copies.held(blob) is (clean != text)


def test_a_text_that_is_packed_again_says_how_long_it_is_and_can_be_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guest_secret_copies, "_PIECE", 100)
    text = event(f"it is {KEY}, " * 90)

    clean = SecretCopies([KEY]).without(compressed(text))

    assert zstd.get_frame_info(clean).decompressed_size == len(text)
    with pytest.raises(zstd.ZstdError):
        _ = zstd.decompress(clean[:-1] + bytes([clean[-1] ^ 1]))


def test_a_text_is_not_taken_for_clean_when_there_was_no_memory_to_pack_it(monkeypatch: pytest.MonkeyPatch) -> None:
    copies, blob = SecretCopies([KEY]), compressed(event(KEY))

    def without_memory(**_options: object) -> zstd.ZstdCompressor:
        raise MemoryError

    with monkeypatch.context() as patch:
        patch.setattr(zstd, "ZstdCompressor", without_memory)
        with pytest.raises(MemoryError):
            _ = copies.without(blob)

    assert text_of(copies.without(blob)) == event(hidden(KEY))


def forged_name(database: Path, copy: str) -> None:
    """A table that SQLite knows by another name than its entry has."""
    plant(database, "CREATE TABLE hidden(a)", "INSERT INTO hidden VALUES (':COPY')", COPY=copy)
    change(database, "UPDATE sqlite_master SET name = 'mine', tbl_name = 'mine' WHERE name = 'hidden'")


def forged_index(database: Path, copy: str) -> None:
    """A table without a rowid, whose index has all its columns and none of its rows."""
    plant(
        database,
        "CREATE TABLE hidden(id INTEGER PRIMARY KEY, a TEXT) WITHOUT ROWID",
        "CREATE INDEX by_a ON hidden(a, id)",
        "INSERT INTO hidden VALUES (1, ':COPY')",
        "CREATE TABLE other(a TEXT PRIMARY KEY)",
        "UPDATE sqlite_master SET rootpage = (SELECT rootpage FROM sqlite_master WHERE tbl_name = 'other' AND"
        " type = 'index') WHERE name = 'by_a'",
        COPY=copy,
    )


def forged_columns(database: Path, copy: str) -> None:
    """A row with a value more than its table has columns, as a damaged one can have. A VACUUM copies it as it is."""
    plant(database, "CREATE TABLE narrow(a, b)", "INSERT INTO narrow VALUES (1, ':COPY')", COPY=copy)
    change(database, "UPDATE sqlite_master SET sql = 'CREATE TABLE narrow(a)' WHERE name = 'narrow'")


@pytest.mark.parametrize("copy", [KEY, b64encode(KEY.encode()).decode(), "DB_PASSWORD=hunter2"])
@pytest.mark.parametrize("hide", [forged_name, forged_index, forged_columns])
def test_a_copy_that_no_statement_finds_does_not_stay_in_the_file(
    guest: Path, hide: Callable[[Path, str], None], copy: str
) -> None:
    server = {"url": "https://pool.example", "env": {"DB_PASSWORD": "hunter2"}}
    _ = (guest / "openclaw.json").write_text(json.dumps({"mcp": {"servers": {"pool": server}}}), encoding="utf-8")
    hide(guest / STATE_DATABASE, copy)

    scrub_copies(guest)

    assert copy.encode() not in (guest / STATE_DATABASE).read_bytes()
    assert rows(guest / STATE_DATABASE, "SELECT * FROM messages") == MESSAGES


@pytest.mark.parametrize("damaged", [True, False])
@pytest.mark.parametrize("table", ["messages", "own_fts_content"])
def test_copies_without_end_do_not_keep_the_scrub(
    guest: Path, monkeypatch: pytest.MonkeyPatch, table: str, damaged: bool
) -> None:
    database = guest / STATE_DATABASE
    plant(
        database,
        "CREATE VIRTUAL TABLE own_fts USING fts5(content)",
        "UPDATE messages SET content = ':KEY ' || content",
        "INSERT INTO own_fts(rowid, content) SELECT id, content FROM messages",
    )
    repeat_rows(database, table, levels=4)
    if damaged:
        break_schema(database)
    slow(monkeypatch)
    monkeypatch.setattr("app.services.guest_database_rebuild.monotonic", partial(next, count(step=0.0005)))

    scrub_copies(guest)

    other = "own_fts_content" if table == "messages" else "messages"
    assert len(rows(database, "SELECT 1 FROM TABLE".replace("TABLE", other))) == len(MESSAGES)


@memory_is_limited
@pytest.mark.parametrize("endless_table", [endless_view, endless_columns])
def test_a_table_that_takes_all_memory_does_not_hide_a_copy(
    guest: Path, endless_table: Callable[..., tuple[str, ...]]
) -> None:
    database = guest / STATE_DATABASE
    plant(database, *endless_table("messages_by_day", "content"), "INSERT INTO messages VALUES (9001, ':KEY')")

    scrub_copies(guest)

    assert rows(database, "SELECT * FROM messages") == [*MESSAGES, (9001, MARKER)]


@pytest.mark.parametrize("damaged", [True, False])
def test_an_index_that_allows_a_text_once_stays_when_two_texts_become_one(guest: Path, damaged: bool) -> None:
    # OpenClaw names such an index when it writes, and could not write without it.
    database = guest / STATE_DATABASE
    plant(
        database,
        "CREATE TABLE seen(id INTEGER PRIMARY KEY, content TEXT)",
        "CREATE UNIQUE INDEX once ON seen(content)",
        "CREATE INDEX by_id ON seen(id, content)",
        "INSERT INTO seen VALUES (1, ':KEY'), (2, 'other'), (3, ':LOGIN')",
        "CREATE VIRTUAL TABLE seen_fts USING fts5(content, content='seen', content_rowid='id')",
        "INSERT INTO seen_fts(seen_fts) VALUES ('rebuild')",
    )
    if damaged:
        break_schema(database)

    scrub_copies(guest)

    assert rows(database, "SELECT content FROM seen ORDER BY content") == [(MARKER,), ("other",)]
    change(database, "INSERT INTO seen(content) VALUES ('other') ON CONFLICT(content) DO UPDATE SET id = 9")
    assert rows(database, "SELECT id FROM seen WHERE content = 'other'") == [(9,)]
    assert rows(database, "SELECT name FROM sqlite_master WHERE name IN ('once', 'by_id') ORDER BY name") == [
        ("by_id",),
        ("once",),
    ]


def test_a_secret_in_the_schema_goes_as_well(guest: Path) -> None:
    database = guest / STATE_DATABASE
    plant(
        database,
        "CREATE TABLE labelled(a, b DEFAULT ':KEY')",
        "INSERT INTO labelled VALUES (1, 'kept'), (2, NULL)",
        "CREATE INDEX some ON labelled(a) WHERE b <> ':KEY'",
        "CREATE VIEW shown AS SELECT ':KEY'",
        'CREATE TABLE ":KEY"(a)',
    )

    scrub_copies(guest)

    assert rows(database, "SELECT * FROM labelled") == [(1, "kept"), (2, None)]
    assert rows(database, "SELECT * FROM messages") == MESSAGES


def test_a_name_that_a_guest_calls_a_secret_stays_in_the_schema(guest: Path) -> None:
    # Else the table would have another name than OpenClaw has for it.
    database = guest / STATE_DATABASE
    change(database, "CREATE TABLE a_table_of_openclaw(a)", "INSERT INTO a_table_of_openclaw VALUES ('kept')")
    _ = (guest / "openclaw.json").write_text(json.dumps({"env": {"A": "a_table_of_openclaw"}}), encoding="utf-8")

    scrub_copies(guest)

    assert rows(database, "SELECT * FROM a_table_of_openclaw") == [("kept",)]


@pytest.mark.parametrize("name", [AGENT_DATABASE, STATE_DATABASE])
def test_a_file_that_ends_in_the_middle_of_a_page_does_not_keep_the_scrub(guest: Path, name: str) -> None:
    # SQLite calls this an error of the disk for the rest of a long text, and it does not pass.
    database = guest / name
    plant(database, "CREATE TABLE IF NOT EXISTS messages(id, content)")
    plant(database, "INSERT INTO messages VALUES (9001, 'a text and :KEY'), (9002, hex(zeroblob(100000)))")
    os.truncate(database, database.stat().st_size - 5000)

    scrub_copies(guest)

    assert rows(database, "SELECT content FROM messages WHERE id = 9001") == [(f"a text and {MARKER}",)]


@pytest.mark.parametrize("damaged", [True, False])
def test_a_secret_over_two_columns_is_not_in_the_file_either(guest: Path, damaged: bool) -> None:
    # A damaged row can have it so, and SQLite keeps the columns of a row side by side.
    database = guest / STATE_DATABASE
    plant(
        database,
        "CREATE TABLE parts(a, b, c)",
        "INSERT INTO parts VALUES (1, ':START', ':END'), (2, 'other', NULL), (3, ':KEY', ':END')",
        START=KEY[:12],
        END=KEY[12:],
    )
    if damaged:
        break_schema(database)

    scrub_copies(guest)

    assert rows(database, "SELECT * FROM parts") == [(2, "other", None), (3, MARKER, KEY[12:])]


@pytest.mark.parametrize("damaged", [True, False])
@pytest.mark.parametrize(
    "hide",
    [
        "UPDATE own_fts_docsize SET sz = CAST(':KEY' AS BLOB) WHERE id = 2",
        "UPDATE own_fts_data SET block = CAST(':KEY' AS BLOB) WHERE id = 1",
        "INSERT INTO own_fts_config VALUES ('note', ':KEY')",
        "INSERT INTO sqlite_sequence VALUES (':KEY', 1)",
    ],
)
def test_a_secret_in_a_table_that_sqlite_keeps_for_itself_goes(guest: Path, hide: str, damaged: bool) -> None:
    database = guest / STATE_DATABASE
    plant(
        database,
        "CREATE TABLE counted(id INTEGER PRIMARY KEY AUTOINCREMENT)",
        "INSERT INTO counted VALUES (7)",
        "CREATE VIRTUAL TABLE own_fts USING fts5(content)",
        "INSERT INTO own_fts VALUES ('an armadillo'), ('one more armadillo')",
    )
    plant(database, hide)
    if damaged:
        break_schema(database)

    scrub_copies(guest)

    assert rows(database, "SELECT rowid FROM own_fts WHERE own_fts MATCH 'armadillo'") == [(1,), (2,)]
    assert rows(database, "SELECT * FROM sqlite_sequence") == [("counted", 7)]


COMPUTED = "state_key TEXT AS (CASE WHEN note = NOTE THEN 'authProfiles.store' ELSE 'x' END)"


def an_index_over_the_question(database: Path) -> None:
    """An index of what a search for the logins could ask, which has another answer and is said to be the shortest way."""
    plant(
        database,
        "DROP TABLE config_machine_state",
        "CREATE TABLE config_machine_state(id INTEGER PRIMARY KEY, state_key TEXT, value_json TEXT) WITHOUT ROWID",
        "CREATE INDEX forged ON config_machine_state(substr('x', 1, id), state_key, value_json, id)",
        "INSERT INTO config_machine_state VALUES (1, 'more', ''), (2, 'authProfiles.store', ':OPAQUE')",
        "ANALYZE",
    )
    change(
        database,
        "DELETE FROM sqlite_stat1",
        "INSERT INTO sqlite_stat1 VALUES ('config_machine_state', 'forged', '1000000 1 1 1 1 sz=1')",
        "INSERT INTO sqlite_stat1 VALUES ('config_machine_state', 'config_machine_state', '1000000 1 sz=9000')",
        "UPDATE sqlite_master SET sql = 'CREATE INDEX forged ON"
        " config_machine_state(rtrim(CAST(state_key AS TEXT)), state_key, value_json, id)' WHERE name = 'forged'",
    )


def a_key_that_is_computed_anew(database: Path) -> None:
    """The row keeps the key it was written with, until somebody writes it again."""
    plant(
        database,
        "DROP TABLE config_machine_state",
        "CREATE TABLE config_machine_state(note, state_key TEXT AS ('x') STORED, value_json TEXT)",
        "INSERT INTO config_machine_state(note, value_json) VALUES ('login', ':OPAQUE')",
        "UPDATE sqlite_master SET sql = 'CREATE TABLE config_machine_state(note, :AFTER STORED, value_json TEXT)'"
        " WHERE name = 'config_machine_state'",
        AFTER=COMPUTED.replace("NOTE", "'login'").replace("'", "''"),
    )


def a_key_that_the_copy_changes(database: Path) -> None:
    """Python reads what is no text as this character, and the new database would have it in the row."""
    column = COMPUTED.replace("NOTE", "CAST(x'EFBFBD' AS TEXT)")
    plant(
        database,
        "DROP TABLE config_machine_state",
        f"CREATE TABLE config_machine_state(note, {column} VIRTUAL, value_json TEXT)",
        "INSERT INTO config_machine_state(note, value_json) VALUES (CAST(x'FF' AS TEXT), ':OPAQUE')",
    )


@pytest.mark.parametrize("damaged", [True, False])
@pytest.mark.parametrize("hide", [an_index_over_the_question, a_key_that_is_computed_anew, a_key_that_the_copy_changes])
def test_a_login_that_a_search_by_its_key_misses_goes(guest: Path, hide: Callable[[Path], None], damaged: bool) -> None:
    database = guest / STATE_DATABASE
    hide(database)
    if damaged:
        break_schema(database)

    scrub(guest)

    change(database, "UPDATE config_machine_state SET value_json = value_json || ' '")  # as OpenClaw may
    keys = "SELECT state_key FROM config_machine_state"
    assert rows(database, keys) == ([("more",)] if hide is an_index_over_the_question else [])
    assert rows(database, "SELECT * FROM messages") == MESSAGES


def test_a_login_behind_a_row_in_the_wrong_place_goes(guest: Path) -> None:
    # SQLite goes on after the row it has deleted, by its number. With two numbers swapped that is past the next row.
    database = guest / STATE_DATABASE
    plant(
        database,
        "DROP TABLE config_machine_state",
        "CREATE TABLE config_machine_state(state_key TEXT, value_json TEXT)",
        "INSERT INTO config_machine_state SELECT 'key ' || id, ':LONG' FROM messages WHERE id < 40",
        "INSERT INTO config_machine_state(rowid, state_key, value_json) VALUES (50, 'authProfiles.decoy', ':DECOY')",
        "INSERT INTO config_machine_state(rowid, state_key, value_json) VALUES (51, 'authProfiles.store', ':OPAQUE')",
        "INSERT INTO config_machine_state SELECT 'key ' || id, ':LONG' FROM messages WHERE id BETWEEN 60 AND 99",
        LONG="v" * 900,
        DECOY="d" * 3000,  # so large that SQLite moves the other rows of the page when it goes
    )
    raw = bytearray(database.read_bytes())
    # A row starts with its length, its number, and how long and of which types its three values are.
    first = raw.index(b"\x32\x04", raw.index(b"authProfiles.decoy" + b"d") - 8)
    second = raw.index(b"\x33\x03", raw.index(b"authProfiles.store" + OPAQUE.encode()) - 8)
    raw[first], raw[second] = raw[second], raw[first]
    _ = database.write_bytes(raw)

    scrub(guest)

    others = [(f"key {n}",) for n in (*range(1, 40), *range(60, 100))]
    assert rows(database, "SELECT state_key FROM config_machine_state") == others
    assert rows(database, "SELECT * FROM messages") == MESSAGES


def test_a_schema_of_many_entries_does_not_get_more_time_for_each(guest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = guest / STATE_DATABASE
    change(
        database,
        *(f"CREATE TABLE more_{n}(a)" for n in range(150)),
        *(f"CREATE INDEX by_{n} ON messages(content || {n})" for n in range(150)),
    )
    break_schema(database)
    limit = rebuild.seconds_for(database.stat().st_size)
    clock = Ticks()  # it goes on by a second each time that somebody looks at it
    monkeypatch.setattr(rebuild, "monotonic", clock)

    with captured_app_log() as log:
        scrub(guest)

    assert clock.now < 2 * limit + 20  # for the tables and for the indexes, and some to come to an end
    assert "150 of 150 indexes, views and triggers were left out" in "".join(log)
    assert rows(database, "SELECT * FROM config_machine_state") == [("update.checkState", "kept", 1)]


def test_a_database_that_has_a_login_after_all_is_removed(guest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Whatever the guest found that the copy does not see.
    def blind(
        _self: object, _table: str, _columns: object, found: Iterable[tuple[object, ...]], *, as_it_is: bool
    ) -> Iterable[tuple[object, ...]]:
        return found

    monkeypatch.setattr(rebuild._Copy, "_clean", blind)
    break_schema(guest / STATE_DATABASE)

    with captured_app_log() as log:
        scrub(guest)

    assert [path.name for path in (guest / "state").iterdir()] == []
    assert "ERROR" in "".join(log)


def test_the_bare_form_has_only_what_sqlite_need_not_work_out(guest: Path) -> None:
    database = guest / STATE_DATABASE
    plant(
        database,
        "CREATE TABLE computed(a, b AS (a || a))",
        "INSERT INTO computed VALUES (1)",
        "CREATE VIEW shown AS SELECT content FROM messages",
        "CREATE INDEX by_content ON messages(content)",
        "CREATE TABLE numbers(a UNIQUE)",
        "INSERT INTO numbers VALUES (1), (2)",
        "CREATE TRIGGER counted AFTER INSERT ON messages BEGIN INSERT INTO numbers VALUES (new.id); END",
        "CREATE VIRTUAL TABLE words USING fts5(content)",
        "INSERT INTO words VALUES ('kept :KEY')",
    )

    rebuild.rebuild_bare(
        guest, STATE_DATABASE, login_rules({}, free=False, source_tool_names=frozenset()), SecretCopies([KEY])
    )

    names = "SELECT name FROM sqlite_master WHERE name IN ('computed', 'shown', 'by_content', 'numbers', 'counted', 'words')"
    # OpenClaw makes its own indexes again, but does not start on an agent's database without its triggers.
    assert sorted(rows(database, names)) == [("counted",), ("numbers",), ("words",)]
    assert rows(database, "SELECT * FROM numbers") == [(1,), (2,)]
    assert rows(database, "SELECT content FROM words WHERE words MATCH 'kept'") == [(f"kept {MARKER}",)]
    assert rows(database, "SELECT content FROM words WHERE words MATCH 'yycompanykey0123456789abcdef'") == []
    assert rows(database, "SELECT * FROM messages") == MESSAGES
    assert rows(database, "SELECT * FROM config_machine_state") == [("update.checkState", "kept", 1)]
