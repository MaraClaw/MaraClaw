"""DAO for agent_agent_relationships"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import ClassVar, final
from uuid import UUID

from app.core.json_types import str_from_row, uuid_from_row
from app.dao.base import BaseDAO
from app.dao.projection_contracts import RosterNameProjection
from app.records.agent import AgentRecord
from app.records.agent_agent_relationship import AgentAgentRelationshipRecord

_COLUMNS = (
    "id",
    "agent_id",
    "target_agent_id",
    "relation",
    "description",
    "created_by_user_id",
    "updated_by_user_id",
    "created_at",
    "updated_at",
)

# The agents a collection can still reach: not system agents, not stopped or failed ones.
_TRACKED_TARGET_SQL = "r.agent_id = %(agent_id)s AND a.is_system IS FALSE AND NOT (a.status = ANY(%(excluded)s))"
_UNREACHABLE_STATUSES = ["stopped", "error"]


@final
class AgentAgentRelationshipDAO(BaseDAO[AgentAgentRelationshipRecord]):
    table: ClassVar[str] = "agent_agent_relationships"
    columns: ClassVar[tuple[str, ...]] = _COLUMNS
    record_factory = staticmethod(AgentAgentRelationshipRecord.from_row)

    async def exists(self, agent_id: UUID, target_agent_id: UUID) -> bool:
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT 1 FROM agent_agent_relationships "
                "WHERE agent_id = %(agent_id)s AND target_agent_id = %(target_agent_id)s LIMIT 1",
                {"agent_id": agent_id, "target_agent_id": target_agent_id},
            )
            return value is not None

    async def ensure(self, agent_id: UUID, target_agent_id: UUID, *, relation: str = "collaborator") -> bool:
        """Create link if missing; return True when a row was inserted."""
        if await self.exists(agent_id, target_agent_id):
            return False
        _ = await self.create(
            obj_in={
                "agent_id": agent_id,
                "target_agent_id": target_agent_id,
                "relation": relation,
                "description": "",
            }
        )
        return True

    async def list_target_agents(
        self,
        agent_id: UUID,
        *,
        exclude_system: bool = True,
        exclude_statuses: Sequence[str] | None = None,
        agent_ids: Sequence[UUID] | None = None,
    ) -> Sequence[AgentRecord]:
        """Agents linked as targets of agent_id, with optional filters."""
        from app.dao.agent_dao import agent_dao

        agent_cols = ", ".join(f"a.{col}" for col in agent_dao.columns)
        params: dict[str, object] = {"agent_id": agent_id}
        clauses = [
            "r.agent_id = %(agent_id)s",
        ]
        if exclude_system:
            clauses.append("a.is_system IS FALSE")
        if exclude_statuses is not None and exclude_statuses:
            clauses.append("NOT (a.status = ANY(%(exclude_statuses)s))")
            params["exclude_statuses"] = list(exclude_statuses)
        if agent_ids is not None:
            clauses.append("a.id = ANY(%(agent_ids)s)")
            params["agent_ids"] = list(agent_ids)
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {agent_cols} FROM agents a "
                "JOIN agent_agent_relationships r ON r.target_agent_id = a.id "
                f"WHERE {' AND '.join(clauses)}",
                params,
            )
            return [AgentRecord.from_row(row) for row in rows]

    async def list_tracked_target_page(
        self, agent_id: UUID, after: UUID | None, limit: int
    ) -> list[RosterNameProjection]:
        """The next ``limit`` reachable agents the agent tracks after agent ``after``, each once, in agent id order."""
        boundary = " AND r.target_agent_id > %(after)s" if after is not None else ""
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT DISTINCT ON (r.target_agent_id) a.id, a.name FROM agent_agent_relationships r "
                "JOIN agents a ON a.id = r.target_agent_id "
                f"WHERE {_TRACKED_TARGET_SQL}{boundary} ORDER BY r.target_agent_id LIMIT %(limit)s",
                {"agent_id": agent_id, "excluded": _UNREACHABLE_STATUSES, "after": after, "limit": limit},
            )
            return [{"id": uuid_from_row(row["id"]), "name": str_from_row(row["name"])} for row in rows]

    async def get_tracked_target(self, agent_id: UUID, target_agent_id: UUID) -> AgentAgentRelationshipRecord | None:
        """The relationship with one reachable agent the agent tracks, with that agent attached."""
        from app.dao.agent_dao import agent_dao

        agent_cols = ", ".join(f"a.{col} AS a_{col}" for col in agent_dao.columns)
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list('r')}, {agent_cols} FROM agent_agent_relationships r "
                "JOIN agents a ON a.id = r.target_agent_id "
                f"WHERE {_TRACKED_TARGET_SQL} AND r.target_agent_id = %(target)s ORDER BY r.id LIMIT 1",
                {"agent_id": agent_id, "excluded": _UNREACHABLE_STATUSES, "target": target_agent_id},
            )
            return _relationship_with_target(row, agent_dao.columns) if row is not None else None

    async def get_for_agent_and_target(
        self, agent_id: UUID, target_agent_id: UUID
    ) -> AgentAgentRelationshipRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agent_agent_relationships "
                "WHERE agent_id = %(agent_id)s AND target_agent_id = %(target)s ORDER BY id LIMIT 1",
                {"agent_id": agent_id, "target": target_agent_id},
            )
            return AgentAgentRelationshipRecord.from_row(row) if row is not None else None

    async def list_for_agent(self, agent_id: UUID) -> Sequence[AgentAgentRelationshipRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agent_agent_relationships WHERE agent_id = %(agent_id)s",
                {"agent_id": agent_id},
            )
            return [AgentAgentRelationshipRecord.from_row(row) for row in rows]

    async def list_for_agent_with_targets(
        self, agent_id: UUID, *, name_part: str | None = None
    ) -> list[AgentAgentRelationshipRecord]:
        """Relationships for an agent with attached target agent records, oldest first.

        ``name_part`` keeps the targets whose name holds it, whatever the letter case.
        """
        from app.dao.agent_dao import agent_dao

        matching = " AND strpos(lower(a.name), lower(%(name_part)s::text)) > 0" if name_part is not None else ""
        agent_cols = ", ".join(f"a.{col} AS a_{col}" for col in agent_dao.columns)
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('r')}, {agent_cols} "
                "FROM agent_agent_relationships r "
                "LEFT JOIN agents a ON a.id = r.target_agent_id "
                f"WHERE r.agent_id = %(agent_id)s{matching} ORDER BY r.created_at, r.id",
                {"agent_id": agent_id, "name_part": name_part},
            )
            return [_relationship_with_target(row, agent_dao.columns) for row in rows]

    async def insert_company_agents(self, *, agent_id: UUID, tenant_id: UUID, relation: str, description: str) -> None:
        """Link the agent to every other company-visible, non-system, live agent of the tenant."""
        async with self.session() as db:
            await db.execute(
                "INSERT INTO agent_agent_relationships (id, agent_id, target_agent_id, relation, description) "
                "SELECT gen_random_uuid(), %(agent_id)s, a.id, %(relation)s, %(description)s FROM agents a "
                "WHERE a.tenant_id = %(tenant_id)s AND a.is_system IS FALSE AND NOT (a.status = ANY(%(excluded)s)) "
                "AND a.id <> %(agent_id)s AND a.access_mode = 'company'",
                {
                    "agent_id": agent_id,
                    "tenant_id": tenant_id,
                    "relation": relation,
                    "description": description,
                    "excluded": ["stopped", "error"],
                },
            )

    async def delete_for_agent(self, agent_id: UUID) -> int:
        async with self.session() as db:
            rows = await db.fetchall(
                "DELETE FROM agent_agent_relationships WHERE agent_id = %(agent_id)s RETURNING id",
                {"agent_id": agent_id},
            )
            return len(rows)

    async def get_for_agent_by_id(self, agent_id: UUID, rel_id: UUID) -> AgentAgentRelationshipRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agent_agent_relationships "
                "WHERE id = %(rel_id)s AND agent_id = %(agent_id)s LIMIT 1",
                {"rel_id": rel_id, "agent_id": agent_id},
            )
            return AgentAgentRelationshipRecord.from_row(row) if row is not None else None


def _relationship_with_target(row: Mapping[str, object], agent_columns: Sequence[str]) -> AgentAgentRelationshipRecord:
    target: AgentRecord | None = None
    if row.get("a_id") is not None:
        agent_row = {col: row.get(f"a_{col}") for col in agent_columns}
        target = AgentRecord.from_row(agent_row)
    record = AgentAgentRelationshipRecord.from_row(row)
    record.target_agent = target
    return record


agent_agent_relationship_dao = AgentAgentRelationshipDAO()
