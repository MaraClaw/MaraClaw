"""A dispatch row built in memory, for the tests that need no database."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.core.domain.boards import BoardDispatchState
from app.records.board_dispatch import BoardDispatchRecord, DispatchEffects

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)


def a_claim(
    *, ticket_id: UUID | None = None, attempts: int = 1, effects: DispatchEffects | None = None
) -> BoardDispatchRecord:
    """A dispatch some worker has just claimed at ``NOW``."""
    ticket = ticket_id or uuid4()
    return BoardDispatchRecord(
        id=uuid4(),
        tenant_id=uuid4(),
        board_id=uuid4(),
        ticket_id=ticket,
        source_id=ticket,
        agent_id=uuid4(),
        created_by=uuid4(),
        state=BoardDispatchState.RUNNING,
        attempts=attempts,
        available_at=NOW,
        claim_token=uuid4(),
        lease_expires_at=NOW + timedelta(seconds=300),
        effects=effects or DispatchEffects(),
        detail="",
        created_at=NOW,
        updated_at=NOW,
        finished_at=None,
    )
