"""Moving a ticket: to the top of a column or right after one of its tickets, in its own column or in another.

A move is judged under the board row, like every write to a board, so the column and the ticket it follows are read
after the movers ahead of it committed and the key is made from the neighbors found there: two movers never choose the
same key for a place. A move to the place the ticket already holds writes nothing, whatever version it names, so a retry
of a move that was made and a double drop both answer the ticket as it is; the bump that took the board row is given
back with a rollback then, which keeps the board version moving only when something moved. An agent moves the ticket it
was handed through the same steps, against the version the ticket has under the board row (``move_ticket_as_agent``).
"""

from uuid import UUID

from app.dao.board_dao import board_ticket_dao
from app.dao.board_placement import PlaceAt, PlacementQuery
from app.db.connection import DbConnection
from app.db.session import connection_ctx
from app.records.board import BoardRecord
from app.schemas.board_tickets import BoardTicketMove, BoardTicketMoveOut
from app.services.board_access import BoardCaller, visible_board
from app.services.board_agent_access import Granted
from app.services.board_columns import INVALID_MOVE_TARGET_CODE
from app.services.board_tickets import stale_or_gone, stale_ticket, ticket_not_found, ticket_out
from app.services.board_writes import (
    judge_place,
    lock_for_agent_write,
    lock_for_write,
    make_slot,
    retry_position_conflicts,
    sits_in_place,
)


async def _move_locked(
    db: DbConnection,
    board: BoardRecord,
    version: int,
    ticket_id: UUID,
    query: PlacementQuery,
    expected_version: int | None,
    author_avatar_url: str | None,
) -> BoardTicketMoveOut:
    """Move the ticket once the board row is locked and bumped to ``version``; the place is judged here, under that row.

    ``expected_version`` is the ticket version the mover read. None takes the ticket's own, for a mover that reads it
    under the lock, which therefore never meets a stale one. ``author_avatar_url`` is read before that lock.
    """
    before = version - 1
    ticket = await board_ticket_dao.lock_in_board(ticket_id, board.id)
    if ticket is None:
        raise ticket_not_found()
    near = await board_ticket_dao.placement(query)
    judge_place(near, query, INVALID_MOVE_TARGET_CODE)
    if sits_in_place(ticket, query.column_id, near):
        await db.rollback()
        return BoardTicketMoveOut(ticket=await ticket_out(ticket, author_avatar_url), board_version=before)
    expected = ticket.version if expected_version is None else expected_version
    if ticket.version != expected:
        raise await stale_ticket(ticket, before, author_avatar_url)
    slot = await make_slot(query, near)
    if slot.renumbered:
        await board_ticket_dao.renumber(board.id, query.column_id, slot.renumbered)
    changes = {"column_id": query.column_id, "position": slot.key}
    moved = await board_ticket_dao.update_if_version(ticket.id, board.id, expected, changes)
    if moved is None:
        raise await stale_or_gone(board.id, ticket.id, before, author_avatar_url)
    return BoardTicketMoveOut(ticket=await ticket_out(moved, author_avatar_url), board_version=version)


async def move_ticket(
    caller: BoardCaller, board_id: UUID, ticket_id: UUID, data: BoardTicketMove
) -> BoardTicketMoveOut:
    """Move a ticket against the version the client read; 409 with the ticket as it is when it changed since.

    ``after_id`` is the ticket of ``to_column_id`` it goes right behind, or null for the top of that column; the key it
    gets is made here from the neighbors of that place, never taken from the client. A column whose keys ran out of
    room is renumbered first, in order, in the same transaction.
    """
    board = (await visible_board(caller, board_id)).board
    at = PlaceAt.TOP if data.after_id is None else PlaceAt.AFTER
    query = PlacementQuery(board.id, data.to_column_id, at, data.after_id, ticket_id)
    avatar_url = await board_ticket_dao.author_avatar(ticket_id, board.id)

    async def attempt() -> BoardTicketMoveOut:
        async with connection_ctx() as db:
            locked = await lock_for_write(db, caller, board)
            return await _move_locked(db, board, locked.version, ticket_id, query, data.expected_version, avatar_url)

    return await retry_position_conflicts(attempt)


async def move_ticket_as_agent(grant: Granted, to_column_id: UUID, after_id: UUID | None) -> BoardTicketMoveOut:
    """Move the ticket of ``grant`` to the top of a column, or right behind ``after_id``, against the version it has now.

    The steps are a person's, under the same board row, with the ticket's own version read there. A move to the place
    the ticket already holds writes nothing, so a repeat of a move answers the ticket as it is.
    """
    at = PlaceAt.TOP if after_id is None else PlaceAt.AFTER
    query = PlacementQuery(grant.board.id, to_column_id, at, after_id, grant.ticket.id)
    avatar_url = await board_ticket_dao.author_avatar(grant.ticket.id, grant.board.id)

    async def attempt() -> BoardTicketMoveOut:
        async with connection_ctx() as db:
            locked = await lock_for_agent_write(db, grant)
            return await _move_locked(db, grant.board, locked.version, grant.ticket.id, query, None, avatar_url)

    return await retry_position_conflicts(attempt)
