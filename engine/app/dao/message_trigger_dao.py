"""Durable bookkeeping of ``on_message`` triggers: what a completed scan saw, and the hourly limit on new executions.

A scan takes a PostgreSQL snapshot before its first read. When it finds nothing (or the match is queued) the snapshot
and the scopes it depended on are stored on the trigger row. Every write that could change the answer leaves a row in
``trigger_scan_changes`` in its own transaction (triggers in ``schema_baseline.sql``); a row whose transaction the
stored snapshot cannot see committed after the scan began, whatever ``created_at`` the message carries. The due page
skips a trigger until such a row exists, so an idle trigger costs an index probe per tick, not a search of the
history, and an observation never expires with time. Editing a trigger forgets its observation and moves
``scan_version``, which the store compares, so an observation made from an older row is never recorded.

``prune_changes`` keeps the journal short without forgetting a change: the rows of transactions that had finished when
its statement began are removed and, in that statement, the newest one of each scope is kept in
``trigger_scan_floors``, which an observation whose snapshot may not have seen it counts as a change. A transaction that
stays open holds the cleanup back, so its row and everything newer stay in the journal until it ends.
"""

from __future__ import annotations

from uuid import UUID

from app.core.json_types import int_from_row
from app.db.connection import DbConnection
from app.db.session import connection_ctx
from app.records.trigger import FireLimit, MessageScan

PRUNE_BATCH = 5000
PRUNE_BATCHES = 10

ELIGIBLE_SQL = (
    "(t.scan_snapshot IS NULL OR t.expires_at <= %(now)s "
    "OR pg_snapshot_xmax(t.scan_snapshot) > pg_snapshot_xmax(pg_current_snapshot()) "
    "OR EXISTS (SELECT 1 FROM trigger_scan_floors f WHERE f.scope = ANY(t.scan_scopes) "
    "AND f.txid >= pg_snapshot_xmin(t.scan_snapshot)) "
    "OR EXISTS (SELECT 1 FROM trigger_scan_changes c WHERE c.scope = ANY(t.scan_scopes) "
    "AND c.txid >= pg_snapshot_xmin(t.scan_snapshot) AND NOT pg_visible_in_snapshot(c.txid, t.scan_snapshot)))"
)
"""Expiry must still reach the daemon to disable the trigger and settle pending work. Otherwise read a due trigger
when it has no observation, its snapshot is from a later transaction than this cluster has reached (a restore),
a change its snapshot could not see is in the journal, or a floor may be one it could not see."""

_RECORD_SQL = """
    UPDATE agent_triggers t
    SET scan_snapshot = %(snapshot)s::pg_snapshot,
        scan_scopes = ARRAY[t.agent_id, trigger_scan_tenant_scope(a.tenant_id)]
            || CASE WHEN %(inbox)s THEN ARRAY[trigger_scan_inbox_scope(t.agent_id)] ELSE ARRAY[]::uuid[] END
            || %(watched)s::uuid[]
    FROM agents a
    WHERE t.id = %(trigger_id)s AND a.id = t.agent_id AND t.scan_version = %(version)s
      AND t.is_enabled IS TRUE AND t.type = 'on_message'
    RETURNING t.id
"""

_FOLD_SQL = """
    WITH horizon AS (
        SELECT pg_snapshot_xmin(pg_current_snapshot()) AS xid
    ), doomed AS MATERIALIZED (
        SELECT c.scope, c.txid FROM trigger_scan_changes c, horizon h
        WHERE c.txid < h.xid
        ORDER BY c.txid
        LIMIT %(limit)s
        FOR UPDATE OF c SKIP LOCKED
    ), removed AS (
        DELETE FROM trigger_scan_changes c USING doomed d
        WHERE c.scope = d.scope AND c.txid = d.txid
        RETURNING c.scope, c.txid
    ), newest AS (
        SELECT DISTINCT ON (scope) scope, txid FROM removed ORDER BY scope, txid DESC
    ), folded AS (
        INSERT INTO trigger_scan_floors AS f (scope, txid)
        SELECT scope, txid FROM newest ORDER BY scope
        ON CONFLICT (scope) DO UPDATE SET txid = GREATEST(f.txid, EXCLUDED.txid)
        RETURNING f.scope
    )
    SELECT count(*) FROM removed
"""


class FireLimitExceededError(Exception):
    """The new execution would be one more than the agent may queue within the window."""


async def take_snapshot() -> str:
    """The snapshot of the statement that reads it: whatever committed before it is visible to every later read."""
    async with connection_ctx() as db:
        return str(await db.fetchval("SELECT pg_current_snapshot()::text"))


async def record_scan(db: DbConnection, trigger_id: UUID, scan: MessageScan) -> bool:
    """Store the scan on the trigger row if the row is still the one the scan began from; whether it was stored."""
    row = await db.fetchone(
        _RECORD_SQL,
        {
            "trigger_id": trigger_id,
            "version": scan.version,
            "snapshot": scan.snapshot,
            "inbox": scan.inbox,
            "watched": list(scan.watched),
        },
    )
    return row is not None


async def record_miss(trigger_id: UUID, scan: MessageScan) -> bool:
    async with connection_ctx() as db:
        return await record_scan(db, trigger_id, scan)


async def hold_fire_slot(db: DbConnection, agent_id: UUID, source: str) -> None:
    """Queue behind every other enqueue of this agent's ``source`` executions until this transaction ends."""
    await db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%(key)s, 0))", {"key": f"trigger_fires:{source}:{agent_id}"}
    )


async def enforce_fire_limit(db: DbConnection, agent_id: UUID, source: str, limit: FireLimit) -> None:
    """Refuse the execution just inserted when it is more than the agent may queue; the caller holds the slot."""
    fires = int_from_row(
        await db.fetchval(
            "SELECT count(*) FROM trigger_executions WHERE agent_id = %(agent)s AND source = %(source)s "
            "AND created_at > now() - make_interval(secs => %(window)s)",
            {"agent": agent_id, "source": source, "window": limit.window_seconds},
        )
    )
    if fires > limit.max_fires:
        raise FireLimitExceededError


async def prune_changes() -> int:
    """Fold the journal rows of finished transactions into the floors in bounded batches; the number of rows removed."""
    removed = 0
    for _ in range(PRUNE_BATCHES):
        async with connection_ctx() as db:
            batch = int_from_row(await db.fetchval(_FOLD_SQL, {"limit": PRUNE_BATCH}))
        removed += batch
        if batch < PRUNE_BATCH:
            break
    return removed
