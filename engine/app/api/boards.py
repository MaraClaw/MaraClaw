"""Kanban boards of an organization: the status read, and create, read, rename and delete of a board.

The router has no prefix and is mounted with ``API_PREFIX``. Every route but the status read opens only while a
platform admin has turned boards on for the organization (``open_boards``); the status read answers either way so a
client can tell the feature is off. The access rule, the locks, the limit and the audit rows live in
``services/board_access.py`` and ``services/boards.py``. A write commits the request before it answers, so a client that
opens the board it just changed reads the change. The member, column, mention and ticket routes live in
``board_members.py``, ``board_mentions.py`` and ``board_tickets.py`` and are included below.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, Response

from app.api.board_members import router as board_members_router
from app.api.board_mentions import router as board_mentions_router
from app.api.board_tickets import router as board_tickets_router
from app.core.security import get_current_user
from app.db.session import flush_request_transaction
from app.records.user import UserRecord
from app.schemas.board import BoardCreate, BoardOut, BoardRename, BoardsStatusOut
from app.services.board_access import board_caller, open_boards, visible_board
from app.services.boards import board_out, boards_status, create_board, delete_board, rename_board

router = APIRouter(tags=["boards"])
router.include_router(board_members_router)
router.include_router(board_mentions_router)
router.include_router(board_tickets_router)


@router.get("/boards", response_model=BoardsStatusOut)
async def get_boards_status(current_user: UserRecord = Depends(get_current_user)) -> BoardsStatusOut:
    """Whether boards are on, the organization's limit and use, and the boards the caller reaches with their role."""
    return await boards_status(await board_caller(current_user))


@router.post("/boards", response_model=BoardOut, status_code=201)
async def post_board(data: BoardCreate, current_user: UserRecord = Depends(get_current_user)) -> BoardOut:
    """Organization admins only; 409 ``board_limit_reached`` at the tier's limit and ``board_name_taken`` on a name."""
    board = await create_board(await open_boards(current_user), data.name)
    await flush_request_transaction()
    return board


@router.get("/boards/{board_id}", response_model=BoardOut)
async def get_board(board_id: UUID, current_user: UserRecord = Depends(get_current_user)) -> BoardOut:
    """A board the caller reaches; every other board, another organization's included, is 404."""
    return board_out(await visible_board(await open_boards(current_user), board_id))


@router.patch("/boards/{board_id}", response_model=BoardOut)
async def patch_board(
    board_id: UUID, data: BoardRename, current_user: UserRecord = Depends(get_current_user)
) -> BoardOut:
    """Organization admins only; 403 for someone who reaches the board without being one."""
    board = await rename_board(await open_boards(current_user), board_id, data.name)
    await flush_request_transaction()
    return board


@router.delete("/boards/{board_id}", status_code=204)
async def remove_board(board_id: UUID, current_user: UserRecord = Depends(get_current_user)) -> Response:
    """Organization admins only; the board goes with its columns, tickets and members, and its slot is free again."""
    await delete_board(await open_boards(current_user), board_id)
    await flush_request_transaction()
    return Response(status_code=204)
