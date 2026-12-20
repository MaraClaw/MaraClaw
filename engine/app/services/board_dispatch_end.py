"""How a claimed dispatch's row ends, and the one notice that goes with a refusal or a failure.

The settlement and its notice commit together, so a row never ends without its notice and a claim lost to another worker
sends nothing."""

from datetime import datetime
from typing import Final

from app.core.domain.boards import BoardDispatchState
from app.core.notification_kinds import NotificationKind
from app.dao.board_dispatch_dao import board_dispatch_dao
from app.db.session import connection_ctx
from app.records.board_dispatch import BoardDispatchRecord, DispatchSettlement
from app.services.board_dispatch_settlement import POLICY, RUN_FAILED, UNKNOWN_OUTCOME
from app.services.notification_service import send_notification

NOTICE_TITLE: Final = "An agent did not act on your board mention"
_TOLD: Final = frozenset({BoardDispatchState.SKIPPED, BoardDispatchState.FAILED})


async def _tell(dispatch: BoardDispatchRecord, detail: str) -> None:
    """The notice for the person who mentioned the agent, who may be gone: the fixed title, the detail as the body."""
    if dispatch.created_by is None:
        return
    _ = await send_notification(
        dispatch.created_by,
        notification_kind=NotificationKind.SYSTEM_ALERT,
        title=NOTICE_TITLE,
        body=detail,
        link=f"/app/boards/{dispatch.board_id}?ticket={dispatch.ticket_id}",
        ref_id=dispatch.id,
    )


async def end_claim(claim: BoardDispatchRecord, settlement: DispatchSettlement, *, now: datetime) -> None:
    """Settle the claim and, when it ended skipped or failed, tell its mentioner, in one transaction."""
    async with connection_ctx():
        if await board_dispatch_dao.settle(claim, settlement, now=now) and settlement.state in _TOLD:
            await _tell(claim, settlement.detail)


async def fail_exhausted(now: datetime) -> None:
    """Fail the dispatches out of attempts and tell each mentioner, in one transaction."""
    async with connection_ctx():
        failed = await board_dispatch_dao.fail_exhausted(
            POLICY, unfinished=RUN_FAILED, may_have_run=UNKNOWN_OUTCOME, now=now
        )
        for dispatch in failed:
            await _tell(dispatch, dispatch.detail)
