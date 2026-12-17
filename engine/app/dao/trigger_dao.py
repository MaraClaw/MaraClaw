"""DAO for agent_triggers and trigger_executions"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import ClassVar, final, override
from uuid import UUID

from app.core.domain.triggers import TRIGGER_DISABLED_ERROR, TriggerExecutionStatus
from app.core.json_types import int_from_row, is_str_dict, str_from_row, uuid_from_row
from app.core.trigger_schedule import next_due_at
from app.dao.agent_billing_gate import (
    agent_work_sql,
    billing_refusal,
    claim_candidate_sql,
    lock_work_tenant,
    work_allowed,
)
from app.dao.base import BaseDAO
from app.dao.message_trigger_dao import ELIGIBLE_SQL, enforce_fire_limit, hold_fire_slot, record_scan
from app.db.errors import LockNotAvailableError, UniqueViolationError
from app.records.trigger import AgentTriggerRecord, DueTrigger, EnqueueConditions, TriggerExecutionRecord
from app.records.trigger_execution_history import TriggerExecutionHistoryRecord

ENQUEUE_LOCK_ATTEMPTS = 3

_TRIGGER_COLUMNS = (
    "id",
    "agent_id",
    "name",
    "type",
    "config",
    "reason",
    "focus_ref",
    "is_enabled",
    "self_disabled",
    "last_fired_at",
    "fire_count",
    "max_fires",
    "cooldown_seconds",
    "is_system",
    "created_at",
    "expires_at",
    "next_due_at",
    "scan_version",
)

_SCHEDULE_COLUMNS = frozenset(
    {
        "type",
        "config",
        "is_enabled",
        "last_fired_at",
        "fire_count",
        "max_fires",
        "cooldown_seconds",
        "created_at",
        "expires_at",
    }
)
"""Columns a trigger's ``next_due_at`` is computed from: a write to any of them reschedules the trigger."""

_AGENT_ZONE_SQL = "COALESCE(NULLIF(a.timezone, ''), NULLIF(x.timezone, ''), 'UTC')"
"""The agent's effective timezone, as ``timezone_utils.get_agent_timezone`` resolves it: agent, then tenant, then UTC."""

_EXECUTION_COLUMNS = (
    "id",
    "trigger_id",
    "agent_id",
    "source",
    "status",
    "idempotency_key",
    "payload",
    "payload_text",
    "lease_owner",
    "lease_expires_at",
    "scheduled_at",
    "started_at",
    "finished_at",
    "last_error",
    "created_at",
)


@final
class AgentTriggerDAO(BaseDAO[AgentTriggerRecord]):
    """DAO for agent trigger definitions."""

    table: ClassVar[str] = "agent_triggers"
    columns: ClassVar[tuple[str, ...]] = _TRIGGER_COLUMNS
    record_factory = staticmethod(AgentTriggerRecord.from_row)

    @override
    async def create(self, *, obj_in: Mapping[str, object]) -> AgentTriggerRecord:
        # The schedule counts from creation, so the row is created with the instant it is scheduled from.
        data = {"created_at": datetime.now(UTC), **obj_in}
        async with self.session():
            created = await super().create(obj_in=data)
            await self._apply_schedule(created)
        return created

    @override
    async def update(self, *, db_obj: AgentTriggerRecord, obj_in: Mapping[str, object]) -> AgentTriggerRecord:
        changes = obj_in
        if "is_enabled" in obj_in and "self_disabled" not in obj_in:
            changes = {**obj_in, "self_disabled": False}
        # A disable settles the work that came due before it, so a later enable never runs it.
        settles = changes.get("is_enabled") is False and changes.get("self_disabled") is not True
        reschedules = not _SCHEDULE_COLUMNS.isdisjoint(changes)
        if not (settles or reschedules):
            return await super().update(db_obj=db_obj, obj_in=changes)
        async with self.session():
            updated = await super().update(db_obj=db_obj, obj_in=changes)
            if settles:
                _ = await trigger_execution_dao.fail_pending_for_triggers([db_obj.id])
            if reschedules:
                await self._apply_schedule(updated)
        return updated

    async def reschedule(self, trigger_ids: Sequence[UUID]) -> dict[UUID, datetime | None]:
        """Recompute ``next_due_at`` of the triggers from their stored state and return what it became.

        Every write of a schedule input calls it in the transaction of that write. The rows are read under a
        ``FOR NO KEY UPDATE`` lock, so a concurrent writer's committed state is what the schedule is computed from.
        """
        if not trigger_ids:
            return {}
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('t')}, {_AGENT_ZONE_SQL} AS agent_timezone FROM agent_triggers t "
                "JOIN agents a ON a.id = t.agent_id LEFT JOIN tenants x ON x.id = a.tenant_id "
                "WHERE t.id = ANY(%(ids)s) ORDER BY t.id FOR NO KEY UPDATE OF t",
                {"ids": list(trigger_ids)},
            )
            due = {
                uuid_from_row(row["id"]): next_due_at(
                    AgentTriggerRecord.from_row(row), str_from_row(row["agent_timezone"])
                )
                for row in rows
            }
            if not due:
                return due
            await db.execute(
                "UPDATE agent_triggers AS t SET next_due_at = v.due "
                "FROM unnest(%(ids)s::uuid[], %(dues)s::timestamptz[]) AS v(id, due) "
                "WHERE t.id = v.id AND t.next_due_at IS DISTINCT FROM v.due",
                {"ids": list(due), "dues": list(due.values())},
            )
        return due

    async def reschedule_for_agent(self, agent_id: UUID) -> None:
        """Recompute the enabled cron triggers of an agent whose effective timezone changed."""
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id FROM agent_triggers WHERE agent_id = %(agent_id)s AND type = 'cron' AND is_enabled IS TRUE",
                {"agent_id": agent_id},
            )
            _ = await self.reschedule([uuid_from_row(row["id"]) for row in rows])

    async def reschedule_for_tenant(self, tenant_id: UUID) -> None:
        """Recompute the enabled cron triggers of the tenant's agents that follow the tenant's timezone."""
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT t.id FROM agent_triggers t JOIN agents a ON a.id = t.agent_id "
                "WHERE a.tenant_id = %(tenant_id)s AND NULLIF(a.timezone, '') IS NULL "
                "AND t.type = 'cron' AND t.is_enabled IS TRUE",
                {"tenant_id": tenant_id},
            )
            _ = await self.reschedule([uuid_from_row(row["id"]) for row in rows])

    async def mark_skipped(self, trigger_id: UUID, now: datetime) -> None:
        """Record a skipped occurrence (a non-workday) as the last firing, which moves the schedule on."""
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE agent_triggers SET last_fired_at = %(now)s WHERE id = %(id)s RETURNING id",
                {"now": now, "id": trigger_id},
            )
            if row is not None:
                _ = await self.reschedule([trigger_id])

    async def _apply_schedule(self, trigger: AgentTriggerRecord) -> None:
        due = await self.reschedule([trigger.id])
        if trigger.id in due:
            trigger.next_due_at = due[trigger.id]

    async def advance_poll_baseline(self, trigger_id: UUID, *, expected_seq: int, value: str) -> bool:
        """Store a poll observation as the new baseline, only if the sequence is still ``expected_seq``.

        Touches just the internal ``_last_value`` and ``_poll_seq`` config keys (an absent sequence counts as 0).
        Returns False when another writer advanced the sequence first, so the caller never adopts its observation.
        """
        async with self.session() as db:
            row = await db.fetchone(
                """
                UPDATE agent_triggers
                SET config = config || jsonb_build_object(
                    '_last_value', %(value)s::text,
                    '_poll_seq', %(expected_seq)s::bigint + 1
                )
                WHERE id = %(trigger_id)s
                  AND COALESCE((config->>'_poll_seq')::bigint, 0) = %(expected_seq)s
                RETURNING id
                """,
                {"trigger_id": trigger_id, "expected_seq": expected_seq, "value": value},
            )
            return row is not None

    async def claim_poll_checkpoint(
        self, trigger_id: UUID, *, seen: str | None, expected_seq: int, claimed_at: datetime
    ) -> bool:
        """Record ``claimed_at`` as the poll checkpoint, only if the checkpoint is still ``seen`` and the trigger enabled.

        The caller polls only after winning, so one replica requests the URL per interval and a failed poll waits
        for the next interval too. Touches just ``_poll_checked_at``: ``_poll_seq``, ``_last_value`` and
        ``last_fired_at`` keep their meaning. A stored value that is not a string counts as absent.
        """
        async with self.session() as db:
            row = await db.fetchone(
                """
                UPDATE agent_triggers
                SET config = config || jsonb_build_object('_poll_checked_at', %(claimed_at)s::text)
                WHERE id = %(trigger_id)s
                  AND is_enabled IS TRUE
                  AND COALESCE((config->>'_poll_seq')::bigint, 0) = %(expected_seq)s
                  AND CASE WHEN jsonb_typeof(config->'_poll_checked_at') = 'string'
                           THEN config->>'_poll_checked_at' END IS NOT DISTINCT FROM %(seen)s::text
                RETURNING id
                """,
                {
                    "trigger_id": trigger_id,
                    "seen": seen,
                    "expected_seq": expected_seq,
                    "claimed_at": claimed_at.astimezone(UTC).isoformat(),
                },
            )
            if row is None:
                return False
            _ = await self.reschedule([trigger_id])
            return True

    async def merge_user_config(self, trigger_id: UUID, user_config: Mapping[str, object]) -> bool:
        """Merge user-edited config keys into the row's current config inside the UPDATE statement.

        Internal underscore keys are never accepted from callers, and the merge keeps whatever internal keys the
        row holds now, so a concurrent baseline advance is not rolled back. Changing a poll trigger's ``url`` or
        ``json_path`` drops ``_last_value`` and the ``_poll_checked_at`` checkpoint and bumps ``_poll_seq``: the next
        poll re-establishes the baseline, and an observation of the old source loses its conditional update.
        """
        internal = sorted(key for key in user_config if key.startswith("_"))
        if internal:
            raise ValueError(f"User config cannot set internal keys: {', '.join(internal)}")

        from app.db.types import as_jsonb

        async with self.session() as db:
            row = await db.fetchone(
                """
                UPDATE agent_triggers
                SET config = CASE
                    WHEN type = 'poll' AND (
                        config->'url' IS DISTINCT FROM (config || %(user_config)s::jsonb)->'url'
                        OR COALESCE(config->'json_path', '"$"'::jsonb)
                            IS DISTINCT FROM COALESCE((config || %(user_config)s::jsonb)->'json_path', '"$"'::jsonb)
                    ) THEN ((config || %(user_config)s::jsonb) - '_last_value' - '_poll_checked_at')
                        || jsonb_build_object('_poll_seq', COALESCE((config->>'_poll_seq')::bigint, 0) + 1)
                    ELSE config || %(user_config)s::jsonb
                END
                WHERE id = %(trigger_id)s
                RETURNING id
                """,
                {"trigger_id": trigger_id, "user_config": as_jsonb(dict(user_config))},
            )
            if row is None:
                return False
            _ = await self.reschedule([trigger_id])
            return True

    async def record_first_starts(self, execution_ids: Sequence[UUID], *, now: datetime) -> None:
        """Record first starts with trigger row locks already held by the caller (claim)."""
        if not execution_ids:
            return
        async with self.session() as db:
            rows = await db.fetchall(
                """
                UPDATE agent_triggers AS t
                SET last_fired_at = %(now)s,
                    fire_count = t.fire_count + f.fires,
                    is_enabled = CASE
                        WHEN t.type = 'once' THEN FALSE
                        WHEN t.max_fires IS NOT NULL AND t.fire_count + f.fires >= t.max_fires THEN FALSE
                        ELSE t.is_enabled
                    END,
                    self_disabled = CASE
                        WHEN t.is_enabled IS TRUE AND (t.type = 'once' OR
                            (t.max_fires IS NOT NULL AND t.fire_count + f.fires >= t.max_fires))
                        THEN TRUE ELSE t.self_disabled
                    END
                FROM (
                    SELECT trigger_id, COUNT(*) AS fires FROM trigger_executions
                    WHERE id = ANY(%(ids)s) GROUP BY trigger_id
                ) AS f
                WHERE t.id = f.trigger_id
                RETURNING t.id
                """,
                {"ids": list(execution_ids), "now": now},
            )
            _ = await self.reschedule([uuid_from_row(row["id"]) for row in rows])

    async def list_for_agent(self, agent_id: UUID) -> list[AgentTriggerRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agent_triggers "
                "WHERE agent_id = %(agent_id)s ORDER BY created_at DESC",
                {"agent_id": agent_id},
            )
            return [AgentTriggerRecord.from_row(row) for row in rows]

    async def get_for_agent(self, trigger_id: UUID, agent_id: UUID) -> AgentTriggerRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agent_triggers WHERE id = %(id)s AND agent_id = %(agent_id)s",
                {"id": trigger_id, "agent_id": agent_id},
            )
            return AgentTriggerRecord.from_row(row) if row is not None else None

    async def list_enabled_by_type(self, trigger_type: str) -> list[AgentTriggerRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agent_triggers WHERE type = %(type)s AND is_enabled IS TRUE",
                {"type": trigger_type},
            )
            return [AgentTriggerRecord.from_row(row) for row in rows]

    async def list_due_page(
        self, *, now: datetime, after: tuple[datetime, UUID] | None, limit: int
    ) -> list[DueTrigger]:
        """Keyset page, by (``next_due_at``, id), of the enabled triggers due at ``now``, each with its agent's zone.

        Reads through the partial index ``ix_agent_triggers_due``, so the cost follows the rows that are due, not the
        rows configured. An on_message trigger whose last look found nothing, or whose match is queued, is skipped
        until something it watches changes (``message_trigger_dao.ELIGIBLE_SQL``), so it never holds an evaluation
        slot while it is idle. ``after`` is the position of the last row of the previous page (the start when
        ``None``).
        """
        params: dict[str, object] = {"now": now, "limit": limit}
        keyset_sql = ""
        if after is not None:
            params["after_due"], params["after_id"] = after
            keyset_sql = " AND (t.next_due_at, t.id) > (%(after_due)s, %(after_id)s)"
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('t')}, {_AGENT_ZONE_SQL} AS agent_timezone FROM agent_triggers t "
                "JOIN agents a ON a.id = t.agent_id LEFT JOIN tenants x ON x.id = a.tenant_id "
                "WHERE t.is_enabled IS TRUE AND t.next_due_at IS NOT NULL AND t.next_due_at <= %(now)s"
                f" AND {ELIGIBLE_SQL} AND {agent_work_sql('t.agent_id')}"
                f"{keyset_sql} ORDER BY t.next_due_at, t.id LIMIT %(limit)s",
                params,
            )
        due: list[DueTrigger] = []
        for row in rows:
            trigger = AgentTriggerRecord.from_row(row)
            if trigger.next_due_at is not None:
                due.append(DueTrigger(trigger, trigger.next_due_at, str_from_row(row["agent_timezone"])))
        return due

    async def find_webhook_by_token(self, token: str) -> AgentTriggerRecord | None:
        """Find an enabled webhook trigger whose config.token matches."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agent_triggers "
                "WHERE type = 'webhook' AND is_enabled IS TRUE "
                "AND config->>'token' = %(token)s LIMIT 1",
                {"token": token},
            )
            return AgentTriggerRecord.from_row(row) if row is not None else None

    async def get_by_agent_and_name(self, agent_id: UUID, name: str) -> AgentTriggerRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agent_triggers "
                "WHERE agent_id = %(agent_id)s AND name = %(name)s LIMIT 1",
                {"agent_id": agent_id, "name": name},
            )
            return AgentTriggerRecord.from_row(row) if row is not None else None

    async def count_enabled_for_agent(self, agent_id: UUID) -> int:
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT COUNT(*) FROM agent_triggers WHERE agent_id = %(agent_id)s AND is_enabled IS TRUE",
                {"agent_id": agent_id},
            )
            return int_from_row(value)

    async def _disable_agents(self, agent_filter: str, params: Mapping[str, object]) -> int:
        """Disable the triggers of the filtered agents and settle their pending executions in one transaction."""
        async with self.session() as db:
            rows = await db.fetchall(
                "UPDATE agent_triggers SET is_enabled = FALSE, self_disabled = FALSE, next_due_at = NULL "
                "WHERE (is_enabled IS TRUE OR self_disabled IS TRUE) AND agent_id IN ("
                f"SELECT id FROM agents WHERE {agent_filter}"
                ") RETURNING id",
                params,
            )
            _ = await trigger_execution_dao.fail_pending_for_triggers([uuid_from_row(row["id"]) for row in rows])
            return len(rows)

    async def disable_for_tenant(self, tenant_id: UUID) -> int:
        return await self._disable_agents("tenant_id = %(tenant_id)s", {"tenant_id": tenant_id})

    async def disable_for_creator(self, creator_id: UUID, *, tenant_id: UUID | None = None) -> int:
        agent_filter = "creator_id = %(creator_id)s"
        params: dict[str, object] = {"creator_id": creator_id}
        if tenant_id is not None:
            agent_filter += " AND tenant_id = %(tenant_id)s"
            params["tenant_id"] = tenant_id
        return await self._disable_agents(agent_filter, params)

    async def disable_for_agent(self, agent_id: UUID) -> int:
        return await self._disable_agents("id = %(agent_id)s", {"agent_id": agent_id})


@final
class TriggerExecutionDAO(BaseDAO[TriggerExecutionRecord]):
    """DAO for durable trigger execution queue rows."""

    table: ClassVar[str] = "trigger_executions"
    columns: ClassVar[tuple[str, ...]] = _EXECUTION_COLUMNS
    record_factory = staticmethod(TriggerExecutionRecord.from_row)

    async def list_history_for_trigger(
        self,
        agent_id: UUID,
        trigger_id: UUID,
        *,
        limit: int = 21,
        before: tuple[datetime, UUID] | None = None,
    ) -> list[TriggerExecutionHistoryRecord]:
        """Read a bounded safe projection, including at most one page lookahead."""
        params: dict[str, object] = {"agent_id": agent_id, "trigger_id": trigger_id, "limit": max(1, min(limit, 101))}
        position_filter = ""
        if before is not None:
            position_filter = " AND (created_at, id) < (%(before_created_at)s, %(before_id)s)"
            params.update(before_created_at=before[0], before_id=before[1])
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id, trigger_id, agent_id, source, status, scheduled_at, started_at, finished_at, created_at "
                "FROM trigger_executions WHERE agent_id = %(agent_id)s AND trigger_id = %(trigger_id)s"
                + position_filter
                + " ORDER BY created_at DESC, id DESC LIMIT %(limit)s",
                params,
            )
        return [TriggerExecutionHistoryRecord.from_row(row) for row in rows]

    async def purge_finished_before(self, *, finished_before: datetime, limit: int) -> int:
        """Delete up to ``limit`` completed or failed executions finished before ``finished_before``.

        Pending and processing rows (an expired lease included), terminal rows without ``finished_at`` and
        recent rows stay. Rows another transaction holds, such as one a trigger delete is cascading into, are
        skipped rather than waited on. The status predicate is written exactly like the partial index
        ``ix_trigger_executions_finished_at`` so the planner can use it. The picked rows are deleted by ``ctid``
        (a TID scan): ``id IN (SELECT ... LIMIT)`` plans as a scan of the whole table per batch. The statement's
        own row locks keep each ``ctid`` in place.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                """
                WITH expired AS (
                    SELECT ctid FROM trigger_executions
                    WHERE status IN ('completed', 'failed') AND finished_at IS NOT NULL AND finished_at < %(cutoff)s
                    ORDER BY finished_at LIMIT %(limit)s FOR UPDATE SKIP LOCKED
                ) DELETE FROM trigger_executions WHERE ctid = ANY(ARRAY(SELECT ctid FROM expired))
                  RETURNING id
                """,
                {"cutoff": finished_before, "limit": limit},
            )
            return len(rows)

    async def renew_lease(self, execution_id: UUID, *, lease_token: str, lease_until: datetime) -> bool:
        async with self.session() as db:
            rows = await db.fetchall(
                """
                UPDATE trigger_executions
                SET lease_expires_at = %(lease_until)s
                WHERE id = %(id)s
                  AND status = 'processing'
                  AND lease_owner = %(lease_token)s
                RETURNING id
                """,
                {"id": execution_id, "lease_token": lease_token, "lease_until": lease_until},
            )
            return bool(rows)

    async def finish(
        self,
        execution_id: UUID,
        *,
        lease_token: str,
        status: TriggerExecutionStatus,
        error_text: str | None,
        now: datetime,
    ) -> bool:
        async with self.session() as db:
            rows = await db.fetchall(
                """
                UPDATE trigger_executions
                SET status = %(status)s,
                    finished_at = %(now)s,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error = %(error_text)s
                WHERE id = %(id)s
                  AND status = 'processing'
                  AND lease_owner = %(lease_token)s
                RETURNING id
                """,
                {
                    "id": execution_id,
                    "lease_token": lease_token,
                    "status": status.value,
                    "error_text": error_text,
                    "now": now,
                },
            )
            return bool(rows)

    async def fail_expired_for_disabled_triggers(self, *, now: datetime, error_text: str) -> list[UUID]:
        async with self.session() as db:
            rows = await db.fetchall(
                """
                UPDATE trigger_executions
                SET status = 'failed',
                    finished_at = %(now)s,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error = %(error_text)s
                WHERE id IN (
                    SELECT e.id
                    FROM trigger_executions AS e
                    JOIN agent_triggers AS t ON t.id = e.trigger_id
                    WHERE e.status = 'processing'
                      AND (e.lease_expires_at IS NULL OR e.lease_expires_at < %(now)s)
                      AND t.is_enabled IS NOT TRUE
                      AND t.self_disabled IS NOT TRUE
                    FOR UPDATE OF e SKIP LOCKED
                )
                RETURNING id
                """,
                {"now": now, "error_text": error_text},
            )
            return [uuid_from_row(row["id"]) for row in rows]

    async def fail_pending_for_triggers(self, trigger_ids: Sequence[UUID]) -> list[UUID]:
        """Fail the pending executions of triggers that were just disabled, recording why.

        Rows a claim holds are skipped, never waited on: that claim moves them to processing, and the lease
        recovery of a disabled trigger settles them. Call it in the transaction that disables the triggers.
        """
        if not trigger_ids:
            return []
        async with self.session() as db:
            rows = await db.fetchall(
                """
                UPDATE trigger_executions
                SET status = 'failed',
                    finished_at = %(now)s,
                    last_error = %(error_text)s
                WHERE id IN (
                    SELECT id FROM trigger_executions
                    WHERE trigger_id = ANY(%(trigger_ids)s) AND status = 'pending'
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING id
                """,
                {"trigger_ids": list(trigger_ids), "now": datetime.now(UTC), "error_text": TRIGGER_DISABLED_ERROR},
            )
            return [uuid_from_row(row["id"]) for row in rows]

    async def retry_later(
        self,
        execution_id: UUID,
        *,
        lease_token: str,
        retry_at: datetime,
        give_up_before: datetime,
        error_text: str,
        now: datetime,
    ) -> bool:
        """Record a failed attempt and queue the execution again at ``retry_at``; fail it for good once it started
        before ``give_up_before``. Fenced like ``finish``: only the lease owner writes."""
        async with self.session() as db:
            rows = await db.fetchall(
                """
                UPDATE trigger_executions
                SET status = CASE WHEN started_at < %(give_up_before)s THEN 'failed' ELSE 'pending' END,
                    scheduled_at = CASE WHEN started_at < %(give_up_before)s THEN scheduled_at ELSE %(retry_at)s END,
                    finished_at = CASE WHEN started_at < %(give_up_before)s THEN %(now)s END,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error = %(error_text)s
                WHERE id = %(id)s
                  AND status = 'processing'
                  AND lease_owner = %(lease_token)s
                RETURNING id
                """,
                {
                    "id": execution_id,
                    "lease_token": lease_token,
                    "retry_at": retry_at,
                    "give_up_before": give_up_before,
                    "error_text": error_text,
                    "now": now,
                },
            )
            return bool(rows)

    async def try_enqueue(
        self, *, obj_in: Mapping[str, object], conditions: EnqueueConditions | None = None
    ) -> tuple[TriggerExecutionRecord | None, bool]:
        """Insert an execution row; return (None, False) on idempotency conflict.

        Precondition: the caller's transaction holds no other row locks.
        Each attempt uses a savepoint so a lock or unique violation does not
        abort an outer request transaction.

        ``conditions`` ride in the same transaction. A fire limit queues the agent's inserts of that source behind
        one another and refuses (``FireLimitExceededError``, nothing inserted) the one that exceeds it, so only a new
        row is ever charged and the last slot goes to one writer. A message scan is recorded on the trigger row
        with the insert, and also when the row already exists, since that match is queued either way.
        """
        from uuid import uuid4 as _uuid4

        from app.db.types import as_jsonb

        data = dict(obj_in)
        if self.pk not in data and self.pk == "id":
            data[self.pk] = _uuid4()
        cols = list(dict.fromkeys([c for c in data if c in self.columns or c == self.pk]))
        if not cols:
            raise ValueError("try_enqueue() requires at least one column value")
        params: dict[str, object] = {}
        for col in cols:
            value: object = data[col]
            params[col] = (
                as_jsonb(value) if is_str_dict(value) else value.value if isinstance(value, StrEnum) else value
            )
        col_sql = ", ".join(cols)
        val_sql = ", ".join(f"%({c})s" for c in cols)
        sql = f"INSERT INTO {self.table} ({col_sql}) VALUES ({val_sql}) RETURNING {self._select_list()}"

        guard = conditions or EnqueueConditions()
        async with self.session() as db:
            agent_id = uuid_from_row(params["agent_id"])
            trigger_id = uuid_from_row(params["trigger_id"])
            source = str(params["source"])
            tenant_id = await lock_work_tenant(db, agent_id)
            if not await work_allowed(db, agent_id, tenant_id):
                raise billing_refusal()
            for attempt in range(ENQUEUE_LOCK_ATTEMPTS):
                try:
                    async with db.raw.transaction():
                        if guard.fire_limit is not None:
                            await hold_fire_slot(db, agent_id, source)
                        await db.fetchone(
                            "SELECT 1 FROM agent_triggers WHERE id = %(trigger_id)s FOR KEY SHARE",
                            {"trigger_id": params.get("trigger_id")},
                        )
                        # Never wait on the agent while holding the trigger lock.
                        await db.fetchone(
                            "SELECT 1 FROM agents WHERE id = %(agent_id)s FOR KEY SHARE NOWAIT",
                            {"agent_id": params.get("agent_id")},
                        )
                        row = await db.fetchone(sql, params)
                        if row is None:
                            raise RuntimeError(f"INSERT into {self.table} returned no row")
                        if guard.fire_limit is not None:
                            await enforce_fire_limit(db, agent_id, source, guard.fire_limit)
                        if guard.scan is not None:
                            _ = await record_scan(db, trigger_id, guard.scan)
                        return TriggerExecutionRecord.from_row(row), True
                except UniqueViolationError:
                    if guard.scan is not None:
                        _ = await record_scan(db, trigger_id, guard.scan)
                    return None, False
                except LockNotAvailableError:
                    if attempt == ENQUEUE_LOCK_ATTEMPTS - 1:
                        raise
                    # The failed attempt's rollback released the trigger lock.
                    async with db.raw.transaction(force_rollback=True):
                        await db.fetchone(
                            "SELECT 1 FROM agents WHERE id = %(agent_id)s FOR KEY SHARE",
                            {"agent_id": params.get("agent_id")},
                        )
        raise RuntimeError("Enqueue lock attempts exhausted")

    async def claim_pending(
        self,
        *,
        sources: list[str],
        now: datetime,
        max_agents: int,
        limit: int,
    ) -> list[tuple[TriggerExecutionRecord, AgentTriggerRecord]]:
        """Lock ready work of at most ``max_agents`` agents and ``limit`` rows, never waiting on a row lock.

        Each round locks the oldest ready row of an agent not chosen yet, then that agent's ready rows up to the row
        ceiling, so one agent's rows batch together and other agents' rows stay unlocked for peers. Locked rows are
        held for the rest of the claim transaction.
        """
        exec_cols = ", ".join(f"e.{c} AS e_{c}" for c in self.columns)
        trig_cols = ", ".join(f"t.{c} AS t_{c}" for c in agent_trigger_dao.columns)
        # Every predicate stays on the locked rows so a concurrent change is rechecked after the lock is taken.
        ready = """
            (
                (
                    e.status = 'pending' AND e.scheduled_at <= %(now)s
                    AND e.source = ANY(%(sources)s) AND t.is_enabled IS TRUE
                )
                OR (
                    e.status = 'processing'
                    AND (e.lease_expires_at IS NULL OR e.lease_expires_at < %(now)s)
                    AND (t.is_enabled IS TRUE OR t.self_disabled IS TRUE)
                )
            )
        """
        pairs: list[tuple[TriggerExecutionRecord, AgentTriggerRecord]] = []
        chosen: list[UUID] = []
        async with self.session() as db:
            while len(chosen) < max_agents and len(pairs) < limit:
                head = await db.fetchone(
                    f"""
                    SELECT t.agent_id
                    FROM trigger_executions e
                    JOIN agent_triggers t ON t.id = e.trigger_id
                    WHERE {ready} AND t.agent_id <> ALL(%(chosen)s::uuid[]) AND {claim_candidate_sql("t.agent_id")}
                    ORDER BY e.scheduled_at ASC, e.id ASC
                    FOR UPDATE OF e SKIP LOCKED FOR NO KEY UPDATE OF t SKIP LOCKED
                    LIMIT 1
                    """,
                    {"sources": sources, "now": now, "chosen": chosen},
                )
                if head is None:
                    break
                agent_id = uuid_from_row(head["agent_id"])
                chosen.append(agent_id)
                rows = await db.fetchall(
                    f"""
                    SELECT {exec_cols}, {trig_cols}
                    FROM trigger_executions e
                    JOIN agent_triggers t ON t.id = e.trigger_id
                    WHERE {ready} AND t.agent_id = %(agent_id)s AND {agent_work_sql("t.agent_id")}
                    ORDER BY e.scheduled_at ASC, e.id ASC
                    FOR UPDATE OF e SKIP LOCKED FOR NO KEY UPDATE OF t SKIP LOCKED
                    LIMIT %(limit)s
                    """,
                    {"sources": sources, "now": now, "agent_id": agent_id, "limit": limit - len(pairs)},
                )
                for row in rows:
                    exec_row = {col: row[f"e_{col}"] for col in self.columns}
                    trig_row = {col: row[f"t_{col}"] for col in agent_trigger_dao.columns}
                    pairs.append((TriggerExecutionRecord.from_row(exec_row), AgentTriggerRecord.from_row(trig_row)))
        return pairs


# Instantiated after class bodies so claim_pending can reference agent_trigger_dao columns.
agent_trigger_dao = AgentTriggerDAO()
trigger_execution_dao = TriggerExecutionDAO()
