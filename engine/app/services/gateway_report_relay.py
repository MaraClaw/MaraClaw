"""Leased report delivery; PostgreSQL is the only durable work queue.

Provider acceptance before a lost checkpoint can still repeat the current chunk.
Supported provider keys mitigate that ambiguity, not guarantee exactly-once delivery.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from secrets import randbelow
from typing import Final, assert_never, override

import anyio
from anyio.abc import TaskGroup

from app.config import get_settings
from app.core.domain.gateway import GatewayMessageStatus
from app.core.logging import logger
from app.dao.agent_dao import agent_dao
from app.dao.chat_dao import chat_session_dao
from app.dao.gateway_message_dao import gateway_message_dao
from app.dao.gateway_report_delivery_dao import gateway_report_delivery_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.gateway_report_delivery import GatewayReportDeliveryRecord, TerminalReason
from app.records.outbound_plan import OutboundProvider
from app.runtime.tasks import loop_progress
from app.services.agent_work_eligibility import agent_work_blocking_codes
from app.services.channels.outbound_errors import (
    ProviderDeliveryError,
    ProviderPayloadRejectedError,
    ProviderPermanentError,
    retry_at,
)
from app.services.channels.outbound_identity import preflight_outbound
from app.services.channels.outbound_plan import build_plan, configured_outbound
from app.services.channels.outbound_transport import send_chunk
from app.services.channels.types import im_provider_key
from app.services.channels.whatsapp_window import WhatsAppReplyWindowError
from app.services.gateway_report_relay_expiry import (
    ExpiredError,
    Retry,
    exhausted,
    expire,
    queued_exhaustion,
    rejection_reason,
    retire_queued,
    retry_or_expire,
)
from app.services.gateway_report_relay_identity import PresendIdentityContentionError, lock_identity as _lock_identity
from app.services.gateway_report_slots import DeliverySlots
from app.services.gateway_report_wake import listen, subscribe_wakes
from app.services.openclaw_routing import enqueue_prepared_openclaw_message, prepare_openclaw_message
from app.services.queue_age import publish_queue_age
from app.services.turn_timing import RelayTimeline


class LostClaimError(RuntimeError):
    """The lease expired or a newer worker owns this intent."""


class InvalidReportDestinationError(RuntimeError):
    """The persisted report relationship no longer permits delivery."""


@dataclass
class _IdentityError(Exception):
    reason: TerminalReason

    @override
    def __str__(self) -> str:
        return self.reason


async def _finish_identity(
    claim: GatewayReportDeliveryRecord, error: _IdentityError, clock: Callable[[], datetime]
) -> None:
    if claim.claim_token is None or not await gateway_report_delivery_dao.finish_terminal(
        claim.id, claim.claim_token, error.reason, now=clock()
    ):
        raise LostClaimError


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _random_unit() -> float:
    return randbelow(1_000_001) / 1_000_000


jitter_unit: Callable[[], float] = _random_unit
RETRY_CEILING_SECONDS: Final = 300
PERSONAL_POLL_CEILING: Final = timedelta(seconds=30)


def retry_delay(attempts: int, unit: float) -> timedelta:
    """Exponential delay capped at the ceiling, cut by up to half by ``unit`` (0 is the shortest, 1 the full delay)."""
    base = min(RETRY_CEILING_SECONDS, 1 << min(max(attempts - 1, 0), 9))
    return timedelta(seconds=base * (0.5 + 0.5 * unit))


def _failure_detail(error: BaseException) -> str:
    return str(error) if isinstance(error, ProviderDeliveryError) else type(error).__name__


async def _finish_failed(
    claim: GatewayReportDeliveryRecord, reason: TerminalReason, error: Exception, clock: Callable[[], datetime]
) -> None:
    if claim.claim_token is not None:
        _ = await gateway_report_delivery_dao.finish_terminal(
            claim.id, claim.claim_token, reason, now=clock(), detail=_failure_detail(error)
        )


async def _source(claim: GatewayReportDeliveryRecord) -> tuple[GatewayMessageRecord, AgentRecord]:
    message = await gateway_message_dao.get(claim.message_id)
    if (
        message is None
        or message.status != GatewayMessageStatus.COMPLETED
        or message.result is None
        or not message.result.strip()
    ):
        raise InvalidReportDestinationError("Completed source report is unavailable")
    agent = next(iter(await agent_dao.get_many([message.agent_id])), None)
    if agent is None:
        raise _IdentityError("source_agent_unavailable")
    if agent.tenant_id != claim.tenant_id:
        raise _IdentityError("source_tenant_changed")
    codes = await agent_work_blocking_codes(agent)
    if codes:
        raise InvalidReportDestinationError("Source agent work blocked: " + ",".join(codes))
    return message, agent


async def _agent_destination(claim: GatewayReportDeliveryRecord, message: GatewayMessageRecord) -> AgentRecord:
    agent = next(iter(await agent_dao.get_many([claim.destination_id])), None)
    if agent is None:
        raise _IdentityError("destination_agent_unavailable")
    if agent.tenant_id != claim.tenant_id:
        raise _IdentityError("destination_tenant_changed")
    if message.sender_agent_id != agent.id:
        raise _IdentityError("destination_relationship_changed")
    codes = await agent_work_blocking_codes(agent)
    if codes:
        raise InvalidReportDestinationError("Destination agent work blocked: " + ",".join(codes))
    return agent


async def _im_destination(claim: GatewayReportDeliveryRecord, message: GatewayMessageRecord) -> ChatSessionRecord:
    session = await chat_session_dao.get(claim.destination_id)
    if session is None:
        raise _IdentityError("destination_session_unavailable")
    if session.agent_id != message.agent_id:
        raise _IdentityError("destination_relationship_changed")
    provider = im_provider_key(session.source_channel)
    if provider is None or not (session.external_conv_id or "").strip():
        raise InvalidReportDestinationError("IM session no longer has a usable reply channel")
    if provider != claim.provider_key:
        raise InvalidReportDestinationError("IM provider changed after the claim")
    # A private reply session can be re-attributed after a sender links to a different member.
    if provider is OutboundProvider.ZALO_BOT and message.sender_user_id != session.user_id:
        raise _IdentityError("destination_relationship_changed")
    return session


async def _acknowledge(claim: GatewayReportDeliveryRecord, clock: Callable[[], datetime]) -> None:
    if not await gateway_report_delivery_dao.acknowledge(claim, now=clock()):
        raise LostClaimError


async def _hold_claim(claim: GatewayReportDeliveryRecord, clock: Callable[[], datetime]) -> None:
    """Run inside the journal's transaction, just before a send is queued: only a live, unexpired claim may queue one."""
    if not await gateway_report_delivery_dao.lock_claim(claim, now=clock()):
        raise LostClaimError
    if (reason := exhausted(claim, clock())) is not None:
        raise ExpiredError(reason)


async def _deliver_agent(
    claim: GatewayReportDeliveryRecord, clock: Callable[[], datetime], timing: RelayTimeline
) -> None:
    prepared = None
    try:
        message, _ = await _source(claim)
        timing.completed_at = message.completed_at
        destination = await _agent_destination(claim, message)
    except _IdentityError:
        pass
    else:
        prepared = await prepare_openclaw_message(agent=destination, content=message.result or "")
    async with connection_ctx():
        if not await gateway_report_delivery_dao.lock_claim(claim, now=clock()):
            raise LostClaimError
        await _lock_identity(claim)
        try:
            message, _ = await _source(claim)
            destination = await _agent_destination(claim, message)
        except _IdentityError as error:
            await _finish_identity(claim, error, clock)
            timing.result = "terminal"
            return
        if prepared is None:
            raise InvalidReportDestinationError("Identity recovered; preparation deferred")
        if prepared.content != message.result:
            raise InvalidReportDestinationError("Report changed during preparation")
        _ = await enqueue_prepared_openclaw_message(
            replace(prepared, agent=destination),
            sender_agent_id=message.agent_id,
            conversation_id=message.conversation_id or f"gw_agent_{destination.id}_{message.agent_id}",
        )
        # Raising on a lost fence rolls the destination insert and deferred wake back.
        await _acknowledge(claim, clock)
        timing.result = "acknowledged"


async def _deliver_im(claim: GatewayReportDeliveryRecord, clock: Callable[[], datetime], timing: RelayTimeline) -> None:
    if (reason := queued_exhaustion(claim, clock())) is not None:
        timing.result = await expire(claim, reason, detail=None, clock=clock)
        return
    prepared = None
    candidate = None
    prepared_result = None
    media_invalid = False
    if claim.im_plan is None or claim.next_chunk < len(claim.im_plan.chunks):
        try:
            message, agent = await _source(claim)
            timing.completed_at = message.completed_at
            session = await _im_destination(claim, message)
        except _IdentityError:
            pass
        else:
            prepared = await preflight_outbound(await configured_outbound(agent, session))
            if claim.im_plan is None and prepared.target.provider == OutboundProvider.ZALO_PERSONAL:
                from app.services.channels.channel_media import ChannelMediaError, snapshot_reply_media
                from app.services.openclaw_transcript import ReplyMediaError
                from app.services.storage_runtime.base import StorageReadLimitExceededError

                prepared_result = message.result
                try:
                    content, files = await snapshot_reply_media(agent, message.result or "")
                    candidate = build_plan(prepared.target, content, claim.id, files=files)
                except ChannelMediaError, ReplyMediaError, FileNotFoundError, ValueError, StorageReadLimitExceededError:
                    media_invalid = True
    async with connection_ctx():
        if not await gateway_report_delivery_dao.lock_claim(claim, now=clock()):
            raise LostClaimError
        if claim.im_plan is not None and claim.next_chunk == len(claim.im_plan.chunks):
            await _acknowledge(claim, clock)
            timing.result = "acknowledged"
            return
        await _lock_identity(claim)
        try:
            message, agent = await _source(claim)
            session = await _im_destination(claim, message)
        except _IdentityError as error:
            await retire_queued(claim)
            await _finish_identity(claim, error, clock)
            timing.result = "terminal"
            return
        current = await configured_outbound(agent, session)
        if prepared is None or current != prepared.snapshot:
            raise InvalidReportDestinationError("IM configuration or credentials changed during preflight")
        outbound = replace(prepared.snapshot, target=prepared.target)
        plan = (
            await gateway_report_delivery_dao.stored_plan(claim)
            if outbound.target.provider == OutboundProvider.ZALO_PERSONAL
            else claim.im_plan
        )
        if plan is None:
            if media_invalid:
                from app.services.channels.whatsapp_personal_journal import PersonalSendTerminalError

                raise PersonalSendTerminalError("zalo_media_source_invalid")
            if candidate is not None and message.result != prepared_result:
                raise InvalidReportDestinationError("Report changed during media preparation")
            plan = candidate or build_plan(outbound.target, message.result or "", claim.id)
            if not await gateway_report_delivery_dao.initialize_plan(claim, plan, now=clock()):
                raise LostClaimError
        elif plan.target != outbound.target:
            raise InvalidReportDestinationError("IM configuration or destination changed after planning")
        if not await gateway_report_delivery_dao.lock_claim(claim, now=clock()):
            raise LostClaimError
    chunk = plan.chunks[claim.next_chunk]
    if outbound.target.mode == "personal_qr":
        await send_chunk(outbound, chunk, clock=clock, guard=partial(_hold_claim, claim, clock))
    elif outbound.target.provider == OutboundProvider.WHATSAPP:
        await send_chunk(outbound, chunk, clock=clock)
    else:
        await send_chunk(outbound, chunk)
    timing.mark("sent")
    async with connection_ctx():
        if not await gateway_report_delivery_dao.checkpoint_chunk(claim, now=clock()):
            raise LostClaimError
    timing.result = "acknowledged" if claim.next_chunk + 1 == len(plan.chunks) else "chunk_sent"


async def deliver_claim(claim: GatewayReportDeliveryRecord, clock: Callable[[], datetime] = _utcnow) -> None:
    """One bounded attempt. Cancellation intentionally leaves the lease untouched."""
    from app.services.channels.whatsapp_personal_journal import (
        PersonalSendPendingError,
        PersonalSendTerminalError,
        PersonalSendUnconfirmedError,
    )

    timing = RelayTimeline(claim.message_id, claim.id, claim.destination_kind, claim.attempts)
    timing.mark("claimed")
    try:
        with anyio.fail_after(45):
            match claim.destination_kind:
                case "agent":
                    await _deliver_agent(claim, clock, timing)
                case "im":
                    await _deliver_im(claim, clock, timing)
                case _:
                    assert_never(claim.destination_kind)
    except LostClaimError:
        timing.result = "lost"
    except ExpiredError as error:
        timing.result = await expire(claim, error.reason, detail=None, clock=clock)
    except PresendIdentityContentionError as error:
        logger.warning(
            "[GatewayReportRelay] identity contention intent={} attempt={} stage={} sqlstate=55P03",
            claim.id,
            claim.attempts,
            error.stage,
        )
        wait = timedelta(milliseconds=1000 + randbelow(1001))
        timing.result = await retry_or_expire(claim, clock, Retry(clock() + wait, str(error)))
    except PersonalSendUnconfirmedError as error:
        timing.result = "terminal"
        if claim.claim_token is not None:
            _ = await gateway_report_delivery_dao.finish_terminal(
                claim.id, claim.claim_token, "dispatch_unconfirmed", now=clock(), detail=str(error)
            )
    except PersonalSendTerminalError as error:
        timing.result = await expire(claim, rejection_reason(error.code), detail=error.code, clock=clock)
    except PersonalSendPendingError as error:
        # A file transfer can hold a retiring bridge for minutes. Back off polls of the same command or recovering
        # route, but check once more before the age deadline and never schedule a poll past it.
        now = clock()
        due = now + min(retry_delay(claim.attempts, jitter_unit()), PERSONAL_POLL_CEILING)
        if claim.created_at is not None:
            deadline = claim.created_at + timedelta(hours=get_settings().GATEWAY_REPORT_MAX_AGE_HOURS)
            if due >= deadline:
                last_check = deadline - timedelta(seconds=1)
                due = last_check if now < last_check else deadline
        timing.result = await retry_or_expire(claim, clock, Retry(due, str(error)))
    except WhatsAppReplyWindowError as error:
        timing.result = "terminal"
        if claim.claim_token is not None:
            _ = await gateway_report_delivery_dao.finish_terminal(
                claim.id, claim.claim_token, error.reason, now=clock()
            )
    except ProviderPayloadRejectedError as error:
        timing.result = "terminal"
        await _finish_failed(claim, "payload_rejected", error, clock)
    except ProviderPermanentError as error:
        timing.result = "terminal"
        logger.warning("[GatewayReportRelay] permanent failure intent={}: {}", claim.id, _failure_detail(error))
        await _finish_failed(claim, "provider_permanent_error", error, clock)
    except Exception as exc:
        detail = _failure_detail(exc)
        logger.warning(
            "[GatewayReportRelay] delivery failed intent={} attempt={}: {}", claim.id, claim.attempts, detail
        )
        now = clock()
        available_at = max(now + retry_delay(claim.attempts, jitter_unit()), retry_at(exc, now) or now)
        timing.result = await retry_or_expire(claim, clock, Retry(available_at, detail))
    finally:
        timing.emit()


MAX_IN_FLIGHT = 20
PROGRESS_BUDGET_SECONDS: Final = 300.0


async def _run_claim(
    claim: GatewayReportDeliveryRecord, clock: Callable[[], datetime], slots: DeliverySlots, done: Callable[[], None]
) -> None:
    try:
        await deliver_claim(claim, clock)
    except Exception as exc:
        logger.warning("[GatewayReportRelay] delivery task failed intent={}: {}", claim.id, _failure_detail(exc))
    finally:
        slots.finish(claim)
        done()


async def _claim_into(
    tasks: TaskGroup, slots: DeliverySlots, clock: Callable[[], datetime], done: Callable[[], None]
) -> list[GatewayReportDeliveryRecord]:
    """Wait for a free slot, then claim up to every free slot and start those deliveries without awaiting them.

    A provider already holding GATEWAY_REPORT_PROVIDER_CLAIM_LIMIT of this process's slots has none of its rows leased.
    """
    free = await slots.reserve()
    try:
        settings = get_settings()
        claims = await gateway_report_delivery_dao.claim_batch(
            limit=free,
            lease_seconds=60,
            now=clock(),
            per_tenant_limit=settings.GATEWAY_REPORT_TENANT_CLAIM_LIMIT,
            provider_free=slots.provider_free(settings.GATEWAY_REPORT_PROVIDER_CLAIM_LIMIT),
        )
    except BaseException:
        slots.give_back(free)
        raise
    slots.give_back(free - len(claims))
    slots.start(claims)
    # Start all bounded claims together instead of consuming the last item's lease waiting in line.
    for claim in claims:
        tasks.start_soon(_run_claim, claim, clock, slots, done)
    return claims


def _no_wake() -> None:
    return None


async def relay_batch(clock: Callable[[], datetime] = _utcnow) -> int:
    """One claim of up to MAX_IN_FLIGHT deliveries, awaited to completion."""
    claims = list[GatewayReportDeliveryRecord]()
    async with anyio.create_task_group() as tasks:
        claims = await _claim_into(tasks, DeliverySlots(MAX_IN_FLIGHT), clock, _no_wake)
    return len(claims)


async def start_gateway_report_relay(*, idle_timeout: float = 1.0, clock: Callable[[], datetime] = _utcnow) -> None:
    """Runtime-owned worker loop; never started from a request or connector.

    Claims continuously with at most MAX_IN_FLIGHT deliveries running. When nothing is due it waits for a wake
    (same-process signal or Redis subscriber) and otherwise polls every ``idle_timeout`` seconds.
    """
    progress = loop_progress()
    slots = DeliverySlots(MAX_IN_FLIGHT)
    with listen() as wake:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(subscribe_wakes)
            while True:
                # Clear before claiming: a wake set after this point is a commit the claim below may have missed.
                wake.clear()
                try:
                    count = len(await _claim_into(tasks, slots, clock, wake.set))
                    progress.beat()
                except Exception as exc:
                    logger.warning("[GatewayReportRelay] batch failed: {}", _failure_detail(exc))
                    count = 0
                else:
                    # An empty claim can also mean that every due report belongs to a provider already at its share.
                    limit = get_settings().GATEWAY_REPORT_PROVIDER_CLAIM_LIMIT
                    await publish_queue_age(
                        "gateway_report",
                        count + slots.providers_at(limit),
                        lambda: gateway_report_delivery_dao.oldest_due(now=clock()),
                    )
                if count == 0:
                    with anyio.move_on_after(idle_timeout):
                        _ = await wake.wait()
