"""A manual OKR daily collection that a retry resumes.

An Idempotency-Key names the operation. The first request freezes the local day and the unique audience, a repeat finds
both again however late it comes, and one request at a time owns the sends under a claim of its own that no scheduled
lease can stand in for. Recipients are settled one at a time against the frozen plan: the destination is read fresh
before each send, a definite refusal is retried up to the scheduled flow's attempt limit, and a send whose outcome is
unknown is never repeated. No database connection is held while a provider answers.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import date
from functools import partial

from app.core.domain.okr import CollectionDeliveryStatus as Status, CollectionTargetKind as Kind
from app.core.logging import logger
from app.dao.okr_manual_collection_dao import ManualFence, ManualFenceError, okr_manual_collection_dao as ledger
from app.db.session import optional_connection_ctx
from app.records.okr_collection_delivery import DeliveryOutcome, DeliveryTally
from app.records.okr_manual_collection import NewManualCollection, OkrManualCollectionRecord, OkrManualDeliveryRecord
from app.schemas.collaboration_response_okr import DailyCollectionResponse
from app.services import okr_daily_collection as collection
from app.services.okr_collection_recipients import Reminder, Skip, resolve_agent, resolve_member
from app.services.okr_collection_run import CLAIM_BATCH, DETAIL_LIMIT, Handoff, _intended, _outcome, send_reminder


@dataclass(frozen=True, slots=True)
class ManualCollectionReport:
    """Where a manual collection stands as the request saw it; ``busy`` means another request still owns the sends, so
    the tally is what was on record rather than a settled result."""

    okr_agent_id: uuid.UUID
    report_day: date
    tally: DeliveryTally
    busy: bool = False


@dataclass(frozen=True, slots=True)
class _Turn:
    fence: ManualFence
    handoff: Handoff
    tenant_id: uuid.UUID


async def run_manual_collection(tenant_id: uuid.UUID, idempotency_key: str) -> ManualCollectionReport:
    """Start the collection this key names for the company, or resume it, and report its counts.

    A repeat of a settled collection reads and sends nothing. ``ValueError`` when work is left to send and the company
    has OKR or its daily collection switched off, or its OKR Agent is no longer the one the collection started with.
    """
    operation = await _frozen(tenant_id, idempotency_key)
    tally = await ledger.tally(operation.id)
    busy = False
    if tally.pending or tally.sending:
        fence = await ledger.claim(operation.id)
        busy = fence is None or not await _resume(tenant_id, operation, fence)
        tally = await ledger.tally(operation.id)
    return ManualCollectionReport(operation.okr_agent_id, operation.report_date, tally, busy)


def daily_collection_response(report: ManualCollectionReport) -> DailyCollectionResponse:
    """The route's answer: every frozen target is in exactly one of the five counts."""
    tally = report.tally
    waiting = tally.pending + tally.sending
    return {
        "status": "accepted" if tally.total else "no_action",
        "message": _describe(report, waiting),
        "okr_agent_id": str(report.okr_agent_id),
        "member_count": tally.total,
        "report_date": report.report_day.isoformat(),
        "sent_count": tally.sent,
        "uncertain_count": tally.uncertain,
        "pending_count": waiting,
        "failed_count": tally.failed,
        "skipped_count": tally.ineligible,
    }


def _describe(report: ManualCollectionReport, waiting: int) -> str:
    tally = report.tally
    if not tally.total:
        return "OKR Agent has no tracked relationships to collect from."
    parts = [f"{tally.sent} of {tally.total} reminder(s) confirmed"]
    if tally.uncertain:
        parts.append(f"{tally.uncertain} with an unknown outcome, not sent again")
    if waiting:
        parts.append(f"{waiting} still waiting")
    if tally.failed:
        parts.append(f"{tally.failed} refused on every attempt")
    if tally.ineligible:
        parts.append(f"{tally.ineligible} skipped because they can no longer be reached")
    summary = f"Daily OKR collection for {report.report_day.isoformat()}: {', '.join(parts)}."
    if report.busy:
        return f"{summary} Another request is still sending this collection."
    if waiting:
        return f"{summary} Repeat the request with the same Idempotency-Key to resume."
    return summary


async def _frozen(tenant_id: uuid.UUID, idempotency_key: str) -> OkrManualCollectionRecord:
    """The collection this key names, created with the day and audience of this moment when it is the first request."""
    existing = await ledger.get_for_key(tenant_id, idempotency_key)
    if existing is not None:
        return existing
    async with optional_connection_ctx():
        okr_agent = await collection.load_okr_agent(tenant_id)
        roster = _intended(*await collection.tracked_roster(okr_agent.id))
        day = await collection.local_today(okr_agent.id)
        return await ledger.freeze(NewManualCollection(tenant_id, idempotency_key, okr_agent.id, day, roster))


async def _resume(tenant_id: uuid.UUID, operation: OkrManualCollectionRecord, fence: ManualFence) -> bool:
    """Send what is still open under ``fence`` and hand the claim back; False when the claim was lost on the way.

    A process that dies leaves its claim to lapse. A request that is cancelled or fails hands it back at once.
    """
    try:
        await _send_open(tenant_id, operation, fence)
    except ManualFenceError as error:
        logger.warning(f"[OKR] Manual collection {operation.id} lost its owner: {error}")
        return False
    except asyncio.CancelledError, Exception:
        await _hand_back(fence)
        raise
    await _hand_back(fence)
    return True


async def _hand_back(fence: ManualFence) -> None:
    """Best effort: a claim that is not handed back lapses by itself."""
    try:
        await asyncio.shield(ledger.release(fence))
    except Exception as error:
        logger.warning(f"[OKR] Could not hand back manual collection {fence.collection_id}: {error}")


async def _send_open(tenant_id: uuid.UUID, operation: OkrManualCollectionRecord, fence: ManualFence) -> None:
    _ = await ledger.recover_interrupted(fence)
    turn: _Turn | None = None
    while batch := await ledger.claim_open(fence, CLAIM_BATCH):
        turn = turn or await _turn(tenant_id, operation, fence)
        for delivery in batch:
            await _deliver(turn, delivery)


async def _turn(tenant_id: uuid.UUID, operation: OkrManualCollectionRecord, fence: ManualFence) -> _Turn:
    okr_agent = await collection.load_okr_agent(tenant_id)
    if okr_agent.id != operation.okr_agent_id:
        raise ValueError("The company's OKR Agent is no longer the one this collection started with")
    # The ledger deduplicates this operation. A second key deliberately queues the same day's text again.
    handoff = Handoff(okr_agent, operation.report_date, partial(ledger.check_lease, fence), deduplicate_pending=False)
    return _Turn(fence, handoff, tenant_id)


async def _deliver(turn: _Turn, delivery: OkrManualDeliveryRecord) -> None:
    fence = turn.fence
    reminder = await _resolve(turn, delivery)
    if isinstance(reminder, Skip):
        await ledger.settle(fence, delivery.id, DeliveryOutcome(Status.INELIGIBLE, reminder.detail))
        return
    started = await ledger.begin_send(fence, delivery.id)
    try:
        result = await send_reminder(turn.handoff, reminder)
    except asyncio.CancelledError:
        await _record_unknown(turn, started, "cancelled during the send")
        raise
    except Exception as error:
        logger.error(
            f"[OKR] Manual collection send to {started.target_kind} {started.target_id} failed: {type(error).__name__}"
        )
        outcome = DeliveryOutcome(Status.UNCERTAIN, f"{type(error).__name__}: {error}"[:DETAIL_LIMIT])
        await ledger.settle(fence, started.id, outcome)
        return
    await ledger.settle(fence, started.id, _outcome(result, started.attempts))


async def _resolve(turn: _Turn, delivery: OkrManualDeliveryRecord) -> Reminder | Skip:
    match delivery.target_kind:
        case Kind.MEMBER:
            return await resolve_member(turn.handoff.okr_agent, turn.tenant_id, delivery.target_id)
        case Kind.AGENT:
            return await resolve_agent(turn.handoff.okr_agent, turn.tenant_id, delivery.target_id)


async def _record_unknown(turn: _Turn, started: OkrManualDeliveryRecord, detail: str) -> None:
    """Best effort while being cancelled; a send left open is closed as unknown by the next owner anyway."""
    try:
        await asyncio.shield(ledger.settle(turn.fence, started.id, DeliveryOutcome(Status.UNCERTAIN, detail)))
    except Exception as error:
        logger.warning(
            f"[OKR] Could not record the interrupted send to {started.target_kind} {started.target_id}: "
            f"{type(error).__name__}"
        )
