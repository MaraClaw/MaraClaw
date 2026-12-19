"""The people and the columns of a board: who is on it, who could join, its admins, and its column list.

One router holds both families, since both are the board's own rows, written by its admins under the same locks. It has
no prefix and is mounted with ``API_PREFIX``; every route opens only while boards are on for the organization
(``open_boards``). Anyone who reaches the board reads its people and columns. The rules, the locks and the audit rows
live in ``services/board_members.py`` and ``services/board_columns.py``. A write commits the request before it answers.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from app.core.security import get_current_user
from app.db.session import flush_request_transaction
from app.records.user import UserRecord
from app.schemas.board_members import (
    MAX_PAGE_CURSOR_LENGTH,
    MAX_SEARCH_LENGTH,
    BoardAdminsOut,
    BoardAdminsSet,
    BoardCandidatesPageOut,
    BoardColumnCreate,
    BoardColumnOut,
    BoardColumnPatch,
    BoardColumnsOut,
    BoardMemberAdd,
    BoardMemberOut,
    BoardMembersPageOut,
)
from app.services.board_access import open_boards
from app.services.board_columns import create_column, delete_column, list_columns, update_column
from app.services.board_members import add_member, list_candidates, list_members, remove_member, set_admins

router = APIRouter(tags=["boards"])


@router.get("/boards/{board_id}/members", response_model=BoardMembersPageOut)
async def get_board_members(
    board_id: UUID,
    cursor: str | None = Query(None, max_length=MAX_PAGE_CURSOR_LENGTH),
    limit: int = Query(50, ge=1, le=100),
    current_user: UserRecord = Depends(get_current_user),
) -> BoardMembersPageOut:
    """The people on a board by name, with their role and whether they are active; anyone who reaches the board."""
    return await list_members(await open_boards(current_user), board_id, cursor, limit)


@router.put("/boards/{board_id}/admins", response_model=BoardAdminsOut)
async def put_board_admins(
    board_id: UUID, data: BoardAdminsSet, current_user: UserRecord = Depends(get_current_user)
) -> BoardAdminsOut:
    """Organization admins only: the listed people administer the board and every other admin becomes a member."""
    admins = await set_admins(await open_boards(current_user), board_id, data.user_ids)
    await flush_request_transaction()
    return admins


@router.post("/boards/{board_id}/members", response_model=BoardMemberOut, status_code=201)
async def post_board_member(
    board_id: UUID, data: BoardMemberAdd, response: Response, current_user: UserRecord = Depends(get_current_user)
) -> BoardMemberOut:
    """Put a person on the board as a member (201); a person already on it is left as they are (200)."""
    added = await add_member(await open_boards(current_user), board_id, data.user_id)
    await flush_request_transaction()
    response.status_code = 201 if added.created else 200
    return added.person


@router.delete("/boards/{board_id}/members/{user_id}", status_code=204)
async def remove_board_member(
    board_id: UUID, user_id: UUID, current_user: UserRecord = Depends(get_current_user)
) -> Response:
    """Take a person off the board; only an organization admin removes a board admin."""
    await remove_member(await open_boards(current_user), board_id, user_id)
    await flush_request_transaction()
    return Response(status_code=204)


@router.get("/boards/{board_id}/member-candidates", response_model=BoardCandidatesPageOut)
async def get_board_member_candidates(
    board_id: UUID,
    q: str | None = Query(None, max_length=MAX_SEARCH_LENGTH),
    include_members: bool = Query(False),
    cursor: str | None = Query(None, max_length=MAX_PAGE_CURSOR_LENGTH),
    limit: int = Query(50, ge=1, le=100),
    current_user: UserRecord = Depends(get_current_user),
) -> BoardCandidatesPageOut:
    """The people the board could take, matching ``q`` in a name or an email; board admins and organization admins."""
    return await list_candidates(await open_boards(current_user), board_id, q, include_members, cursor, limit)


@router.get("/boards/{board_id}/columns", response_model=BoardColumnsOut)
async def get_board_columns(board_id: UUID, current_user: UserRecord = Depends(get_current_user)) -> BoardColumnsOut:
    """The board's columns left to right; anyone who reaches the board."""
    return await list_columns(await open_boards(current_user), board_id)


@router.post("/boards/{board_id}/columns", response_model=BoardColumnOut, status_code=201)
async def post_board_column(
    board_id: UUID, data: BoardColumnCreate, current_user: UserRecord = Depends(get_current_user)
) -> BoardColumnOut:
    """A column at the end of the board, or right behind ``after_id``; 409 ``column_limit_reached`` and ``column_name_taken``."""
    column = await create_column(await open_boards(current_user), board_id, data.name, data.after_id)
    await flush_request_transaction()
    return column


@router.patch("/boards/{board_id}/columns/{column_id}", response_model=BoardColumnOut)
async def patch_board_column(
    board_id: UUID, column_id: UUID, data: BoardColumnPatch, current_user: UserRecord = Depends(get_current_user)
) -> BoardColumnOut:
    """Rename a column, move it (``after_id`` null is the first place) or both."""
    column = await update_column(await open_boards(current_user), board_id, column_id, data)
    await flush_request_transaction()
    return column


@router.delete("/boards/{board_id}/columns/{column_id}", status_code=204)
async def remove_board_column(
    board_id: UUID,
    column_id: UUID,
    move_to: UUID | None = Query(None),
    current_user: UserRecord = Depends(get_current_user),
) -> Response:
    """Delete a column, moving its tickets to the end of ``move_to``; 409 ``column_not_empty`` when it has tickets and no target."""
    await delete_column(await open_boards(current_user), board_id, column_id, move_to)
    await flush_request_transaction()
    return Response(status_code=204)
