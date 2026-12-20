"""The picker behind a board's @ mentions: who and what a ticket or comment on the board may mention.

The router has no prefix: mount it with ``API_PREFIX`` next to the board routes it belongs to. It opens like them:
only while boards are on for the organization, and a board the caller does not reach is 404. The rules live in
``services/board_mentions.py``.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.core.security import get_current_user
from app.records.user import UserRecord
from app.schemas.board_mentions import (
    DEFAULT_MENTION_CANDIDATES,
    MAX_MENTION_CANDIDATES,
    MAX_MENTION_CURSOR_LENGTH,
    MAX_MENTION_SEARCH_LENGTH,
    MentionCandidatesOut,
    MentionKindFilter,
)
from app.services.board_access import open_boards, visible_board
from app.services.board_mentions import mention_candidates

router = APIRouter(tags=["boards"])


@router.get("/boards/{board_id}/mention-candidates", response_model=MentionCandidatesOut)
async def get_mention_candidates(
    board_id: UUID,
    q: str = Query("", max_length=MAX_MENTION_SEARCH_LENGTH),
    kind: MentionKindFilter = MentionKindFilter.ALL,
    limit: int = Query(DEFAULT_MENTION_CANDIDATES, ge=1, le=MAX_MENTION_CANDIDATES),
    cursor: str | None = Query(None, max_length=MAX_MENTION_CURSOR_LENGTH),
    current_user: UserRecord = Depends(get_current_user),
) -> MentionCandidatesOut:
    """The board's access set, then the agents the caller sees; ``q`` is a literal fragment of a name or an email."""
    visible = await visible_board(await open_boards(current_user), board_id)
    return await mention_candidates(visible.board, current_user, search=q, kind=kind, limit=limit, cursor=cursor)
