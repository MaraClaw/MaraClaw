"""DAO for approval_requests"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import ClassVar, final
from uuid import UUID, uuid4

from app.core.domain.approvals import ApprovalExecutionOutcome, ApprovalStatus
from app.core.json_types import JsonObject, int_from_row
from app.dao.base import BaseDAO
from app.db.types import as_jsonb
from app.records.audit import ApprovalRequestRecord

_COLUMNS = (
    "id",
    "agent_id",
    "action_type",
    "details",
    "status",
    "created_at",
    "resolved_at",
    "resolved_by",
    "execution_outcome",
)
# Private replay payload: only the claiming ``resolve`` selects it, never list/get queries.
_REPLAY_COLUMNS = (*_COLUMNS, "execution_args")


@final
class ApprovalRequestDAO(BaseDAO[ApprovalRequestRecord]):
    """DAO for L3 autonomy approval requests."""

    table: ClassVar[str] = "approval_requests"
    columns: ClassVar[tuple[str, ...]] = _COLUMNS
    record_factory = staticmethod(ApprovalRequestRecord.from_row)

    async def create_pending(
        self,
        *,
        agent_id: UUID,
        action_type: str,
        details: JsonObject | None = None,
        execution_args: JsonObject | None = None,
    ) -> ApprovalRequestRecord:
        """Insert a pending approval and return the created row without its private ``execution_args``."""
        approval_id = uuid4()
        async with self.session() as db:
            row = await db.fetchone(
                "INSERT INTO approval_requests "
                "(id, agent_id, action_type, details, execution_args, status, created_at) "
                "VALUES (%(id)s, %(agent_id)s, %(action_type)s, %(details)s, %(execution_args)s, 'pending', "
                "%(created_at)s) "
                f"RETURNING {self._select_list()}",
                {
                    "id": approval_id,
                    "agent_id": agent_id,
                    "action_type": action_type,
                    "details": as_jsonb(details or {}),
                    "execution_args": None if execution_args is None else as_jsonb(execution_args),
                    "created_at": datetime.now(UTC),
                },
            )
            if row is None:
                raise RuntimeError("INSERT into approval_requests returned no row")
            return ApprovalRequestRecord.from_row(row)

    async def resolve(
        self,
        approval: ApprovalRequestRecord,
        *,
        status: ApprovalStatus,
        resolved_by: UUID,
    ) -> ApprovalRequestRecord | None:
        """Claim a pending approval as approved/rejected; ``None`` when it was no longer pending.

        The transition is conditional on ``status = 'pending'``, so exactly one concurrent resolver gets the row
        (with its private ``execution_args``) and every other caller gets ``None``. An approval is marked
        ``unknown`` by the same statement, so no committed approval is ever without evidence of its handoff.
        """
        outcome = ApprovalExecutionOutcome.UNKNOWN.value if status is ApprovalStatus.APPROVED else None
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE approval_requests SET status = %(status)s, "
                "resolved_at = %(resolved_at)s, resolved_by = %(resolved_by)s, execution_outcome = %(outcome)s "
                f"WHERE id = %(id)s AND status = 'pending' RETURNING {', '.join(_REPLAY_COLUMNS)}",
                {
                    "id": approval.id,
                    "status": status.value,
                    "resolved_at": datetime.now(UTC),
                    "resolved_by": resolved_by,
                    "outcome": outcome,
                },
            )
            return None if row is None else ApprovalRequestRecord.from_row(row)

    async def record_execution(self, approval_id: UUID, outcome: ApprovalExecutionOutcome) -> bool:
        """Confirm what an approved call did; ``False`` when the row is not an approval still marked ``unknown``.

        Only the claim's ``unknown`` marker moves, and only once: a confirmed outcome is never overwritten, a pending
        or rejected request never gains one, and an approval decided before evidence existed (no marker) is never
        promoted to a success.
        """
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE approval_requests SET execution_outcome = %(outcome)s "
                "WHERE id = %(id)s AND status = 'approved' AND execution_outcome = 'unknown' RETURNING id",
                {"id": approval_id, "outcome": outcome.value},
            )
            return row is not None

    async def list_for_agent(
        self,
        agent_id: UUID,
        *,
        status: ApprovalStatus | None = None,
    ) -> Sequence[ApprovalRequestRecord]:
        params: dict[str, object] = {"agent_id": agent_id}
        status_sql = ""
        if status is not None:
            status_sql = " AND status = %(status)s"
            params["status"] = status.value
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM approval_requests "
                f"WHERE agent_id = %(agent_id)s{status_sql} "
                "ORDER BY created_at DESC NULLS LAST",
                params,
            )
            return [ApprovalRequestRecord.from_row(row) for row in rows]

    async def list_scoped(
        self,
        *,
        tenant_id: UUID | None = None,
        creator_id: UUID | None = None,
        status: ApprovalStatus | None = None,
    ) -> Sequence[ApprovalRequestRecord]:
        """List approvals optionally scoped to tenant agents and/or creator."""
        params: dict[str, object] = {}
        clauses: list[str] = []
        if tenant_id is not None:
            clauses.append("agent_id IN (SELECT id FROM agents WHERE tenant_id = %(tenant_id)s)")
            params["tenant_id"] = tenant_id
        if creator_id is not None:
            clauses.append(
                "agent_id IN (SELECT a.id FROM agents a JOIN users u ON u.id=a.creator_id "
                "WHERE a.creator_id = %(creator_id)s AND a.tenant_id IS NOT DISTINCT FROM u.tenant_id)"
            )
            params["creator_id"] = creator_id
        if status is not None:
            clauses.append("status = %(status)s")
            params["status"] = status.value
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM approval_requests {where} ORDER BY created_at DESC NULLS LAST",
                params or None,
            )
            return [ApprovalRequestRecord.from_row(row) for row in rows]

    async def count_pending(self, *, tenant_id: UUID | None = None) -> int:
        params: dict[str, object] = {}
        tenant_sql = ""
        if tenant_id is not None:
            tenant_sql = " AND agent_id IN (SELECT id FROM agents WHERE tenant_id = %(tenant_id)s)"
            params["tenant_id"] = tenant_id
        async with self.session() as db:
            value = await db.fetchval(
                f"SELECT COUNT(*) FROM approval_requests WHERE status = 'pending'{tenant_sql}",
                params or None,
            )
            return int_from_row(value)


approval_request_dao = ApprovalRequestDAO()
