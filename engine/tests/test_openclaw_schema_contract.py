r"""The engine's real reads of OpenClaw's guest databases, run against the DDL of every guest in ``GUESTS``.

``fixtures/openclaw_<version>_schema.sql`` holds the CREATE text of every table and index the engine reads, copied
from a real guest of that OpenClaw version. ``GUESTS`` has one guest per OpenClaw schema step: a guest is added at
each step and the older ones stay while the fleet may still hold guests created by those images. Each case builds both
databases from one guest's fixture and calls one production read path. SQLite resolves table
and column names when it prepares a statement, so a renamed or dropped column raises "no such column" here even over
empty tables. Some paths stop before their query when a table is empty (``successful_recovery`` and
``interruption`` need a ``session_nodes`` row), others turn ``sqlite3.Error`` into a quiet default
(``read_turns``, ``_stored_oauth_profile_ids``, ``state_version``) or skip a missing table (``scrub_credentials``). ``build_guest``
therefore seeds the one row each of those needs, and the cases assert what a path returns, not only that nothing was
raised. The fixtures' indexes also pin the query plans of the two transcript reads.

Refresh recipe: add a guest for a new OpenClaw image (the next version bump):

1. Run one turn on a guest of the new image, stop it, and copy ``agents/main/agent/openclaw-agent.sqlite`` and
   ``state/openclaw.sqlite`` out of its state directory together with their ``-wal`` and ``-shm`` files.
2. Make each copy one file without sidecars: open it with ``sqlite3`` and ``backup()`` it into a new path.
3. Save the script below outside the repository as ``gen_fixture.py`` and run it, reading only, from ``engine/``. It
   stops when any entry of a schema comes near the longest one that the engine lets SQLite read
   (``guest_sqlite._LIMITS``): with a longer one, none of the engine's reads of that database would work::

       python -I gen_fixture.py AGENT_COPY STATE_COPY "<image tag, image id, what the copies are>" YYYY-MM-DD \
           > tests/fixtures/openclaw_<version>_schema.sql

       import sqlite3
       import sys
       from contextlib import closing

       AGENT_COPY, STATE_COPY, SOURCE, CAPTURED = sys.argv[1:]
       SECTIONS = (
           (
               "agents/main/agent/openclaw-agent.sqlite",
               AGENT_COPY,
               ("session_nodes", "session_windows", "transcript_events", "session_pending_inputs", "auth_profile_store"),
           ),
           ("state/openclaw.sqlite", STATE_COPY, ("config_machine_state", "schema_meta")),
       )
       print(f"-- OpenClaw database schema the engine reads. Source: {SOURCE}. Captured: {CAPTURED}.")
       print("-- Statements are sqlite_master text, unmodified. Refresh recipe: tests/test_openclaw_schema_contract.py.")
       for relative, copy, tables in SECTIONS:
           with closing(sqlite3.connect(f"file:{copy}?mode=ro&immutable=1", uri=True)) as db:
               name, size = db.execute("SELECT name, max(octet_length(sql)) FROM sqlite_master").fetchone()
               if size > 8 * 1024:
                   sys.exit(f"{name} in {relative} has {size} bytes")
               print()
               print(f"-- @database {relative}")
               print(f"PRAGMA user_version = {db.execute('PRAGMA user_version').fetchone()[0]};")
               for table in tables:
                   for (sql,) in db.execute(
                       "SELECT sql FROM sqlite_master WHERE tbl_name = ? AND sql IS NOT NULL "
                       "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END, name",
                       (table,),
                   ):
                       print(sql + ";")

4. Add a ``Guest`` for the new file to ``GUESTS`` below, keeping the older ones, and run this module: each failure
   names a read the new schema broke. When the engine starts reading another table, add it to the script's table list
   and to a case here.
"""

import json
import re
import sqlite3
import time
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest

from app.services.agent_manager import agent_manager
from app.services.agent_state_snapshot_archive import SnapshotRejectedError, _check_quiescent
from app.services.company_transfer_credentials import scrub_credentials
from app.services.openclaw_guest_reads import GuestReadError, Turn, read_turns
from app.services.openclaw_transcript import ReplyMediaError, TranscriptQuery, TranscriptSource, open_transcript
from app.services.openclaw_update_floor import Version, state_version

FIXTURES = Path(__file__).parent / "fixtures"
AGENT_DB = "agents/main/agent/openclaw-agent.sqlite"
STATE_DB = "state/openclaw.sqlite"
MESSAGE = uuid4()
RUN = str(MESSAGE)
KEY = f"agent:main:hook:maraclaw:{MESSAGE}"
PROFILE = "openai-codex:default"
# The entry of a run the restarted gateway did not resume (captured from real guests stopped mid-run with a per-start
# resume scope): only the interruption check reads events for it, along with the pending input; recovery stops at the
# entry.
ENTRY = {"status": "killed", "abortedLastRun": True, "lastRunId": RUN}


@dataclass(frozen=True)
class Guest:
    """A real guest: its schema fixture, the ``schema_meta`` row ``build_guest`` seeds and the version read back."""

    fixture: Path
    state_schema_version: int
    app_version: str
    expected_state_version: Version


GUESTS = [
    Guest(
        fixture=FIXTURES / "openclaw_2026_12_1_schema.sql",
        state_schema_version=41,
        app_version="2026.12.1",
        expected_state_version=(2026, 12, 1),
    ),
    Guest(
        fixture=FIXTURES / "openclaw_2026_12_6_schema.sql",
        state_schema_version=42,
        app_version="2026.12.6",
        expected_state_version=(2026, 12, 6),
    ),
    Guest(
        fixture=FIXTURES / "openclaw_2026_12_10_schema.sql",
        state_schema_version=42,
        app_version="2026.12.10",
        expected_state_version=(2026, 12, 10),
    ),
    Guest(
        fixture=FIXTURES / "openclaw_2026_12_15_schema.sql",
        state_schema_version=42,
        app_version="2026.12.15",
        expected_state_version=(2026, 12, 15),
    ),
]


def build_guest(root: Path, guest: Guest) -> None:
    sections = re.findall(
        r"^-- @database (\S+)\n(.*?)(?=^-- @database |\Z)", guest.fixture.read_text(), re.DOTALL | re.MULTILINE
    )
    for relative, statements in sections:
        database = root / relative
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(database)) as db:
            db.executescript(statements)
    with closing(sqlite3.connect(root / AGENT_DB)) as db, db:
        _ = db.execute(
            "INSERT INTO session_nodes (session_key, current_session_id, entry_json, updated_at) "
            "VALUES (?, 'window', ?, 0)",
            (KEY, json.dumps(ENTRY)),
        )
        _ = db.execute(
            "INSERT INTO session_pending_inputs (input_id, session_key, session_id, idempotency_key, run_id, "
            "request_hash, message_json, lifecycle_generation, state, accepted_at) "
            "VALUES ('input', ?, 'window', ?, ?, 'hash', '{}', 'generation', 'queued', 0)",
            (KEY, f"{RUN}:user", RUN),
        )
        _ = db.execute("INSERT INTO auth_profile_store (store_key, store_json, updated_at) VALUES ('main', '{}', 0)")
    with closing(sqlite3.connect(root / STATE_DB)) as db, db:
        _ = db.execute(
            "INSERT INTO config_machine_state (state_key, value_json, updated_at_ms) "
            "VALUES ('authProfiles.store', ?, 0)",
            (json.dumps({"profiles": {PROFILE: {}}}),),
        )
        _ = db.execute(
            "INSERT INTO schema_meta (meta_key, role, schema_version, app_version, created_at, updated_at) "
            "VALUES ('primary', 'global', ?, ?, 0, 0)",
            (guest.state_schema_version, guest.app_version),
        )


def transcript_page(root: Path) -> object:
    with open_transcript(root) as source:
        return source.read([TranscriptQuery(KEY, {})])


def transcript_terminal(root: Path) -> object:
    with open_transcript(root) as source:
        return source.terminal(KEY, RUN)


def guest_reads(root: Path) -> object:
    read = read_turns(root, [Turn(KEY, MESSAGE)])[MESSAGE]
    return [isinstance(answer, GuestReadError) for answer in (read.recovery, read.interrupted)]


def snapshot_quiescence(root: Path) -> object:
    """The queued input makes the archive non-quiescent; a cause on the rejection would mean a query failed instead."""
    with pytest.raises(SnapshotRejectedError) as rejected:
        _check_quiescent(root / AGENT_DB, time.monotonic() + 30)
    return rejected.value.__cause__


def stored_oauth_profiles(root: Path) -> object:
    return agent_manager._stored_oauth_profile_ids(root)


def stored_login_replacement(root: Path) -> object:
    removed = agent_manager._remove_stored_logins(root, [PROFILE])
    after_removal = agent_manager._stored_oauth_profile_ids(root)
    agent_manager._restore_stored_logins(root, removed)
    return [set(removed), after_removal, agent_manager._stored_oauth_profile_ids(root)]


def credential_scrub(root: Path) -> object:
    scrub_credentials(root, free=False, source_tool_names=frozenset())
    with closing(sqlite3.connect(root / AGENT_DB)) as agent, closing(sqlite3.connect(root / STATE_DB)) as state:
        return [
            agent.execute("SELECT count(*) FROM auth_profile_store").fetchone(),
            state.execute(
                "SELECT count(*) FROM config_machine_state WHERE state_key = 'authProfiles.store'"
            ).fetchone(),
        ]


@dataclass(frozen=True)
class Read:
    name: str
    call: Callable[[Path], object]
    expected: object


SHARED_READS = [
    Read("transcript_page", transcript_page, ((),)),
    Read("transcript_terminal", transcript_terminal, None),
    Read("guest_reads", guest_reads, [False, False]),
    Read("snapshot_quiescence", snapshot_quiescence, None),
    Read("stored_oauth_profiles", stored_oauth_profiles, {PROFILE}),
    Read("stored_login_replacement", stored_login_replacement, [{PROFILE}, set(), {PROFILE}]),
    Read("credential_scrub", credential_scrub, [(0,), (0,)]),
]

CASES = [
    pytest.param(guest, read.call, read.expected, id=f"{guest.app_version}-{read.name}")
    for guest in GUESTS
    for read in (*SHARED_READS, Read("state_version", state_version, guest.expected_state_version))
]


@pytest.mark.parametrize(("guest", "read", "expected"), CASES)
def test_engine_reads_resolve_against_each_openclaw_schema(
    tmp_path: Path, guest: Guest, read: Callable[[Path], object], expected: object
) -> None:
    build_guest(tmp_path, guest)
    assert read(tmp_path) == expected


@pytest.mark.parametrize("read", [transcript_page, transcript_terminal])
@pytest.mark.parametrize("guest", GUESTS, ids=[guest.app_version for guest in GUESTS])
def test_transcript_reads_search_events_by_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guest: Guest, read: Callable[[Path], object]
) -> None:
    build_guest(tmp_path, guest)
    plan: list[str] = []
    connect = TranscriptSource.connect

    @contextmanager
    def explained(source: TranscriptSource) -> Generator[sqlite3.Connection]:
        statements: list[str] = []
        with connect(source) as db:
            db.set_trace_callback(statements.append)
            yield db
            db.set_trace_callback(None)
            for statement in statements:
                plan.extend(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + statement))

    monkeypatch.setattr(TranscriptSource, "connect", explained)
    _ = read(tmp_path)

    assert not any(line.startswith("SCAN e") for line in plan), plan
    assert any(line.startswith("SEARCH w USING") for line in plan), plan
    event_searches = [line for line in plan if line.startswith("SEARCH e USING")]
    assert event_searches, plan
    if read is transcript_page:
        assert all("seq>?" in line for line in event_searches), plan


def finished_reply(event_id: str, text: str) -> str:
    message = {
        "role": "assistant",
        "stopReason": "stop",
        "content": [{"type": "text", "text": text}],
        "__openclaw": {"runId": RUN},
    }
    return json.dumps({"type": "message", "id": event_id, "message": message})


def test_transcript_reads_cover_every_window_of_the_key(tmp_path: Path) -> None:
    build_guest(tmp_path, next(guest for guest in GUESTS if guest.app_version == "2026.12.15"))
    add_event = "INSERT INTO transcript_events (session_id, seq, event_json, created_at) VALUES (?, ?, ?, 0)"
    with closing(sqlite3.connect(tmp_path / AGENT_DB)) as db, db:
        _ = db.executemany(
            "INSERT INTO session_windows (session_id, session_key, created_at, updated_at) VALUES (?, ?, 0, 0)",
            [("first", KEY), ("second", KEY), ("foreign", "agent:main:hook:maraclaw:another")],
        )
        _ = db.executemany(
            add_event,
            [
                ("first", 1, "{}"),
                ("first", 2, "{}"),
                ("first", 3, finished_reply("first-3", "from first")),
                ("second", 1, "{}"),
                ("second", 2, "{}"),
                ("foreign", 1, finished_reply("foreign-1", "from foreign")),
            ],
        )

    def page(after: dict[str, int]) -> list[tuple[str, int]]:
        with open_transcript(tmp_path) as source:
            (rows,) = source.read([TranscriptQuery(KEY, after)])
        return [(row.session_id, row.seq) for row in rows]

    assert page({}) == [("first", 1), ("second", 1), ("first", 2), ("second", 2), ("first", 3)]
    assert page({"first": 2}) == [("second", 1), ("second", 2), ("first", 3)]
    with open_transcript(tmp_path) as source:
        reply = source.terminal(KEY, RUN)
    assert reply is not None
    assert reply.text == "from first"

    with closing(sqlite3.connect(tmp_path / AGENT_DB)) as db, db:
        _ = db.execute(add_event, ("second", 3, finished_reply("second-3", "from second")))
    with open_transcript(tmp_path) as source, pytest.raises(ReplyMediaError, match="ambiguous_terminal_media"):
        _ = source.terminal(KEY, RUN)
