"""The tickets of a board: its version, a column's cards, creating, reading, editing, moving and deleting a ticket,
and the comments on a ticket.

The router has no prefix: mount it with ``API_PREFIX`` beside the other board routes. Every route opens like them, only
while boards are on for the organization, and a board the caller does not reach is a 404. Anyone who reaches the board
reads and writes its tickets and their comments. The rules, the locks and the order of a board's writes live in
``services/board_tickets.py``, ``services/board_moves.py``, ``services/board_comments.py``, ``services/board_pages.py`` and
``services/board_writes.py``. A write commits the request before it answers.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from app.core.security import get_current_user
from app.db.session import flush_request_transaction
from app.records.user import UserRecord
from app.schemas.board_members import MAX_PAGE_CURSOR_LENGTH
from app.schemas.board_tickets import (
    BoardCommentCreate,
    BoardCommentPatch,
    BoardCommentsPageOut,
    BoardCommentWriteOut,
    BoardTicketCreate,
    BoardTicketMove,
    BoardTicketMoveOut,
    BoardTicketOut,
    BoardTicketPatch,
    BoardTicketsPageOut,
    BoardTicketWriteOut,
    BoardVersionOut,
)
from app.services.board_access import open_boards
from app.services.board_comments import comments_page, create_comment, delete_comment, patch_comment
from app.services.board_moves import move_ticket
from app.services.board_pages import board_version, column_page
from app.services.board_tickets import create_ticket, delete_ticket, get_ticket, patch_ticket

router = APIRouter(tags=["boards"])


@router.get("/boards/{board_id}/version", response_model=BoardVersionOut)
async def get_board_version(board_id: UUID, current_user: UserRecord = Depends(get_current_user)) -> BoardVersionOut:
    """The version a client polls: it moves with every write to the board or to anything on it."""
    return await board_version(await open_boards(current_user), board_id)


@router.get("/boards/{board_id}/columns/{column_id}/tickets", response_model=BoardTicketsPageOut)
async def get_column_tickets(
    board_id: UUID,
    column_id: UUID,
    cursor: str | None = Query(None, max_length=MAX_PAGE_CURSOR_LENGTH),
    limit: int = Query(50, ge=1, le=100),
    current_user: UserRecord = Depends(get_current_user),
) -> BoardTicketsPageOut:
    """One column's cards in order, with the board version the page was read at."""
    return await column_page(await open_boards(current_user), board_id, column_id, limit, cursor)


@router.post("/boards/{board_id}/tickets", response_model=BoardTicketWriteOut, status_code=201)
async def post_ticket(
    board_id: UUID, data: BoardTicketCreate, response: Response, current_user: UserRecord = Depends(get_current_user)
) -> BoardTicketWriteOut:
    """Create a ticket under the client's id (201); the same request again answers the ticket it made (200)."""
    created = await create_ticket(await open_boards(current_user), board_id, data)
    await flush_request_transaction()
    response.status_code = 201 if created.created else 200
    return created.ticket


@router.get("/boards/{board_id}/tickets/{ticket_id}", response_model=BoardTicketOut)
async def get_board_ticket(
    board_id: UUID, ticket_id: UUID, current_user: UserRecord = Depends(get_current_user)
) -> BoardTicketOut:
    """One ticket with its description and the people and agents it mentions."""
    return await get_ticket(await open_boards(current_user), board_id, ticket_id)


@router.patch("/boards/{board_id}/tickets/{ticket_id}", response_model=BoardTicketWriteOut)
async def patch_board_ticket(
    board_id: UUID, ticket_id: UUID, data: BoardTicketPatch, current_user: UserRecord = Depends(get_current_user)
) -> BoardTicketWriteOut:
    """Edit a ticket against the version the client read; a 409 answers with the ticket as it is."""
    ticket = await patch_ticket(await open_boards(current_user), board_id, ticket_id, data)
    await flush_request_transaction()
    return ticket


@router.post("/boards/{board_id}/tickets/{ticket_id}/move", response_model=BoardTicketMoveOut)
async def move_board_ticket(
    board_id: UUID, ticket_id: UUID, data: BoardTicketMove, current_user: UserRecord = Depends(get_current_user)
) -> BoardTicketMoveOut:
    """Put a ticket at the top of a column or right after one of its tickets; a repeated move answers 200."""
    moved = await move_ticket(await open_boards(current_user), board_id, ticket_id, data)
    await flush_request_transaction()
    return moved


@router.delete("/boards/{board_id}/tickets/{ticket_id}", status_code=204)
async def delete_board_ticket(
    board_id: UUID, ticket_id: UUID, current_user: UserRecord = Depends(get_current_user)
) -> Response:
    """Delete a ticket: board and organization admins any, a member the ones they wrote."""
    await delete_ticket(await open_boards(current_user), board_id, ticket_id)
    await flush_request_transaction()
    return Response(status_code=204)


@router.get("/boards/{board_id}/tickets/{ticket_id}/comments", response_model=BoardCommentsPageOut)
async def get_ticket_comments(
    board_id: UUID,
    ticket_id: UUID,
    cursor: str | None = Query(None, max_length=MAX_PAGE_CURSOR_LENGTH),
    limit: int = Query(50, ge=1, le=100),
    current_user: UserRecord = Depends(get_current_user),
) -> BoardCommentsPageOut:
    """A ticket's comments, oldest first, ``limit`` at a time."""
    return await comments_page(await open_boards(current_user), board_id, ticket_id, limit, cursor)


@router.post("/boards/{board_id}/tickets/{ticket_id}/comments", response_model=BoardCommentWriteOut, status_code=201)
async def post_ticket_comment(
    board_id: UUID,
    ticket_id: UUID,
    data: BoardCommentCreate,
    response: Response,
    current_user: UserRecord = Depends(get_current_user),
) -> BoardCommentWriteOut:
    """Write a comment under the client's id (201); the same request again answers the comment it made (200)."""
    created = await create_comment(await open_boards(current_user), board_id, ticket_id, data)
    await flush_request_transaction()
    response.status_code = 201 if created.created else 200
    return created.comment


@router.patch("/boards/{board_id}/tickets/{ticket_id}/comments/{comment_id}", response_model=BoardCommentWriteOut)
async def patch_ticket_comment(
    board_id: UUID,
    ticket_id: UUID,
    comment_id: UUID,
    data: BoardCommentPatch,
    current_user: UserRecord = Depends(get_current_user),
) -> BoardCommentWriteOut:
    """Give a comment a new body and mentions; only the person who wrote it may."""
    comment = await patch_comment(await open_boards(current_user), board_id, ticket_id, comment_id, data)
    await flush_request_transaction()
    return comment


@router.delete("/boards/{board_id}/tickets/{ticket_id}/comments/{comment_id}", status_code=204)
async def delete_ticket_comment(
    board_id: UUID, ticket_id: UUID, comment_id: UUID, current_user: UserRecord = Depends(get_current_user)
) -> Response:
    """Remove a comment: its author, the board's admins and the organization's."""
    await delete_comment(await open_boards(current_user), board_id, ticket_id, comment_id)
    await flush_request_transaction()
    return Response(status_code=204)
