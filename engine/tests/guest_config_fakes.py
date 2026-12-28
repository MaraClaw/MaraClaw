"""Seams for the guest-config lane tests: a detector of blocking calls, a guest root, and models to write."""

import asyncio
import builtins
import io
import json
import os
import sqlite3
import struct
import threading
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, Self
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.config import get_settings
from app.core.json_types import JsonObject
from app.core.security import encrypt_data
from app.core.stored_credentials import seal_credential
from app.core.thread_lanes import ThreadLane
from app.dao.credential_contexts import model_key_context
from app.records.llm import LLMModelRecord
from app.services import agent_manager as manager_module, enterprise_llm
from app.services.agent_manager import AgentManager
from app.services.isolated_calls import IsolatedCalls
from app.services.storage_runtime.guest_sqlite import GuestDatabase

LANE_THREAD_PREFIX = "guest-config-lane"
BLOCKING_CALLS = frozenset({"_atomic_write_json", "open_guest_database"})
STATE_DATABASE = "state/openclaw.sqlite"
HAND_OFF_FILES = ("agents/main/agent/auth-profiles.json", "credentials/oauth.json")
ROW_ACCESS = "engine-test-access"
# What a guest holds after an import before access-only logins: an older access token, with the refresh token it kept.
STALE_XAI = {
    "type": "oauth",
    "provider": "xai",
    "access": "older-access",
    "refresh": "older-refresh",
    "expires": 1,
    "clientId": "client",
}


class CallsInThisProcess:
    """`IsolatedCalls` without the other process, for a test that replaces something which that one would not see."""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_error: object) -> None:
        """There is no process to end."""

    def call[**P, T](self, _seconds: float, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        return function(*args, **kwargs)


@dataclass(slots=True)
class BlockingCalls:
    """Each blocking call a guest configuration write makes, and whether a running event loop shared its thread."""

    on_loop: list[str] = field(default_factory=list)
    threads: list[tuple[str, str]] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    written: list[Path] = field(default_factory=list)

    def note(self, call: str, target: Path | None = None) -> None:
        if target is not None:
            self.written.append(target)
        try:
            _ = asyncio.get_running_loop()
        except RuntimeError:
            self.threads.append((call, threading.current_thread().name))
        else:
            self.on_loop.append(call)
        self.order.append(call)

    def reset(self) -> None:
        self.on_loop.clear()
        self.threads.clear()
        self.order.clear()
        self.written.clear()

    def assert_off_the_loop(self) -> None:
        """Fails when a call ran beside a running loop, off the lane, or when none ran at all."""
        assert self.on_loop == []
        assert self.threads
        assert all(thread.startswith(LANE_THREAD_PREFIX) for _, thread in self.threads)

    def assert_only_on_the_lane(self) -> None:
        """Also fails when no config was written or the guest's state database was never looked for."""
        self.assert_off_the_loop()
        assert {call for call, _ in self.threads} == BLOCKING_CALLS


@pytest.fixture
def blocking(monkeypatch: pytest.MonkeyPatch) -> BlockingCalls:
    calls = BlockingCalls()
    write = AgentManager._atomic_write_json
    find = manager_module.open_guest_database

    def watched_write(self: AgentManager, agent_dir: Path, relative: str, data: JsonObject) -> bool:
        calls.note("_atomic_write_json", agent_dir / relative)
        return write(self, agent_dir, relative, data)

    def watched_find(agent_dir: Path, relative: str) -> AbstractContextManager[GuestDatabase]:
        calls.note("open_guest_database")
        return find(agent_dir, relative)

    monkeypatch.setattr(AgentManager, "_atomic_write_json", watched_write)
    monkeypatch.setattr(manager_module, "open_guest_database", watched_find)
    return calls


@pytest.fixture
def guest_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """One directory per agent id under `tmp_path`, as the real manager lays them out, no stale fingerprints, no catalog."""
    monkeypatch.setattr(manager_module.agent_manager, "_agent_dir", lambda agent_id: tmp_path / str(agent_id))
    monkeypatch.setattr(enterprise_llm, "company_provider_catalog", AsyncMock(return_value=()))
    manager_module._guest_config_fingerprints.clear()
    return tmp_path


def act_before_open(monkeypatch: pytest.MonkeyPatch, name: str, act: Callable[[], object]) -> None:
    """The guest does ``act`` once, right before the engine first opens or lists ``name``: after all it checked."""
    waiting = [act]

    def patch(module: ModuleType, function: str) -> None:
        original = getattr(module, function)

        def opened(path: object, *args: object, **kwargs: object) -> object:
            if waiting and isinstance(path, (str, os.PathLike)) and Path(os.fsdecode(path)).name == name:
                _ = waiting.pop()()
            return original(path, *args, **kwargs)

        monkeypatch.setattr(module, function, opened)

    for module, function in ((os, "open"), (io, "open"), (builtins, "open"), (os, "scandir")):
        patch(module, function)


@dataclass(slots=True)
class Saturation:
    """Every thread and queue place of a lane taken by callers that stay parked until `release`."""

    parked: threading.Event
    callers: list[asyncio.Task[None]]

    async def release(self) -> None:
        self.parked.set()
        _ = await asyncio.gather(*self.callers)


def saturate(lane: ThreadLane, places: int) -> Saturation:
    """Park `places` callers on `lane`; eager tasks reach their thread or queue place before this returns."""
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    parked = threading.Event()

    def stay() -> None:
        assert parked.wait(10)

    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        return Saturation(parked, [asyncio.create_task(lane.run(stay)) for _ in range(places)])
    finally:
        loop.set_task_factory(previous)


def write_auth_store(agent_dir: Path, store: Mapping[str, object] | str) -> None:
    """Replace the guest's ``authProfiles.store`` row; a string is stored as it is, so it can be broken JSON.

    The table is OpenClaw 2026.12.1's own DDL, so a column the engine writes has to exist in it.
    """
    database = agent_dir / STATE_DATABASE
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.execute(
            "CREATE TABLE IF NOT EXISTS config_machine_state ("
            "state_key TEXT NOT NULL PRIMARY KEY, value_json TEXT NOT NULL, updated_at_ms INTEGER NOT NULL) STRICT"
        )
        _ = db.execute(
            "INSERT OR REPLACE INTO config_machine_state VALUES ('authProfiles.store', ?, 1)",
            (store if isinstance(store, str) else json.dumps(store),),
        )


def store_profiles(agent_dir: Path, *profile_ids: str, access: str = ROW_ACCESS) -> None:
    """The state database of a guest that holds the current, access-only login of each profile id."""
    profiles = {
        profile_id: {
            "type": "oauth",
            "provider": profile_id.split(":")[0],
            "access": access,
            "expires": 1,
            "clientId": "client",
        }
        for profile_id in profile_ids
    }
    write_auth_store(agent_dir, {"version": 1, "profiles": profiles})


def auth_store_row(agent_dir: Path) -> tuple[str, int]:
    """The store row's JSON text and ``updated_at_ms``, from the file alone, whatever the guest has beside it."""
    with closing(sqlite3.connect(f"{(agent_dir / STATE_DATABASE).as_uri()}?immutable=1", uri=True)) as db:
        row = db.execute(
            "SELECT value_json, updated_at_ms FROM config_machine_state WHERE state_key = 'authProfiles.store'"
        ).fetchone()
    assert row is not None
    return str(row[0]), int(row[1])


def stored_profiles(agent_dir: Path) -> dict[str, dict[str, Any]]:
    """The profiles the guest stores; none when it has no state database, or one without the auth store table."""
    if not (agent_dir / STATE_DATABASE).exists():
        return {}
    try:
        return json.loads(auth_store_row(agent_dir)[0])["profiles"]
    except sqlite3.OperationalError:
        return {}


def _names(other: Path, page_size: int) -> bytes:
    """How the journal of a transaction over several databases ends: with the path of the journal they share."""
    name = os.fsencode(other)
    end = struct.pack(">I", 0x40000000 // page_size + 1) + name + struct.pack(">II", len(name), sum(name))
    return end + bytes.fromhex("d9d505f920a163d7")


def plant_journal(database: Path, other: Path) -> None:
    """A journal that SQLite rolls back at the next write of ``database``, and that has it delete ``other`` then.

    SQLite 3.46, the one of the production image, does so; 3.54, the one of uv's Python, does not.
    """
    with closing(sqlite3.connect(database, isolation_level=None)) as db:
        _ = db.execute("PRAGMA synchronous=OFF")
        _ = db.execute("BEGIN IMMEDIATE")
        _ = db.execute("PRAGMA user_version = 99")
        journal = database.with_name(f"{database.name}-journal")
        started = journal.read_bytes()
        _ = db.execute("ROLLBACK")
        (page_size,) = db.execute("PRAGMA page_size").fetchone()
    _ = journal.write_bytes(started + _names(other, page_size))


def plant_journal_with_nothing_to_roll_back(database: Path, other: Path) -> None:
    """One that names ``other`` as well, after a header that no SQLite takes for one."""
    _ = database.with_name(f"{database.name}-journal").write_bytes(b"x" * 512 + _names(other, 4096))


def leave_a_change_half_done(database: Path) -> None:
    """What a guest leaves that is killed while it makes each "before" in the 200 rows of a table a "behind".

    Some pages of the database are the new ones, and its journal has what was there.
    """
    with closing(sqlite3.connect(database, isolation_level=None)) as db:
        _ = db.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)")
        _ = db.executemany("INSERT INTO notes(body) VALUES (?)", [("before " * 300,)] * 200)
        for pragma in ("cache_size", "cache_spill"):  # so that a changed page is written at once
            _ = db.execute(f"PRAGMA {pragma} = 1").fetchall()
        _ = db.execute("BEGIN IMMEDIATE")
        _ = db.execute("UPDATE notes SET body = replace(body, 'before', 'behind')")
        left = {file: file.read_bytes() for file in (database, database.with_name(f"{database.name}-journal"))}
        _ = db.execute("ROLLBACK")
    for file, data in left.items():
        _ = file.write_bytes(data)


def plant_journal_of_a_long_database(database: Path, pages: int, page_size: int) -> None:
    """One that says how long the database was before a change, and has nothing else to take back."""
    header = bytes.fromhex("d9d505f920a163d7") + struct.pack(">IIIII", 0, 0, pages, 512, page_size)
    _ = database.with_name(f"{database.name}-journal").write_bytes(header.ljust(1024, b"\0"))


def plant_database_that_is_its_journal(database: Path, other: Path) -> None:
    """One file under both names that does the same, whatever is written after its end: SQLite cuts that off again."""
    pages, page_size = 2, 4096
    header = bytes.fromhex("d9d505f920a163d7") + struct.pack(">IIIII", 0xFFFFFFFF, 0, pages, 512, page_size)
    end = _names(other, page_size)
    _ = database.write_bytes(header.ljust(pages * page_size - len(end), b"\0") + end)
    database.with_name(f"{database.name}-journal").hardlink_to(database)


def archive_hand_off(agent_dir: Path) -> None:
    for relative in HAND_OFF_FILES:
        if (agent_dir / relative).exists():
            (agent_dir / relative).rename(agent_dir / f"{relative}.migrated-1")


def import_hand_off(agent_dir: Path) -> None:
    """What ``openclaw doctor --fix`` does with the hand-off files, as a real 2026.12.3 doctor did in its lab.

    It imports only the profiles whose id the store lacks and never replaces a stored one; an empty ``refresh`` leaves
    no ``refresh`` key; both files are archived.
    """
    hand_off = json.loads((agent_dir / HAND_OFF_FILES[0]).read_text(encoding="utf-8"))
    profiles = stored_profiles(agent_dir)
    for profile_id, profile in hand_off["profiles"].items():
        if profile_id not in profiles:
            profiles[profile_id] = {key: value for key, value in profile.items() if key != "refresh" or value}
    write_auth_store(agent_dir, {"version": 1, "profiles": profiles})
    archive_hand_off(agent_dir)


def guest_dir(root: Path, agent_id: UUID) -> Path:
    path = root / str(agent_id)
    path.mkdir(exist_ok=True)
    return path


def api_key_model(name: str, tenant_id: UUID | None = None) -> LLMModelRecord:
    model_id = uuid4()
    return LLMModelRecord(
        model_id, "anthropic", name, seal_credential("sk-test", model_key_context(tenant_id, model_id)), name, tenant_id
    )


def subscription_model(tenant_id: UUID | None = None) -> LLMModelRecord:
    """A Grok subscription row: its write also reads the guest's OAuth store (SQLite) and writes the profile files."""
    model_id = uuid4()
    return LLMModelRecord(
        model_id,
        "grok",
        "grok-4.8",
        encrypt_data("xai-access-token", get_settings().SECRET_KEY),
        "SuperGrok",
        tenant_id,
        refresh_token_encrypted=encrypt_data("refresh-token", get_settings().SECRET_KEY),
        token_expires_at=datetime.now(UTC) + timedelta(hours=2),
        auth_kind="grok_subscription",
    )


def repeat_rows(database: Path, table: str, levels: int = 1) -> None:
    """Make each row of ``table`` come up over a hundred times at each level, in a file that hardly grows.

    The guest can write such a file: every place for a child on the table's first page then leads to one page, a copy of
    what the first page was. The table must have more than one page.
    """
    with closing(sqlite3.connect(database)) as db:
        (root,) = db.execute("SELECT rootpage FROM sqlite_master WHERE name = ?", (table,)).fetchone()
    raw = bytearray(database.read_bytes())
    size = int.from_bytes(raw[16:18])
    start = (root - 1) * size
    assert raw[start] == 5  # a table's inner page
    cells = [
        int.from_bytes(raw[at : at + 2])
        for at in range(start + 12, start + 12 + 2 * int.from_bytes(raw[start + 3 : start + 5]), 2)
    ]
    for _ in range(levels):
        raw += raw[start : start + size]
        for at in (8, *cells):
            raw[start + at : start + at + 4] = (len(raw) // size).to_bytes(4)
    raw[28:32] = (len(raw) // size).to_bytes(4)
    _ = database.write_bytes(raw)


def _page(kind: int, cells: Sequence[bytes], right: int = 0, size: int = 4096) -> bytes:
    """A page of a table: 13 for one with rows, 5 for one whose cells lead to other pages, as `right` does."""
    places, content = [], b""
    for cell in cells:
        content = cell + content
        places.append(size - len(content))
    start = struct.pack(">BHHHB", kind, 0, len(cells), size - len(content), 0) + (
        right.to_bytes(4) if kind == 5 else b""
    )
    page = start + b"".join(place.to_bytes(2) for place in places)
    return page + bytes(size - len(page) - len(content)) + content


def schema_without_end(database: Path) -> None:
    """Write a database of a few pages whose list of tables does not end while anybody reads it.

    SQLite reads that list when it opens a database, and takes the same index as often as the list names it.
    """

    def row(*values: str | int | None) -> bytes:
        kinds = bytes(0 if value is None else 1 if isinstance(value, int) else 13 + 2 * len(value) for value in values)
        body = b"".join(bytes([value]) if isinstance(value, int) else (value or "").encode() for value in values)
        return bytes([len(kinds) + 1 + len(body), 1, len(kinds) + 1]) + kinds + body

    with closing(sqlite3.connect(database)) as db:
        _ = db.execute("CREATE TABLE t (a UNIQUE)")
    table, index = (
        row("table", "t", "t", 2, "CREATE TABLE t (a UNIQUE)"),
        row("index", "sqlite_autoindex_t_1", "t", 3, None),
    )
    pages = [_page(13, [table, index]), _page(13, [index])]  # after the first three, which SQLite wrote
    pages += [_page(5, [(4).to_bytes(4) + b"\1"], right=7)]
    pages += [_page(5, [(below).to_bytes(4) + b"\1"] * 400, right=below) for below in (8, 9, 10, 5)]
    written = bytearray(database.read_bytes() + b"".join(pages))
    written[28:32] = (len(written) // 4096).to_bytes(4)
    written[100:112] = struct.pack(">BHHHBI", 5, 0, 0, 4096, 0, 6)  # all of the list is at page 6
    _ = database.write_bytes(written)


def _limits_memory() -> bool:
    with closing(sqlite3.connect(":memory:")) as db:
        return ("DEFAULT_MEMSTATUS=0",) not in db.execute("PRAGMA compile_options").fetchall()


# Apple's SQLite counts no memory, so it keeps to no limit, and what follows would end the test run.
memory_is_limited = pytest.mark.skipif(not _limits_memory(), reason="this SQLite takes no limit on its memory")


def endless_view(name: str, *columns: str) -> tuple[str, ...]:
    """A view that SQLite writes out twice as long for each of its parts, before it runs a statement."""
    twice = "NEXT AS (SELECT x.a FROM LAST x, LAST y)"
    parts = [
        "p0 AS (SELECT 1 AS a)",
        *(twice.replace("NEXT", f"p{n}").replace("LAST", f"p{n - 1}") for n in range(1, 60)),
    ]
    shown = ", ".join(f"a AS {column}" for column in columns)
    view = "CREATE VIEW NAME AS WITH PARTS SELECT SHOWN FROM p59"
    return (view.replace("NAME", name).replace("PARTS", ", ".join(parts)).replace("SHOWN", shown),)


def endless_columns(name: str, *columns: str) -> tuple[str, ...]:
    """A table whose generated columns each take the one before twice, which SQLite writes out for the last of them.

    It would do so for a CREATE TABLE as well, so the schema is written by hand (``PRAGMA writable_schema``).
    """
    parts = ["g0 TEXT", *(f"g{n} TEXT AS (g{n - 1} || g{n - 1})" for n in range(1, 60))]
    table = f"CREATE TABLE {name}({', '.join([*parts, *(f'{column} TEXT AS (g59)' for column in columns)])})"
    entry = "UPDATE sqlite_master SET sql = 'TABLE' WHERE name = 'NAME'"
    return f"CREATE TABLE {name}(a)", entry.replace("TABLE", table).replace("NAME", name)


# Takes SQLite days, and it looks at no time limit before it has the answer.
ENDLESS_FUNCTION = "(printf('%.*c', 100000000, 'a') LIKE '%' || printf('%.*c', 49000, 'a') || 'b')"


def write_schema(db: sqlite3.Connection, name: str, sql: str) -> None:
    """Have the list of tables say this about ``name``, which SQLite would not let everybody create."""
    _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
    _ = db.execute("PRAGMA writable_schema=ON")
    try:
        _ = db.execute("UPDATE sqlite_schema SET sql = ? WHERE name = ?", (sql, name))
    except sqlite3.OperationalError:
        pytest.skip("This SQLite does not let anybody write to the list of tables")


def plant_function_in_statistics(database: Path) -> None:
    """Have SQLite call a function while it opens ``database``: it reads this table of its own before any statement."""
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.execute("CREATE TABLE counted(x UNIQUE)")
        _ = db.execute("INSERT INTO counted VALUES (1)")
        _ = db.execute("ANALYZE")
        write_schema(db, "sqlite_stat1", f"CREATE TABLE sqlite_stat1(tbl, idx, stat AS {ENDLESS_FUNCTION})")


@pytest.fixture(scope="module")
def another_process() -> Generator[IsolatedCalls]:
    """For a call that would hold up the test run if it did not end."""
    with IsolatedCalls() as calls:
        yield calls


def guards(db: sqlite3.Connection) -> tuple[bool, bool]:
    """Whether the connection runs no function for the guest's schema, and whether it refuses every write."""
    runs_none = False
    try:
        _ = db.execute("SELECT lower('A')").fetchall()
    except sqlite3.OperationalError:
        runs_none = True
    return runs_none, db.execute("PRAGMA query_only").fetchall() == [(1,)]
