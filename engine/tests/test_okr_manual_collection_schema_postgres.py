"""The schema of a manual OKR collection on disposable PostgreSQL: a second bootstrap keeps outstanding work, and the
constraints keep enforcing who owns what."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from tests.okr_collection_postgres_fixtures import schema_db

from app.db.connection import DbConnection
from app.db.errors import CheckViolationError, ForeignKeyViolationError, UniqueViolationError
from app.scripts import bootstrap_db
from test_openclaw_update_postgres import agent as insert_agent, member, tenant as insert_tenant

__all__ = ["schema_db"]

DAY = date(2026, 12, 14)


async def _insert_collection(
    db: DbConnection,
    tenant_id: UUID,
    agent_id: UUID,
    key: str,
    *,
    lease_token: str | None = None,
    lease_expires_at: datetime | None = None,
) -> UUID:
    operation = uuid4()
    await db.execute(
        "INSERT INTO okr_manual_collections "
        "(id, tenant_id, idempotency_key, okr_agent_id, report_date, lease_token, lease_expires_at) "
        "VALUES (%(id)s, %(tenant)s, %(key)s, %(agent)s, %(day)s, %(token)s, %(expires)s)",
        {
            "id": operation,
            "tenant": tenant_id,
            "key": key,
            "agent": agent_id,
            "day": DAY,
            "token": lease_token,
            "expires": lease_expires_at,
        },
    )
    return operation


async def _insert_delivery(
    db: DbConnection,
    operation: UUID,
    *,
    position: int = 1,
    target_kind: str = "member",
    target_id: UUID | None = None,
    status: str = "pending",
    attempts: int = 0,
    claim_token: str | None = None,
) -> None:
    await db.execute(
        "INSERT INTO okr_manual_collection_deliveries "
        "(id, collection_id, target_kind, target_id, position, status, attempts, claim_token) "
        "VALUES (gen_random_uuid(), %(collection)s, %(kind)s, %(target)s, %(position)s, %(status)s, %(attempts)s, %(token)s)",
        {
            "collection": operation,
            "kind": target_kind,
            "target": target_id or uuid4(),
            "position": position,
            "status": status,
            "attempts": attempts,
            "token": claim_token,
        },
    )


async def test_two_bootstraps_keep_outstanding_manual_work_and_the_schema_keeps_its_rules(
    schema_db: DbConnection,
) -> None:
    # Given a bootstrapped schema holding a collection owned by a live lease, with a waiting, an open and a sent target
    await bootstrap_db.main()
    tenant_id = await insert_tenant(schema_db)
    agent_id = await insert_agent(schema_db, tenant_id, await member(schema_db, tenant_id))
    live = datetime.now(UTC) + timedelta(minutes=2)
    operation = await _insert_collection(
        schema_db, tenant_id, agent_id, "op-1", lease_token="owner", lease_expires_at=live
    )
    await _insert_delivery(schema_db, operation, position=1)
    await _insert_delivery(schema_db, operation, position=2, status="sending", attempts=1, claim_token="owner")
    await _insert_delivery(schema_db, operation, position=3, status="sent", attempts=1, claim_token="owner")
    rows = (
        "SELECT 'c' AS kind, id, xmin::text AS version FROM okr_manual_collections "
        "UNION ALL SELECT 'd', id, xmin::text FROM okr_manual_collection_deliveries ORDER BY 1, 2"
    )
    before = await schema_db.fetchall(rows)
    # When the baseline runs again, Then the outstanding work was not rewritten
    await bootstrap_db.main()
    assert await schema_db.fetchall(rows) == before
    # And the schema still enforces who owns what: one operation per company and key, a lease that is a pair, one row
    # per typed target and place, a claim only for a send that began, known kinds and states, and a real collection
    with pytest.raises(UniqueViolationError):
        _ = await _insert_collection(schema_db, tenant_id, agent_id, "op-1")
    for key in ("", "   "):
        with pytest.raises(CheckViolationError):
            _ = await _insert_collection(schema_db, tenant_id, agent_id, key)
    with pytest.raises(CheckViolationError):
        _ = await _insert_collection(schema_db, tenant_id, agent_id, "half-a-lease", lease_token="owner")
    target = uuid4()
    await _insert_delivery(schema_db, operation, position=4, target_id=target)
    with pytest.raises(UniqueViolationError):
        await _insert_delivery(schema_db, operation, position=5, target_id=target)
    with pytest.raises(UniqueViolationError):
        await _insert_delivery(schema_db, operation, position=4)
    broken = (
        _insert_delivery(schema_db, operation, position=9, target_kind="team"),
        _insert_delivery(schema_db, operation, position=9, status="done"),
        _insert_delivery(schema_db, operation, position=9, claim_token="owner"),
        _insert_delivery(schema_db, operation, position=9, attempts=1),
    )
    for insert in broken:
        with pytest.raises(CheckViolationError):
            await insert
    with pytest.raises(ForeignKeyViolationError):
        await _insert_delivery(schema_db, uuid4())
    # And deleting the OKR agent takes its operations and their targets with it
    await schema_db.execute("DELETE FROM agents WHERE id = %(id)s", {"id": agent_id})
    assert await schema_db.fetchval("SELECT count(*) FROM okr_manual_collections") == 0
    assert await schema_db.fetchval("SELECT count(*) FROM okr_manual_collection_deliveries") == 0
