"""DAO for agent_relationships"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import ClassVar, final
from uuid import UUID

from app.core.json_types import int_from_row, str_from_row, uuid_from_row, uuid_from_row_opt
from app.dao.base import BaseDAO
from app.records.agent_relationship import AgentRelationshipRecord
from app.records.org import OrgMemberRecord

_COLUMNS = (
    "id",
    "agent_id",
    "member_id",
    "relation",
    "description",
    "created_by_user_id",
    "updated_by_user_id",
    "created_at",
    "updated_at",
)

# The login behind an org member, read by the statement that links it: same tenant, active, and an active identity
# if it has one.
_ELIGIBLE_LOGIN_SQL = (
    "EXISTS (SELECT 1 FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
    "WHERE u.id = m.user_id AND u.tenant_id = %(tenant_id)s AND u.is_active AND (i.id IS NULL OR i.is_active))"
)


@final
class AgentRelationshipDAO(BaseDAO[AgentRelationshipRecord]):
    table: ClassVar[str] = "agent_relationships"
    columns: ClassVar[tuple[str, ...]] = _COLUMNS
    record_factory = staticmethod(AgentRelationshipRecord.from_row)

    async def list_related_user_ids(
        self,
        *,
        agent_id: UUID,
        tenant_id: UUID,
        user_ids: Sequence[UUID],
    ) -> set[UUID]:
        """Return user_ids already linked to the agent via active org members."""
        if not user_ids:
            return set()
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT m.user_id FROM org_members m "
                "JOIN agent_relationships r ON r.member_id = m.id "
                "WHERE r.agent_id = %(agent_id)s "
                "AND m.tenant_id = %(tenant_id)s "
                "AND m.status = 'active' "
                "AND m.user_id = ANY(%(user_ids)s)",
                {"agent_id": agent_id, "tenant_id": tenant_id, "user_ids": list(user_ids)},
            )
            return {uuid_from_row(row["user_id"]) for row in rows if row.get("user_id")}

    async def get_for_agent_and_member(self, agent_id: UUID, member_id: UUID) -> AgentRelationshipRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agent_relationships "
                "WHERE agent_id = %(agent_id)s AND member_id = %(member_id)s LIMIT 1",
                {"agent_id": agent_id, "member_id": member_id},
            )
            return AgentRelationshipRecord.from_row(row) if row is not None else None

    async def get_for_agent_and_user(self, agent_id: UUID, user_id: UUID) -> AgentRelationshipRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list('r')} FROM agent_relationships r "
                "JOIN org_members m ON m.id = r.member_id "
                "WHERE r.agent_id = %(agent_id)s AND m.user_id = %(user_id)s "
                "AND m.status = 'active' LIMIT 1",
                {"agent_id": agent_id, "user_id": user_id},
            )
            return AgentRelationshipRecord.from_row(row) if row is not None else None

    async def insert_eligible_members(
        self, *, agent_id: UUID, tenant_id: UUID, relation: str, description: str
    ) -> None:
        """Link the agent to every active member of the tenant in one statement.

        A member with a login is linked only while that login is eligible; members without one are always linked.
        Eligibility is read by the statement itself, so callers hold their locks first.
        """
        async with self.session() as db:
            await db.execute(
                "INSERT INTO agent_relationships (id, agent_id, member_id, relation, description) "
                "SELECT gen_random_uuid(), %(agent_id)s, m.id, %(relation)s, %(description)s FROM org_members m "
                "WHERE m.tenant_id = %(tenant_id)s AND m.status = 'active' "
                f"AND (m.user_id IS NULL OR {_ELIGIBLE_LOGIN_SQL})",
                {"agent_id": agent_id, "tenant_id": tenant_id, "relation": relation, "description": description},
            )

    async def insert_missing_linked_members(
        self, *, agent_id: UUID, tenant_id: UUID, relation: str, description: str
    ) -> int:
        """Link the agent to active members with an eligible login that it has no relationship with, in one statement.

        A member with any existing relationship to the agent is left as it is. Returns the number of rows added.
        """
        async with self.session() as db:
            added = await db.fetchval(
                "WITH added AS ("
                "INSERT INTO agent_relationships (id, agent_id, member_id, relation, description) "
                "SELECT gen_random_uuid(), %(agent_id)s, m.id, %(relation)s, %(description)s FROM org_members m "
                "WHERE m.tenant_id = %(tenant_id)s AND m.status = 'active' AND m.user_id IS NOT NULL "
                f"AND {_ELIGIBLE_LOGIN_SQL} "
                "AND NOT EXISTS (SELECT 1 FROM agent_relationships r "
                "WHERE r.agent_id = %(agent_id)s AND r.member_id = m.id) "
                "RETURNING 1) SELECT count(*) FROM added",
                {"agent_id": agent_id, "tenant_id": tenant_id, "relation": relation, "description": description},
            )
            return int_from_row(added)

    async def list_for_agent(self, agent_id: UUID) -> Sequence[AgentRelationshipRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agent_relationships WHERE agent_id = %(agent_id)s",
                {"agent_id": agent_id},
            )
            return [AgentRelationshipRecord.from_row(row) for row in rows]

    async def get_active_for_agent_by_feishu_id(self, agent_id: UUID, feishu_id: str) -> AgentRelationshipRecord | None:
        """Relationship + active org member matching external_id or open_id."""
        async with self.session() as db:
            row = await db.fetchone(
                "SELECT "
                "r.id AS r_id, r.agent_id AS r_agent_id, r.member_id AS r_member_id, "
                "r.relation AS r_relation, r.description AS r_description, "
                "m.id AS m_id, m.name AS m_name, m.open_id AS m_open_id, "
                "m.unionid AS m_unionid, m.external_id AS m_external_id, "
                "m.provider_id AS m_provider_id, m.email AS m_email, "
                "m.phone AS m_phone, m.status AS m_status, m.tenant_id AS m_tenant_id, "
                "m.user_id AS m_user_id, m.avatar_url AS m_avatar_url, "
                "m.title AS m_title "
                "FROM agent_relationships r "
                "JOIN org_members m ON m.id = r.member_id "
                "WHERE r.agent_id = %(agent_id)s AND m.status = 'active' "
                "AND (m.external_id = %(feishu_id)s OR m.open_id = %(feishu_id)s) "
                "LIMIT 1",
                {"agent_id": agent_id, "feishu_id": feishu_id},
            )
            if row is None:
                return None
            return _relationship_with_member(row)

    async def list_for_agent_with_members(
        self,
        agent_id: UUID,
        *,
        active_only: bool = False,
    ) -> list[AgentRelationshipRecord]:
        """Relationships for an agent, each with an attached org member record."""
        status_sql = " AND m.status = 'active'" if active_only else ""
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT "
                "r.id AS r_id, r.agent_id AS r_agent_id, r.member_id AS r_member_id, "
                "r.relation AS r_relation, r.description AS r_description, "
                "r.created_by_user_id AS r_created_by_user_id, "
                "r.updated_by_user_id AS r_updated_by_user_id, "
                "m.id AS m_id, m.name AS m_name, m.open_id AS m_open_id, "
                "m.unionid AS m_unionid, m.external_id AS m_external_id, "
                "m.provider_id AS m_provider_id, m.email AS m_email, "
                "m.phone AS m_phone, m.status AS m_status, m.tenant_id AS m_tenant_id, "
                "m.user_id AS m_user_id, m.avatar_url AS m_avatar_url, "
                "m.title AS m_title "
                "FROM agent_relationships r "
                "JOIN org_members m ON m.id = r.member_id "
                f"WHERE r.agent_id = %(agent_id)s{status_sql}",
                {"agent_id": agent_id},
            )
            return [_relationship_with_member(row) for row in rows]

    async def list_page_ids(self, agent_id: UUID, limit: int, after_id: UUID | None = None) -> list[UUID]:
        """Select stable relationship keys before hydrating a retained display page."""
        boundary = " AND id > %(after_id)s" if after_id is not None else ""
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id FROM agent_relationships WHERE agent_id = %(agent_id)s"
                f"{boundary} ORDER BY id ASC LIMIT %(limit)s",
                {"agent_id": agent_id, "after_id": after_id, "limit": limit},
            )
            return [uuid_from_row(row["id"]) for row in rows]

    async def list_for_agent_with_members_and_providers(
        self, agent_id: UUID, *, relationship_ids: Sequence[UUID] | None = None
    ) -> list[AgentRelationshipRecord]:
        """Relationships with org member + identity provider labels for the API."""
        if relationship_ids is not None and not relationship_ids:
            return []
        retained = " AND r.id = ANY(%(ids)s)" if relationship_ids is not None else ""
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT "
                "r.id AS r_id, r.agent_id AS r_agent_id, r.member_id AS r_member_id, "
                "r.relation AS r_relation, r.description AS r_description, "
                "r.created_by_user_id AS r_created_by_user_id, "
                "r.updated_by_user_id AS r_updated_by_user_id, "
                "m.id AS m_id, m.name AS m_name, m.open_id AS m_open_id, "
                "m.unionid AS m_unionid, m.external_id AS m_external_id, "
                "m.provider_id AS m_provider_id, m.email AS m_email, "
                "m.phone AS m_phone, m.status AS m_status, m.tenant_id AS m_tenant_id, "
                "m.user_id AS m_user_id, m.avatar_url AS m_avatar_url, "
                "m.title AS m_title, "
                "p.name AS provider_name, p.provider_type AS provider_type "
                "FROM agent_relationships r "
                "LEFT JOIN org_members m ON m.id = r.member_id "
                "LEFT JOIN identity_providers p ON p.id = m.provider_id "
                f"WHERE r.agent_id = %(agent_id)s{retained} ORDER BY r.id ASC",
                {"agent_id": agent_id, "ids": list(relationship_ids) if relationship_ids is not None else None},
            )
            return [_relationship_with_member(row, include_provider=True) for row in rows]

    async def delete_for_agent(self, agent_id: UUID) -> int:
        async with self.session() as db:
            rows = await db.fetchall(
                "DELETE FROM agent_relationships WHERE agent_id = %(agent_id)s RETURNING id",
                {"agent_id": agent_id},
            )
            return len(rows)

    async def get_for_agent_by_id(self, agent_id: UUID, rel_id: UUID) -> AgentRelationshipRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agent_relationships "
                "WHERE id = %(rel_id)s AND agent_id = %(agent_id)s LIMIT 1",
                {"rel_id": rel_id, "agent_id": agent_id},
            )
            return AgentRelationshipRecord.from_row(row) if row is not None else None


def _relationship_with_member(row: Mapping[str, object], *, include_provider: bool = False) -> AgentRelationshipRecord:
    member: OrgMemberRecord | None = None
    if row.get("m_id") is not None:
        member = OrgMemberRecord(
            id=uuid_from_row(row["m_id"]),
            name=str_from_row(row["m_name"]),
            open_id=str_from_row(row.get("m_open_id")) or None,
            unionid=str_from_row(row.get("m_unionid")) or None,
            external_id=str_from_row(row.get("m_external_id")) or None,
            provider_id=uuid_from_row_opt(row.get("m_provider_id")),
            email=str_from_row(row.get("m_email")) or None,
            phone=str_from_row(row.get("m_phone")) or None,
            status=str_from_row(row.get("m_status"), "active") or "active",
            tenant_id=uuid_from_row_opt(row.get("m_tenant_id")),
            user_id=uuid_from_row_opt(row.get("m_user_id")),
            avatar_url=str_from_row(row.get("m_avatar_url")) or None,
            title=str_from_row(row.get("m_title")) or "",
        )
    provider_name = row.get("provider_name") if include_provider else None
    provider_type = row.get("provider_type") if include_provider else None
    return AgentRelationshipRecord(
        id=uuid_from_row(row["r_id"]),
        agent_id=uuid_from_row(row["r_agent_id"]),
        member_id=uuid_from_row(row["r_member_id"]),
        relation=str_from_row(row.get("r_relation"), "collaborator") or "collaborator",
        description=str_from_row(row.get("r_description")) or "",
        created_by_user_id=uuid_from_row_opt(row.get("r_created_by_user_id")),
        updated_by_user_id=uuid_from_row_opt(row.get("r_updated_by_user_id")),
        member=member,
        provider_name=provider_name if isinstance(provider_name, str) else None,
        provider_type=provider_type if isinstance(provider_type, str) else None,
    )


agent_relationship_dao = AgentRelationshipDAO()
