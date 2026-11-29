"""One lap's guest transcript reads: each agent's database is opened once and a failure is memoized with it."""

import sqlite3
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.services import openclaw_guest_reads as guest_reads
from app.services.agent_manager import agent_manager
from app.services.openclaw_guest_reads import GuestReadError, GuestReads, Turn, TurnRead, read_turns
from app.services.openclaw_transcript import TranscriptSource, open_transcript
from app.services.openclaw_turns import runtime_session_key
from test_openclaw_interrupted_inputs import open_guest, pending, seed, tombstone


@pytest.fixture
def opens(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    seen: list[Path] = []

    def counted(root: Path) -> AbstractContextManager[TranscriptSource]:
        seen.append(root)
        return open_transcript(root)

    monkeypatch.setattr(guest_reads, "open_transcript", counted)
    return seen


@pytest.fixture
def guests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(agent_manager, "_agent_dir", lambda agent_id: tmp_path / str(agent_id))
    return tmp_path


def turn_of(agent: AgentRecord) -> GatewayMessageRecord:
    return GatewayMessageRecord(uuid4(), agent.id, "turn", status="delivered", reply_binding_id=uuid4())


def interrupt(db: sqlite3.Connection, message: GatewayMessageRecord) -> None:
    seed(db, tombstone(str(message.id)), [pending(str(message.id))], key=runtime_session_key(message))


def interrupted_turn(db: sqlite3.Connection, agent: AgentRecord) -> GatewayMessageRecord:
    message = turn_of(agent)
    interrupt(db, message)
    return message


def test_one_open_answers_every_turn_of_an_agent(tmp_path: Path, opens: list[Path]) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    db = open_guest(tmp_path)
    try:
        interrupted, quiet = interrupted_turn(db, agent), turn_of(agent)
        turns = [Turn(runtime_session_key(message), message.id) for message in (interrupted, quiet)]

        answers = read_turns(tmp_path, turns)

        assert opens == [tmp_path]
        assert answers[interrupted.id].interrupted is True
        assert answers[quiet.id] == TurnRead(None, False)
    finally:
        db.close()


def test_a_guest_without_a_database_has_no_evidence(tmp_path: Path) -> None:
    turn = Turn("agent:main:hook:maraclaw:any", uuid4())

    assert read_turns(tmp_path / "absent", [turn]) == {turn.message_id: TurnRead(None, False)}


def test_an_unreadable_database_fails_every_turn_alike(tmp_path: Path) -> None:
    database = tmp_path / "agents/main/agent/openclaw-agent.sqlite"
    database.parent.mkdir(parents=True)
    database.write_bytes(b"not a SQLite database" * 200)
    turns = [Turn("agent:main:hook:maraclaw:one", uuid4()), Turn("agent:main:hook:maraclaw:two", uuid4())]

    answers = read_turns(tmp_path, turns)

    assert set(answers) == {turn.message_id for turn in turns}
    assert all(
        isinstance(answer.recovery, GuestReadError) and isinstance(answer.interrupted, GuestReadError)
        for answer in answers.values()
    )


def test_one_failing_answer_leaves_the_other_turns_and_answers_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    db = open_guest(tmp_path)
    try:
        slow, fine = interrupted_turn(db, agent), interrupted_turn(db, agent)
        real = guest_reads.interrupted_before_consumption

        def question(conn: sqlite3.Connection, key: str, message_id: UUID) -> bool:
            if message_id == slow.id:
                raise sqlite3.OperationalError("interrupted")
            return real(conn, key, message_id)

        monkeypatch.setattr(guest_reads, "interrupted_before_consumption", question)
        answers = read_turns(tmp_path, [Turn(runtime_session_key(message), message.id) for message in (slow, fine)])

        assert isinstance(answers[slow.id].interrupted, GuestReadError)
        assert answers[slow.id].recovery is None
        assert answers[fine.id] == TurnRead(None, True)
    finally:
        db.close()


async def test_a_lap_opens_each_agent_once_however_many_turns_and_questions(guests: Path, opens: list[Path]) -> None:
    first, second = (AgentRecord(id=uuid4(), name=name, creator_id=uuid4()) for name in ("First", "Second"))
    dbs = {agent.id: open_guest(guests / str(agent.id)) for agent in (first, second)}
    try:
        turns = [(first, interrupted_turn(dbs[first.id], first)), (first, turn_of(first))]
        turns.append((second, interrupted_turn(dbs[second.id], second)))
        reads = GuestReads(turns)

        for agent, message in turns:
            assert await reads.recovery(agent, message) is None
            _ = await reads.interrupted(agent, message)
            _ = await reads.interrupted(agent, message)

        assert sorted(opens) == sorted([guests / str(first.id), guests / str(second.id)])
    finally:
        for db in dbs.values():
            db.close()


async def test_a_failed_open_is_remembered_for_the_lap_and_raised_for_each_question(
    guests: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    turns = [(agent, turn_of(agent)), (agent, turn_of(agent))]
    refuse = Mock(side_effect=PermissionError("private path"))
    monkeypatch.setattr(guest_reads, "open_transcript", refuse)
    reads = GuestReads(turns)

    for _, message in turns:
        with pytest.raises(GuestReadError):
            _ = await reads.recovery(agent, message)
        with pytest.raises(GuestReadError):
            _ = await reads.interrupted(agent, message)

    refuse.assert_called_once()


async def test_a_new_lap_reads_again_and_sees_evidence_that_arrived_since(guests: Path, opens: list[Path]) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    message = turn_of(agent)
    db = open_guest(guests / str(agent.id))
    try:
        assert await GuestReads([(agent, message)]).interrupted(agent, message) is False
        interrupt(db, message)

        assert await GuestReads([(agent, message)]).interrupted(agent, message) is True
        assert len(opens) == 2
    finally:
        db.close()
