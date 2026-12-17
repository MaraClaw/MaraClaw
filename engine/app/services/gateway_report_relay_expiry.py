"""Report limits: when a delivery may try again, and how an expired one ends.

An expired report is settled in one transaction under its live claim: the personal journal's queued command for the
current chunk is cancelled and the report's terminal state is written together, so a lease lost in between rolls both
back. A send the bridge already dispatched is never cancelled; what the bridge made of it decides the report's reason.
A report that ends for a reason of its own, such as a changed destination or a refused route, cancels the queued send
the same way.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, override

from app.config import get_settings
from app.core.logging import logger
from app.dao.gateway_report_delivery_dao import gateway_report_delivery_dao
from app.dao.personal_send_retirement_dao import RetiredState
from app.db.session import connection_ctx
from app.records.gateway_report_delivery import GatewayReportDeliveryRecord, TerminalReason
from app.records.outbound_plan import OutboundPlan
from app.services.channels.outbound_transport import retire_chunk
from app.services.turn_timing import RelayResult


class _LostClaimError(Exception):
    """The lease ended before the expiry could commit."""


@dataclass
class ExpiredError(Exception):
    """The claim reached a limit while its send was about to be queued, so it must expire instead of queueing."""

    reason: TerminalReason

    @override
    def __str__(self) -> str:
        return self.reason


_ROUTE_CODES: Final = frozenset(
    {
        "personal_route_revoked",
        "personal_route_invalid",
        "personal_cloud_route_forbidden",
        "personal_provider_forbidden",
        "personal_send_cancelled",
        "personal_target_changed",
        "zalo_route_revoked",
        "zalo_route_invalid",
        "zalo_peer_unbound",
    }
)


@dataclass(frozen=True, slots=True)
class Retry:
    """The next attempt of a delivery that failed for a reason that may pass, and what to record if none is left."""

    available_at: datetime
    detail: str


def exhausted(claim: GatewayReportDeliveryRecord, now: datetime) -> TerminalReason | None:
    if claim.attempts >= get_settings().GATEWAY_REPORT_MAX_ATTEMPTS:
        return "attempts_exhausted"
    if claim.created_at is not None and now - claim.created_at >= timedelta(
        hours=get_settings().GATEWAY_REPORT_MAX_AGE_HOURS
    ):
        return "age_exhausted"
    return None


def rejection_reason(code: str) -> TerminalReason:
    """How a report ends when the personal transport refuses its send with ``code``.

    A route that was revoked, replaced or made unusable, a peer that is no longer bound, or a command queued for another
    route changed the destination; any other refusal rejects the content itself."""
    return "destination_relationship_changed" if code in _ROUTE_CODES else "payload_rejected"


def queued_exhaustion(claim: GatewayReportDeliveryRecord, now: datetime) -> TerminalReason | None:
    """The limit a claim reached while a send of its stored plan may wait in the bridge's journal.

    It reads the plan alone, so a destination or configuration that changed since the send was queued cannot keep the
    queued send alive: the expiry settles it under the route it was queued on."""
    plan = claim.im_plan
    if plan is None or plan.target.mode != "personal_qr" or claim.next_chunk >= len(plan.chunks):
        return None
    return exhausted(claim, now)


async def retry_or_expire(
    claim: GatewayReportDeliveryRecord, clock: Callable[[], datetime], retry: Retry
) -> RelayResult:
    """Schedule ``retry``, or settle the report when this claim used its last attempt or its whole age window."""
    now = clock()
    if (reason := exhausted(claim, now)) is not None:
        return await expire(claim, reason, detail=retry.detail, clock=clock)
    _ = await gateway_report_delivery_dao.retry(claim, available_at=retry.available_at, now=now)
    return "retry"


async def _retire(claim: GatewayReportDeliveryRecord, plan: OutboundPlan | None) -> RetiredState | None:
    if plan is None or claim.next_chunk >= len(plan.chunks):
        return None
    return await retire_chunk(plan.target, plan.chunks[claim.next_chunk])


async def _settle(
    claim: GatewayReportDeliveryRecord, reason: TerminalReason, detail: str | None, clock: Callable[[], datetime]
) -> RelayResult:
    if claim.claim_token is None or not await gateway_report_delivery_dao.finish_terminal(
        claim.id, claim.claim_token, reason, now=clock(), detail=detail
    ):
        raise _LostClaimError
    return "terminal"


async def _confirm(
    claim: GatewayReportDeliveryRecord,
    final: bool,
    reason: TerminalReason,
    detail: str | None,
    clock: Callable[[], datetime],
) -> RelayResult:
    """Count a chunk the bridge confirmed: the last one delivers the report, an earlier one ends it as ``reason`` in the
    same write, so no further claim is scheduled for chunks that were never sent."""
    if final:
        if not await gateway_report_delivery_dao.checkpoint_chunk(claim, now=clock()):
            raise _LostClaimError
        return "acknowledged"
    if not await gateway_report_delivery_dao.checkpoint_terminal(claim, reason, now=clock(), detail=detail):
        raise _LostClaimError
    return "terminal"


async def expire(
    claim: GatewayReportDeliveryRecord, reason: TerminalReason, *, detail: str | None, clock: Callable[[], datetime]
) -> RelayResult:
    """Settle a report that must end now, as ``reason`` unless the bridge's send decides otherwise.

    ``reason`` is the limit the report reached or what ended it, such as a refused route.

    Nothing queued, or a send cancelled before any dispatch, ends as ``reason``; a dispatched or uncertain send ends as
    ``dispatch_unconfirmed``, a rejected one as ``payload_rejected``, and a confirmed one counts as the chunk's
    delivery. Returns ``lost`` with nothing changed when the lease ended first."""
    from app.services.channels.whatsapp_personal_journal import PersonalSendTerminalError

    try:
        async with connection_ctx():
            if claim.claim_token is None or not await gateway_report_delivery_dao.lock_claim(claim, now=clock()):
                raise _LostClaimError
            plan = await gateway_report_delivery_dao.stored_plan(claim)
            try:
                state = await _retire(claim, plan)
            except PersonalSendTerminalError as error:
                return await _settle(claim, rejection_reason(error.code), error.code, clock)
            match state:
                case None | "cancelled":
                    return await _settle(claim, reason, detail, clock)
                case "dispatch_started" | "uncertain":
                    return await _settle(claim, "dispatch_unconfirmed", state, clock)
                case "rejected":
                    return await _settle(claim, "payload_rejected", state, clock)
                case "accepted":
                    final = plan is None or claim.next_chunk + 1 >= len(plan.chunks)
                    return await _confirm(claim, final, reason, detail, clock)
    except _LostClaimError:
        return "lost"


async def retire_queued(claim: GatewayReportDeliveryRecord) -> None:
    """Cancel the current chunk's send while it still waits in the bridge's journal, in the caller's transaction.

    The caller ends the report for a reason of its own in that same transaction, so a lease lost on the way keeps both
    the send and the report as they were. A send the bridge started or answered keeps its state, and a journal row of
    another route is left alone with a warning: the report's own reason is never replaced."""
    from app.services.channels.whatsapp_personal_journal import PersonalSendTerminalError

    try:
        _ = await _retire(claim, await gateway_report_delivery_dao.stored_plan(claim))
    except PersonalSendTerminalError as error:
        logger.warning("[GatewayReportRelay] queued send not retired intent={}: {}", claim.id, error)
