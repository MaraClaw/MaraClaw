"""The checks a claimed board dispatch passes again, from fresh reads, before its model runs.

What the people involved may do now decides, never what the mention once allowed: first the agent's own grant on the
ticket, then the dispatch's own mentioner (an active member of the board's organization who still reaches the board and
may use the agent), then the agent's daily budget. Each refusal is one of the fixed texts below, so nothing a person
wrote ever reaches a notice."""

from datetime import datetime, timedelta
from typing import Final, assert_never

from fastapi import HTTPException

from app.core.domain.boards import MAX_AGENT_DISPATCHES_PER_DAY
from app.core.permissions import check_agent_access
from app.core.security import load_user_principal
from app.dao.board_dispatch_dao import board_dispatch_dao
from app.records.board import BoardRecord
from app.records.board_dispatch import BoardDispatchRecord
from app.services.board_access import access_for
from app.services.board_agent_access import AgentRefusal, Refused, agent_grant

AGENT_GONE: Final = "The agent is no longer there"
SYSTEM_AGENT: Final = "System agents do not work on boards"
OTHER_COMPANY: Final = "The agent belongs to another company"
BOARDS_OFF: Final = "Boards are turned off for your company"
TICKET_GONE: Final = "The ticket is no longer there"
MENTION_TAKEN_BACK: Final = "The mention was taken back"
MENTIONER_GONE: Final = "The person who mentioned the agent is no longer there"
LOST_ACCESS: Final = "The person who mentioned the agent no longer has access to the board or to the agent"
DAILY_LIMIT: Final = f"The agent has reached its limit of {MAX_AGENT_DISPATCHES_PER_DAY} board runs a day"
DAY: Final = timedelta(hours=24)


def _why(reason: AgentRefusal) -> str:
    match reason:
        case AgentRefusal.AGENT_MISSING:
            return AGENT_GONE
        case AgentRefusal.SYSTEM_AGENT:
            return SYSTEM_AGENT
        case AgentRefusal.OTHER_COMPANY:
            return OTHER_COMPANY
        case AgentRefusal.FEATURE_OFF:
            return BOARDS_OFF
        case AgentRefusal.TICKET_MISSING:
            return TICKET_GONE
        case AgentRefusal.NO_MENTION:
            return MENTION_TAKEN_BACK
        case AgentRefusal.MENTIONER_GONE:
            return MENTIONER_GONE
        case AgentRefusal.MENTIONER_LOST_ACCESS:
            return LOST_ACCESS
        case _:
            assert_never(reason)


async def _mentioner_may_still(claim: BoardDispatchRecord, board: BoardRecord) -> bool:
    """Whether the person who made this dispatch's mention is still an active member who reaches the board and may use
    the agent, read from SQL now; another person's mention of the agent on the same ticket is no help to them."""
    if claim.created_by is None:
        return False
    try:
        mentioner = await load_user_principal(claim.created_by, fresh=True)
        _ = await check_agent_access(mentioner, claim.agent_id, fresh=True)
    except HTTPException:
        return False
    return mentioner.tenant_id == board.tenant_id and await access_for(mentioner, board) is not None


async def refusal(claim: BoardDispatchRecord, *, now: datetime) -> str | None:
    """The fixed text of what stops this dispatch from running now, in the order checked; None when it may run.

    The daily budget counts the agent's older dispatches of the last day that were not skipped, so the burst that
    exceeds it loses its newest runs and never starves one already waiting.
    """
    granted = await agent_grant(claim.agent_id, claim.ticket_id)
    if isinstance(granted, Refused):
        return _why(granted.reason)
    if claim.created_by is None:
        return MENTIONER_GONE
    if not await _mentioner_may_still(claim, granted.board):
        return LOST_ACCESS
    if await board_dispatch_dao.count_before(claim, since=now - DAY) >= MAX_AGENT_DISPATCHES_PER_DAY:
        return DAILY_LIMIT
    return None
