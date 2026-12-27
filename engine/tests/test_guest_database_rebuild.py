"""The scrub ends without the logins, and with the history that can be read, whatever a guest did to its databases."""

import errno
import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterable
from compression import zstd
from contextlib import closing
from functools import partial
from itertools import chain, count, repeat
from pathlib import Path
from random import Random
from typing import override
from uuid import uuid4

import pytest
from pydantic import TypeAdapter

from app.services import (
    company_transfer_credentials as credentials,
    guest_database_rebuild as rebuild,
    guest_secret_copies,
    host_disk_headroom,
)
from app.services.guest_secret_copies import MARKER, SecretCopies
from app.services.storage_runtime.guest_sqlite import SIDECARS, GuestDatabase
from guest_config_fakes import (
    STATE_DATABASE,
    endless_columns,
    endless_view,
    memory_is_limited,
    repeat_rows,
    store_profiles,
)
from host_disk_fakes import Ticks, Usage, fake_disk, full_disk
from im_token_cache_fakes import captured_app_log

AGENT_DATABASE = "agents/main/agent/openclaw-agent.sqlite"
LOGIN = "zzloginmarker0123456789"  # one word, as a full-text index keeps it
KEY = "sk-Yycompanykey0123456789abcdef"
OPAQUE = '{"a": "short"}'  # a login in which nothing looks like a secret, so that only its key tells what it is
ROWS = TypeAdapter(list[tuple[object, ...]])
MESSAGES = [(n, f"message {n:05d} " + "x" * 200) for n in range(1, 3001)]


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
    """Overwrite the page that holds ``content``, and answer what was on it."""
    raw = bytearray(database.read_bytes())
    start = raw.index(content.encode()) // 4096 * 4096
    page = bytes(raw[start : start + 4096])
    raw[start : start + 4096] = b"\xff" * 4096
    database.write_bytes(raw)
    return page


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
    monkeypatch.setattr(credentials, "monotonic", partial(next, count(step=10)))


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
