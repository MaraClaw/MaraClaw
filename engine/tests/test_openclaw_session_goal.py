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
    read_session_goals,
)

KEY = "agent:main:hook:maraclaw:task:6f1d3a3e-8c0b-4a55-9a53-0d6f3c1b7e42:0b8a1c7e-52d4-4f0e-9a6b-3e7d5c2a9f10"
OTHER = "agent:main:main"
THIRD = "agent:main:hook:maraclaw:task:2b7f6a10-3c1e-4d0a-8b53-7a1f0c9e4d21:5d9e0b3a-7c41-4f6e-8a02-1b3c5d7e9f11"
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

        found = read_session_goals(tmp_path, [KEY])[KEY]

    assert found == SessionGoal("goal-1", status, UPDATED, 3, 2500, "halfway")
    assert isinstance(found, SessionGoal)
    assert found.status is status


@pytest.mark.parametrize(
    "stamp", [pytest.param(UPDATED, id="epoch-ms"), pytest.param("2026-12-10T09:00:00.000Z", id="iso")]
)
def test_the_update_stamp_is_kept_as_stored(tmp_path: Path, stamp: object) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, KEY, {"goal": goal(updatedAt=stamp)})

        found = read_session_goals(tmp_path, [KEY])[KEY]

    assert isinstance(found, SessionGoal)
    assert found.updated_at == stamp


@pytest.mark.parametrize("stamp", [[[]] * 1000, "9" * 1000], ids=["no-time", "longer-than-a-time"])
def test_a_stamp_unlike_any_of_openclaw_is_not_kept(tmp_path: Path, stamp: object) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, KEY, {"goal": goal(updatedAt=stamp)})

        found = read_session_goals(tmp_path, [KEY])[KEY]

    assert found == SessionGoal("goal-1", GoalStatus.ACTIVE, None, 3, 2500, "halfway")


def test_no_more_of_a_note_is_kept_than_a_chat_could_ever_show(tmp_path: Path) -> None:
    """A chat cuts it to 500 characters after it has replaced the names of models, each of at most 256 characters."""
    note = "".join(f"{n:07} " for n in range(100_000))
    with closing(guest(tmp_path)) as db:
        put(db, KEY, {"goal": goal(lastStatusNote=note)})

        found = read_session_goals(tmp_path, [KEY])[KEY]

    assert isinstance(found, SessionGoal)
    assert found.last_status_note is not None
    assert note.startswith(found.last_status_note)
    assert 500 * 256 // 8 <= len(found.last_status_note) <= 100_000


def test_a_goal_without_a_note_counters_or_stamp_reads_with_defaults(tmp_path: Path) -> None:
    bare = without(goal(pausedAt=1_765_000_009_000), "lastStatusNote", "continuationTurns", "tokensUsed", "updatedAt")
    with closing(guest(tmp_path)) as db:
        put(db, KEY, {"goal": bare})

        found = read_session_goals(tmp_path, [KEY])[KEY]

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

        assert read_session_goals(tmp_path, [KEY]) == {KEY: None}


def test_a_session_without_a_row_has_no_goal_and_another_sessions_goal_is_not_read(tmp_path: Path) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, OTHER, {"goal": goal(status="complete")})

        assert read_session_goals(tmp_path, [KEY]) == {KEY: None}
        other = read_session_goals(tmp_path, [OTHER])[OTHER]

    assert isinstance(other, SessionGoal)
    assert other.status is GoalStatus.COMPLETE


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

        found = read_session_goals(tmp_path, [KEY])[KEY]

    assert isinstance(found, SessionGoalUnreadableError)
    assert found.code == "malformed_entry"


def test_a_write_through_the_reader_connection_is_refused(tmp_path: Path) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, KEY, {"goal": goal()})

        with (
            open_transcript(tmp_path) as source,
            source.connect() as reader,
            pytest.raises(sqlite3.OperationalError, match="readonly"),
        ):
            _ = reader.execute("UPDATE session_nodes SET entry_json = '{}'")

        found = read_session_goals(tmp_path, [KEY])[KEY]

    assert isinstance(found, SessionGoal)
    assert found.status is GoalStatus.ACTIVE


def test_a_commit_by_another_connection_while_the_reader_is_open_is_seen(tmp_path: Path) -> None:
    with closing(guest(tmp_path)) as writer, open_transcript(tmp_path) as source:
        before = source.goals([KEY])[KEY]
        put(writer, KEY, {"goal": goal(status="active")})
        running = source.goals([KEY])[KEY]
        put(writer, KEY, {"goal": goal(status="complete", continuationTurns=4)})
        finished = source.goals([KEY])[KEY]

    assert before is None
    assert isinstance(running, SessionGoal)
    assert running.status is GoalStatus.ACTIVE
    assert isinstance(finished, SessionGoal)
    assert (finished.status, finished.continuation_turns) == (GoalStatus.COMPLETE, 4)


def test_several_sessions_are_read_in_one_call_with_one_outcome_each(tmp_path: Path) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, KEY, {"goal": goal(status="complete")})
        put(db, OTHER, {"goal": goal(id="goal-2")})
        put(db, THIRD, {"status": "done"})

        found = read_session_goals(tmp_path, [KEY, OTHER, THIRD, "agent:main:absent"])

    assert found == {
        KEY: SessionGoal("goal-1", GoalStatus.COMPLETE, UPDATED, 3, 2500, "halfway"),
        OTHER: SessionGoal("goal-2", GoalStatus.ACTIVE, UPDATED, 3, 2500, "halfway"),
        THIRD: None,
        "agent:main:absent": None,
    }


@pytest.mark.parametrize(
    ("entry", "code"),
    [
        pytest.param("not json", "malformed_entry", id="malformed-json"),
        pytest.param({"goal": goal(status="finished")}, "malformed_entry", id="unknown-status"),
        pytest.param(
            {"goal": goal(status="complete"), "padding": "x" * MAX_EVENT_BYTES}, "oversized_entry", id="oversized"
        ),
    ],
)
def test_a_session_that_cannot_be_trusted_does_not_hide_a_valid_sibling(
    tmp_path: Path, entry: str | dict[str, object], code: str
) -> None:
    with closing(guest(tmp_path)) as db:
        put(db, KEY, entry)
        put(db, OTHER, {"goal": goal(status="complete")})

        found = read_session_goals(tmp_path, [KEY, OTHER])

    unreadable = found[KEY]
    assert isinstance(unreadable, SessionGoalUnreadableError)
    assert unreadable.code == code
    sibling = found[OTHER]
    assert isinstance(sibling, SessionGoal)
    assert sibling.status is GoalStatus.COMPLETE


def test_two_entries_for_one_session_are_unreadable_and_a_valid_sibling_still_reads(tmp_path: Path) -> None:
    with closing(guest(tmp_path, "CREATE TABLE session_nodes (session_key TEXT, entry_json TEXT NOT NULL)")) as db:
        put(db, KEY, {"goal": goal(status="paused")})
        put(db, KEY, {"goal": goal(status="complete")})
        put(db, OTHER, {"goal": goal(status="complete")})

        found = read_session_goals(tmp_path, [KEY, OTHER])

    ambiguous = found[KEY]
    assert isinstance(ambiguous, SessionGoalUnreadableError)
    assert ambiguous.code == "ambiguous_entry"
    assert isinstance(found[OTHER], SessionGoal)


def test_a_sqlite_failure_on_one_session_is_isolated_to_that_session(tmp_path: Path) -> None:
    with closing(guest(tmp_path, "CREATE TABLE session_nodes (session_key TEXT PRIMARY KEY, raw TEXT NOT NULL)")) as db:
        for key, entry in (("boom", "{}"), (KEY, json.dumps({"goal": goal(status="complete")}))):
            _ = db.execute("INSERT INTO session_nodes VALUES (?, ?)", (key, entry))
        _ = db.execute(
            "ALTER TABLE session_nodes ADD COLUMN entry_json TEXT "
            "AS (CASE WHEN session_key = 'boom' THEN abs(-9223372036854775808) ELSE raw END)"
        )
        db.commit()

        found = read_session_goals(tmp_path, ["boom", KEY])

    failed = found["boom"]
    assert isinstance(failed, SessionGoalUnreadableError)
    assert failed.code == "read_failed"
    sibling = found[KEY]
    assert isinstance(sibling, SessionGoal)
    assert sibling.status is GoalStatus.COMPLETE


def test_an_entry_stored_as_undecodable_bytes_is_unreadable_and_a_valid_sibling_still_reads(tmp_path: Path) -> None:
    with closing(guest(tmp_path)) as db:
        _ = db.execute("INSERT INTO session_nodes VALUES (?, ?)", (KEY, b"\xff\xfe"))
        put(db, OTHER, {"goal": goal(status="complete")})

        found = read_session_goals(tmp_path, [KEY, OTHER])

    undecodable = found[KEY]
    assert isinstance(undecodable, SessionGoalUnreadableError)
    assert undecodable.code == "malformed_entry"
    assert isinstance(found[OTHER], SessionGoal)


def test_a_database_without_session_nodes_has_no_goal_for_any_session(tmp_path: Path) -> None:
    with closing(guest(tmp_path, "CREATE TABLE session_windows (session_id TEXT, session_key TEXT)")):
        assert read_session_goals(tmp_path, [KEY, OTHER]) == {KEY: None, OTHER: None}


@pytest.mark.parametrize(
    "damage", [pytest.param("missing", id="no-file"), pytest.param("garbage", id="not-a-database")]
)
def test_a_database_that_cannot_be_opened_leaves_every_session_unreadable_not_absent(
    tmp_path: Path, damage: str
) -> None:
    if damage == "garbage":
        path = tmp_path / "agents/main/agent/openclaw-agent.sqlite"
        path.parent.mkdir(parents=True)
        _ = path.write_bytes(b"this is not a database " * 400)

    found = read_session_goals(tmp_path, [KEY, OTHER])

    assert set(found) == {KEY, OTHER}
    for outcome in found.values():
        assert isinstance(outcome, SessionGoalUnreadableError)
        assert outcome.code == "database_unreadable"


def test_one_call_opens_the_guest_database_once_read_only_with_the_schema_untrusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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

        assert read_session_goals(tmp_path, [KEY, OTHER, THIRD]) == {
            KEY: SessionGoal("goal-1", GoalStatus.ACTIVE, UPDATED, 3, 2500, "halfway"),
            OTHER: None,
            THIRD: None,
        }
        assert read_session_goals(tmp_path, [KEY])[KEY] is not None
        assert read_session_goals(tmp_path, [OTHER])[OTHER] is None

    # One connection for the three-session call, and one fresh connection for each single-session call.
    assert seen == [(0, 1)] * 3


def test_every_session_of_one_call_is_read_from_the_same_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = TranscriptSource.connect
    with closing(guest(tmp_path)) as writer:
        put(writer, KEY, {"goal": goal(status="active")})
        put(writer, OTHER, {"goal": goal(status="active")})
        goal_reads: list[str] = []

        def commit_after_the_first_session_is_asked(statement: str) -> None:
            if "FROM session_nodes" in statement:
                goal_reads.append(statement)
                if len(goal_reads) == 1:
                    put(writer, OTHER, {"goal": goal(status="complete")})

        @contextmanager
        def spy(source: TranscriptSource) -> Generator[sqlite3.Connection]:
            with connect(source) as db:
                db.set_trace_callback(commit_after_the_first_session_is_asked)
                yield db

        monkeypatch.setattr(TranscriptSource, "connect", spy)

        found = read_session_goals(tmp_path, [KEY, OTHER])

        later = read_session_goals(tmp_path, [OTHER])

    assert len(goal_reads) == 3
    snapshot = found[OTHER]
    assert isinstance(snapshot, SessionGoal)
    assert snapshot.status is GoalStatus.ACTIVE
    committed = later[OTHER]
    assert isinstance(committed, SessionGoal)
    assert committed.status is GoalStatus.COMPLETE
