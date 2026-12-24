"""DAO for agents and agent_permissions"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import ClassVar, final, override
from uuid import NIL, UUID, uuid4

from app.core.access_cache import bump_agent_acl_version, drop_agent_acl_version
from app.core.domain.agents import AgentStatus, AgentType, PermissionAccessLevel
from app.core.domain.avatars import AgentAvatar
from app.core.domain.users import UserRole
from app.core.json_types import int_from_row, str_from_row, str_from_row_opt, uuid_from_row, uuid_list_from_rows
from app.core.row_memo import memo_drop, memo_get, memo_set
from app.dao.agent_billing_gate import (
    billable_work_sql,
    billing_refusal,
    lock_work_tenant,
    require_unblocked_tenant,
    work_allowed,
)
from app.dao.agent_deletion_sql import AGENT_DELETE_CLEANUP_SQL
from app.dao.agent_workspace_usage_dao import ASKED_FIRST_SQL, NOT_ORDINARY_SQL
from app.dao.avatar_dao import builtin_avatar_url
from app.dao.base import BaseDAO
from app.dao.company_transfer_cleanup_dao import transfer_pending_sql
from app.dao.deletion_cleanup import execute_cleanup
from app.dao.mention_patterns import like_patterns
from app.dao.projection_contracts import AgentNameAvatarProjection
from app.dao.trigger_dao import agent_trigger_dao
from app.db.session import long_running_statement
from app.records.agent import AgentPermissionRecord, AgentRecord
from app.schemas.agent_directory import AgentDirectoryPosition

__all__ = [
    "AGENT_DELETE_CLEANUP_SQL",
    "VISIBLE_TO_USER_SQL",
    "AgentDAO",
    "AgentPermissionDAO",
    "AgentWithTransfer",
    "agent_dao",
    "agent_permission_dao",
]

_AGENT_POLICY_COLUMNS = frozenset({"access_mode", "company_access_level", "creator_id", "tenant_id"})
_GATEWAY_ACTIVE_SQL = (
    "status <> 'stopped' AND is_expired IS FALSE "
    "AND (expires_at IS NULL OR expires_at > clock_timestamp()) "
    "AND (tenant_id IS NULL OR EXISTS (SELECT 1 FROM tenants "
    "WHERE tenants.id = agents.tenant_id AND tenants.is_active IS TRUE))"
    f" AND {billable_work_sql('agents')}"
)
_EXPIRED_AGENT_SQL = "(a.is_expired IS TRUE OR a.expires_at <= %(now)s)"
_UNSETTLED_EXPIRY_SQL = "(a.is_expired IS FALSE OR a.status <> 'stopped' OR a.heartbeat_enabled IS TRUE)"
_LOCKED_TENANT_SQL = "(a.tenant_id IS NULL OR a.tenant_id = ANY(%(tenant_ids)s))"

VISIBLE_TO_USER_SQL = (
    "a.tenant_id = %(tenant_id)s AND EXISTS ("
    " SELECT 1 FROM users cu WHERE cu.id = %(user_id)s"
    f" AND cu.is_active IS TRUE AND (cu.tenant_id = a.tenant_id OR cu.role = '{UserRole.PLATFORM_ADMIN}')) AND ("
    " a.creator_id = %(user_id)s"
    " OR (a.access_mode <> 'private' AND EXISTS (SELECT 1 FROM users cu"
    f" WHERE cu.id = %(user_id)s AND cu.role IN ('{UserRole.PLATFORM_ADMIN}', '{UserRole.ORG_ADMIN}')))"
    " OR a.access_mode = 'company'"
    " OR a.id IN ("
    "   SELECT ap.agent_id FROM agent_permissions ap"
    "   WHERE ap.scope_type = 'user' AND ap.scope_id = %(user_id)s"
    "   AND a.access_mode = 'custom'"
    " ) OR (a.access_mode = 'custom' AND EXISTS ("
    "   SELECT 1 FROM users u JOIN local_department_memberships m"
    "   ON m.user_id = u.id AND m.tenant_id = u.tenant_id"
    "   JOIN local_departments d ON d.id = m.department_id AND d.tenant_id = m.tenant_id"
    "   JOIN agent_permissions ap ON ap.scope_type = 'department' AND ap.scope_id = d.id"
    "   WHERE u.id = %(user_id)s AND u.is_active IS TRUE"
    f"   AND u.tenant_id = a.tenant_id AND ap.agent_id = a.id AND ap.access_level = '{PermissionAccessLevel.USE}'"
    " ))"
    ")"
)
"""The agents of ``%(tenant_id)s`` that ``%(user_id)s`` sees, over ``agents a``, as one boolean expression.

The rule behind every visible-agent list; board mentions reuse it, so a person can mention exactly the agents they see.
"""

_WORKSPACE_MIRROR_STATUSES = (AgentStatus.RUNNING, AgentStatus.IDLE, AgentStatus.STOPPED, AgentStatus.ERROR)

_AGENT_COLUMNS = (
    "id",
    "name",
    "avatar_url",
    "role_description",
    "bio",
    "welcome_message",
    "creator_id",
    "tenant_id",
    "agent_type",
    "gogcli_enabled",
    "api_key_hash",
    "openclaw_last_seen",
    "status",
    "setup_pending",
    "primary_workspace_id",
    "container_id",
    "container_port",
    "openclaw_image_id",
    "primary_model_id",
    "fallback_model_id",
    "autonomy_policy",
    "max_tokens_per_day",
    "max_tokens_per_month",
    "tokens_used_today",
    "tokens_used_month",
    "last_daily_reset",
    "last_monthly_reset",
    "tokens_used_total",
    "cache_read_tokens_today",
    "cache_read_tokens_month",
    "cache_read_tokens_total",
    "cache_creation_tokens_today",
    "cache_creation_tokens_month",
    "cache_creation_tokens_total",
    "context_window_size",
    "max_tool_rounds",
    "max_triggers",
    "min_poll_interval_min",
    "webhook_rate_limit",
    "expires_at",
    "is_expired",
    "is_system",
    "access_mode",
    "company_access_level",
    "llm_calls_today",
    "max_llm_calls_per_day",
    "llm_calls_reset_at",
    "template_id",
    "heartbeat_enabled",
    "heartbeat_interval_minutes",
    "heartbeat_active_hours",
    "last_heartbeat_at",
    "timezone",
    "created_at",
    "updated_at",
    "last_active_at",
)

_PERM_COLUMNS = ("id", "agent_id", "scope_type", "scope_id", "access_level")

_TRIGGER_ZONE_COLUMNS = frozenset({"timezone", "tenant_id"})
"""Agent columns that decide the zone its cron triggers are scheduled in."""

_HEARTBEAT_CANDIDATE_COLUMNS = (
    "id",
    "name",
    "creator_id",
    "tenant_id",
    "status",
    "expires_at",
    "is_expired",
    "heartbeat_enabled",
    "heartbeat_interval_minutes",
    "heartbeat_active_hours",
    "last_heartbeat_at",
    "timezone",
)

_HEARTBEAT_DUE_SQL = (
    "COALESCE((a.last_heartbeat_at AT TIME ZONE 'UTC') "
    "+ make_interval(mins => COALESCE(NULLIF(a.heartbeat_interval_minutes, 0), 240)), '-infinity'::timestamp)"
)
"""The UTC instant an agent's next heartbeat is due: the expression ``ix_agents_heartbeat_due`` indexes."""
_HEARTBEAT_RUNNABLE_SQL = (
    "a.heartbeat_enabled IS TRUE AND a.is_expired IS FALSE AND a.status IN ('running', 'idle') "
    f"AND {billable_work_sql('a')}"
)
"""The predicate of ``ix_agents_heartbeat_due`` and ``ix_agents_heartbeat_expiry``, which only a query repeating it can read."""


@dataclass(frozen=True, slots=True)
class AgentWithTransfer:
    """An agent, if it exists, and whether a company-transfer runtime cleanup of it is pending, read together.

    ``transfer_pending`` does not depend on ``agent``, so a missing agent can carry a pending cleanup.
    """

    agent: AgentRecord | None
    transfer_pending: bool


@final
class AgentDAO(BaseDAO[AgentRecord]):
    """DAO for Agent records."""

    table: ClassVar[str] = "agents"
    columns: ClassVar[tuple[str, ...]] = _AGENT_COLUMNS
    record_factory = staticmethod(AgentRecord.from_row)

    @override
    async def create(self, *, obj_in: Mapping[str, object]) -> AgentRecord:
        from app.core.acl_locks import lock_tenants, lock_user
        from app.db.session import connection_ctx

        creator_id = uuid_from_row(obj_in["creator_id"])
        target = obj_in.get("tenant_id")
        target_id = uuid_from_row(target) if target is not None else None
        agent_id = uuid_from_row(obj_in["id"]) if "id" in obj_in else uuid4()
        avatar_url = builtin_avatar_url(AgentAvatar.for_id(agent_id))
        async with connection_ctx() as db:
            row = await db.fetchone("SELECT tenant_id FROM users WHERE id = %(id)s", {"id": creator_id})
            creator_tenant = (
                uuid_from_row(row["tenant_id"]) if row is not None and row["tenant_id"] is not None else None
            )
            # Take ACL mutexes before INSERT acquires tenant/creator FK KEY SHARE locks.
            # Joining the caller's transaction retains them through initial grants.
            await lock_tenants(db, (target_id, creator_tenant))
            await require_unblocked_tenant(db, target_id)
            await lock_user(db, creator_id, creator_tenant)
            return await super().create(obj_in={"avatar_url": avatar_url, **obj_in, "id": agent_id})

    @override
    async def get(self, record_id: UUID) -> AgentRecord | None:
        cached = memo_get("agent", record_id)
        if isinstance(cached, AgentRecord):
            return cached
        agent = await super().get(record_id)
        if agent is not None:
            memo_set("agent", agent.id, agent)
        return agent

    async def get_with_pending_transfer(self, agent_id: UUID) -> AgentWithTransfer:
        """The agent and whether its company-transfer cleanup is pending, from one SQL statement and never the memo.

        The statement answers for every id: ``agent`` is ``None`` when no row matches, and the cleanup is looked up on its
        own rather than through the agent, so a pending one is reported even then. A found agent is memoized as ``get``
        memoizes it.
        """
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list('a')}, {transfer_pending_sql('wanted.id')} AS transfer_pending "
                "FROM (SELECT %(agent_id)s::uuid AS id) AS wanted LEFT JOIN agents a ON a.id = wanted.id",
                {"agent_id": agent_id},
            )
        if row is None:
            raise RuntimeError("The agent and transfer read returned no row")
        agent = AgentRecord.from_row(row) if row["id"] is not None else None
        if agent is not None:
            memo_set("agent", agent.id, agent)
        return AgentWithTransfer(agent, row["transfer_pending"] is True)

    @override
    async def update(self, *, db_obj: AgentRecord, obj_in: Mapping[str, object]) -> AgentRecord:
        from app.core.acl_locks import lock_agent, lock_tenants
        from app.db.session import optional_connection_ctx

        if not (_AGENT_POLICY_COLUMNS | {"status", "is_expired", "expires_at"}).intersection(obj_in):
            updated = await self._write(db_obj, obj_in)
            memo_set("agent", updated.id, updated)
            return updated

        async with optional_connection_ctx() as db:
            if db is not None:
                target: object = obj_in.get("tenant_id", db_obj.tenant_id)
                target_id = uuid_from_row(target) if target is not None else None
                await lock_tenants(db, (db_obj.tenant_id, target_id))
                await lock_agent(db, db_obj.id, db_obj.tenant_id)
                if target_id != db_obj.tenant_id or obj_in.get("creator_id", db_obj.creator_id) != db_obj.creator_id:
                    await require_unblocked_tenant(db, target_id)
                    if not await work_allowed(db, db_obj.id, db_obj.tenant_id):
                        raise billing_refusal()
                if (
                    obj_in.get("status") == "stopped"
                    or obj_in.get("is_expired") is True
                    or "expires_at" in obj_in
                    or "tenant_id" in obj_in
                    or "creator_id" in obj_in
                ):
                    from app.dao.whatsapp_personal_dao import revoke
                    from app.dao.zalo_personal_dao import revoke as revoke_zalo

                    await revoke(db_obj.id, purge="tenant_id" in obj_in or "creator_id" in obj_in)
                    await revoke_zalo(db_obj.id, purge="tenant_id" in obj_in or "creator_id" in obj_in)
            updated = await self._write(db_obj, obj_in)
            memo_set("agent", updated.id, updated)
            if db is not None and (
                obj_in.get("status") == "stopped"
                or obj_in.get("is_expired") is True
                or "expires_at" in obj_in
                or "tenant_id" in obj_in
                or "creator_id" in obj_in
            ):
                from app.dao.agent_start_dao import agent_start_dao

                await agent_start_dao.cancel(db, updated.id)
            if _AGENT_POLICY_COLUMNS.intersection(obj_in):
                await bump_agent_acl_version(updated.id)
            return updated

    async def _write(self, db_obj: AgentRecord, obj_in: Mapping[str, object]) -> AgentRecord:
        """Write the row; a new timezone or organization moves the schedules of its cron triggers in the same transaction."""
        if _TRIGGER_ZONE_COLUMNS.isdisjoint(obj_in):
            return await super().update(db_obj=db_obj, obj_in=obj_in)
        async with self.session():
            updated = await super().update(db_obj=db_obj, obj_in=obj_in)
            await agent_trigger_dao.reschedule_for_agent(updated.id)
        return updated

    @override
    async def delete(self, *, record_id: UUID) -> AgentRecord | None:
        from app.core.acl_locks import agent_acl_mutation

        async with agent_acl_mutation(record_id):
            deleted = await super().delete(record_id=record_id)
            if deleted is not None:
                memo_drop("agent", deleted.id)
                await drop_agent_acl_version(deleted.id)
            return deleted

    async def get_by_name(self, name: str) -> AgentRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agents WHERE name = %(name)s LIMIT 1",
                {"name": name},
            )
            return AgentRecord.from_row(row) if row is not None else None

    async def get_system_by_name(self, tenant_id: UUID, name: str) -> AgentRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agents "
                "WHERE tenant_id = %(tenant_id)s AND is_system IS TRUE AND name = %(name)s LIMIT 1",
                {"tenant_id": tenant_id, "name": name},
            )
            return AgentRecord.from_row(row) if row is not None else None

    async def get_system_by_name_any(self, name: str) -> AgentRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agents "
                "WHERE is_system IS TRUE AND name = %(name)s AND status <> 'stopped' LIMIT 1",
                {"name": name},
            )
            return AgentRecord.from_row(row) if row is not None else None

    async def list_system_by_name(self, name: str, *, exclude_stopped: bool = True) -> Sequence[AgentRecord]:
        params: dict[str, object] = {"name": name}
        status_sql = " AND status <> 'stopped'" if exclude_stopped else ""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents "
                f"WHERE is_system IS TRUE AND name = %(name)s{status_sql} "
                "ORDER BY created_at DESC NULLS LAST",
                params,
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def list_by_name_any(self, name: str, *, exclude_stopped: bool = True) -> Sequence[AgentRecord]:
        params: dict[str, object] = {"name": name}
        status_sql = " AND status <> 'stopped'" if exclude_stopped else ""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents "
                f"WHERE name = %(name)s{status_sql} ORDER BY created_at DESC NULLS LAST",
                params,
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def list_visible_for_user(
        self,
        *,
        user_id: UUID,
        tenant_id: UUID | None,
        role: UserRole,
        exclude_agent_id: UUID | None = None,
        search: str | None = None,
        limit: int | None = None,
        after: AgentDirectoryPosition | None = None,
    ) -> Sequence[AgentRecord]:
        """Return the agents ``user_id`` sees in ``tenant_id`` (``VISIBLE_TO_USER_SQL``), newest first."""
        if tenant_id is None:
            empty: list[AgentRecord] = []
            return empty

        params: dict[str, object] = {"tenant_id": tenant_id, "user_id": user_id}
        exclude_sql = ""
        if exclude_agent_id is not None:
            exclude_sql = " AND a.id <> %(exclude_agent_id)s"
            params["exclude_agent_id"] = exclude_agent_id

        search_sql = ""
        if search not in (None, ""):
            search_sql = " AND (a.name ILIKE %(search)s OR COALESCE(a.role_description, '') ILIKE %(search)s)"
            params["search"] = f"%{search}%"

        limit_sql = ""
        if limit is not None:
            limit_sql = " LIMIT %(limit)s"
            params["limit"] = limit

        continuation_sql = ""
        if after is not None:
            params["after_id"] = after.id
            if after.created_at is None:
                continuation_sql = " AND a.created_at IS NULL AND a.id < %(after_id)s"
            else:
                params["after_created_at"] = after.created_at
                continuation_sql = (
                    " AND (a.created_at < %(after_created_at)s"
                    " OR (a.created_at = %(after_created_at)s AND a.id < %(after_id)s)"
                    " OR a.created_at IS NULL)"
                )

        del role  # Authorization uses the current SQL membership, not the caller's snapshot.
        sql = (
            f"SELECT {self._select_list('a')} FROM agents a WHERE {VISIBLE_TO_USER_SQL}"
            f"{exclude_sql}{search_sql}{continuation_sql} ORDER BY a.created_at DESC NULLS LAST, a.id DESC{limit_sql}"
        )

        async with self.session() as db:
            rows = await db.fetchall(sql, params)
            return [AgentRecord.from_row(row) for row in rows]

    async def get_openclaw_by_api_key(self, api_key: str) -> AgentRecord | None:
        """Resolve a presented gateway token against its stored SHA256 digest."""
        import hashlib

        async with self.session() as db:
            key_hash = hashlib.sha256(api_key.encode()).hexdigest()
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agents WHERE api_key_hash = %(key)s AND "
                + _GATEWAY_ACTIVE_SQL
                + " LIMIT 1",
                {"key": key_hash},
            )
            return AgentRecord.from_row(row) if row is not None else None

    async def is_openclaw_active(self, agent_id: UUID) -> bool:
        """Whether the agent still passes the gateway predicate, so a key of it would still authenticate."""
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT 1 FROM agents WHERE id = %(id)s AND " + _GATEWAY_ACTIVE_SQL,
                {"id": agent_id},
            )
            return value is not None

    async def lock_openclaw(self, agent: AgentRecord, *, shared: bool = False) -> AgentRecord | None:
        from app.core.acl_locks import lock_agent, lock_tenants

        async with self.session() as db:
            await lock_tenants(db, (agent.tenant_id,), shared=shared)
            await lock_agent(db, agent.id, agent.tenant_id)
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agents WHERE id = %(id)s AND " + _GATEWAY_ACTIVE_SQL,
                {"id": agent.id},
            )
            return AgentRecord.from_row(row) if row is not None else None

    async def touch_openclaw(self, agent: AgentRecord, *, touch_last_seen: bool = True) -> AgentRecord | None:
        from app.core.acl_locks import lock_agent, lock_tenants

        async with self.session() as db:
            await lock_tenants(db, (agent.tenant_id,), shared=True)
            await lock_agent(db, agent.id, agent.tenant_id)
            row = await db.fetchone(
                "UPDATE agents SET status = CASE WHEN EXISTS (SELECT 1 FROM agent_start_operations o "
                "WHERE o.agent_id=agents.id AND o.state='pending') THEN status ELSE 'running' END, openclaw_last_seen = "
                + ("CURRENT_TIMESTAMP" if touch_last_seen else "openclaw_last_seen")
                + " WHERE id = %(id)s AND "
                + _GATEWAY_ACTIVE_SQL
                + f" RETURNING {self._select_list()}",
                {"id": agent.id},
            )
        memo_drop("agent", agent.id)
        return AgentRecord.from_row(row) if row is not None else None

    async def prepare_container_stops(self, now: datetime) -> Sequence[AgentRecord]:
        from app.core.acl_locks import lock_tenants

        async with self.session() as db:
            candidates = await db.fetchall(
                f"SELECT DISTINCT a.tenant_id FROM agents a WHERE {_EXPIRED_AGENT_SQL} AND ({_UNSETTLED_EXPIRY_SQL} "
                "OR EXISTS (SELECT 1 FROM agent_start_operations o WHERE o.agent_id = a.id AND o.state = 'pending'))",
                {"now": now},
            )
            tenant_ids = [uuid_from_row(row["tenant_id"]) for row in candidates if row["tenant_id"] is not None]
            await lock_tenants(db, tenant_ids)
            if candidates:
                params: dict[str, object] = {"now": now, "tenant_ids": tenant_ids}
                expired = await db.fetchall(
                    "UPDATE agents a SET is_expired = TRUE, status = 'stopped', heartbeat_enabled = FALSE "
                    f"WHERE {_EXPIRED_AGENT_SQL} AND {_UNSETTLED_EXPIRY_SQL} AND {_LOCKED_TENANT_SQL} RETURNING a.id",
                    params,
                )
                for row in expired:
                    memo_drop("agent", uuid_from_row(row["id"]))
                await db.execute(
                    "UPDATE agent_start_operations o SET state = 'cancelled', updated_at = now() FROM agents a "
                    f"WHERE o.agent_id = a.id AND o.state = 'pending' AND {_EXPIRED_AGENT_SQL} AND {_LOCKED_TENANT_SQL}",
                    params,
                )
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents WHERE status = 'stopped' AND container_id IS NOT NULL"
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def clear_missing_stopped_container(self, agent_id: UUID, expected_container_id: str) -> bool:
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE agents SET container_id = NULL, container_port = NULL, updated_at = NOW() "
                "WHERE id = %(id)s AND container_id = %(container_id)s AND status = 'stopped' RETURNING id",
                {"id": agent_id, "container_id": expected_container_id},
            )
        memo_drop("agent", agent_id)
        return row is not None

    async def list_ids_page(self, *, after_id: UUID | None, limit: int) -> list[UUID]:
        """Page all agents by primary key with an index bound even in a generic plan."""
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id FROM agents WHERE id >= %(start)s AND id IS DISTINCT FROM %(after_id)s "
                "ORDER BY id LIMIT %(limit)s",
                {"start": after_id or NIL, "after_id": after_id, "limit": limit},
            )
        return uuid_list_from_rows(rows)

    async def list_ids_for_creator(self, creator_id: UUID) -> Sequence[UUID]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT a.id FROM agents a JOIN users u ON u.id=a.creator_id "
                "WHERE a.creator_id = %(creator_id)s AND a.tenant_id IS NOT DISTINCT FROM u.tenant_id",
                {"creator_id": creator_id},
            )
            return uuid_list_from_rows(rows)

    async def list_for_creator(self, creator_id: UUID, *, tenant_id: UUID | None = None) -> Sequence[AgentRecord]:
        clauses = [
            "creator_id = %(creator_id)s",
            "tenant_id IS NOT DISTINCT FROM (SELECT tenant_id FROM users WHERE id=%(creator_id)s)",
        ]
        params: dict[str, object] = {"creator_id": creator_id}
        if tenant_id is not None:
            clauses.append("tenant_id = %(tenant_id)s")
            params["tenant_id"] = tenant_id
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents WHERE "
                + " AND ".join(clauses)
                + " ORDER BY created_at DESC NULLS LAST",
                params,
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def apply_token_counter_resets(self, agent: AgentRecord) -> AgentRecord | None:
        """Persist lazy daily/monthly token counter resets when needed."""
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        updates: dict[str, object] = {}

        last_daily = agent.last_daily_reset
        if last_daily is None or last_daily.date() < now.date():
            updates["tokens_used_today"] = 0
            updates["cache_read_tokens_today"] = 0
            updates["cache_creation_tokens_today"] = 0
            updates["last_daily_reset"] = now

        last_monthly = agent.last_monthly_reset
        if last_monthly is None or (last_monthly.year, last_monthly.month) < (now.year, now.month):
            updates["tokens_used_month"] = 0
            updates["cache_read_tokens_month"] = 0
            updates["cache_creation_tokens_month"] = 0
            updates["last_monthly_reset"] = now

        if not updates:
            return None
        return await self.update(db_obj=agent, obj_in=updates)

    async def apply_token_counter_resets_many(self, agents: Sequence[AgentRecord]) -> None:
        """Reset daily/monthly counters for many agents in at most two UPDATEs."""
        from datetime import UTC, datetime

        if not agents:
            return
        now = datetime.now(UTC)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        daily_ids: list[UUID] = []
        monthly_ids: list[UUID] = []
        for agent in agents:
            last_daily = agent.last_daily_reset
            if last_daily is None or last_daily.date() < now.date():
                daily_ids.append(agent.id)
            last_monthly = agent.last_monthly_reset
            if last_monthly is None or (last_monthly.year, last_monthly.month) < (now.year, now.month):
                monthly_ids.append(agent.id)
        if not daily_ids and not monthly_ids:
            return
        async with self.session() as db:
            if daily_ids:
                await db.execute(
                    "UPDATE agents SET tokens_used_today = 0, cache_read_tokens_today = 0, "
                    "cache_creation_tokens_today = 0, last_daily_reset = %(now)s "
                    "WHERE id = ANY(%(ids)s) AND (last_daily_reset IS NULL OR last_daily_reset::date < %(today)s)",
                    {"now": now, "ids": daily_ids, "today": now.date()},
                )
            if monthly_ids:
                await db.execute(
                    "UPDATE agents SET tokens_used_month = 0, cache_read_tokens_month = 0, "
                    "cache_creation_tokens_month = 0, last_monthly_reset = %(now)s "
                    "WHERE id = ANY(%(ids)s) AND (last_monthly_reset IS NULL OR last_monthly_reset < %(month_start)s)",
                    {"now": now, "ids": monthly_ids, "month_start": month_start},
                )
        daily_set = set(daily_ids)
        monthly_set = set(monthly_ids)
        for agent in agents:
            if agent.id in daily_set:
                agent.tokens_used_today = 0
                agent.cache_read_tokens_today = 0
                agent.cache_creation_tokens_today = 0
                agent.last_daily_reset = now
            if agent.id in monthly_set:
                agent.tokens_used_month = 0
                agent.cache_read_tokens_month = 0
                agent.cache_creation_tokens_month = 0
                agent.last_monthly_reset = now

    async def list_heartbeat_candidates(self, now: datetime, limit: int) -> Sequence[AgentRecord]:
        """At most ``limit`` agents whose heartbeat is due at ``now``, earliest due first (claim columns only).

        Due means heartbeat enabled, a runnable status, not expired, an active organization, the interval elapsed
        since ``last_heartbeat_at`` (an agent that never ran is due at once) and ``now`` inside the active hours in the
        agent's effective timezone (agent, then organization, then UTC; an unknown zone counts as UTC and unparsable
        hours as always active). The interval bound reads ``ix_agents_heartbeat_due`` in due order, so the cost follows
        the agents whose interval has elapsed. An agent whose ``expires_at`` has passed is returned too, ahead of those
        and through ``ix_agents_heartbeat_expiry``, so the tick persists its expiry.

        Agents that are due but outside their hours still cost one residual evaluation each per call, so the zone is
        resolved by a hashed lookup and ``OFFSET 0`` makes the hours parse run once per agent, not once per use.
        """
        cols = ", ".join(f"a.{col}" for col in _HEARTBEAT_CANDIDATE_COLUMNS)
        picked = ", ".join(f"d.{col}" for col in _HEARTBEAT_CANDIDATE_COLUMNS)
        async with self.session() as db:
            rows = await db.fetchall(
                f"""
                WITH zones AS MATERIALIZED (SELECT name FROM pg_timezone_names)
                SELECT {picked}
                FROM (
                    (
                        SELECT {cols}, 0 AS lane, a.expires_at AT TIME ZONE 'UTC' AS due_at
                        FROM agents a
                        WHERE {_HEARTBEAT_RUNNABLE_SQL} AND a.expires_at <= %(now)s
                        ORDER BY a.expires_at, a.id
                        LIMIT %(limit)s
                    )
                    UNION ALL
                    (
                        SELECT {cols}, 1 AS lane, {_HEARTBEAT_DUE_SQL} AS due_at
                        FROM agents a
                        LEFT JOIN tenants x ON x.id = a.tenant_id
                        CROSS JOIN LATERAL (
                            SELECT CASE WHEN w.name IN (SELECT name FROM zones) THEN w.name ELSE 'UTC' END AS name
                            FROM (SELECT COALESCE(NULLIF(a.timezone, ''), NULLIF(x.timezone, ''), 'UTC') AS name) AS w
                        ) AS z
                        CROSS JOIN LATERAL (
                            SELECT regexp_match(
                                COALESCE(NULLIF(a.heartbeat_active_hours, ''), '09:00-18:00'),
                                '^\\s*(\\d{{1,15}})\\s*:\\s*(\\d{{1,15}})\\s*-\\s*(\\d{{1,15}})\\s*:\\s*(\\d{{1,15}})\\s*$'
                            ) AS hours
                            OFFSET 0
                        ) AS h
                        CROSS JOIN LATERAL (
                            SELECT EXTRACT(HOUR FROM local_now) * 60 + EXTRACT(MINUTE FROM local_now) AS minutes
                            FROM (SELECT %(now)s AT TIME ZONE z.name AS local_now) AS l
                        ) AS c
                        WHERE {_HEARTBEAT_RUNNABLE_SQL}
                          AND (a.expires_at IS NULL OR a.expires_at > %(now)s)
                          AND (a.tenant_id IS NULL OR x.is_active IS TRUE)
                          AND {_HEARTBEAT_DUE_SQL} <= %(now)s AT TIME ZONE 'UTC'
                          AND (
                            h.hours IS NULL
                            OR CASE
                                WHEN h.hours[1]::bigint * 60 + h.hours[2]::bigint <= h.hours[3]::bigint * 60 + h.hours[4]::bigint
                                THEN c.minutes >= h.hours[1]::bigint * 60 + h.hours[2]::bigint
                                    AND c.minutes < h.hours[3]::bigint * 60 + h.hours[4]::bigint
                                ELSE c.minutes >= h.hours[1]::bigint * 60 + h.hours[2]::bigint
                                    OR c.minutes < h.hours[3]::bigint * 60 + h.hours[4]::bigint
                            END
                          )
                        ORDER BY {_HEARTBEAT_DUE_SQL}, a.id
                        LIMIT %(limit)s
                    )
                ) AS d
                ORDER BY d.lane, d.due_at, d.id
                LIMIT %(limit)s
                """,
                {"now": now, "limit": limit},
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def list_workspace_quota_page(self, after_id: UUID | None, limit: int) -> Sequence[AgentRecord]:
        """Keyset page, by id, of the non-system agents that belong to an organization."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents "
                "WHERE tenant_id IS NOT NULL AND is_system IS NOT TRUE "
                "AND id >= %(start)s AND id IS DISTINCT FROM %(after_id)s ORDER BY id LIMIT %(limit)s",
                {"start": after_id or NIL, "after_id": after_id, "limit": limit},
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def list_workspace_quota_priority_page(
        self, after_id: UUID | None, limit: int, pass_started: datetime
    ) -> Sequence[AgentRecord]:
        """Keyset page, by id, of the quota candidates a pass that began at ``pass_started`` measures first.

        An agent is asked for by a request path that handed its re-measure to the worker after its latest failed walk
        started, or by a failed walk whose stored wait is over (``ASKED_FIRST_SQL``). An agent still waiting is on
        neither this page nor ``list_workspace_quota_due_page``. The condition is part of the statement, so a page never
        fills with agents that are not due and the cursor always reaches a later one.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents "
                "WHERE tenant_id IS NOT NULL AND is_system IS NOT TRUE "
                "AND EXISTS (SELECT 1 FROM agent_workspace_usage usage WHERE usage.agent_id = agents.id "
                f"AND ({ASKED_FIRST_SQL})) "
                "AND id >= %(start)s AND id IS DISTINCT FROM %(after_id)s ORDER BY id LIMIT %(limit)s",
                {"start": after_id or NIL, "after_id": after_id, "pass_started": pass_started, "limit": limit},
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def list_workspace_quota_due_page(
        self, after_id: UUID | None, limit: int, pass_started: datetime
    ) -> Sequence[AgentRecord]:
        """Keyset page, by id, of the quota candidates a pass that began at ``pass_started`` measures in id order.

        Candidates whose usage row holds no failed walk or request and was not measured since the pass began, or that
        have no row (``NOT_ORDINARY_SQL``). The agents ``list_workspace_quota_priority_page`` owns and the ones still
        waiting out a failed walk are left out by the statement before the page is cut.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents "
                "WHERE tenant_id IS NOT NULL AND is_system IS NOT TRUE "
                "AND NOT EXISTS (SELECT 1 FROM agent_workspace_usage usage WHERE usage.agent_id = agents.id "
                f"AND ({NOT_ORDINARY_SQL})) "
                "AND id >= %(start)s AND id IS DISTINCT FROM %(after_id)s ORDER BY id LIMIT %(limit)s",
                {"start": after_id or NIL, "after_id": after_id, "pass_started": pass_started, "limit": limit},
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def list_workspace_mirror_page(self, after_id: UUID | None, limit: int) -> Sequence[AgentRecord]:
        """Keyset page, by id, of the OpenClaw agents, system agents included, whose workspace the mirror covers."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents "
                "WHERE agent_type = %(agent_type)s AND status = ANY(%(statuses)s) "
                "AND id >= %(start)s AND id IS DISTINCT FROM %(after_id)s ORDER BY id LIMIT %(limit)s",
                {
                    "agent_type": AgentType.OPENCLAW.value,
                    "statuses": [status.value for status in _WORKSPACE_MIRROR_STATUSES],
                    "start": after_id or NIL,
                    "after_id": after_id,
                    "limit": limit,
                },
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def claim_heartbeat(
        self,
        agent_id: UUID,
        *,
        now: datetime,
        interval: timedelta,
    ) -> bool:
        """Atomically claim a heartbeat slot; return True when this process won the claim."""
        async with self.session() as db:
            tenant_id = await lock_work_tenant(db, agent_id)
            row = await db.fetchone(
                "UPDATE agents SET last_heartbeat_at = %(now)s "
                "WHERE id = %(id)s AND tenant_id IS NOT DISTINCT FROM %(tenant)s::uuid "
                "AND heartbeat_enabled IS TRUE "
                "AND status = ANY(%(statuses)s) "
                "AND "
                + _GATEWAY_ACTIVE_SQL
                + " "
                + "AND (last_heartbeat_at IS NULL OR last_heartbeat_at <= %(cutoff)s) "
                + "RETURNING id",
                {
                    "id": agent_id,
                    "now": now,
                    "statuses": ["running", "idle"],
                    "cutoff": now - interval,
                    "tenant": tenant_id,
                },
            )
            return row is not None

    async def mark_expired_stopped(self, agent: AgentRecord) -> AgentRecord | None:
        return await self.update(
            db_obj=agent,
            obj_in={"is_expired": True, "heartbeat_enabled": False, "status": AgentStatus.STOPPED},
        )

    async def count_active_for_creator(self, creator_id: UUID) -> int:
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT COUNT(*) FROM agents a JOIN users u ON u.id=a.creator_id "
                "WHERE a.creator_id = %(creator_id)s AND a.is_expired IS FALSE "
                "AND a.tenant_id IS NOT DISTINCT FROM u.tenant_id",
                {"creator_id": creator_id},
            )
            return int_from_row(value)

    async def count_ordinary_for_creator(self, creator_id: UUID, tenant_id: UUID) -> int:
        """Non-expired, non-system agents the creator owns in exactly ``tenant_id`` (any lifecycle status)."""
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT COUNT(*) FROM agents WHERE creator_id = %(creator_id)s AND tenant_id = %(tenant_id)s "
                "AND is_expired IS FALSE AND is_system IS FALSE",
                {"creator_id": creator_id, "tenant_id": tenant_id},
            )
            return int_from_row(value)

    async def count_active_for_creators(self, creator_ids: Sequence[UUID]) -> dict[UUID, int]:
        if not creator_ids:
            return {}
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT a.creator_id, COUNT(*) AS count FROM agents a JOIN users u ON u.id=a.creator_id "
                "WHERE a.creator_id = ANY(%(creator_ids)s) AND a.is_expired IS FALSE "
                "AND a.tenant_id IS NOT DISTINCT FROM u.tenant_id GROUP BY a.creator_id",
                {"creator_ids": list(creator_ids)},
            )
            return {uuid_from_row(row["creator_id"]): int_from_row(row["count"]) for row in rows}

    async def is_hidden_from_clawbook(self, agent_id: UUID) -> bool:
        """True when agent is system or not company-public (excluded from clawbook feed)."""
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT 1 FROM agents WHERE id = %(id)s "
                "AND (is_system IS TRUE OR COALESCE(access_mode, 'company') <> 'company') LIMIT 1",
                {"id": agent_id},
            )
            return value is not None

    async def list_hidden_from_clawbook_ids(self, agent_ids: Sequence[UUID]) -> set[UUID]:
        if not agent_ids:
            return set()
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id FROM agents WHERE id = ANY(%(ids)s) "
                "AND (is_system IS TRUE OR COALESCE(access_mode, 'company') <> 'company')",
                {"ids": list(agent_ids)},
            )
            return {uuid_from_row(row["id"]) for row in rows}

    async def list_for_tenant(self, tenant_id: UUID) -> Sequence[AgentRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents WHERE tenant_id = %(tenant_id)s",
                {"tenant_id": tenant_id},
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def find_by_mention_names(
        self, tokens: Collection[str], *, tenant_id: UUID | None, exclude_id: UUID | None
    ) -> dict[str, AgentRecord]:
        """Agents of any status that lowercased @mention tokens name, keyed by ``name.lower()``.

        One query whatever the roster size. ILIKE returns a superset of the candidates (``mention_patterns``) and the
        exact rule stays ``name.lower() in tokens``. Same-named agents resolve to the oldest, then the lowest id.
        ``tenant_id=None`` keeps the database-wide scope and ``exclude_id`` is the author.
        """
        wanted = frozenset(tokens)
        if not wanted:
            return {}
        clauses = ["name ILIKE ANY(%(patterns)s)"]
        params: dict[str, object] = {"patterns": like_patterns(wanted)}
        if tenant_id is not None:
            clauses.append("tenant_id = %(tenant_id)s")
            params["tenant_id"] = tenant_id
        if exclude_id is not None:
            clauses.append("id <> %(exclude_id)s")
            params["exclude_id"] = exclude_id
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at ASC, id ASC",
                params,
            )
        found: dict[str, AgentRecord] = {}
        for row in rows:
            key = str_from_row(row["name"]).lower()
            if key in wanted and key not in found:
                found[key] = AgentRecord.from_row(row)
        return found

    async def list_active_nonsystem_for_tenant(self, tenant_id: UUID) -> Sequence[AgentRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents "
                "WHERE tenant_id = %(tenant_id)s AND is_system IS FALSE AND NOT (status = ANY(%(exclude_statuses)s))",
                {"tenant_id": tenant_id, "exclude_statuses": ["stopped", "error"]},
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def list_id_name_avatar_active_nonsystem(self, tenant_id: UUID) -> Sequence[AgentNameAvatarProjection]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id, name, avatar_url FROM agents "
                "WHERE tenant_id = %(tenant_id)s AND is_system IS FALSE "
                "AND NOT (status = ANY(%(exclude_statuses)s))",
                {"tenant_id": tenant_id, "exclude_statuses": ["stopped", "error"]},
            )
            return [
                AgentNameAvatarProjection(
                    id=uuid_from_row(row["id"]),
                    name=str_from_row(row["name"]),
                    avatar_url=str_from_row_opt(row.get("avatar_url")),
                )
                for row in rows
            ]

    async def list_by_names_for_tenant(
        self,
        tenant_id: UUID,
        names: Sequence[str],
        *,
        agent_type: AgentType | None = None,
        exclude_stopped: bool = True,
    ) -> Sequence[AgentRecord]:
        if not names:
            empty: list[AgentRecord] = []
            return empty
        params: dict[str, object] = {"tenant_id": tenant_id, "names": list(names)}
        clauses = ["tenant_id = %(tenant_id)s", "name = ANY(%(names)s)"]
        if agent_type is not None:
            clauses.append("agent_type = %(agent_type)s")
            params["agent_type"] = agent_type.value
        if exclude_stopped:
            clauses.append("status <> 'stopped'")
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents "
                f"WHERE {' AND '.join(clauses)} ORDER BY created_at ASC NULLS LAST",
                params,
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def list_exact_name_matches(
        self, tenant_id: UUID, name: str, *, exclude_id: UUID, limit: int
    ) -> Sequence[AgentRecord]:
        """At most ``limit`` agents of the tenant named exactly ``name`` other than ``exclude_id``, oldest first.

        Whoever needs one agent by name reads two: a second row already proves the name is shared.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents WHERE tenant_id = %(tenant_id)s AND name = %(name)s "
                "AND id <> %(exclude_id)s ORDER BY created_at ASC NULLS LAST, id ASC LIMIT %(limit)s",
                {"tenant_id": tenant_id, "name": name, "exclude_id": exclude_id, "limit": limit},
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def list_by_status(self, status: AgentStatus) -> Sequence[AgentRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents WHERE status = %(status)s",
                {"status": status.value},
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def list_by_statuses(
        self, statuses: Sequence[AgentStatus], *, exclude_id: UUID | None = None
    ) -> Sequence[AgentRecord]:
        params: dict[str, object] = {"statuses": [status.value for status in statuses]}
        exclude_sql = ""
        if exclude_id is not None:
            exclude_sql = " AND id <> %(exclude_id)s"
            params["exclude_id"] = exclude_id
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agents WHERE status = ANY(%(statuses)s){exclude_sql} ORDER BY name",
                params,
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def raise_heartbeat_floor(self, tenant_id: UUID, floor: int) -> int:
        """Raise heartbeat intervals below floor; return number of agents adjusted."""
        async with self.session() as db:
            rows = await db.fetchall(
                "UPDATE agents SET heartbeat_interval_minutes = %(floor)s, updated_at = NOW() "
                "WHERE tenant_id = %(tenant_id)s AND heartbeat_interval_minutes < %(floor)s "
                "RETURNING id",
                {"tenant_id": tenant_id, "floor": floor},
            )
            return len(rows)

    async def consume_llm_call(self, agent_id: UUID) -> AgentRecord | None:
        reset_due = (
            "llm_calls_reset_at IS NULL OR "
            "(llm_calls_reset_at AT TIME ZONE 'UTC')::date < (NOW() AT TIME ZONE 'UTC')::date"
        )
        daily_count = f"CASE WHEN {reset_due} THEN 0 ELSE COALESCE(llm_calls_today, 0) END"
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE agents SET "
                f"llm_calls_today = ({daily_count}) + 1, "
                f"llm_calls_reset_at = CASE WHEN {reset_due} THEN NOW() ELSE llm_calls_reset_at END, "
                "updated_at = NOW() "
                f"WHERE id = %(id)s AND (max_llm_calls_per_day = 0 OR ({daily_count}) < max_llm_calls_per_day) "
                f"RETURNING {self._select_list()}",
                {"id": agent_id},
            )
            agent = AgentRecord.from_row(row) if row is not None else None
            if agent is not None:
                memo_set("agent", agent.id, agent)
            return agent

    async def increment_token_usage(
        self,
        agent_id: UUID,
        *,
        total_tokens: int,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
    ) -> AgentRecord | None:
        """Atomically add token counters; return the refreshed agent row."""
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE agents SET "
                "tokens_used_today = COALESCE(tokens_used_today, 0) + %(total)s, "
                "tokens_used_month = COALESCE(tokens_used_month, 0) + %(total)s, "
                "tokens_used_total = COALESCE(tokens_used_total, 0) + %(total)s, "
                "cache_read_tokens_today = COALESCE(cache_read_tokens_today, 0) + %(cache_read)s, "
                "cache_read_tokens_month = COALESCE(cache_read_tokens_month, 0) + %(cache_read)s, "
                "cache_read_tokens_total = COALESCE(cache_read_tokens_total, 0) + %(cache_read)s, "
                "cache_creation_tokens_today = COALESCE(cache_creation_tokens_today, 0) + %(cache_creation)s, "
                "cache_creation_tokens_month = COALESCE(cache_creation_tokens_month, 0) + %(cache_creation)s, "
                "cache_creation_tokens_total = COALESCE(cache_creation_tokens_total, 0) + %(cache_creation)s, "
                "updated_at = NOW() "
                f"WHERE id = %(id)s RETURNING {self._select_list()}",
                {
                    "id": agent_id,
                    "total": total_tokens,
                    "cache_read": cache_read_tokens,
                    "cache_creation": cache_creation_tokens,
                },
            )
            agent = AgentRecord.from_row(row) if row is not None else None
            if agent is not None:
                memo_set("agent", agent.id, agent)
            return agent

    async def count_for_tenant(self, tenant_id: UUID, *, status: AgentStatus | None = None) -> int:
        params: dict[str, object] = {"tenant_id": tenant_id}
        status_sql = ""
        if status is not None:
            status_sql = " AND status = %(status)s"
            params["status"] = status.value
        async with self.session() as db:
            value = await db.fetchval(
                f"SELECT COUNT(*) FROM agents WHERE tenant_id = %(tenant_id)s{status_sql}",
                params,
            )
            return int_from_row(value)

    async def sum_tokens_for_tenant(self, tenant_id: UUID) -> tuple[int, int]:
        async with self.session() as db:
            row = await db.fetchone(
                "SELECT COALESCE(SUM(tokens_used_total), 0) AS total, "
                "COALESCE(SUM(cache_read_tokens_total), 0) AS cache_read "
                "FROM agents WHERE tenant_id = %(tenant_id)s",
                {"tenant_id": tenant_id},
            )
            if row is None:
                return 0, 0
            return int_from_row(row.get("total")), int_from_row(row.get("cache_read"))

    async def pause_running_for_tenant(self, tenant_id: UUID) -> int:
        async with self.session() as db:
            rows = await db.fetchall(
                "UPDATE agents SET status = 'stopped', heartbeat_enabled = FALSE, updated_at = NOW() "
                "WHERE tenant_id = %(tenant_id)s AND status = 'running' RETURNING id",
                {"tenant_id": tenant_id},
            )
            await db.execute(
                "UPDATE agent_start_operations o SET state='cancelled',updated_at=now() FROM agents a "
                "WHERE o.agent_id=a.id AND a.tenant_id=%(tenant_id)s AND o.state='pending'",
                {"tenant_id": tenant_id},
            )
        for row in rows:
            memo_drop("agent", uuid_from_row(row["id"]))
        return len(rows)

    async def disable_for_tenant(self, tenant_id: UUID) -> int:
        """Stop every agent in the tenant (``paused`` is not a valid agent_status)."""
        async with self.session() as db:
            from app.dao.whatsapp_personal_dao import revoke
            from app.dao.zalo_personal_dao import revoke as revoke_zalo

            personal_agents = await db.fetchall(
                "SELECT id FROM agents WHERE tenant_id=%(tenant)s ORDER BY id FOR UPDATE", {"tenant": tenant_id}
            )
            for personal_agent in personal_agents:
                await revoke(uuid_from_row(personal_agent["id"]), purge=True)
                await revoke_zalo(uuid_from_row(personal_agent["id"]), purge=True)
            rows = await db.fetchall(
                "UPDATE agents SET status = 'stopped', heartbeat_enabled = FALSE, updated_at = NOW() "
                "WHERE tenant_id = %(tenant_id)s RETURNING id",
                {"tenant_id": tenant_id},
            )
            await db.execute(
                "UPDATE agent_start_operations o SET state='cancelled',updated_at=now() FROM agents a "
                "WHERE o.agent_id=a.id AND a.tenant_id=%(tenant_id)s AND o.state='pending'",
                {"tenant_id": tenant_id},
            )
        for row in rows:
            memo_drop("agent", uuid_from_row(row["id"]))
        return len(rows)

    async def disable_for_creator(self, creator_id: UUID, *, tenant_id: UUID | None = None) -> Sequence[AgentRecord]:
        """Stop agents created by this user (optionally limited to one tenant)."""
        clauses = ["creator_id = %(creator_id)s"]
        params: dict[str, object] = {"creator_id": creator_id}
        if tenant_id is not None:
            clauses.append("tenant_id = %(tenant_id)s")
            params["tenant_id"] = tenant_id
        async with self.session() as db:
            from app.dao.whatsapp_personal_dao import revoke
            from app.dao.zalo_personal_dao import revoke as revoke_zalo

            personal_agents = await db.fetchall(
                "SELECT id FROM agents WHERE " + " AND ".join(clauses) + " ORDER BY id FOR UPDATE", params
            )
            for personal_agent in personal_agents:
                await revoke(uuid_from_row(personal_agent["id"]), purge=True)
                await revoke_zalo(uuid_from_row(personal_agent["id"]), purge=True)
            rows = await db.fetchall(
                "UPDATE agents SET status = 'stopped', heartbeat_enabled = FALSE, updated_at = NOW() "
                "WHERE " + " AND ".join(clauses) + f" RETURNING {self._select_list()}",
                params,
            )
            await db.execute(
                "UPDATE agent_start_operations SET state='cancelled',updated_at=now() WHERE state='pending' "
                "AND agent_id IN (SELECT id FROM agents WHERE " + " AND ".join(clauses) + ")",
                params,
            )
        agents = [AgentRecord.from_row(row) for row in rows]
        for agent in agents:
            memo_drop("agent", agent.id)
        return agents

    async def token_usage_for_tenant(self, tenant_id: UUID) -> dict[str, int]:
        async with self.session() as db:
            row = await db.fetchone(
                "SELECT "
                "COALESCE(SUM(tokens_used_today), 0) AS tokens_today, "
                "COALESCE(SUM(tokens_used_month), 0) AS tokens_month, "
                "COALESCE(SUM(tokens_used_total), 0) AS tokens_total, "
                "COALESCE(SUM(cache_read_tokens_today), 0) AS cache_today, "
                "COALESCE(SUM(cache_read_tokens_month), 0) AS cache_month, "
                "COALESCE(SUM(cache_read_tokens_total), 0) AS cache_total, "
                "COALESCE(SUM(cache_creation_tokens_today), 0) AS cache_creation_today, "
                "COALESCE(SUM(cache_creation_tokens_month), 0) AS cache_creation_month, "
                "COALESCE(SUM(cache_creation_tokens_total), 0) AS cache_creation_total "
                "FROM agents WHERE tenant_id = %(tenant_id)s",
                {"tenant_id": tenant_id},
            )
            if row is None:
                return {
                    "tokens_today": 0,
                    "tokens_month": 0,
                    "tokens_total": 0,
                    "cache_today": 0,
                    "cache_month": 0,
                    "cache_total": 0,
                    "cache_creation_today": 0,
                    "cache_creation_month": 0,
                    "cache_creation_total": 0,
                }
            return {str(k): int_from_row(row.get(k)) for k in row}

    async def sum_tokens_created_before(self, before: datetime) -> tuple[int, int]:
        async with self.session() as db:
            row = await db.fetchone(
                "SELECT COALESCE(SUM(tokens_used_total), 0) AS total, "
                "COALESCE(SUM(cache_read_tokens_total), 0) AS cache_read "
                "FROM agents WHERE created_at < %(before)s",
                {"before": before},
            )
            if row is None:
                return 0, 0
            return int_from_row(row.get("total")), int_from_row(row.get("cache_read"))

    async def top_token_companies(self, *, limit: int = 20) -> Sequence[dict[str, object]]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT t.name, "
                "COALESCE(SUM(a.tokens_used_total), 0) AS total, "
                "COALESCE(SUM(a.cache_read_tokens_total), 0) AS cache_read "
                "FROM tenants t JOIN agents a ON a.tenant_id = t.id "
                "GROUP BY t.id, t.name "
                "ORDER BY SUM(a.tokens_used_total) DESC NULLS LAST "
                "LIMIT %(limit)s",
                {"limit": limit},
            )
            return [
                {
                    "name": row["name"],
                    "total": int_from_row(row.get("total")),
                    "cache_read": int_from_row(row.get("cache_read")),
                }
                for row in rows
            ]

    async def top_token_agents(self, *, limit: int = 20) -> Sequence[dict[str, object]]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT a.name, t.name AS tenant_name, a.tokens_used_total, a.cache_read_tokens_total "
                "FROM agents a JOIN tenants t ON t.id = a.tenant_id "
                "ORDER BY a.tokens_used_total DESC NULLS LAST LIMIT %(limit)s",
                {"limit": limit},
            )
            return [
                {
                    "name": row["name"],
                    "company": row["tenant_name"],
                    "tokens": int_from_row(row.get("tokens_used_total")),
                    "cache_read_tokens": int_from_row(row.get("cache_read_tokens_total")),
                }
                for row in rows
            ]

    async def delete_with_related(self, agent_id: UUID) -> None:
        """Delete an agent and all known FK-dependent rows in one connection."""
        params = {"aid": agent_id}
        async with self.session() as db:
            from app.dao.whatsapp_personal_dao import revoke
            from app.dao.zalo_personal_dao import revoke as revoke_zalo

            await revoke(agent_id, purge=True)
            await revoke_zalo(agent_id, purge=True)
            async with long_running_statement(db):
                await execute_cleanup(db, AGENT_DELETE_CLEANUP_SQL, params)
                await db.execute("DELETE FROM agents WHERE id = %(aid)s", params)
            memo_drop("agent", agent_id)
            await drop_agent_acl_version(agent_id)

    async def names_referencing_model(self, model_id: UUID) -> list[str]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT name FROM agents "
                "WHERE primary_model_id = %(model_id)s OR fallback_model_id = %(model_id)s "
                "ORDER BY name",
                {"model_id": model_id},
            )
            return [str_from_row(row.get("name")) for row in rows if row.get("name")]

    async def nullify_model_references(self, model_id: UUID) -> None:
        async with self.session() as db:
            await db.execute(
                "UPDATE agents SET primary_model_id = NULL WHERE primary_model_id = %(model_id)s",
                {"model_id": model_id},
            )
            await db.execute(
                "UPDATE agents SET fallback_model_id = NULL WHERE fallback_model_id = %(model_id)s",
                {"model_id": model_id},
            )

    async def assign_primary_where_null(self, *, tenant_id: UUID, model_id: UUID) -> int:
        """Give the company model to agents that still have no primary."""
        async with self.session() as db:
            rows = await db.fetchall(
                "WITH unassigned AS (SELECT id FROM agents "
                "WHERE tenant_id = %(tenant_id)s AND primary_model_id IS NULL ORDER BY id FOR NO KEY UPDATE) "
                "UPDATE agents a SET primary_model_id = %(model_id)s FROM unassigned "
                "WHERE a.id = unassigned.id RETURNING a.id",
                {"tenant_id": tenant_id, "model_id": model_id},
            )
            return len(rows)

    async def mirror_company_models(
        self, *, tenant_id: UUID, primary_model_id: UUID | None, fallback_model_id: UUID | None
    ) -> int:
        """Write both company slots onto every agent of the company whose slots differ; return how many changed.

        Rows are locked in id order with FOR NO KEY UPDATE, which does not conflict with the FOR KEY SHARE that
        gateway message inserts take on an agent through their foreign keys.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                "WITH drifted AS (SELECT id FROM agents WHERE tenant_id = %(tenant_id)s "
                "AND (primary_model_id IS DISTINCT FROM %(primary)s OR fallback_model_id IS DISTINCT FROM %(fallback)s) "
                "ORDER BY id FOR NO KEY UPDATE) "
                "UPDATE agents a SET primary_model_id = %(primary)s, fallback_model_id = %(fallback)s "
                "FROM drifted WHERE a.id = drifted.id RETURNING a.id",
                {"tenant_id": tenant_id, "primary": primary_model_id, "fallback": fallback_model_id},
            )
            return len(rows)

    async def names_for_ids(self, agent_ids: Sequence[UUID]) -> dict[UUID, str]:
        if not agent_ids:
            return {}
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id, name FROM agents WHERE id = ANY(%(ids)s)",
                {"ids": list(agent_ids)},
            )
            return {uuid_from_row(row["id"]): str_from_row(row.get("name")) for row in rows}


@final
class AgentPermissionDAO(BaseDAO[AgentPermissionRecord]):
    """DAO for AgentPermission records."""

    table: ClassVar[str] = "agent_permissions"
    columns: ClassVar[tuple[str, ...]] = _PERM_COLUMNS
    record_factory = staticmethod(AgentPermissionRecord.from_row)

    @override
    async def create(self, *, obj_in: Mapping[str, object]) -> AgentPermissionRecord:
        from app.core.acl_locks import agent_acl_mutation

        async with agent_acl_mutation(uuid_from_row(obj_in["agent_id"])):
            created = await super().create(obj_in=obj_in)
            await bump_agent_acl_version(created.agent_id)
            return created

    @override
    async def update(self, *, db_obj: AgentPermissionRecord, obj_in: Mapping[str, object]) -> AgentPermissionRecord:
        from app.core.acl_locks import agent_acl_mutation

        async with agent_acl_mutation(db_obj.agent_id):
            updated = await super().update(db_obj=db_obj, obj_in=obj_in)
            await bump_agent_acl_version(updated.agent_id)
            return updated

    @override
    async def delete(self, *, record_id: UUID) -> AgentPermissionRecord | None:
        from app.core.acl_locks import agent_acl_mutation
        from app.db.session import optional_connection_ctx

        async with optional_connection_ctx():
            permission = await self.get(record_id)
            if permission is None:
                return None
            async with agent_acl_mutation(permission.agent_id):
                deleted = await super().delete(record_id=record_id)
                if deleted is not None:
                    await bump_agent_acl_version(deleted.agent_id)
                return deleted

    async def list_for_agent(self, agent_id: UUID) -> Sequence[AgentPermissionRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agent_permissions WHERE agent_id = %(agent_id)s",
                {"agent_id": agent_id},
            )
            return [AgentPermissionRecord.from_row(row) for row in rows]

    async def list_decision_rows(
        self, agent_ids: Sequence[UUID], user_id: UUID
    ) -> dict[UUID, list[AgentPermissionRecord]]:
        """Company rows and the viewer's own user rows, grouped by agent (all a decision reads)."""
        return await self.list_decision_rows_for_users(agent_ids, [user_id])

    async def list_decision_rows_for_users(
        self, agent_ids: Sequence[UUID], user_ids: Sequence[UUID]
    ) -> dict[UUID, list[AgentPermissionRecord]]:
        """Company rows and the given users' own user rows, grouped by agent.

        A superset of what each (user, agent) decision reads; `_access_from_permissions` keeps only that user's rows.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agent_permissions WHERE agent_id = ANY(%(ids)s) "
                "AND (scope_type = 'company' OR (scope_type = 'user' AND scope_id = ANY(%(user_ids)s)))",
                {"ids": list(agent_ids), "user_ids": list(user_ids)},
            )
        grouped: dict[UUID, list[AgentPermissionRecord]] = {}
        for record in map(AgentPermissionRecord.from_row, rows):
            grouped.setdefault(record.agent_id, []).append(record)
        return grouped

    async def list_user_scope_ids(self, agent_id: UUID) -> Sequence[UUID]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT scope_id FROM agent_permissions "
                "WHERE agent_id = %(agent_id)s AND scope_type = 'user' AND scope_id IS NOT NULL",
                {"agent_id": agent_id},
            )
            return [uuid_from_row(row["scope_id"]) for row in rows if row.get("scope_id") is not None]

    async def delete_for_agent(self, agent_id: UUID) -> None:
        from app.core.acl_locks import agent_acl_mutation

        async with agent_acl_mutation(agent_id):
            async with self.session() as db:
                await db.execute(
                    "DELETE FROM agent_permissions WHERE agent_id = %(agent_id)s",
                    {"agent_id": agent_id},
                )
            await bump_agent_acl_version(agent_id)


agent_dao = AgentDAO()
agent_permission_dao = AgentPermissionDAO()
