"""Lightweight asyncio scheduler for agent cron jobs.

Runs as a background task inside the FastAPI process.
Every 30 seconds, checks for schedules whose next_run_at <= now
and executes them by calling the LLM with the schedule's instruction.
"""

import asyncio
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from functools import partial

from fastapi import HTTPException

from app.config import get_settings
from app.core.domain.activity import ActivityAction
from app.core.json_types import JsonObject
from app.core.logging import logger, new_trace_id
from app.db.session import connection_ctx
from app.records.schedule import AgentScheduleRecord
from app.records.schedule_start import StartVerdict
from app.runtime.tasks import loop_progress
from app.services.schedule_time import next_local_run
from app.services.scheduler_tasks import free_schedule_capacity, schedule_execution

PROGRESS_BUDGET_SECONDS = 300.0


def compute_next_run(cron_expr: str, after: datetime | None = None, timezone: str = "UTC") -> datetime | None:
    """Return the first eligible local occurrence strictly after the base, in UTC."""
    return next_local_run(cron_expr, after or datetime.now(UTC), timezone)


async def _execute_schedule(schedule_id: uuid.UUID, agent_id: uuid.UUID, instruction: str) -> None:
    """Execute a single schedule by calling the LLM with the instruction."""
    new_trace_id()
    try:
        from app.core.permissions import is_agent_expired
        from app.dao.agent_dao import agent_dao

        agent = await agent_dao.get(agent_id)
        if not agent:
            logger.warning(f"Schedule {schedule_id}: agent {agent_id} not found")
            return

        if agent.status != "running":
            logger.info(f"Schedule {schedule_id}: agent {agent_id} not running, skipping")
            return

        if is_agent_expired(agent):
            logger.info(f"Schedule {schedule_id}: agent {agent_id} has expired, skipping")
            return

        from app.dao.schedule_dao import agent_schedule_dao
        from app.services.activity_logger import log_activity

        await agent_schedule_dao.record_started(schedule_id, datetime.now(UTC))

        summary = f"Scheduled task failed: {instruction[:60]}"
        detail: JsonObject = {"schedule_id": str(schedule_id), "instruction": instruction, "status": "failure"}
        try:
            from app.services.agent_context import build_agent_context
            from app.services.llm import call_agent_llm_with_tools

            static_prompt, dynamic_prompt = await build_agent_context(
                agent_id, agent.name, agent.role_description or ""
            )
            system_prompt = f"{static_prompt}\n\n{dynamic_prompt}"

            user_prompt = f"[Scheduled task] {instruction}"

            reply = await call_agent_llm_with_tools(
                agent_id=agent_id,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_rounds=50,
                session_id=str(schedule_id),
            )
            summary = f"Scheduled task executed: {instruction[:60]}"
            detail["reply"] = reply[:500]
            detail["status"] = "success"
        except asyncio.CancelledError:
            summary = f"Scheduled task cancelled: {instruction[:60]}"
            detail["status"] = "cancelled"
            raise
        finally:
            await log_activity(agent_id, ActivityAction.SCHEDULE_RUN, summary, detail=detail)

        logger.info(f"Schedule {schedule_id} executed for agent {agent_id}: reply of {len(reply)} characters")

    except Exception as e:
        logger.exception(f"Schedule {schedule_id} execution error: {e}")


async def _execute_periodic_schedule(schedule: AgentScheduleRecord) -> None:
    """Run the claimed occurrence snapshot within its run budget, leaving interrupted work recoverable.

    A spent budget settles the occurrence as a failed run while the lease still renews; a lost lease only logs.
    """
    new_trace_id()
    from app.core.notification_kinds import NotificationKind
    from app.core.permissions import check_agent_access, is_agent_expired
    from app.core.security import load_user_principal
    from app.dao.activity_log_dao import agent_activity_log_dao
    from app.dao.agent_dao import agent_dao
    from app.dao.schedule_dao import agent_schedule_dao
    from app.services.agent_context import build_agent_context
    from app.services.llm import call_agent_llm_with_tools
    from app.services.llm.background_guard import ScheduleLeaseLostError
    from app.services.notification_service import send_notification
    from app.services.schedule_lease import (
        SCHEDULE_RESTARTS_EXHAUSTED_ERROR,
        SCHEDULE_RUN_TIMEOUT_ERROR,
        ScheduleLeaseHold,
        ScheduleRunTimeoutError,
        in_fresh_schedule_context,
    )

    token, instruction, due_at = schedule.lease_token, schedule.pending_instruction, schedule.pending_due_at
    if token is None or instruction is None or due_at is None:
        raise ValueError("Periodic execution requires a claimed schedule occurrence")
    detail: JsonObject = {
        "schedule_id": str(schedule.id),
        "instruction": instruction,
        "due_at": due_at.isoformat(),
        "status": "skipped",
    }
    summary = f"Scheduled task skipped: {instruction[:60]}"

    async def finish(guard: Callable[[], None]) -> None:
        guard()
        async with connection_ctx():
            if not await agent_schedule_dao.finish_occurrence(schedule.id, token, datetime.now(UTC)):
                raise ScheduleLeaseLostError("Schedule occurrence ownership was revoked before finish")
            guard()
            _ = await agent_activity_log_dao.create(
                obj_in={
                    "agent_id": schedule.agent_id,
                    "action_type": "schedule_run",
                    "summary": summary,
                    "detail_json": detail,
                    "related_id": None,
                }
            )
            guard()
            if schedule.pending_notify_on_failure is True and detail["status"] == "failure":
                try:
                    creator = await load_user_principal(schedule.created_by, fresh=True)
                    authorized_agent, _ = await check_agent_access(creator, schedule.agent_id, fresh=True)
                except HTTPException:
                    recipient = None
                else:
                    recipient = (
                        creator.id
                        if creator.identity is not None
                        and creator.tenant_id is not None
                        and creator.tenant_id == authorized_agent.tenant_id
                        else None
                    )
                guard()
                if recipient is not None:
                    _ = await send_notification(
                        user_id=recipient,
                        notification_kind=NotificationKind.SYSTEM_ALERT,
                        title="Scheduled run failed",
                        body="A scheduled run failed. Open schedule history to review the run.",
                        link=f"/app/agents/{schedule.agent_id}/schedules",
                        ref_id=schedule.id,
                    )
                guard()

    try:
        async with ScheduleLeaseHold(schedule.id, token) as hold:
            try:
                async with hold.within_budget(get_settings().SCHEDULE_RUN_BUDGET_SECONDS):
                    agent = await agent_dao.get(schedule.agent_id)
                    await hold.confirm()
                    if agent is not None and agent.status == "running" and not is_agent_expired(agent):
                        started = await in_fresh_schedule_context(
                            agent_schedule_dao.start_occurrence(schedule.id, token, datetime.now(UTC))
                        )
                        if started is StartVerdict.LOST:
                            raise ScheduleLeaseLostError("Schedule occurrence ownership was revoked before start")
                        await hold.confirm()
                        summary = f"Scheduled task failed: {instruction[:60]}"
                        detail["status"] = "failure"
                        if started is StartVerdict.EXHAUSTED:
                            detail["error"] = SCHEDULE_RESTARTS_EXHAUSTED_ERROR
                        else:
                            try:
                                static_prompt, dynamic_prompt = await build_agent_context(
                                    schedule.agent_id, agent.name, agent.role_description or ""
                                )
                                await hold.confirm()
                                outcome = await call_agent_llm_with_tools(
                                    agent_id=schedule.agent_id,
                                    system_prompt=f"{static_prompt}\n\n{dynamic_prompt}",
                                    user_prompt=f"[Scheduled task] {instruction}",
                                    max_rounds=50,
                                    session_id=str(schedule.id),
                                    guard=hold,
                                )
                                await hold.confirm()
                                detail["status"] = outcome.status
                                detail["reply"] = outcome.content[:500]
                                if outcome.status == "success":
                                    summary = f"Scheduled task executed: {instruction[:60]}"
                            except ScheduleLeaseLostError:
                                raise
                            except Exception as exc:
                                await hold.confirm()
                                detail["error"] = str(exc)[:500]
                                logger.bind(schedule_id=str(schedule.id)).exception(
                                    "Periodic schedule execution failed"
                                )
                    await hold.confirm()
            except ScheduleRunTimeoutError:
                summary = f"Scheduled task timed out: {instruction[:60]}"
                detail["status"] = "failure"
                detail["error"] = SCHEDULE_RUN_TIMEOUT_ERROR
                await hold.settle(partial(finish, hold.ensure_owned))
                return

        await in_fresh_schedule_context(finish(hold.ensure_held))
    except ScheduleLeaseLostError as exc:
        logger.bind(schedule_id=str(schedule.id)).info("Periodic schedule stopped after lease loss: {}", exc)
    except Exception:
        logger.bind(schedule_id=str(schedule.id)).exception("Periodic schedule execution error")


async def _release_unlaunched(claims: Sequence[AgentScheduleRecord]) -> None:
    """Expire the leases of claims that never launched, keeping their occurrence slot for a peer."""
    from app.dao.schedule_dao import agent_schedule_dao

    logger.warning("Releasing {} periodic schedule claims that could not launch", len(claims))
    now = datetime.now(UTC)
    async with connection_ctx():
        for claim in claims:
            if claim.lease_token is not None:
                _ = await agent_schedule_dao.release_unstarted_occurrence(claim.id, claim.lease_token, now)


async def _tick(limit: int | None = None) -> bool:
    """One scheduler tick: claim and execute at most ``limit`` due schedules (default: free capacity)."""
    new_trace_id()
    from app.dao.schedule_dao import agent_schedule_dao
    from app.services.audit_logger import write_audit_log

    now = datetime.now(UTC)
    budget = free_schedule_capacity() if limit is None else limit
    if budget < 1:
        return True

    try:
        async with connection_ctx():
            due_schedules = await agent_schedule_dao.claim_due(now, compute_next_run, budget)
            launches = [
                (sched, schedule_execution(partial(_execute_periodic_schedule, sched))) for sched in due_schedules
            ]
        launched = [sched for sched, started in launches if not started.done() or started.result()]
        unlaunched = [sched for sched, started in launches if started.done() and not started.result()]

        # Audit writes swallow errors, so they must not share the claim transaction.
        if launched:
            await write_audit_log("schedule_tick", {"due_count": len(launched)})

        for sched in launched:
            await write_audit_log(
                "schedule_fire",
                {
                    "schedule_id": str(sched.id),
                    "name": sched.name,
                    "instruction": (sched.pending_instruction or "")[:100],
                    "next_run": str(sched.next_run_at),
                },
                agent_id=sched.agent_id,
            )

            logger.info(f"Triggered schedule {sched.id} of agent {sched.agent_id} (next: {sched.next_run_at})")

        if unlaunched:
            await _release_unlaunched(unlaunched)

    except Exception as e:
        logger.exception(f"Scheduler tick error: {e}")
        await write_audit_log("schedule_error", {"error": str(e)[:300]})
        return False
    return True


_manual_first = True


async def _dispatch_round() -> bool:
    """Split free capacity between manual and periodic work, alternating who claims first each round.

    The first class takes the larger half, the second takes whatever is still free, so a spare slot is never wasted
    and a single slot goes to each class on alternate rounds.
    """
    global _manual_first
    from app.services.schedule_manual import recover_manual_runs

    capacity = free_schedule_capacity()
    if capacity < 1:
        return True
    first_share = (capacity + 1) // 2
    if _manual_first:
        manual = await recover_manual_runs(first_share)
        periodic = await _tick(free_schedule_capacity())
    else:
        periodic = await _tick(first_share)
        manual = await recover_manual_runs(free_schedule_capacity())
    _manual_first = not _manual_first
    return manual and periodic


async def start_scheduler() -> None:
    """Start the background scheduler loop. Call from FastAPI startup."""
    new_trace_id()
    logger.info("🕐 Agent scheduler started (30s interval)")

    while True:
        if await _dispatch_round():
            loop_progress().beat()
        await asyncio.sleep(30)
