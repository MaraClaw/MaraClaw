"""What a board shows without opening a ticket: its version, which a client polls, and one page of a column's cards.

Anyone who reaches the board reads both. The cursor of a page is read only after the caller is let in and the column
is known to be the board's, and it continues only that column of that board.
"""

from uuid import UUID

from fastapi import HTTPException

from app.dao.board_dao import board_column_dao, board_ticket_dao
from app.dao.board_page import BoardTicketPosition, BoardTicketWindow
from app.records.board import BoardTicketRecord
from app.records.board_person import BoardAssignee
from app.schemas.board_tickets import BoardTicketAssigneeOut, BoardTicketCardOut, BoardTicketsPageOut, BoardVersionOut
from app.services.board_access import BoardCaller, visible_board
from app.services.page_cursor import decode_cursor, encode_cursor


def _card(ticket: BoardTicketRecord, assignee: BoardAssignee | None) -> BoardTicketCardOut:
    return BoardTicketCardOut(
        id=ticket.id,
        column_id=ticket.column_id,
        number=ticket.number,
        type=ticket.type,
        priority=ticket.priority,
        title=ticket.title,
        assignee=None if assignee is None else BoardTicketAssigneeOut.model_validate(assignee, from_attributes=True),
        author_name=ticket.author_name,
        version=ticket.version,
        created_at=ticket.created_at,
        updated_at=ticket.updated_at,
    )


async def board_version(caller: BoardCaller, board_id: UUID) -> BoardVersionOut:
    """The board's version, which every write to the board or anything on it moves one step."""
    return BoardVersionOut(version=(await visible_board(caller, board_id)).board.version)


async def column_page(
    caller: BoardCaller, board_id: UUID, column_id: UUID, limit: int, cursor: str | None
) -> BoardTicketsPageOut:
    """The cards of one column in order, ``limit`` at a time, after the position ``cursor`` holds.

    ``board_version`` is read before the page, in the same request, so a page is never older than the version it
    carries: a client that polls a higher one fetches again, and one that polls the same has missed nothing.
    """
    board = (await visible_board(caller, board_id)).board
    if await board_column_dao.get_in_board(column_id, board.id) is None:
        raise HTTPException(404, "Column not found")
    scope = f"board:{board.id}:column:{column_id}"
    after = decode_cursor(cursor, scope, BoardTicketPosition)
    page = await board_ticket_dao.list_page(BoardTicketWindow(board.id, column_id, after, limit))
    wanted = sorted({ticket.assignee_id for ticket in page.items if ticket.assignee_id is not None})
    assignees = await board_ticket_dao.assignees(board.tenant_id, wanted)
    return BoardTicketsPageOut(
        items=[
            _card(ticket, None if ticket.assignee_id is None else assignees.get(ticket.assignee_id))
            for ticket in page.items
        ],
        next_cursor=None if page.next_position is None else encode_cursor(scope, page.next_position),
        board_version=board.version,
    )
