"""DAO for agent_relationships"""

from __future__ import annotations

from collections.abc import Sequence
from typing import ClassVar, final
from uuid import UUID

from app.core.json_types import int_from_row, str_from_row, uuid_from_row
from app.dao.base import BaseDAO
from app.dao.member_relationship_rows import MEMBER_ACCOUNT_JOIN, MEMBER_COLUMNS, relationship_with_member
from app.dao.projection_contracts import RosterNameProjection
from app.records.agent_relationship import AgentRelationshipRecord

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

# A relationship with its org member and the identity provider that member belongs to.
_WITH_PROVIDERS = (
    f"{MEMBER_COLUMNS}, p.name AS provider_name, p.provider_type AS provider_type "
    "FROM agent_relationships r "
    "LEFT JOIN org_members m ON m.id = r.member_id "
    f"{MEMBER_ACCOUNT_JOIN}"
    "LEFT JOIN identity_providers p ON p.id = m.provider_id "
)

# A literal, case-insensitive piece of a member's name or its transliterations: `%` and `_` match themselves.
_NAME_PART_SQL = (
    "strpos(lower(m.name), lower(%(name_part)s::text)) > 0 "
    "OR strpos(lower(m.name_translit_full), lower(%(name_part)s::text)) > 0 "
    "OR strpos(lower(m.name_translit_initial), lower(%(name_part)s::text)) > 0"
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
                f"SELECT {MEMBER_COLUMNS} FROM agent_relationships r "
                f"JOIN org_members m ON m.id = r.member_id {MEMBER_ACCOUNT_JOIN}"
                "WHERE r.agent_id = %(agent_id)s AND m.status = 'active' "
                "AND (m.external_id = %(feishu_id)s OR m.open_id = %(feishu_id)s) "
                "LIMIT 1",
                {"agent_id": agent_id, "feishu_id": feishu_id},
            )
            if row is None:
                return None
            return relationship_with_member(row)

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
                f"SELECT {MEMBER_COLUMNS} FROM agent_relationships r "
                f"JOIN org_members m ON m.id = r.member_id {MEMBER_ACCOUNT_JOIN}"
                f"WHERE r.agent_id = %(agent_id)s{status_sql}",
                {"agent_id": agent_id},
            )
            return [relationship_with_member(row) for row in rows]

    async def list_tracked_member_page(
        self, agent_id: UUID, after: UUID | None, limit: int
    ) -> list[RosterNameProjection]:
        """The next ``limit`` active members the agent tracks after member ``after``, each once, in member id order."""
        boundary = " AND r.member_id > %(after)s" if after is not None else ""
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT DISTINCT ON (r.member_id) m.id, m.name FROM agent_relationships r "
                "JOIN org_members m ON m.id = r.member_id "
                f"WHERE r.agent_id = %(agent_id)s AND m.status = 'active'{boundary} "
                "ORDER BY r.member_id LIMIT %(limit)s",
                {"agent_id": agent_id, "after": after, "limit": limit},
            )
            return [{"id": uuid_from_row(row["id"]), "name": str_from_row(row["name"])} for row in rows]

    async def get_tracked_member(self, agent_id: UUID, member_id: UUID) -> AgentRelationshipRecord | None:
        """The relationship the agent has with one active member, with that member attached."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {MEMBER_COLUMNS} FROM agent_relationships r "
                f"JOIN org_members m ON m.id = r.member_id {MEMBER_ACCOUNT_JOIN}"
                "WHERE r.agent_id = %(agent_id)s AND r.member_id = %(member_id)s AND m.status = 'active' "
                "ORDER BY r.id LIMIT 1",
                {"agent_id": agent_id, "member_id": member_id},
            )
            return relationship_with_member(row) if row is not None else None

    async def get_tracked_person(self, agent_id: UUID, person_id: UUID) -> AgentRelationshipRecord | None:
        """The relationship with the active member a report names: by linked user id, or by member id when unlinked.

        Of several members linked to one user it is the one that sorts last by group and name.
        """
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {MEMBER_COLUMNS} FROM agent_relationships r "
                f"JOIN org_members m ON m.id = r.member_id {MEMBER_ACCOUNT_JOIN}"
                "WHERE r.agent_id = %(agent_id)s AND m.status = 'active' "
                "AND (m.user_id = %(person_id)s OR (m.user_id IS NULL AND m.id = %(person_id)s)) "
                "ORDER BY COALESCE(NULLIF(m.title, ''), 'Members') COLLATE \"C\" DESC, "
                'lower(m.name) COLLATE "C" DESC, r.id LIMIT 1',
                {"agent_id": agent_id, "person_id": person_id},
            )
            return relationship_with_member(row) if row is not None else None

    async def count_tracked_namesakes(self, agent_id: UUID, name: str) -> int:
        """How many distinct active members the agent tracks under exactly this name."""
        async with self.session() as db:
            count = await db.fetchval(
                "SELECT count(DISTINCT m.id) FROM agent_relationships r JOIN org_members m ON m.id = r.member_id "
                "WHERE r.agent_id = %(agent_id)s AND m.status = 'active' AND m.name = %(name)s",
                {"agent_id": agent_id, "name": name},
            )
            return int_from_row(count)

    async def list_tracked_namesakes(self, agent_id: UUID, name: str, limit: int) -> list[AgentRelationshipRecord]:
        """The relationship with each of at most ``limit`` active members of exactly this name, provider attached.

        A second answer proves the name is shared, so a send that needs one member reads two however many share it.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT DISTINCT ON (r.member_id) {_WITH_PROVIDERS}"
                "WHERE r.agent_id = %(agent_id)s AND m.status = 'active' AND m.name = %(name)s "
                "ORDER BY r.member_id, r.id LIMIT %(limit)s",
                {"agent_id": agent_id, "name": name, "limit": limit},
            )
            return [relationship_with_member(row, include_provider=True) for row in rows]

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
        self,
        agent_id: UUID,
        *,
        relationship_ids: Sequence[UUID] | None = None,
        member_name: str | None = None,
        name_part: str | None = None,
    ) -> list[AgentRelationshipRecord]:
        """Relationships with org member + identity provider labels, optionally only those of members of that name.

        ``name_part`` keeps the members whose name or transliteration holds it, whatever the letter case.
        """
        if relationship_ids is not None and not relationship_ids:
            return []
        retained = " AND r.id = ANY(%(ids)s)" if relationship_ids is not None else ""
        named = " AND m.name = %(member_name)s" if member_name is not None else ""
        matching = f" AND ({_NAME_PART_SQL})" if name_part is not None else ""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {_WITH_PROVIDERS}WHERE r.agent_id = %(agent_id)s{retained}{named}{matching} ORDER BY r.id ASC",
                {
                    "agent_id": agent_id,
                    "ids": list(relationship_ids) if relationship_ids is not None else None,
                    "member_name": member_name,
                    "name_part": name_part,
                },
            )
            return [relationship_with_member(row, include_provider=True) for row in rows]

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


agent_relationship_dao = AgentRelationshipDAO()
