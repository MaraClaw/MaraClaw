"""How a claimed board dispatch ends, judged from what its writes confirmed and never from what the model said."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from app.core.domain.boards import BoardDispatchState
from app.records.board_dispatch import BoardDispatchRecord, DispatchEffects, DispatchPolicy, DispatchSettlement
from app.services.oneshot_contract import OneshotOutcome, OneshotStatus

POLICY: Final = DispatchPolicy(lease_seconds=300, max_attempts=3)
RETRY_BASE_SECONDS: Final = 30
UNKNOWN_OUTCOME: Final = "It may have run, so it was not retried"
RUN_FAILED: Final = "The run did not complete"
QUOTA_SPENT: Final = "The agent has no model calls left to make"
NO_MODEL: Final = "Your company has no model set up for this agent"
UPDATE_PENDING: Final = "The agent is being updated and could not run"


@dataclass(frozen=True, slots=True)
class TerminalRefusal:
    """A refusal raised before the model ran that no later attempt can change; ``detail`` is one of the fixed texts."""

    detail: str


def retry_delay(attempts: int) -> timedelta:
    """The wait before the next attempt after this many: 30 s, 2 min, 8 min."""
    return timedelta(seconds=RETRY_BASE_SECONDS << (2 * (attempts - 1)))


def settle_began(effects: DispatchEffects) -> DispatchSettlement | None:
    """The end of a claim whose run already began a write, whatever came after it: never another run.

    A write whose outcome is unknown fails the dispatch; writes that are all confirmed finish it. None when nothing
    was written, so the model may still run.
    """
    if effects.inflight is not None:
        return DispatchSettlement(BoardDispatchState.FAILED, UNKNOWN_OUTCOME)
    if effects.confirmed:
        return DispatchSettlement(BoardDispatchState.DONE)
    return None


def decide(
    claim: BoardDispatchRecord, effects: DispatchEffects, ended: OneshotOutcome | TerminalRefusal, now: datetime
) -> DispatchSettlement:
    """The end of a claim after its run: the writes it confirmed decide first, then how the run itself ended.

    A run that wrote nothing is done when it finished, failed for good when its quota is spent or it was refused outright,
    and otherwise tried again after a growing delay until the attempts are spent.
    """
    if (settled := settle_began(effects)) is not None:
        return settled
    if isinstance(ended, TerminalRefusal):
        return DispatchSettlement(BoardDispatchState.FAILED, ended.detail)
    match ended.status:
        case OneshotStatus.FINISHED:
            return DispatchSettlement(BoardDispatchState.DONE)
        case OneshotStatus.QUOTA:
            return DispatchSettlement(BoardDispatchState.FAILED, QUOTA_SPENT)
        case OneshotStatus.FAILED | OneshotStatus.ABORTED | OneshotStatus.ROUNDS_EXHAUSTED | OneshotStatus.REFUSED:
            if claim.attempts >= POLICY.max_attempts:
                return DispatchSettlement(BoardDispatchState.FAILED, RUN_FAILED)
            return DispatchSettlement(BoardDispatchState.PENDING, RUN_FAILED, now + retry_delay(claim.attempts))
