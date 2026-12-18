"""Retire suspended work without changing enablement or deleting user history."""

from datetime import UTC, datetime
from uuid import UUID

from app.core.json_types import uuid_from_row
from app.dao.personal_burst_dispatch_dao import personal_burst_dispatch_dao
from app.dao.schedule_dao import agent_schedule_dao
from app.dao.trigger_dao import agent_trigger_dao
from app.db.connection import DbConnection
from app.services.schedule_time import next_local_run


async def retire_suspended_work(db: DbConnection, agent_id: UUID) -> None:
    params = {"id": agent_id}
    lanes = await db.fetchall(
        """SELECT DISTINCT transcript_session_id FROM personal_burst_batches
           WHERE agent_id=%(id)s AND state IN ('pending','sealed') ORDER BY transcript_session_id""",
        params,
    )
    for lane in lanes:
        _ = await personal_burst_dispatch_dao.cancel_open(
            agent_id, uuid_from_row(lane["transcript_session_id"]), "agent_unavailable"
        )
    await db.execute(
        """WITH retired AS (
             UPDATE gateway_messages SET status='completed', completed_at=clock_timestamp(),
                  result='Work cancelled: billing suspension'
             WHERE agent_id=%(id)s AND status IN ('pending','delivered') RETURNING id)
           UPDATE gateway_report_deliveries SET terminal_reason='source_agent_unavailable', terminal_at=clock_timestamp(),
               claim_token=NULL,lease_expires_at=NULL WHERE message_id IN (SELECT id FROM retired)
               AND delivered_at IS NULL AND terminal_at IS NULL""",
        params,
    )
    await db.execute(
        """UPDATE personal_burst_batches SET state='completed',finished_at=clock_timestamp()
           WHERE agent_id=%(id)s AND state='claimed'""",
        params,
    )
    await db.execute(
        """UPDATE trigger_executions SET status='failed', finished_at=clock_timestamp(),lease_owner=NULL,
           lease_expires_at=NULL,last_error='billing_suspended' WHERE agent_id=%(id)s AND status IN ('pending','processing')""",
        params,
    )
    await db.execute(
        """UPDATE agent_schedule_manual_runs SET finished_at=clock_timestamp(),
           outcome=CASE WHEN started_at IS NULL THEN 'cancelled' ELSE 'unknown' END,
           lease_token=NULL,lease_expires_at=NULL WHERE agent_id=%(id)s AND finished_at IS NULL""",
        params,
    )
    await db.execute(
        """UPDATE agent_schedules SET pending_due_at=NULL,pending_instruction=NULL,pending_notify_on_failure=NULL,
           lease_token=NULL,lease_expires_at=NULL,pending_started_at=NULL,pending_start_count=NULL,
           pending_start_lease=NULL WHERE agent_id=%(id)s AND pending_due_at IS NOT NULL""",
        params,
    )


async def skip_missed_occurrences(db: DbConnection, agent_id: UUID) -> None:
    now = datetime.now(UTC)
    for sched in await agent_schedule_dao.list_for_agent(agent_id):
        if sched.is_enabled and sched.next_run_at is not None and sched.next_run_at <= now:
            following = next_local_run(sched.cron_expr, now, sched.timezone)
            await db.execute(
                "UPDATE agent_schedules SET next_run_at=%(next)s WHERE id=%(id)s AND next_run_at=%(previous)s",
                {
                    "id": sched.id,
                    "previous": sched.next_run_at,
                    "next": following if following and (sched.ends_at is None or following < sched.ends_at) else None,
                },
            )
    # mark_skipped uses last_fired_at as the scheduler cursor without incrementing fire_count.
    rows = await db.fetchall(
        """SELECT id,type FROM agent_triggers WHERE agent_id=%(id)s AND is_enabled AND next_due_at<=%(now)s
           ORDER BY id FOR UPDATE""",
        {"id": agent_id, "now": now},
    )
    for row in rows:
        trigger_id = uuid_from_row(row["id"])
        if row["type"] == "once":
            await db.execute("UPDATE agent_triggers SET next_due_at=NULL WHERE id=%(id)s", {"id": trigger_id})
        else:
            _ = await agent_trigger_dao.mark_skipped(trigger_id, now)
