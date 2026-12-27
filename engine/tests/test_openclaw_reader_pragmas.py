"""Every connection the engine opens to read a guest database refuses writes and runs nothing of the guest's schema."""

import json
import sqlite3
from collections.abc import Collection, Generator
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from app.services.agent_manager import AgentManager
from app.services.openclaw_guest_reads import Turn, read_turns
from app.services.openclaw_transcript import TranscriptQuery, open_transcript
from app.services.openclaw_update_floor import schema_versions, state_version
from app.services.storage_runtime.guest_sqlite import GuestDatabase
from guest_config_fakes import guards
from test_openclaw_delayed_replies import append, transcript
from test_openclaw_interrupted_inputs import open_guest

BOTH = (True, True)


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[tuple[bool, bool]]:
    """What `guards` says of every connection to a guest's database."""
    seen: list[tuple[bool, bool]] = []
    connect = GuestDatabase.connect

    @contextmanager
    def spy(
        database: GuestDatabase, *, timeout: float = 1, tables: Collection[str] | None = ()
    ) -> Generator[sqlite3.Connection]:
        with connect(database, timeout=timeout, tables=tables) as db:
            seen.append(guards(db))
            yield db

    monkeypatch.setattr(GuestDatabase, "connect", spy)
    return seen


def test_the_transcript_page_and_terminal_readers_open_guarded(tmp_path: Path, opened: list[tuple[bool, bool]]) -> None:
    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        append(db, "s", 1, run="run", run_terminal=True)
        with open_transcript(tmp_path) as source:
            _ = source.read((TranscriptQuery("key", {}),))
            _ = source.terminal("key", "run")

    assert opened == [BOTH] * 2


def test_the_lap_reader_opens_guarded(tmp_path: Path, opened: list[tuple[bool, bool]]) -> None:
    db = open_guest(tmp_path)
    try:
        _ = db.execute("SELECT 1 FROM session_nodes").fetchall()  # makes the -wal, without which macOS cannot read
        _ = read_turns(tmp_path, [Turn("agent:main:hook:maraclaw:any", uuid4())])
    finally:
        db.close()

    assert opened == [BOTH]


def test_the_readers_of_the_state_open_guarded(tmp_path: Path, opened: list[tuple[bool, bool]]) -> None:
    database = tmp_path / "state/openclaw.sqlite"
    database.parent.mkdir(parents=True)
    store = json.dumps({"version": 1, "profiles": {"openai:default": {}}})
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.execute("CREATE TABLE config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT NOT NULL)")
        _ = db.execute("INSERT INTO config_machine_state VALUES ('authProfiles.store', ?)", (store,))
        _ = db.execute("CREATE TABLE schema_meta (meta_key TEXT PRIMARY KEY, app_version TEXT)")
        _ = db.execute("INSERT INTO schema_meta VALUES ('primary', '2026.12.21')")
        _ = db.execute("PRAGMA user_version = 21")

    assert AgentManager._stored_oauth_profile_ids(tmp_path) == {"openai:default"}
    assert state_version(tmp_path) == (2026, 12, 21)
    assert schema_versions(tmp_path) == {"state/openclaw.sqlite": 21}

    assert opened == [BOTH] * 3
