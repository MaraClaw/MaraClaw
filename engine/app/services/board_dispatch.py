"""Working one claimed board dispatch: check again that the agent may act, run it as one bounded model task offered
only the board tools, and settle the row from what those tools confirmed. The model run and its tool calls never sit
inside a transaction: every database call here is its own short one."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

import anyio

from app.core.domain.boards import BoardDispatchState
from app.dao.board_dispatch_dao import board_dispatch_dao
from app.records.board_dispatch import BoardDispatchRecord, DispatchEffects, DispatchSettlement
from app.services.board_dispatch_authorization import refusal
from app.services.board_dispatch_effects import BOARD_TOOLS, DispatchObserver
from app.services.board_dispatch_end import end_claim
from app.services.board_dispatch_prompt import build_prompt
from app.services.board_dispatch_settlement import (
    NO_MODEL,
    POLICY,
    UPDATE_PENDING,
    TerminalRefusal,
    decide,
    settle_began,
)
from app.services.heartbeat import run_agent_oneshot
from app.services.oneshot_contract import OneshotOutcome, OneshotStatus, OneshotTask
from app.services.openclaw_model_selection import NoCompanyModelError
from app.services.openclaw_update_gate import OpenClawUpdateGateError

MAX_ROUNDS: Final = 6
# The model run ends before the lease does, so a run that outlives its claim settles while it still holds it.
RUN_DEADLINE_SECONDS: Final = float(POLICY.lease_seconds - 60)

__all__ = ["LIVE", "POLICY", "DispatchDeps", "process_dispatch", "utc_now"]


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class DispatchDeps:
    """The model run and the clock a dispatch uses; tests replace both."""

    run_oneshot: Callable[[UUID, OneshotTask], Awaitable[OneshotOutcome]]
    clock: Callable[[], datetime]


LIVE: Final = DispatchDeps(run_agent_oneshot, utc_now)


async def process_dispatch(claim: BoardDispatchRecord, deps: DispatchDeps = LIVE) -> None:
    """Work a claimed dispatch to its settlement, or hand it back if cancelled.

    A worker that dies instead leaves its claim to lapse: what the run confirmed is already on the row, and a claim whose
    run began a write is settled from that and never run again.
    """
    try:
        await end_claim(claim, await _settlement(claim, deps), now=deps.clock())
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            _ = await board_dispatch_dao.release(claim, now=deps.clock())
        raise


async def _settlement(claim: BoardDispatchRecord, deps: DispatchDeps) -> DispatchSettlement:
    """How the claim ends: from the writes an earlier run began, else from a refusal found now, else from a run."""
    if (settled := settle_began(claim.effects)) is not None:
        return settled
    if (reason := await refusal(claim, now=deps.clock())) is not None:
        return DispatchSettlement(BoardDispatchState.SKIPPED, reason)
    effects, ended = await _run(claim, deps)
    return decide(claim, effects, ended, deps.clock())


async def _run(
    claim: BoardDispatchRecord, deps: DispatchDeps
) -> tuple[DispatchEffects, OneshotOutcome | TerminalRefusal]:
    """One bounded model run on the dispatch's ticket and what it wrote. An error the model run itself raises is
    settled here when no retry can change it; any other error leaves the claim to lapse."""
    observer = DispatchObserver(claim, board_dispatch_dao, deps.clock)
    task = OneshotTask(build_prompt(claim.ticket_id), MAX_ROUNDS, BOARD_TOOLS, observer)
    ended: OneshotOutcome | TerminalRefusal
    try:
        async with asyncio.timeout(RUN_DEADLINE_SECONDS):
            ended = await deps.run_oneshot(claim.agent_id, task)
    except TimeoutError:
        ended = OneshotOutcome(OneshotStatus.FAILED, error="The run ran past its deadline")
    except NoCompanyModelError:
        ended = TerminalRefusal(NO_MODEL)
    except OpenClawUpdateGateError:
        ended = TerminalRefusal(UPDATE_PENDING)
    return observer.effects, ended
