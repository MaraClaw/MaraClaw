"""DAO for approval_requests"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import ClassVar, final
from uuid import UUID, uuid4

from app.core.domain.approvals import ApprovalExecutionOutcome, ApprovalStatus
from app.core.json_types import JsonObject, int_from_row
from app.dao.approval_page import ApprovalPage, ApprovalPosition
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
# Newest first with an undated row last, as one key the page indexes (``ix_approval_requests_*page``) can seek.
_SEEK_AT = "COALESCE(created_at, '-infinity'::timestamptz)"
_AFTER = f"({_SEEK_AT}, id) < (COALESCE(%(after_at)s::timestamptz, '-infinity'::timestamptz), %(after_id)s)"


def _scoped_agents(tenant_id: UUID | None, creator_id: UUID | None) -> tuple[str, str, dict[str, object]] | None:
    """FROM and WHERE over agents ``a`` that select the agents whose approvals a scope covers; ``None`` is no scope."""
    if tenant_id is None and creator_id is None:
        return None
    source = "agents a"
    clauses: list[str] = []
    params: dict[str, object] = {}
    if creator_id is not None:
        source = "agents a JOIN users u ON u.id = a.creator_id"
        clauses += ["a.creator_id = %(creator_id)s", "a.tenant_id IS NOT DISTINCT FROM u.tenant_id"]
        params["creator_id"] = creator_id
    if tenant_id is not None:
        clauses.append("a.tenant_id = %(tenant_id)s")
        params["tenant_id"] = tenant_id
    return source, " AND ".join(clauses), params


def _row_filters(status: ApprovalStatus | None, after: ApprovalPosition | None) -> tuple[list[str], dict[str, object]]:
    """The restrictions on the approval rows themselves: the status, as a literal so the pending index matches, and the seek."""
    clauses: list[str] = []
    params: dict[str, object] = {}
    if status is not None:
        clauses.append(f"status = '{status.value}'")
    if after is not None:
        clauses.append(_AFTER)
        params |= {"after_at": after.created_at, "after_id": after.id}
    return clauses, params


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
                "ORDER BY created_at DESC NULLS LAST, id DESC",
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
        clauses: list[str] = []
        params: dict[str, object] = {}
        if (agents := _scoped_agents(tenant_id, creator_id)) is not None:
            source, where_agents, params = agents
            clauses.append(f"agent_id IN (SELECT a.id FROM {source} WHERE {where_agents})")
        if status is not None:
            clauses.append("status = %(status)s")
            params["status"] = status.value
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM approval_requests {where} "
                "ORDER BY created_at DESC NULLS LAST, id DESC",
                params or None,
            )
            return [ApprovalRequestRecord.from_row(row) for row in rows]

    async def page_for_agent(
        self, agent_id: UUID, *, status: ApprovalStatus | None, after: ApprovalPosition | None, limit: int
    ) -> ApprovalPage:
        """Seek the next ``limit`` approvals of one agent after ``after``, newest first, ties by id descending."""
        clauses, params = _row_filters(status, after)
        where = " AND ".join(["agent_id = %(agent_id)s", *clauses])
        query = f"SELECT {self._select_list()} FROM approval_requests WHERE {where} ORDER BY {_SEEK_AT} DESC, id DESC"
        return await self._page(f"{query} LIMIT %(limit)s", {"agent_id": agent_id, **params}, limit)

    async def page_scoped(
        self,
        *,
        tenant_id: UUID | None,
        creator_id: UUID | None,
        status: ApprovalStatus | None,
        after: ApprovalPosition | None,
        limit: int,
    ) -> ApprovalPage:
        """Seek the next ``limit`` approvals of the tenant's agents (and one creator's) after ``after``.

        Each agent in scope is sought on its own seek index and contributes at most one page and one row, so the
        cost follows the page and the agents in scope, never the history behind the cursor.
        """
        clauses, params = _row_filters(status, after)
        order = f"ORDER BY {_SEEK_AT} DESC, id DESC LIMIT %(limit)s"
        agents = _scoped_agents(tenant_id, creator_id)
        if agents is None:
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            query = f"SELECT {self._select_list()} FROM approval_requests {where} {order}"
            return await self._page(query, params, limit)
        source, where_agents, scope_params = agents
        seek = f"SELECT {self._select_list()} FROM approval_requests WHERE {' AND '.join(['agent_id = a.id', *clauses])} {order}"
        query = (
            f"SELECT {self._select_list('ar')} FROM {source} CROSS JOIN LATERAL ({seek}) AS ar "
            f"WHERE {where_agents} ORDER BY COALESCE(ar.created_at, '-infinity'::timestamptz) DESC, ar.id DESC "
            "LIMIT %(limit)s"
        )
        return await self._page(query, {**scope_params, **params}, limit)

    async def _page(self, query: str, params: dict[str, object], limit: int) -> ApprovalPage:
        """Run a page query for ``limit`` + 1 rows: the extra one only tells whether more follow."""
        async with self.session() as db:
            rows = await db.fetchall(query, {**params, "limit": limit + 1})
        kept = [ApprovalRequestRecord.from_row(row) for row in rows[:limit]]
        if len(rows) <= limit:
            return ApprovalPage(kept, None)
        last = kept[-1]
        return ApprovalPage(kept, ApprovalPosition(created_at=last.created_at, id=last.id))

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
