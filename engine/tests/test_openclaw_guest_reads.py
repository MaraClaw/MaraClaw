"""One lap's guest transcript reads: each agent's database is opened once and a failure is memoized with it."""

import sqlite3
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from app.core.domain.gateway import GatewayMessageStatus
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.services import openclaw_guest_reads as guest_reads
from app.services.agent_manager import agent_manager
from app.services.openclaw_guest_reads import GuestReadError, GuestReads, Turn, TurnRead, read_turns
from app.services.openclaw_interrupted_inputs import Interruption
from app.services.openclaw_recovered_inputs import SuccessfulRecovery
from app.services.openclaw_transcript import TranscriptSource, open_transcript
from test_openclaw_interrupted_inputs import (
    K_CRASHED,
    K_KILLED,
    K_STOPPED,
    KILLED_BEFORE_RESUME_STEP,
    Session,
    open_guest,
    seed,
)
from test_openclaw_recovered_inputs import R_STOPPED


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


def turn_of(agent: AgentRecord, session: Session) -> GatewayMessageRecord:
    """The engine row of ``session``'s turn: its message id and the reply binding its session key is made of."""
    return GatewayMessageRecord(
        session.message, agent.id, "turn", status=GatewayMessageStatus.DELIVERED, reply_binding_id=session.binding
    )


def test_one_open_answers_every_turn_of_an_agent(tmp_path: Path, opens: list[Path]) -> None:
    db = open_guest(tmp_path)
    try:
        seed(db, K_KILLED)
        seed(db, R_STOPPED)
        quiet = Turn(K_KILLED.key, uuid4())

        answers = read_turns(tmp_path, [K_KILLED.turn(), R_STOPPED.turn(), quiet])

        assert opens == [tmp_path]
        assert answers[K_KILLED.message] == TurnRead(None, Interruption.WHILE_RUNNING)
        assert isinstance(answers[R_STOPPED.message].recovery, SuccessfulRecovery)
        assert answers[R_STOPPED.message].interrupted is None
        assert answers[quiet.message_id] == TurnRead(None, None)
    finally:
        db.close()


def test_a_guest_without_a_database_has_no_evidence(tmp_path: Path) -> None:
    turn = Turn("agent:main:hook:maraclaw:any", uuid4())

    assert read_turns(tmp_path / "absent", [turn]) == {turn.message_id: TurnRead(None, None)}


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
    slow, fine = K_STOPPED, K_KILLED
    db = open_guest(tmp_path)
    try:
        seed(db, slow)
        seed(db, fine)
        real = guest_reads.interruption

        def question(conn: sqlite3.Connection, key: str, message_id: UUID) -> Interruption | None:
            if message_id == slow.message:
                raise sqlite3.OperationalError("interrupted")
            return real(conn, key, message_id)

        monkeypatch.setattr(guest_reads, "interruption", question)
        answers = read_turns(tmp_path, [slow.turn(), fine.turn()])

        assert isinstance(answers[slow.message].interrupted, GuestReadError)
        assert answers[slow.message].recovery is None
        assert answers[fine.message] == TurnRead(None, Interruption.WHILE_RUNNING)
    finally:
        db.close()


async def test_a_lap_opens_each_agent_once_however_many_turns_and_questions(guests: Path, opens: list[Path]) -> None:
    first, second = (AgentRecord(id=uuid4(), name=name, creator_id=uuid4()) for name in ("First", "Second"))
    dbs = {agent.id: open_guest(guests / str(agent.id)) for agent in (first, second)}
    try:
        seed(dbs[first.id], K_STOPPED)
        seed(dbs[second.id], K_KILLED)
        turns = [(first, turn_of(first, K_STOPPED)), (first, turn_of(first, K_CRASHED))]
        turns.append((second, turn_of(second, K_KILLED)))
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
    turns = [(agent, turn_of(agent, K_STOPPED)), (agent, turn_of(agent, K_KILLED))]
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
    message = turn_of(agent, K_KILLED)
    db = open_guest(guests / str(agent.id))
    try:
        seed(db, KILLED_BEFORE_RESUME_STEP)
        assert await GuestReads([(agent, message)]).interrupted(agent, message) is None
        seed(db, K_KILLED)

        assert await GuestReads([(agent, message)]).interrupted(agent, message) is Interruption.WHILE_RUNNING
        assert len(opens) == 2
    finally:
        db.close()
