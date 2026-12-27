"""Every connection the engine opens to read a guest database refuses writes and distrusts the guest's schema."""

import json
import sqlite3
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from app.services.agent_manager import AgentManager
from app.services.openclaw_guest_reads import Turn, read_turns
from app.services.openclaw_transcript import TranscriptQuery, TranscriptSource, open_transcript
from test_openclaw_delayed_replies import append, transcript
from test_openclaw_interrupted_inputs import open_guest

TRUSTED_SCHEMA_OFF_AND_QUERY_ONLY_ON = (0, 1)


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """The (trusted_schema, query_only) of every connection a reader gets from `TranscriptSource.connect`."""
    seen: list[tuple[int, int]] = []
    connect = TranscriptSource.connect

    @contextmanager
    def spy(source: TranscriptSource) -> Generator[sqlite3.Connection]:
        with connect(source) as db:
            seen.append(
                (
                    int(db.execute("PRAGMA trusted_schema").fetchone()[0]),
                    int(db.execute("PRAGMA query_only").fetchone()[0]),
                )
            )
            yield db

    monkeypatch.setattr(TranscriptSource, "connect", spy)
    return seen


def test_the_transcript_page_and_terminal_readers_open_with_the_guest_schema_untrusted(
    tmp_path: Path, opened: list[tuple[int, int]]
) -> None:
    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        append(db, "s", 1, run="run", run_terminal=True)
        with open_transcript(tmp_path) as source:
            _ = source.read((TranscriptQuery("key", {}),))
            _ = source.terminal("key", "run")

    assert opened == [TRUSTED_SCHEMA_OFF_AND_QUERY_ONLY_ON] * 2


def test_the_lap_reader_opens_with_the_guest_schema_untrusted(tmp_path: Path, opened: list[tuple[int, int]]) -> None:
    db = open_guest(tmp_path)
    try:
        _ = read_turns(tmp_path, [Turn("agent:main:hook:maraclaw:any", uuid4())])
    finally:
        db.close()

    assert opened == [TRUSTED_SCHEMA_OFF_AND_QUERY_ONLY_ON]


def test_the_stored_oauth_profile_reader_opens_with_the_guest_schema_untrusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "state/openclaw.sqlite"
    database.parent.mkdir(parents=True)
    store = json.dumps({"version": 1, "profiles": {"openai:default": {}}})
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.execute("CREATE TABLE config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT NOT NULL)")
        _ = db.execute("INSERT INTO config_machine_state VALUES ('authProfiles.store', ?)", (store,))
    seen: list[tuple[int, int]] = []
    connect = sqlite3.connect

    class Spy:
        """Records the (trusted_schema, query_only) in force when the reader runs its query."""

        def __init__(self, db: sqlite3.Connection) -> None:
            self.db = db

        def execute(self, sql: str) -> sqlite3.Cursor:
            if sql.startswith("SELECT"):
                seen.append(
                    (
                        int(self.db.execute("PRAGMA trusted_schema").fetchone()[0]),
                        int(self.db.execute("PRAGMA query_only").fetchone()[0]),
                    )
                )
            return self.db.execute(sql)

        def setconfig(self, option: int, enable: bool) -> bool:
            return self.db.setconfig(option, enable)

        def set_progress_handler(self, handler: Callable[[], bool], steps: int) -> None:
            self.db.set_progress_handler(handler, steps)

        def close(self) -> None:
            self.db.close()

    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: Spy(connect(*args, **kwargs)))

    assert AgentManager._stored_oauth_profile_ids(tmp_path) == {"openai:default"}
    assert seen == [TRUSTED_SCHEMA_OFF_AND_QUERY_ONLY_ON]
