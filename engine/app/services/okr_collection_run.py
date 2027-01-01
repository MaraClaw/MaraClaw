"""One scheduled OKR daily collection: the recipients are planned once and then settled one send at a time.

Progress is kept per recipient under the execution's lease, so an attempt that stops part-way is resumed by the next
one: it never sends to a recipient that was already reached, never widens the audience, and never repeats a send
whose outcome is unknown.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date
from functools import partial

from app.core.domain.okr import CollectionDeliveryStatus as Status, CollectionTargetKind as Kind
from app.core.logging import logger
from app.dao.agent_agent_relationship_dao import agent_agent_relationship_dao
from app.dao.agent_relationship_dao import agent_relationship_dao
from app.dao.okr_collection_delivery_dao import DeliveryFence, okr_collection_delivery_dao as ledger
from app.db.session import optional_connection_ctx
from app.records.agent import AgentRecord
from app.records.agent_relationship import AgentRelationshipRecord
from app.records.okr_collection_delivery import (
    DeliveryOutcome,
    DeliveryTally,
    OkrCollectionDeliveryRecord,
    PlannedTarget,
)
from app.services import okr_daily_collection as collection
from app.services.agent_tool_exec.delivery_target import DeliveryTarget, delivery_target
from app.services.okr_collection_recipients import (
    AgentReminder,
    MemberReminder,
    Reminder,
    Skip,
    resolve_agent,
    resolve_member,
)

MAX_SEND_ATTEMPTS = 5
"""Times one recipient is sent to before a provider that keeps refusing makes the failure final."""
CLAIM_BATCH = 25
"""Recipients read from the ledger at a time."""
PLAN_BATCH = 25
"""Recipients read from the roster, and handed to the ledger, at a time while a collection is planned."""
DETAIL_LIMIT = 500


@dataclass(frozen=True, slots=True)
class CollectionRun:
    """The execution a collection belongs to, under the lease its owner holds, and the day it collects for."""

    fence: DeliveryFence
    tenant_id: uuid.UUID
    report_day: date


@dataclass(frozen=True, slots=True)
class _Turn:
    run: CollectionRun
    okr_agent: AgentRecord
    guard: Callable[[], None]


def _intended(
    rel_rows: Sequence[AgentRelationshipRecord], tracked_agents: Sequence[AgentRecord]
) -> list[PlannedTarget]:
    """Members, then digital employees, each once and in name order, so a roster always plans the same way."""
    members = {rel.member.id: rel.member for rel in rel_rows if rel.member is not None}
    return [
        *(
            PlannedTarget(Kind.MEMBER, member.id)
            for member in sorted(members.values(), key=lambda m: (m.name.casefold(), m.id))
        ),
        *(
            PlannedTarget(Kind.AGENT, agent.id)
            for agent in sorted(tracked_agents, key=lambda a: (a.name.casefold(), a.id))
        ),
    ]


async def _roster_batches(okr_agent_id: uuid.UUID) -> AsyncIterator[list[PlannedTarget]]:
    """The audience of a collection a page at a time, members first and then digital employees.

    Pages follow ids, so no page needs the names before it; each recipient carries its folded name, which is how the
    ledger numbers the plan in the order ``_intended`` gives a complete roster.
    """
    after: uuid.UUID | None = None
    while page := await agent_relationship_dao.list_tracked_member_page(okr_agent_id, after, PLAN_BATCH):
        yield [PlannedTarget(Kind.MEMBER, member["id"], member["name"].casefold()) for member in page]
        after = page[-1]["id"]
    after = None
    while page := await agent_agent_relationship_dao.list_tracked_target_page(okr_agent_id, after, PLAN_BATCH):
        yield [PlannedTarget(Kind.AGENT, agent["id"], agent["name"].casefold()) for agent in page]
        after = page[-1]["id"]


async def run_collection(run: CollectionRun, *, guard: Callable[[], None]) -> DeliveryTally:
    """Send every reminder the execution has not settled yet and return where each recipient stands.

    ``guard`` raises once the lease is lost and runs right before each send; no database connection is held while a
    provider answers. A fenced write that finds the lease gone raises ``DeliveryFenceError``.
    """
    async with optional_connection_ctx():
        okr_agent = await collection.load_okr_agent(run.tenant_id)
        planned = await ledger.planned(run.fence.execution_id)
    if not planned:
        _ = await ledger.plan(run.fence, _roster_batches(okr_agent.id))
    _ = await ledger.recover_interrupted(run.fence)
    turn = _Turn(run, okr_agent, guard)
    while batch := await ledger.claim_open(run.fence, CLAIM_BATCH):
        for delivery in batch:
            await _deliver(turn, delivery)
    return await ledger.tally(run.fence.execution_id)


async def _deliver(turn: _Turn, delivery: OkrCollectionDeliveryRecord) -> None:
    fence = turn.run.fence
    reminder = await _resolve(turn, delivery)
    if isinstance(reminder, Skip):
        await ledger.settle(fence, delivery.id, DeliveryOutcome(Status.INELIGIBLE, reminder.detail))
        return
    turn.guard()
    started = await ledger.begin_send(fence, delivery.id)
    try:
        result = await _send(turn, reminder)
    except asyncio.CancelledError:
        await _record_unknown(turn, started, "cancelled during the send")
        raise
    except Exception as error:
        logger.error(
            f"[OKR] Daily collection send to {started.target_kind} {started.target_id} failed: {type(error).__name__}"
        )
        await ledger.settle(
            fence, started.id, DeliveryOutcome(Status.UNCERTAIN, f"{type(error).__name__}: {error}"[:DETAIL_LIMIT])
        )
        return
    await ledger.settle(fence, started.id, _outcome(result, started.attempts))


async def _resolve(turn: _Turn, delivery: OkrCollectionDeliveryRecord) -> Reminder | Skip:
    match delivery.target_kind:
        case Kind.MEMBER:
            return await resolve_member(turn.okr_agent, turn.run.tenant_id, delivery.target_id)
        case Kind.AGENT:
            return await resolve_agent(turn.okr_agent, turn.run.tenant_id, delivery.target_id)


@dataclass(frozen=True, slots=True)
class Handoff:
    """What one send runs under: the OKR agent it is sent as, the day it asks for and the recheck that the sender still
    owns the collection."""

    okr_agent: AgentRecord
    report_day: date
    check_lease: Callable[[], Awaitable[None]]
    deduplicate_pending: bool = True


async def send_reminder(handoff: Handoff, reminder: Reminder) -> str:
    """Send one reminder to the recipient that was resolved: the name-addressed tool refuses a destination that changed
    since, and rechecks the lease right before each request. Shared by every flow that settles sends one at a time."""
    check_lease = handoff.check_lease
    match reminder:
        case MemberReminder(member=member, platform_name=platform_name):
            target = (
                DeliveryTarget("user", member.user_id, check_lease, tracked_member_id=member.id)
                if platform_name is not None and member.user_id is not None
                else DeliveryTarget("member", member.id, check_lease)
            )
            with delivery_target.set(target):
                return await collection.remind_member(handoff.okr_agent.id, member, platform_name, handoff.report_day)
        case AgentReminder(agent=agent):
            target = DeliveryTarget("agent", agent.id, check_lease, deduplicate_pending=handoff.deduplicate_pending)
            with delivery_target.set(target):
                return await collection.remind_agent(handoff.okr_agent.id, agent, handoff.report_day)


async def _send(turn: _Turn, reminder: Reminder) -> str:
    handoff = Handoff(turn.okr_agent, turn.run.report_day, partial(ledger.check_lease, turn.run.fence))
    return await send_reminder(handoff, reminder)


def _outcome(result: str, attempts: int) -> DeliveryOutcome:
    """Only a definite refusal is retryable. The tools also return caught exceptions as strings."""
    if collection.delivered(result):
        return DeliveryOutcome(Status.SENT)
    detail = result[:DETAIL_LIMIT]
    # Channel, platform and OpenClaw wrap transport errors, including errors
    # after handoff. Warnings and unrecognized replies prove no refusal either.
    if not result.startswith("❌") or any(
        marker in detail.lower() for marker in ("message error:", "send error", "a2a context error")
    ):
        return DeliveryOutcome(Status.UNCERTAIN, detail)
    return DeliveryOutcome(Status.FAILED if attempts >= MAX_SEND_ATTEMPTS else Status.PENDING, detail)


async def _record_unknown(turn: _Turn, started: OkrCollectionDeliveryRecord, detail: str) -> None:
    """Best effort while being cancelled; a send left open is closed as unknown by the next owner anyway."""
    try:
        await asyncio.shield(ledger.settle(turn.run.fence, started.id, DeliveryOutcome(Status.UNCERTAIN, detail)))
    except Exception as error:
        logger.warning(
            f"[OKR] Could not record the interrupted send to {started.target_kind} {started.target_id}: "
            f"{type(error).__name__}"
        )
