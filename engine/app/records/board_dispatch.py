"""Board agent dispatches: the queue row an @ mention of an agent leaves, and the writes a worker has confirmed on it."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final, cast
from uuid import UUID

from pydantic import TypeAdapter

from app.core.domain.boards import BoardDispatchState, BoardToolName


@dataclass(frozen=True, slots=True)
class DispatchPolicy:
    lease_seconds: int
    max_attempts: int


@dataclass(frozen=True, slots=True)
class NewDispatches:
    """The agents one save newly mentioned in one text (``source_id``: the ticket for its description, else the comment),
    queued for the person who wrote it."""

    tenant_id: UUID
    board_id: UUID
    ticket_id: UUID
    source_id: UUID
    created_by: UUID
    agent_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class DispatchEffects:
    """What a dispatch's run has written to the board: the write tool started and not yet answered (its outcome is unknown
    until it is confirmed or refused), and the writes confirmed so far."""

    inflight: BoardToolName | None = None
    confirmed: tuple[BoardToolName, ...] = ()

    @property
    def began(self) -> bool:
        """Whether a write has started: one more run could repeat it."""
        return self.inflight is not None or bool(self.confirmed)

    def to_json(self) -> dict[str, object]:
        return cast("dict[str, object]", _EFFECTS.dump_python(self, mode="json"))


@dataclass(frozen=True, slots=True)
class DispatchSettlement:
    """How a claimed dispatch ends: a terminal state, or ``PENDING`` with the time it may be claimed again."""

    state: BoardDispatchState
    detail: str = ""
    available_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class BoardDispatchRecord:
    """One agent run an @ mention queued. ``created_by`` is the person who mentioned the agent, None once they are deleted."""

    id: UUID
    tenant_id: UUID
    board_id: UUID
    ticket_id: UUID
    source_id: UUID
    agent_id: UUID
    created_by: UUID | None
    state: BoardDispatchState
    attempts: int
    available_at: datetime
    claim_token: UUID | None
    lease_expires_at: datetime | None
    effects: DispatchEffects
    detail: str
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> BoardDispatchRecord:
        return _DISPATCH.validate_python(dict(row))


_EFFECTS: Final = TypeAdapter(DispatchEffects)
_DISPATCH: Final = TypeAdapter(BoardDispatchRecord)
