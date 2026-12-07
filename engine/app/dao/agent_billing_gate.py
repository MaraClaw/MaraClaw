"""Workload-only admission. A fresh statement after the tenant lock sees the winning billing writer."""

from uuid import UUID

from fastapi import HTTPException

from app.core.acl_locks import lock_tenants
from app.core.json_types import uuid_from_row
from app.db.connection import DbConnection


# SQL fragments interpolate only static agent aliases, never values supplied by a caller.
def billable_work_sql(alias: str) -> str:
    return (
        f"NOT EXISTS (SELECT FROM organization_billing_blocks b WHERE b.tenant_id={alias}.tenant_id) "
        f"AND NOT EXISTS (SELECT FROM agent_billing_suspensions s WHERE s.agent_id={alias}.id)"
    )


async def lock_work_tenant(db: DbConnection, agent_id: UUID, *, shared: bool = True) -> UUID | None:
    value = await db.fetchval("SELECT tenant_id FROM agents WHERE id=%(id)s", {"id": agent_id})
    tenant_id = uuid_from_row(value) if value is not None else None
    await lock_tenants(db, (tenant_id,), shared=shared)
    return tenant_id


def claim_candidate_sql(agent_id_sql: str) -> str:
    """Take the tenant lock before a queue row. Mutation must recheck in a fresh statement."""
    return (
        f"EXISTS (SELECT FROM agents a WHERE a.id={agent_id_sql} AND {billable_work_sql('a')} "
        "AND (a.tenant_id IS NULL OR EXISTS (SELECT FROM tenants bt WHERE bt.id=a.tenant_id FOR SHARE SKIP LOCKED)))"
    )


def agent_work_sql(agent_id_sql: str) -> str:
    return f"EXISTS (SELECT FROM agents a WHERE a.id={agent_id_sql} AND {billable_work_sql('a')})"


async def work_allowed(db: DbConnection, agent_id: UUID, tenant_id: UUID | None) -> bool:
    return (
        await db.fetchval(
            f"SELECT {billable_work_sql('a')} FROM agents a WHERE a.id=%(id)s "
            "AND a.tenant_id IS NOT DISTINCT FROM %(tenant)s::uuid",
            {"id": agent_id, "tenant": tenant_id},
        )
        is True
    )


async def require_unblocked_tenant(db: DbConnection, tenant_id: UUID | None) -> None:
    if tenant_id is not None and await db.fetchval(
        "SELECT 1 FROM organization_billing_blocks WHERE tenant_id=%(t)s", {"t": tenant_id}
    ):
        raise billing_refusal()


def billing_refusal() -> HTTPException:
    return HTTPException(403, {"code": "agent_work_blocked", "blocking_codes": ["billing_suspended"]})
