"""The host-side read of one session's OpenClaw goal from the guest's agent database, through the read-only door."""

import json
import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from app.services.openclaw_transcript import (
    MAX_EVENT_BYTES,
    GoalStatus,
    SessionGoal,
    SessionGoalUnreadableError,
    TranscriptSource,
    open_transcript,
    read_session_goal,
)

KEY = "agent:main:hook:maraclaw:task:6f1d3a3e-8c0b-4a55-9a53-0d6f3c1b7e42:0b8a1c7e-52d4-4f0e-9a6b-3e7d5c2a9f10"
OTHER = "agent:main:main"
UPDATED = 1_765_000_005_000
KEYED = "CREATE TABLE session_nodes (session_key TEXT PRIMARY KEY, entry_json TEXT NOT NULL)"


def guest(root: Path, table: str = KEYED) -> sqlite3.Connection:
    """A live-WAL guest database under ``root`` holding only the table the goal read needs.

    The pragma's row is fetched so its statement is finished before the DDL runs: left open, the table lands in the main
    file and no ``-wal``/``-shm`` exists, which a read-only reader cannot open.
    """
    path = root / "agents/main/agent/openclaw-agent.sqlite"
    path.parent.mkdir(parents=True)
    db = sqlite3.connect(path)
    _ = db.execute("PRAGMA journal_mode=WAL").fetchall()
    _ = db.execute(table)
    return db


def put(db: sqlite3.Connection, key: str, entry: str | dict[str, object]) -> None:
    text = entry if isinstance(entry, str) else json.dumps(entry)
    _ = db.execute("INSERT OR REPLACE INTO session_nodes VALUES (?, ?)", (key, text))
    db.commit()


def goal(**fields: object) -> dict[str, object]:
    """A goal object with the fields the lab saw on OpenClaw 2026.12.7; ``fields`` replace or add to them."""
    return {
        "schemaVersion": 1,
        "id": "goal-1",
        "objective": "Write the summary",
        "status": "active",
        "createdAt": 1_765_000_000_000,
        "updatedAt": UPDATED,
        "tokenStart": 100,
        "tokensUsed": 2500,
        "continuationTurns": 3,
        "lastStatusNote": "halfway",
    } | fields


def without(entry: dict[str, object], *names: str) -> dict[str, object]:
    return {name: value for name, value in entry.items() if name not in names}


@pytest.mark.parametrize(
    ("stored", "status"),
    [
        pytest.param("active", GoalStatus.ACTIVE, id="active"),
        pytest.param("paused", GoalStatus.PAUSED, id="paused"),
        pytest.param("blocked", GoalStatus.BLOCKED, id="blocked"),
        pytest.param("usage_limited", GoalStatus.USAGE_LIMITED, id="usage-limited"),
        pytest.param("budget_limited", GoalStatus.BUDGET_LIMITED, id="budget-limited"),
        pytest.param("complete", GoalStatus.COMPLETE, id="complete"),
    ],
)
def test_each_goal_status_is_read(tmp_path: Path, stored: str, status: GoalStatus) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, KEY, {"status": "running", "goal": goal(status=stored)})

        found = read_session_goal(tmp_path, KEY)

    assert found == SessionGoal("goal-1", status, UPDATED, 3, 2500, "halfway")
    assert found is not None
    assert found.status is status


@pytest.mark.parametrize(
    "stamp", [pytest.param(UPDATED, id="epoch-ms"), pytest.param("2026-12-10T09:00:00.000Z", id="iso")]
)
def test_the_update_stamp_is_kept_as_stored(tmp_path: Path, stamp: object) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, KEY, {"goal": goal(updatedAt=stamp)})

        found = read_session_goal(tmp_path, KEY)

    assert found is not None
    assert found.updated_at == stamp


def test_a_goal_without_a_note_counters_or_stamp_reads_with_defaults(tmp_path: Path) -> None:
    bare = without(goal(pausedAt=1_765_000_009_000), "lastStatusNote", "continuationTurns", "tokensUsed", "updatedAt")
    with closing(guest(tmp_path)) as db:
        put(db, KEY, {"goal": bare})

        found = read_session_goal(tmp_path, KEY)

    assert found == SessionGoal("goal-1", GoalStatus.ACTIVE, None, 0, 0, None)


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param({"status": "done"}, id="no-goal-object"),
        pytest.param({"status": "done", "goal": None}, id="goal-null"),
    ],
)
def test_an_entry_without_a_goal_object_has_no_goal(tmp_path: Path, entry: dict[str, object]) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, KEY, entry)

        assert read_session_goal(tmp_path, KEY) is None


def test_a_session_without_a_row_has_no_goal_and_another_sessions_goal_is_not_read(tmp_path: Path) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, OTHER, {"goal": goal(status="complete")})

        assert read_session_goal(tmp_path, KEY) is None
        other = read_session_goal(tmp_path, OTHER)

    assert other is not None
    assert other.status is GoalStatus.COMPLETE


def test_a_database_without_session_nodes_has_no_goal(tmp_path: Path) -> None:
    with closing(guest(tmp_path, "CREATE TABLE session_windows (session_id TEXT, session_key TEXT)")):
        assert read_session_goal(tmp_path, KEY) is None


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param("not json", id="malformed-json"),
        pytest.param("[]", id="entry-not-an-object"),
        pytest.param({"goal": "complete"}, id="goal-not-an-object"),
        pytest.param({"goal": without(goal(), "id")}, id="no-id"),
        pytest.param({"goal": goal(id="")}, id="empty-id"),
        pytest.param({"goal": without(goal(), "status")}, id="no-status"),
        pytest.param({"goal": goal(status=None)}, id="null-status"),
        pytest.param({"goal": goal(status="finished")}, id="unknown-status"),
        pytest.param({"goal": goal(tokensUsed="many")}, id="counter-not-a-number"),
    ],
)
def test_an_entry_or_goal_that_cannot_be_trusted_is_unreadable_not_absent_or_complete(
    tmp_path: Path, entry: str | dict[str, object]
) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, KEY, entry)

        with pytest.raises(SessionGoalUnreadableError) as caught:
            _ = read_session_goal(tmp_path, KEY)

    assert caught.value.code == "malformed_entry"


def test_an_oversized_entry_is_unreadable_even_when_its_goal_is_complete(tmp_path: Path) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, KEY, {"goal": goal(status="complete"), "padding": "x" * MAX_EVENT_BYTES})

        with pytest.raises(SessionGoalUnreadableError) as caught:
            _ = read_session_goal(tmp_path, KEY)

    assert caught.value.code == "oversized_entry"


def test_two_entries_for_one_session_are_unreadable(tmp_path: Path) -> None:
    with closing(guest(tmp_path, "CREATE TABLE session_nodes (session_key TEXT, entry_json TEXT NOT NULL)")) as db:
        put(db, KEY, {"goal": goal(status="paused")})
        put(db, KEY, {"goal": goal(status="complete")})

        with pytest.raises(SessionGoalUnreadableError) as caught:
            _ = read_session_goal(tmp_path, KEY)

    assert caught.value.code == "ambiguous_entry"


def test_a_write_through_the_reader_connection_is_refused(tmp_path: Path) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, KEY, {"goal": goal()})

        with (
            open_transcript(tmp_path) as source,
            source.connect() as reader,
            pytest.raises(sqlite3.OperationalError, match="readonly"),
        ):
            _ = reader.execute("UPDATE session_nodes SET entry_json = '{}'")

        found = read_session_goal(tmp_path, KEY)

    assert found is not None
    assert found.status is GoalStatus.ACTIVE


def test_the_goal_reader_opens_with_the_guest_schema_untrusted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    with closing(guest(tmp_path)) as db:
        put(db, KEY, {"goal": goal()})

        assert read_session_goal(tmp_path, KEY) is not None

    assert seen == [(0, 1)]


def test_a_commit_by_another_connection_while_the_reader_is_open_is_seen(tmp_path: Path) -> None:
    with closing(guest(tmp_path)) as writer, open_transcript(tmp_path) as source:
        before = source.goal(KEY)
        put(writer, KEY, {"goal": goal(status="active")})
        running = source.goal(KEY)
        put(writer, KEY, {"goal": goal(status="complete", continuationTurns=4)})
        finished = source.goal(KEY)

    assert before is None
    assert running is not None
    assert running.status is GoalStatus.ACTIVE
    assert finished is not None
    assert (finished.status, finished.continuation_turns) == (GoalStatus.COMPLETE, 4)
