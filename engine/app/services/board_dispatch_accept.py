"""Queueing the agent runs a save's mentions start, in the transaction that wrote the mentions."""

from uuid import UUID

from app.dao.board_dispatch_dao import board_dispatch_dao
from app.db.connection import DbConnection
from app.records.board import BoardRecord
from app.records.board_dispatch import NewDispatches
from app.records.user import UserRecord


async def queue_dispatches(
    db: DbConnection,
    *,
    board: BoardRecord,
    ticket_id: UUID,
    source_id: UUID,
    author: UserRecord,
    agent_ids: tuple[UUID, ...],
) -> None:
    """Queue a run for each agent a person's save newly mentioned in one text, for that person.

    ``source_id`` is the text: the ticket for its description, else the comment. Call it right after ``apply_mentions``
    with the agents that reported as new, on the connection of the same save: the dispatches commit with the ledger rows
    they answer, a rolled-back save leaves none, and it takes no lock of its own.
    """
    if agent_ids:
        _ = await board_dispatch_dao.accept(
            db, NewDispatches(board.tenant_id, board.id, ticket_id, source_id, author.id, agent_ids)
        )
