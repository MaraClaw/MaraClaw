r"""The engine's real reads of OpenClaw's guest databases, run against the DDL a 2026.12.1 guest ships.

``fixtures/openclaw_2026_12_1_schema.sql`` holds the CREATE text of every table and index the engine reads, copied
from a real guest. Each case builds both databases from it and calls one production read path. SQLite resolves table
and column names when it prepares a statement, so a renamed or dropped column raises "no such column" here even over
empty tables. Some paths stop before their query when a table is empty (``successful_recovery`` and
``interruption`` need a ``session_nodes`` row), others turn ``sqlite3.Error`` into a quiet default
(``read_turns``, ``_stored_oauth_profile_ids``, ``state_version``) or skip a missing table (``scrub_credentials``). ``build_guest``
therefore seeds the one row each of those needs, and the cases assert what a path returns, not only that nothing was
raised.

Refresh for a new OpenClaw image (the next version bump):

1. Run one turn on a guest of the new image, stop it, and copy ``agents/main/agent/openclaw-agent.sqlite`` and
   ``state/openclaw.sqlite`` out of its state directory together with their ``-wal`` and ``-shm`` files.
2. Make each copy one file without sidecars: open it with ``sqlite3`` and ``backup()`` it into a new path.
3. Save the script below outside the repository as ``gen_fixture.py`` and run it, reading only, from ``engine/``::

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

4. Point ``FIXTURE`` below at the new file and run this module: each failure names a read the new schema broke.
   When the engine starts reading another table, add it to the script's table list and to a case here.
"""

import json
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from app.services.agent_manager import agent_manager
from app.services.agent_state_snapshot_archive import SnapshotRejectedError, _check_quiescent
from app.services.company_transfer_credentials import scrub_credentials
from app.services.openclaw_guest_reads import GuestReadError, Turn, read_turns
from app.services.openclaw_transcript import TranscriptQuery, open_transcript
from app.services.openclaw_update_floor import state_version

FIXTURE = Path(__file__).parent / "fixtures" / "openclaw_2026_12_1_schema.sql"
AGENT_DB = "agents/main/agent/openclaw-agent.sqlite"
STATE_DB = "state/openclaw.sqlite"
MESSAGE = uuid4()
RUN = str(MESSAGE)
KEY = f"agent:main:hook:maraclaw:{MESSAGE}"
PROFILE = "openai-codex:default"
# The entry of a run the restarted gateway did not resume (captured from real guests stopped mid-run with a per-start
# resume scope): both evidence readers accept it and go on to their transcript and pending-input queries.
ENTRY = {"status": "killed", "abortedLastRun": True, "lastRunId": RUN}


def build_guest(root: Path) -> None:
    sections = re.findall(
        r"^-- @database (\S+)\n(.*?)(?=^-- @database |\Z)", FIXTURE.read_text(), re.DOTALL | re.MULTILINE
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
            "VALUES ('primary', 'global', 41, '2026.12.1', 0, 0)"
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


READS = [
    pytest.param(transcript_page, ((),), id="transcript_page"),
    pytest.param(transcript_terminal, None, id="transcript_terminal"),
    pytest.param(guest_reads, [False, False], id="guest_reads"),
    pytest.param(snapshot_quiescence, None, id="snapshot_quiescence"),
    pytest.param(stored_oauth_profiles, {PROFILE}, id="stored_oauth_profiles"),
    pytest.param(stored_login_replacement, [{PROFILE}, set(), {PROFILE}], id="stored_login_replacement"),
    pytest.param(credential_scrub, [(0,), (0,)], id="credential_scrub"),
    pytest.param(state_version, (2026, 12, 1), id="state_version"),
]


@pytest.mark.parametrize(("read", "expected"), READS)
def test_engine_reads_resolve_against_the_2026_12_1_schema(
    tmp_path: Path, read: Callable[[Path], object], expected: object
) -> None:
    build_guest(tmp_path)
    assert read(tmp_path) == expected
