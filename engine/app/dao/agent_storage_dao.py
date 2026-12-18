from collections.abc import Mapping, Sequence
from uuid import UUID

from app.core.json_types import int_from_row, json_as_bool, str_from_row, uuid_from_row, uuid_from_row_opt
from app.db.connection import DbConnection
from app.records.agent_storage import StorageBreakdownRecord, StorageObjectRecord, StorageUsageRecord


class AgentStorageDAO:
    """Managed S3 accounting rows. Every method runs on the caller's connection: the ledger commits on a durable
    connection of its own, while the company-transfer preflight joins the transfer transaction on purpose."""

    async def agent_tenant(self, db: DbConnection, agent_id: UUID) -> UUID | None:
        """The agent's current organization; ``None`` when the agent row is gone or unowned."""
        return uuid_from_row_opt(
            await db.fetchval("SELECT tenant_id FROM agents WHERE id = %(agent)s", {"agent": agent_id})
        )

    async def lock_usage(self, db: DbConnection, agent_id: UUID) -> int:
        """Serialize on the agent's usage row (creating it first), advance its change stamp, return its charged bytes.

        Every managed storage transaction starts here, so the stamp moves in the same transaction as each mutation,
        one that changes no byte count and a reservation that never settles included (``listing_stamp``).
        """
        await db.execute(
            "INSERT INTO agent_storage_usage (agent_id) VALUES (%(agent)s) ON CONFLICT (agent_id) DO NOTHING",
            {"agent": agent_id},
        )
        return int_from_row(
            await db.fetchval(
                "UPDATE agent_storage_usage SET change_stamp = change_stamp + 1 WHERE agent_id = %(agent)s "
                "RETURNING charged_bytes",
                {"agent": agent_id},
            )
        )

    async def listing_stamp(self, db: DbConnection, agent_id: UUID) -> int | None:
        """The agent's change stamp (0 before its first managed write), or ``None`` while one of its managed operations
        is unresolved: that provider request may still land after any listing, so no listing can stand for a stamp."""
        row = await db.fetchone(
            "SELECT COALESCE((SELECT change_stamp FROM agent_storage_usage WHERE agent_id = %(agent)s), 0) AS stamp, "
            "EXISTS (SELECT 1 FROM agent_storage_objects WHERE agent_id = %(agent)s AND operation_id IS NOT NULL) "
            "AS pending",
            {"agent": agent_id},
        )
        values = row or {}
        return None if json_as_bool(values.get("pending")) else int_from_row(values.get("stamp"))

    async def adjust_usage(self, db: DbConnection, agent_id: UUID, delta: int) -> None:
        if delta:
            await db.execute(
                "UPDATE agent_storage_usage SET charged_bytes = charged_bytes + %(delta)s, updated_at = now() "
                "WHERE agent_id = %(agent)s",
                {"agent": agent_id, "delta": delta},
            )

    async def usage(self, db: DbConnection, agent_id: UUID) -> StorageUsageRecord:
        row = await db.fetchone(
            "SELECT COALESCE((SELECT charged_bytes FROM agent_storage_usage WHERE agent_id = %(agent)s), 0) AS charged, "
            "COALESCE((SELECT max(GREATEST(committed_bytes, reserved_bytes)) FROM agent_storage_objects "
            "WHERE agent_id = %(agent)s), 0) AS largest",
            {"agent": agent_id},
        )
        values = row or {}
        return StorageUsageRecord(agent_id, int_from_row(values.get("charged")), int_from_row(values.get("largest")))

    async def charged_for_agents(self, db: DbConnection, agent_ids: Sequence[UUID]) -> dict[UUID, int]:
        """Charged bytes of the agents that have a usage row (the others never wrote through managed storage)."""
        if not agent_ids:
            return {}
        rows = await db.fetchall(
            "SELECT agent_id, charged_bytes FROM agent_storage_usage WHERE agent_id = ANY(%(agents)s)",
            {"agents": list(agent_ids)},
        )
        return {uuid_from_row(row["agent_id"]): int_from_row(row["charged_bytes"]) for row in rows}

    async def breakdown_for_agents(
        self, db: DbConnection, agent_ids: Sequence[UUID]
    ) -> dict[UUID, StorageBreakdownRecord]:
        """What each agent's charge is made of, from one statement and so one snapshot of both tables.

        Every requested agent gets a record, all zeros when it never wrote through managed storage. Only a key with an
        operation counts as pending or unknown (``outcome_unknown`` splits the two, so they never overlap), each at
        ``GREATEST(committed_bytes, reserved_bytes)``. A write in flight is charged the larger of the bytes it
        replaces and the bytes it reserved. A delete in flight reserves nothing but keeps its committed bytes
        charged until the provider confirms it. A key with nothing committed and nothing reserved, such as one
        whose delete is in flight but which was never written, is charged zero bytes and still counts as a key.
        The read takes no lock and writes nothing, so a settlement in flight is seen whole or not at all.
        """
        if not agent_ids:
            return {}
        rows = await db.fetchall(
            "SELECT a.agent_id, COALESCE(u.charged_bytes, 0) AS charged_bytes, "
            "COALESCE(p.pending_keys, 0) AS pending_keys, COALESCE(p.pending_bytes, 0) AS pending_bytes, "
            "COALESCE(p.unknown_keys, 0) AS unknown_keys, COALESCE(p.unknown_bytes, 0) AS unknown_bytes "
            "FROM unnest(%(agents)s::uuid[]) AS a(agent_id) "
            "LEFT JOIN agent_storage_usage u ON u.agent_id = a.agent_id "
            "LEFT JOIN (SELECT agent_id, count(*) FILTER (WHERE NOT outcome_unknown) AS pending_keys, "
            "COALESCE(sum(GREATEST(committed_bytes, reserved_bytes)) FILTER (WHERE NOT outcome_unknown), 0)::bigint "
            "AS pending_bytes, count(*) FILTER (WHERE outcome_unknown) AS unknown_keys, "
            "COALESCE(sum(GREATEST(committed_bytes, reserved_bytes)) FILTER (WHERE outcome_unknown), 0)::bigint "
            "AS unknown_bytes FROM agent_storage_objects WHERE agent_id = ANY(%(agents)s) "
            "AND operation_id IS NOT NULL GROUP BY agent_id) p ON p.agent_id = a.agent_id",
            {"agents": list(agent_ids)},
        )
        return {record.agent_id: record for record in map(StorageBreakdownRecord.from_row, rows)}

    async def get_object(self, db: DbConnection, agent_id: UUID, object_key: str) -> StorageObjectRecord | None:
        row = await db.fetchone(
            "SELECT * FROM agent_storage_objects WHERE agent_id = %(agent)s AND object_key = %(key)s",
            {"agent": agent_id, "key": object_key},
        )
        return StorageObjectRecord.from_row(row) if row is not None else None

    async def get_objects(
        self, db: DbConnection, agent_id: UUID, object_keys: Sequence[str]
    ) -> dict[str, StorageObjectRecord]:
        rows = await db.fetchall(
            "SELECT * FROM agent_storage_objects WHERE agent_id = %(agent)s AND object_key = ANY(%(keys)s)",
            {"agent": agent_id, "keys": list(object_keys)},
        )
        return {record.object_key: record for record in map(StorageObjectRecord.from_row, rows)}

    async def upsert_objects(self, db: DbConnection, records: Sequence[StorageObjectRecord]) -> None:
        """``upsert_object`` for many rows in one statement; every record must name the same agent."""
        if not records:
            return
        await db.execute(
            "INSERT INTO agent_storage_objects (agent_id, object_key, committed_bytes, reserved_bytes, operation_id, "
            "operation_kind, outcome_unknown, expected_etag) SELECT %(agent)s, v.key, v.committed, v.reserved, %(op)s, "
            "%(kind)s, false, v.etag FROM unnest(%(keys)s::text[], %(committed)s::bigint[], %(reserved)s::bigint[], "
            "%(etags)s::text[]) AS v(key, committed, reserved, etag) ON CONFLICT (agent_id, object_key) DO UPDATE SET "
            "committed_bytes = EXCLUDED.committed_bytes, reserved_bytes = EXCLUDED.reserved_bytes, "
            "operation_id = EXCLUDED.operation_id, operation_kind = EXCLUDED.operation_kind, "
            "outcome_unknown = EXCLUDED.outcome_unknown, expected_etag = EXCLUDED.expected_etag, updated_at = now()",
            {
                "agent": records[0].agent_id,
                "op": records[0].operation_id,
                "kind": records[0].operation_kind.value if records[0].operation_kind is not None else None,
                "keys": [record.object_key for record in records],
                "committed": [record.committed_bytes for record in records],
                "reserved": [record.reserved_bytes for record in records],
                "etags": [record.expected_etag for record in records],
            },
        )

    async def settle_write_batch(
        self, db: DbConnection, agent_id: UUID, operation_id: UUID, landed: Mapping[str, int], rejected: Sequence[str]
    ) -> int:
        """Close the batch's pending write rows and return how much the usage total changes.

        A landed key commits its size and a rejected one returns to the bytes it had before; a row left at zero bytes is
        removed. Rows of the operation named in neither are left pending.
        """
        rows = await db.fetchall(
            "SELECT * FROM agent_storage_objects WHERE agent_id = %(agent)s AND operation_id = %(op)s "
            "AND object_key = ANY(%(keys)s)",
            {"agent": agent_id, "op": operation_id, "keys": [*landed, *rejected]},
        )
        final: dict[str, int] = {}
        delta = 0
        for record in map(StorageObjectRecord.from_row, rows):
            final[record.object_key] = landed.get(record.object_key, record.committed_bytes)
            delta += final[record.object_key] - record.charged_bytes
        await db.execute(
            "DELETE FROM agent_storage_objects WHERE agent_id = %(agent)s AND operation_id = %(op)s "
            "AND object_key = ANY(%(keys)s)",
            {"agent": agent_id, "op": operation_id, "keys": [key for key, size in final.items() if size == 0]},
        )
        kept = {key: size for key, size in final.items() if size > 0}
        await db.execute(
            "UPDATE agent_storage_objects AS o SET committed_bytes = v.size, reserved_bytes = 0, operation_id = NULL, "
            "operation_kind = NULL, outcome_unknown = false, expected_etag = NULL, updated_at = now() "
            "FROM unnest(%(keys)s::text[], %(sizes)s::bigint[]) AS v(key, size) "
            "WHERE o.agent_id = %(agent)s AND o.operation_id = %(op)s AND o.object_key = v.key",
            {"agent": agent_id, "op": operation_id, "keys": list(kept), "sizes": list(kept.values())},
        )
        return delta

    async def upsert_object(self, db: DbConnection, record: StorageObjectRecord) -> None:
        await db.execute(
            "INSERT INTO agent_storage_objects (agent_id, object_key, committed_bytes, reserved_bytes, operation_id, "
            "operation_kind, outcome_unknown, expected_etag) VALUES (%(agent)s, %(key)s, %(committed)s, %(reserved)s, "
            "%(op)s, %(kind)s, %(unknown)s, %(etag)s) ON CONFLICT (agent_id, object_key) DO UPDATE SET "
            "committed_bytes = EXCLUDED.committed_bytes, reserved_bytes = EXCLUDED.reserved_bytes, "
            "operation_id = EXCLUDED.operation_id, operation_kind = EXCLUDED.operation_kind, "
            "outcome_unknown = EXCLUDED.outcome_unknown, expected_etag = EXCLUDED.expected_etag, updated_at = now()",
            {
                "agent": record.agent_id,
                "key": record.object_key,
                "committed": record.committed_bytes,
                "reserved": record.reserved_bytes,
                "op": record.operation_id,
                "kind": record.operation_kind.value if record.operation_kind is not None else None,
                "unknown": record.outcome_unknown,
                "etag": record.expected_etag,
            },
        )

    async def drop_object(self, db: DbConnection, agent_id: UUID, object_key: str) -> None:
        await db.execute(
            "DELETE FROM agent_storage_objects WHERE agent_id = %(agent)s AND object_key = %(key)s",
            {"agent": agent_id, "key": object_key},
        )

    async def begin_delete_batch(
        self, db: DbConnection, agent_id: UUID, operation_id: UUID, object_keys: Sequence[str]
    ) -> tuple[dict[str, int], list[str]]:
        """Claim settled keys, including zero-byte tombstones for previously absent keys.

        Returns the claimed ``{key: committed_bytes}`` and the keys held back by an unresolved write.
        """
        await db.execute(
            "INSERT INTO agent_storage_objects (agent_id, object_key) "
            "SELECT %(agent)s, unnest(%(keys)s::text[]) ON CONFLICT DO NOTHING",
            {"agent": agent_id, "keys": list(object_keys)},
        )
        claimed = await db.fetchall(
            "UPDATE agent_storage_objects SET operation_id = %(op)s, operation_kind = 'delete', reserved_bytes = 0, "
            "outcome_unknown = false, expected_etag = NULL, updated_at = now() WHERE agent_id = %(agent)s "
            "AND object_key = ANY(%(keys)s) AND operation_id IS NULL "
            "RETURNING object_key, committed_bytes",
            {"agent": agent_id, "op": operation_id, "keys": list(object_keys)},
        )
        held = await db.fetchall(
            "SELECT object_key FROM agent_storage_objects WHERE agent_id = %(agent)s AND object_key = ANY(%(keys)s) "
            "AND operation_id IS NOT NULL AND operation_id <> %(op)s",
            {"agent": agent_id, "keys": list(object_keys), "op": operation_id},
        )
        return (
            {str_from_row(row["object_key"]): int_from_row(row["committed_bytes"]) for row in claimed},
            [str_from_row(row["object_key"]) for row in held],
        )

    async def pending_under(self, db: DbConnection, agent_id: UUID, prefix: str) -> int:
        """Count pending keys even when S3 has not made an in-flight write visible in its listing."""
        return int_from_row(
            await db.fetchval(
                "SELECT count(*) FROM agent_storage_objects WHERE agent_id = %(agent)s "
                "AND starts_with(object_key, %(prefix)s) AND operation_id IS NOT NULL",
                {"agent": agent_id, "prefix": prefix},
            )
        )

    async def drop_deleted_batch(
        self, db: DbConnection, agent_id: UUID, operation_id: UUID, object_keys: Sequence[str]
    ) -> int:
        """Remove rows whose deletion the provider confirmed; returns the bytes to refund."""
        rows = await db.fetchall(
            "DELETE FROM agent_storage_objects WHERE agent_id = %(agent)s AND operation_id = %(op)s "
            "AND object_key = ANY(%(keys)s) RETURNING committed_bytes",
            {"agent": agent_id, "op": operation_id, "keys": list(object_keys)},
        )
        return sum(int_from_row(row["committed_bytes"]) for row in rows)

    async def restore_batch(
        self, db: DbConnection, agent_id: UUID, operation_id: UUID, object_keys: Sequence[str]
    ) -> None:
        """Return rows to settled after the provider refused to delete them."""
        await db.execute(
            "UPDATE agent_storage_objects SET operation_id = NULL, operation_kind = NULL, outcome_unknown = false, "
            "updated_at = now() WHERE agent_id = %(agent)s AND operation_id = %(op)s AND object_key = ANY(%(keys)s)",
            {"agent": agent_id, "op": operation_id, "keys": list(object_keys)},
        )

    async def mark_unknown(self, db: DbConnection, agent_id: UUID, operation_id: UUID) -> None:
        await db.execute(
            "UPDATE agent_storage_objects SET outcome_unknown = true, updated_at = now() "
            "WHERE agent_id = %(agent)s AND operation_id = %(op)s",
            {"agent": agent_id, "op": operation_id},
        )


agent_storage_dao = AgentStorageDAO()
