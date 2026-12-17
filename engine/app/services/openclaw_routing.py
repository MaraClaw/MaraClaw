"""Persist model selection, then drain committed work through native Gateway RPC."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Literal, assert_never
from uuid import UUID

import anyio
from fastapi import HTTPException

from app.core.logging import logger
from app.dao.gateway_message_dao import gateway_message_dao
from app.db.session import connection_ctx, get_connection
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.openclaw_dispatch import PreparedOpenClawMessage
from app.services.agent_manager import guest_model_ref
from app.services.agent_setup_lock import drain_on_cancel
from app.services.agent_work_eligibility import load_agent_for_gated_work
from app.services.enterprise_llm import ensure_agent_company_models
from app.services.llm.router import load_agent_model_bundle, select_turn_model
from app.services.openclaw_dispatch_retry import NOT_STARTED_NOTICE, DispatchMark, HandBack, hand_back
from app.services.openclaw_enqueue import insert_prepared_message as _insert_prepared_message
from app.services.openclaw_guest_config import GuestConfigWriteError
from app.services.openclaw_hot_cache import (
    get_cached_bundle,
    mark_ensured,
    recently_ensured,
    set_cached_bundle,
)
from app.services.openclaw_model_selection import (
    NoCompanyModelError,
    bundle_usable,
)
from app.services.openclaw_native_capacity import (
    LaneKey,
    discard_waiting_lanes,
    release_turn,
    shutdown_native_capacity,
)
from app.services.openclaw_native_dispatch import NativeDispatcher
from app.services.openclaw_release_backoff import release_backoff
from app.services.openclaw_update_exclusion import guest_busy
from app.services.openclaw_update_gate import OpenClawUpdateGateError
from app.services.openclaw_wake_claim import claim_wake as _claim_wake
from app.services.quota_guard import AgentExpired
from app.services.turn_timing import TurnOutcomeKind, TurnTimeline

if TYPE_CHECKING:
    from app.services.openclaw_gateway_rpc import GatewayAnswer

QUEUE_TIMEOUT_NOTICE = (
    "The agent was busy with other work and could not start this request in time. Please send it again."
)


async def prepare_openclaw_message(
    *,
    agent: AgentRecord,
    content: str,
) -> PreparedOpenClawMessage:
    """Ensure models and select routing metadata before queue insertion.

    Raises ``OpenClawUpdateGateError`` before any config or model side effect.
    """
    agent = await load_agent_for_gated_work(agent.id)
    if not recently_ensured(agent):
        agent = await ensure_agent_company_models(agent)
    bundle = get_cached_bundle(agent)
    if bundle is None:
        bundle = await load_agent_model_bundle(agent)
    if not bundle_usable(bundle):
        raise NoCompanyModelError(
            "This company has no model assigned. Connect a Grok or ChatGPT subscription or add a model in Admin → Models, "
            "then set it as primary."
        )
    mark_ensured(agent)
    set_cached_bundle(agent, bundle)
    choice = select_turn_model(bundle, agent_id=agent.id)
    return PreparedOpenClawMessage(agent, content, choice.slot, guest_model_ref(choice.model), choice.reason)


async def enqueue_prepared_openclaw_message(
    prepared: PreparedOpenClawMessage,
    *,
    sender_user_id: UUID | None = None,
    sender_agent_id: UUID | None = None,
    conversation_id: str | None = None,
    deduplicate: bool = True,
    reply_session_id: UUID | None = None,
) -> GatewayMessageRecord:
    """Queue only; wake in a fresh context after the owning transaction commits.

    The row and caller's other writes share the owning transaction;
    rollback drops the deferred wake.
    """
    async with connection_ctx():
        created = await _insert_prepared_message(
            prepared,
            sender_user_id=sender_user_id,
            sender_agent_id=sender_agent_id,
            conversation_id=conversation_id,
            deduplicate=deduplicate,
            reply_session_id=reply_session_id,
        )
        _schedule_inbox_wake(prepared.agent, prepared.content, created.id)
    return created


async def enqueue_openclaw_message(
    *,
    agent: AgentRecord,
    content: str,
    sender_user_id: UUID | None = None,
    sender_agent_id: UUID | None = None,
    conversation_id: str | None = None,
    reply_session_id: UUID | None = None,
) -> GatewayMessageRecord:
    """Prepare and commit a normal turn without waiting for inference."""
    prepared = await prepare_openclaw_message(agent=agent, content=content)
    async with connection_ctx():
        created = await _insert_prepared_message(
            prepared,
            sender_user_id=sender_user_id,
            sender_agent_id=sender_agent_id,
            conversation_id=conversation_id,
            reply_session_id=reply_session_id,
        )
    _schedule_inbox_wake(prepared.agent, content, created.id)
    return created


async def _run_inbox_wake(agent: AgentRecord, _content: str, message_id: UUID | None = None) -> None:
    if message_id is None:
        return
    claimed: GatewayMessageRecord | None = None
    timeline: TurnTimeline | None = None
    outcome_kind: TurnOutcomeKind = "failed"
    dispatch = DispatchMark()
    try:
        from app.services.openclaw_gateway_delivery import publish_report, settle_native_report
        from app.services.openclaw_gateway_rpc import (
            MODEL_POLICY_RETRY_DELAYS,
            NotAdmittedOutcome,
            TerminalOutcome,
            UncertainOutcome,
            execute_gateway_turn,
            refused_by_model_policy,
        )

        try:
            claimed = await _claim_wake(agent, message_id)
        except OpenClawUpdateGateError as gate:
            # The claim checks the gate in its transaction, leaving refused work pending.
            logger.info("[OpenClaw] inbox wake left pending for {}: {}", agent.id, gate.code)
            return
        except AgentExpired, HTTPException:
            return
        if claimed is None:
            return
        timeline = TurnTimeline.claimed(claimed)
        try:
            try:
                outcome = await execute_gateway_turn(agent, claimed, timing=timeline, dispatch=dispatch)
                for attempt, delay in enumerate(MODEL_POLICY_RETRY_DELAYS, start=2):
                    # A refusal the gateway gave before it started the turn: nothing ran, so the same claim runs it again.
                    if not refused_by_model_policy(outcome):
                        break
                    logger.info(
                        "[OpenClaw] message {} refused by the guest model allowlist on attempt {}",
                        claimed.id,
                        attempt - 1,
                    )
                    await _wait_to_rerun(dispatch, delay)
                    outcome = await execute_gateway_turn(
                        agent, claimed, timing=timeline, attempt=attempt, dispatch=dispatch
                    )
            finally:
                release_turn()
        except Exception as error:
            # A busy guest, a gate or an unwritable configuration refuses before any RPC request is sent. Once the
            # guest call was handed over nothing proves what the guest did, so the claim stays.
            if dispatch.handed_over or not (isinstance(error, GuestConfigWriteError) or guest_busy(error)):
                raise
            outcome_kind = "released"
            _ = release_backoff.released(LaneKey.of(claimed))
            _ = await drain_on_cancel(gateway_message_dao.release_delivery(claimed))
            return
        timeline.mark("rpc_returned")
        timeline.adapter(outcome.timing)
        outcome_kind = outcome.kind
        if not isinstance(outcome, NotAdmittedOutcome):
            release_backoff.settled(LaneKey.of(claimed))
        elif not outcome.spends_attempt:
            _ = release_backoff.released(LaneKey.of(claimed))
        match outcome:
            case NotAdmittedOutcome():
                # Exhaustion leaves the row claimed until settlement; cancellation must not split the two.
                await drain_on_cancel(
                    _hand_back_unstarted(agent, claimed, timeline, spends_attempt=outcome.spends_attempt)
                )
            case TerminalOutcome(status=status, text=text, gateway=gateway):
                answered = status == "ok" and bool(text.strip())
                match status:
                    case "ok":
                        from app.services.openclaw_channel_media import native_completion_result
                        from app.services.openclaw_transcript import ReplyMediaError

                        try:
                            result = await native_completion_result(agent, claimed, text)
                        except ReplyMediaError as error:
                            answered = False
                            result = f"The agent could not return the generated file ({error.code})."
                    case "error" | "timeout":
                        result = _unanswered_notice(status, gateway)
                    case _:
                        assert_never(status)
                if claimed.sender_agent_id is not None and not answered:
                    report = await settle_native_report(agent, claimed.id, result, answered=False, claim=claimed)
                else:
                    report = await settle_native_report(agent, claimed.id, result, claim=claimed)
                timeline.mark("settled")
                if report is not None:
                    await publish_report(agent, report)
                    timeline.mark("published")
            case UncertainOutcome():
                logger.warning("[OpenClaw] admission uncertain for message {}", claimed.id)
            case _:
                assert_never(outcome)
    except asyncio.CancelledError:
        outcome_kind = "cancelled"
        if claimed is not None and dispatch.cut_short:
            _ = await drain_on_cancel(gateway_message_dao.release_delivery(claimed))
        raise
    except Exception:
        # Admission is unknown after an unexpected boundary failure. Retain every lane's claim.
        outcome_kind = "failed"
        logger.warning("[OpenClaw] native dispatch failed agent={} code=dispatch_failed", agent.id)
    finally:
        release_turn()
        if timeline is not None:
            timeline.emit(outcome_kind)


async def _wait_to_rerun(dispatch: DispatchMark, delay: float) -> None:
    """Wait for the guest's allowlist to reload after the gateway refused the turn unseen.

    The refusal proved nothing of the turn is in the guest, so a cancellation during the wait, or before the rerun is
    handed over, may hand the claim back instead of stranding it.
    """
    dispatch.refused_unseen()
    try:
        await anyio.sleep(delay)
    except asyncio.CancelledError:
        dispatch.cancelled()
        raise


async def _hand_back_unstarted(
    agent: AgentRecord, claimed: GatewayMessageRecord, timeline: TurnTimeline, *, spends_attempt: bool
) -> None:
    """The turn never reached its guest: hand its claim back, or settle its final failure once when no attempt is left.

    The final failure goes through the normal report path, fenced on this very claim, so a late attempt that a newer
    claim has overtaken records nothing, and its notice is the one report the sender and the lane's next turn wait for.
    """
    from app.services.openclaw_gateway_delivery import publish_report, settle_native_report

    if await hand_back(claimed, spends_attempt=spends_attempt) is not HandBack.EXHAUSTED:
        return
    release_backoff.settled(LaneKey.of(claimed))
    report = await settle_native_report(agent, claimed.id, NOT_STARTED_NOTICE, answered=False, claim=claimed)
    timeline.mark("settled")
    if report is not None:
        await publish_report(agent, report)
        timeline.mark("published")


def _unanswered_notice(status: Literal["error", "timeout"], gateway: GatewayAnswer | None) -> str:
    """Pick the settled text of a turn that ended without a reply from the gateway's structured fields alone."""
    # The reconciler imports this module, so its notice is imported here.
    from app.services.openclaw_dispatch_reconciler import INTERRUPTED_NOTICE

    if gateway is not None and gateway.never_started:
        # The input was withdrawn before delivery, so sending it again cannot repeat any work. Its own queue deadline
        # means the session stayed busy; a restart or an abort interrupted the wait instead.
        return QUEUE_TIMEOUT_NOTICE if gateway.stop_reason == "timeout" else INTERRUPTED_NOTICE
    if status == "error":
        return "The agent could not complete this request."
    return "The agent timed out before completing this request."


_dispatcher = NativeDispatcher(
    lambda agent, text, message_id: _run_inbox_wake(agent, text, message_id), lambda: _LANE_HEAD_PAGE
)
_wake_tasks = _dispatcher.tasks
_wake_admission = _dispatcher.admission
_wake_running = _dispatcher.scanning
_wake_again = _dispatcher.scan_again
_lane_running = _dispatcher.running
_lane_again = _dispatcher.again
_LANE_HEAD_PAGE = 50
_start_lane = _dispatcher.start


def open_wake_admission() -> None:
    """Reopen inbox wake admission for a new lifespan."""
    _wake_admission.open()


def close_wake_admission() -> None:
    """Stop admitting native drains; refused wakes remain durable pending work."""
    _wake_admission.close()
    discard_waiting_lanes()


async def drain_wake_tasks(grace_seconds: float = 20.0) -> None:
    """Drain owned turns within the shutdown step's budget, then release their pool without joining threads."""
    close_wake_admission()
    try:
        await drain_on_cancel(_wake_admission.drain(grace_seconds))
    finally:
        shutdown_native_capacity()


def wake_shared_lane(agent: AgentRecord, message_id: UUID) -> None:
    """Accelerate committed work; pending-only recovery also uses this drain."""
    _schedule_inbox_wake(agent, "", message_id)


def wake_agent_lanes(agent: AgentRecord) -> None:
    """Rescan every pending lane head of ``agent`` in this process (after commit inside a transaction).

    Safe without a running event loop or during shutdown: the wake is then skipped and the worker's
    one-second dispatch reconciler picks the pending heads up instead.
    """
    _schedule_inbox_wake(agent, "")


def _schedule_inbox_wake(agent: AgentRecord, content: str, message_id: UUID | None = None) -> None:
    """Start inbox wake without blocking the chat socket."""
    if not _wake_admission.accepting:
        logger.info("[OpenClaw] inbox wake left pending for {}: shutdown drain in progress", agent.id)
        return
    if get_connection() is not None:
        from app.api.background_tasks import schedule_background_task

        async def after_commit() -> None:
            _schedule_inbox_wake(agent, content, message_id)

        schedule_background_task(after_commit(), description="wake committed OpenClaw inbox")
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    _dispatcher.wake(agent)
