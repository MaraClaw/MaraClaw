"""Accepted chat `/goal` commands: the recorded operation, the runs a pause captured and the hold that fences an attempt.

An operation is held by one attempt at a time: the process that accepted the message, a replay of it, or the recovery
worker once the hold lapsed or was given back. ``GoalHold`` is that attempt's identity; every write of the operation is
fenced on it, and ``GoalHoldLostError`` tells a stale attempt that another one took over.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final
from uuid import UUID

from pydantic import TypeAdapter

from app.services.chat_goal_command import GoalCommandKind

# How long an attempt holds an operation before another may take it over. Each fenced write extends it, so a step that
# waits on the guest (one stop gets `STOP_DEADLINE_SECONDS`, 20 s) starts with a full hold.
GOAL_HOLD_SECONDS: Final = 60.0


class PauseTargetState(StrEnum):
    """Where the pause of one captured run stands."""

    PENDING = "pending"
    # An interrupted stop may already have reached the guest. Recovery cannot confirm it.
    STOPPING = "stopping"
    PAUSED = "paused"
    # Released to pending, but the guest stop failed: the run may still finish in the guest.
    UNSTOPPED = "unstopped"
    # The captured run had ended (or its task is gone), so nothing was released.
    ENDED = "ended"


@dataclass(frozen=True, slots=True)
class GoalHold:
    """One attempt's hold on an operation; ``attempts`` counts every attempt so far, this one included."""

    origin_key: str
    token: UUID
    attempts: int


class GoalHoldLostError(Exception):
    """Another attempt took the operation over, or it finished: this attempt must stop without writing."""


@dataclass(frozen=True, slots=True)
class NewGoalOperation:
    """A command as its accept transaction records it. ``session_id`` is where the replies go."""

    origin_key: str
    kind: GoalCommandKind
    objective: str
    agent_id: UUID
    user_id: UUID
    session_id: UUID


@dataclass(frozen=True, slots=True)
class PauseTarget:
    """A run a pause captured: the task and the claim token it ran under (``None`` for a task set to doing by hand)."""

    task_id: UUID
    claim_token: UUID | None
    title: str


@dataclass(frozen=True, slots=True)
class GoalAnswer:
    """The reply an operation decided on, with the task a start created and the claim it still has to dispatch."""

    text: str
    task_id: UUID | None = None
    start_token: UUID | None = None


@dataclass(frozen=True, slots=True)
class PauseSettlement:
    """How the stop of target ``position`` went, and the task log row its release writes."""

    position: int
    stop_failed: bool
    log: str


@dataclass(frozen=True, slots=True)
class ChatGoalOperationRecord:
    origin_key: str
    agent_id: UUID
    user_id: UUID
    session_id: UUID
    kind: GoalCommandKind
    objective: str
    result: str | None
    task_id: UUID | None
    start_token: UUID | None
    dispatched_at: datetime | None
    replied_at: datetime | None
    finished_at: datetime | None
    claim_token: UUID | None
    lease_expires_at: datetime | None
    attempts: int
    created_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> ChatGoalOperationRecord:
        return _OPERATION_ADAPTER.validate_python(dict(row))

    def answer(self) -> GoalAnswer | None:
        """The recorded answer, or ``None`` while no attempt has decided one."""
        if self.result is None:
            return None
        return GoalAnswer(self.result, self.task_id, self.start_token)


@dataclass(frozen=True, slots=True)
class ChatGoalPauseTargetRecord:
    origin_key: str
    position: int
    task_id: UUID | None
    claim_token: UUID | None
    title: str
    state: PauseTargetState

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> ChatGoalPauseTargetRecord:
        return _TARGET_ADAPTER.validate_python(dict(row))


_OPERATION_ADAPTER = TypeAdapter(ChatGoalOperationRecord)
_TARGET_ADAPTER = TypeAdapter(ChatGoalPauseTargetRecord)
