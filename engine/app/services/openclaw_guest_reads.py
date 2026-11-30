"""One reconciler lap's read-only look at the guest transcripts of delivered turns.

An agent's transcript database is opened once per lap and read inside one snapshot, however many of its delivered
turns the page holds. The memo keeps transcript answers and read failures only and dies with the lap: receipts,
authorization and "no published reply yet" are decided in PostgreSQL on every call and never live here.
"""

import sqlite3
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import final
from uuid import UUID

import anyio

from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.services.openclaw_interrupted_inputs import interrupted_before_consumption
from app.services.openclaw_recovered_inputs import SuccessfulRecovery, successful_recovery
from app.services.openclaw_transcript import open_transcript
from app.services.openclaw_turns import runtime_session_key


class GuestReadError(Exception):
    """The guest transcript, or one answer from it, could not be read: nothing is known about the turn."""


@dataclass(frozen=True, slots=True)
class Turn:
    session_key: str
    message_id: UUID


@dataclass(frozen=True, slots=True)
class TurnRead:
    """Both answers about one delivered turn, each the answer or the failure to give it."""

    recovery: SuccessfulRecovery | GuestReadError | None
    interrupted: bool | GuestReadError


def _ask[Answer](
    question: Callable[[sqlite3.Connection, str, UUID], Answer], db: sqlite3.Connection, turn: Turn
) -> Answer | GuestReadError:
    try:
        return question(db, turn.session_key, turn.message_id)
    except sqlite3.Error:
        return GuestReadError()


def _known[Answer](answer: Answer | GuestReadError) -> Answer:
    if isinstance(answer, GuestReadError):
        raise answer
    return answer


def read_turns(root: Path, turns: Sequence[Turn]) -> dict[UUID, TurnRead]:
    """Answer both questions for every turn from one open of ``root``'s transcript, in one read snapshot.

    A guest without a database yet has no evidence. Any other failure to open or snapshot it fails every turn alike.
    """
    try:
        with open_transcript(root) as source, closing(sqlite3.connect(source.uri, uri=True, timeout=1)) as db:
            _ = db.execute("PRAGMA query_only=ON")
            _ = db.execute("BEGIN")
            return {
                turn.message_id: TurnRead(
                    _ask(successful_recovery, db, turn), _ask(interrupted_before_consumption, db, turn)
                )
                for turn in turns
            }
    except FileNotFoundError:
        return dict.fromkeys((turn.message_id for turn in turns), TurnRead(None, False))
    except OSError, sqlite3.Error:
        failed = GuestReadError()
        return dict.fromkeys((turn.message_id for turn in turns), TurnRead(failed, failed))


@final
class GuestReads:
    """Transcript answers for the delivered turns of one lap, read once per agent on first use.

    Build one per lap and drop it with the lap: a witness found here is evidence for this lap only.
    """

    def __init__(self, delivered: Iterable[tuple[AgentRecord, GatewayMessageRecord]]) -> None:
        self._turns: dict[UUID, list[Turn]] = {}
        for agent, message in delivered:
            self._turns.setdefault(agent.id, []).append(Turn(runtime_session_key(message), message.id))
        self._reads: dict[UUID, dict[UUID, TurnRead]] = {}

    async def recovery(self, agent: AgentRecord, message: GatewayMessageRecord) -> SuccessfulRecovery | None:
        """The exact successful-recovery witness of ``message``, or ``None``; ``GuestReadError`` when unreadable."""
        return _known((await self._read(agent, message)).recovery)

    async def interrupted(self, agent: AgentRecord, message: GatewayMessageRecord) -> bool:
        """Whether ``message`` was interrupted before its input was consumed; ``GuestReadError`` when unreadable."""
        return _known((await self._read(agent, message)).interrupted)

    async def _read(self, agent: AgentRecord, message: GatewayMessageRecord) -> TurnRead:
        reads = self._reads.get(agent.id)
        if reads is None:
            from app.services.agent_manager import agent_manager

            reads = await anyio.to_thread.run_sync(
                read_turns, agent_manager._agent_dir(agent.id), self._turns[agent.id]
            )
            self._reads[agent.id] = reads
        return reads[message.id]
