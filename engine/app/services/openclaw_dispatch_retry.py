"""The durable, finite retry budget of a native turn that provably never reached its guest.

``gateway_messages.dispatch_attempts`` and ``next_attempt_at`` keep the budget in PostgreSQL, so a restart or another
worker respects the same wait and the same limit. Only a refusal raised while staging the turn's own input spends an
attempt (``NotAdmittedOutcome.spends_attempt``); a turn the guest may have received is never handed back here.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from app.core.logging import logger
from app.dao.gateway_message_dao import gateway_message_dao
from app.records.gateway_message import GatewayMessageRecord

# The wait after the first, second, ... failed attempt; one failure more than there are waits is the final one.
DISPATCH_RETRY_DELAYS: Final = (5.0, 15.0, 45.0, 135.0)
NOT_STARTED_NOTICE: Final = (
    "The agent could not prepare this request (for example, an attached file could not be read), "
    "so it was not started. Please send it again."
)


@dataclass(slots=True)
class DispatchMark:
    """Whether a turn's guest call was handed to the guest: from then on the turn may be running there.

    One mark follows a claim through every attempt it makes. ``handed_over`` is set when the guest call is handed over;
    from then on only recovery evidence settles the turn, unless the gateway's own refusal proved it started nothing
    (``refused_unseen``). ``cut_short`` is set when cancellation ended an attempt, or the wait for the next one, while
    nothing was handed over, so the claim may be handed back.
    """

    handed_over: bool = False
    cut_short: bool = False

    def refused_unseen(self) -> None:
        """The gateway's own refusal proved it started nothing: no turn is in the guest until a rerun hands it over."""
        self.handed_over = False

    def cancelled(self) -> None:
        """Cancellation ended the attempt: it cut the turn short unless the guest call had been handed over."""
        self.cut_short = not self.handed_over


class HandBack(StrEnum):
    """What became of a claim whose turn never reached the guest."""

    RELEASED = "released"
    DEFERRED = "deferred"
    EXHAUSTED = "exhausted"
    STALE = "stale"


async def hand_back(claimed: GatewayMessageRecord, *, spends_attempt: bool) -> HandBack:
    """Return a claim to its lane; ``EXHAUSTED`` leaves it claimed for the caller to settle its final failure.

    A refusal that spends no attempt releases the row at once. One that does defers it by the next wait, unless it was
    the last attempt. ``STALE`` means a newer claim or a report has moved the row, and nothing was changed.
    """
    if not spends_attempt:
        released = await gateway_message_dao.release_delivery(claimed)
        return HandBack.RELEASED if released is not None else HandBack.STALE
    failures = claimed.dispatch_attempts + 1
    if failures > len(DISPATCH_RETRY_DELAYS):
        logger.warning("[OpenClaw] native turn {} spent its {} attempts before dispatch", claimed.id, failures)
        return HandBack.EXHAUSTED
    delay = DISPATCH_RETRY_DELAYS[failures - 1]
    if await gateway_message_dao.defer_delivery(claimed, delay_seconds=delay) is None:
        return HandBack.STALE
    logger.info(
        "[OpenClaw] native turn {} deferred {}s after failed attempt {} before dispatch", claimed.id, delay, failures
    )
    return HandBack.DEFERRED
