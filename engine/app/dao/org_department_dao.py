"""Persistence and dynamic access joins for the org department directory."""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar, final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.core.domain.agents import PermissionAccessLevel
from app.core.domain.users import UserRole
from app.core.json_types import uuid_from_row
from app.dao.base import BaseDAO
from app.dao.department_page import DepartmentPage, DepartmentPosition, DepartmentWindow
from app.records.org_department import OrgDepartmentRecord
from app.schemas.department import (
    AssignmentOut,
    AssignmentsOut,
    DepartmentDeletionPreviewOut,
    DepartmentMemberOut,
    DepartmentMergePreviewOut,
    DepartmentOut,
)


@dataclass(frozen=True, slots=True)
class DepartmentMergeState:
    source: OrgDepartmentRecord
    destination: OrgDepartmentRecord
    source_members: frozenset[UUID]
    destination_members: frozenset[UUID]
    source_grants: frozenset[UUID]
    destination_grants: frozenset[UUID]

    def preview(self) -> DepartmentMergePreviewOut:
        identities = (self.source_members, self.destination_members, self.source_grants, self.destination_grants)
        canonical = json.dumps(
            [
                str(self.source.tenant_id),
                [str(self.source.id), self.source.name, self.source.description],
                [str(self.destination.id), self.destination.name, self.destination.description],
                *[[str(identity) for identity in sorted(group)] for group in identities],
            ],
            separators=(",", ":"),
        )
        return DepartmentMergePreviewOut(
            source=DepartmentOut.model_validate(self.source),
            destination=DepartmentOut.model_validate(self.destination),
            confirmation_token=f"v1:{hashlib.sha256(canonical.encode()).hexdigest()}",
            source_membership_count=len(self.source_members),
            destination_membership_count=len(self.destination_members),
            overlapping_membership_count=len(self.source_members & self.destination_members),
            source_agent_grant_count=len(self.source_grants),
            destination_agent_grant_count=len(self.destination_grants),
            overlapping_agent_grant_count=len(self.source_grants & self.destination_grants),
        )


class DepartmentMemberPosition(BaseModel):
    """Where a roster page stopped: the last display name, then the membership that broke the tie."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    display_name: str = Field(max_length=100)
    membership_id: UUID


@dataclass(frozen=True, slots=True)
class DepartmentMembersPage:
    members: list[DepartmentMemberOut]
    next_position: DepartmentMemberPosition | None


@final
class OrgDepartmentDAO(BaseDAO[OrgDepartmentRecord]):
    table: ClassVar[str] = "local_departments"
    columns: ClassVar[tuple[str, ...]] = ("id", "tenant_id", "name", "description", "created_at")
    record_factory = staticmethod(OrgDepartmentRecord.from_row)

    async def list_for_tenant(self, tenant_id: UUID) -> list[OrgDepartmentRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id, tenant_id, name, description, created_at FROM local_departments "
                "WHERE tenant_id = %(tenant)s ORDER BY lower(name), id",
                {"tenant": tenant_id},
            )
            return [OrgDepartmentRecord.from_row(row) for row in rows]

    async def list_page(self, window: DepartmentWindow) -> DepartmentPage:
        """Up to ``window.limit`` departments strictly after ``window.after``, in the order ``list_for_tenant`` uses.

        The company and the name search are conditions of the statement that cuts the page, so a page is full whenever
        enough departments match. The seek compares the lowered name and then the id, both folded by the database, so
        departments whose names fold alike neither repeat nor vanish across a boundary. One row past the page decides
        ``next_position``.
        """
        params: dict[str, object] = {"tenant": window.tenant_id, "lookahead": window.limit + 1}
        conditions = ""
        if window.search is not None:
            params["search"] = window.search
            conditions += "AND strpos(lower(name), lower(%(search)s::text)) > 0 "
        if window.after is not None:
            params.update(after_name=window.after.name, after_id=window.after.id)
            conditions += "AND (lower(name), id) > (lower(%(after_name)s::text), %(after_id)s) "
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id, tenant_id, name, description, created_at FROM local_departments "
                f"WHERE tenant_id = %(tenant)s {conditions}ORDER BY lower(name), id LIMIT %(lookahead)s",
                params,
            )
        departments = [OrgDepartmentRecord.from_row(row) for row in rows]
        kept = departments[: window.limit]
        last = kept[-1] if len(departments) > window.limit else None
        return DepartmentPage(kept, None if last is None else DepartmentPosition(name=last.name, id=last.id))

    async def list_assignments_for_users(self, tenant_id: UUID, user_ids: Sequence[UUID]) -> list[AssignmentOut]:
        if not user_ids:
            return []
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT user_id, tenant_id, department_id FROM local_department_memberships "
                "WHERE tenant_id = %(tenant)s AND user_id = ANY(%(users)s) ORDER BY user_id, department_id",
                {"tenant": tenant_id, "users": list(user_ids)},
            )
            return [AssignmentOut.model_validate(row) for row in rows]

    async def list_members(self, tenant_id: UUID, department_id: UUID) -> list[DepartmentMemberOut]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT u.id AS membership_id, u.display_name, NULLIF(u.avatar_url, '') AS avatar_url FROM users u "
                "JOIN local_department_memberships m ON m.user_id = u.id AND m.tenant_id = u.tenant_id "
                "JOIN local_departments d ON d.id = m.department_id AND d.tenant_id = m.tenant_id "
                "LEFT JOIN identities i ON i.id = u.identity_id "
                "WHERE d.id = %(department)s AND d.tenant_id = %(tenant)s "
                f"AND u.is_active IS TRUE AND u.role IN ('{UserRole.MEMBER}', '{UserRole.AGENT_ADMIN}') "
                "AND (i.id IS NULL OR (i.is_active IS TRUE AND i.is_platform_admin IS FALSE)) "
                "ORDER BY u.display_name, u.id",
                {"tenant": tenant_id, "department": department_id},
            )
            return [DepartmentMemberOut.model_validate(row) for row in rows]

    async def list_members_page(
        self, tenant_id: UUID, department_id: UUID, after: DepartmentMemberPosition | None, limit: int
    ) -> DepartmentMembersPage | None:
        """Up to ``limit`` eligible members strictly after ``after``, in the order ``list_members`` uses.

        The department row and its page come from one statement, so a department removed after the caller resolved
        it is None rather than an empty roster. The seek compares the display name and then the membership id, so
        equal names neither repeat nor vanish across a boundary. One row past the page decides ``next_position``.
        """
        params: dict[str, object] = {"tenant": tenant_id, "department": department_id, "lookahead": limit + 1}
        seek_sql = ""
        if after is not None:
            params.update(after_name=after.display_name, after_id=after.membership_id)
            seek_sql = "AND (u.display_name, u.id) > (%(after_name)s, %(after_id)s) "
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT page.membership_id, page.display_name, page.avatar_url FROM local_departments d LEFT JOIN LATERAL ("
                "SELECT u.id AS membership_id, u.display_name, NULLIF(u.avatar_url, '') AS avatar_url FROM users u "
                "JOIN local_department_memberships m ON m.user_id = u.id AND m.tenant_id = u.tenant_id "
                "LEFT JOIN identities i ON i.id = u.identity_id "
                "WHERE m.department_id = d.id AND m.tenant_id = d.tenant_id "
                f"AND u.is_active IS TRUE AND u.role IN ('{UserRole.MEMBER}', '{UserRole.AGENT_ADMIN}') "
                f"AND (i.id IS NULL OR (i.is_active IS TRUE AND i.is_platform_admin IS FALSE)) {seek_sql}"
                "ORDER BY u.display_name, u.id LIMIT %(lookahead)s) page ON TRUE "
                "WHERE d.id = %(department)s AND d.tenant_id = %(tenant)s "
                "ORDER BY page.display_name, page.membership_id",
                params,
            )
        if not rows:
            return None
        members = [DepartmentMemberOut.model_validate(row) for row in rows if row["membership_id"] is not None]
        kept = members[:limit]
        last = kept[-1] if len(members) > limit else None
        return DepartmentMembersPage(
            kept,
            None
            if last is None
            else DepartmentMemberPosition(display_name=last.display_name, membership_id=last.membership_id),
        )

    async def replace_assignments(self, assignment: AssignmentsOut) -> None:
        async with self.session() as db:
            await db.execute(
                "DELETE FROM local_department_memberships WHERE user_id = %(user)s AND tenant_id = %(tenant)s",
                {"user": assignment.user_id, "tenant": assignment.tenant_id},
            )
            if assignment.department_ids:
                await db.execute(
                    "INSERT INTO local_department_memberships (user_id, tenant_id, department_id) "
                    "SELECT %(user)s, %(tenant)s, department_id FROM unnest(%(departments)s::uuid[]) AS department_id",
                    {
                        "user": assignment.user_id,
                        "tenant": assignment.tenant_id,
                        "departments": assignment.department_ids,
                    },
                )

    async def grant_agents_for_user(self, user_id: UUID) -> set[UUID]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT DISTINCT a.id FROM local_department_memberships m "
                "JOIN agent_permissions p ON p.scope_type = 'department' AND p.scope_id = m.department_id "
                "JOIN agents a ON a.id = p.agent_id AND a.tenant_id = m.tenant_id "
                "WHERE m.user_id = %(user)s",
                {"user": user_id},
            )
            return {uuid_from_row(row["id"]) for row in rows}

    async def member_user_ids(self, department: OrgDepartmentRecord) -> set[UUID]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT user_id FROM local_department_memberships "
                "WHERE tenant_id = %(tenant)s AND department_id = %(department)s",
                {"tenant": department.tenant_id, "department": department.id},
            )
            return {uuid_from_row(row["user_id"]) for row in rows}

    async def grant_agents_for_department(self, department: OrgDepartmentRecord) -> set[UUID]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT DISTINCT a.id FROM agents a JOIN agent_permissions p ON p.agent_id = a.id "
                "WHERE a.tenant_id = %(tenant)s AND p.scope_type = 'department' AND p.scope_id = %(department)s",
                {"tenant": department.tenant_id, "department": department.id},
            )
            return {uuid_from_row(row["id"]) for row in rows}

    async def deletion_preview(self, tenant_id: UUID, department_id: UUID) -> DepartmentDeletionPreviewOut | None:
        async with self.session() as db:
            row = await db.fetchone(
                "SELECT (SELECT count(*) FROM local_department_memberships m "
                "WHERE m.tenant_id = d.tenant_id AND m.department_id = d.id) AS membership_count, "
                "(SELECT count(*) FROM agent_permissions p JOIN agents a ON a.id = p.agent_id "
                "WHERE a.tenant_id = d.tenant_id AND p.scope_type = 'department' "
                "AND p.scope_id = d.id) AS agent_grant_count "
                "FROM local_departments d WHERE d.tenant_id = %(tenant)s AND d.id = %(department)s",
                {"tenant": tenant_id, "department": department_id},
            )
            return None if row is None else DepartmentDeletionPreviewOut.model_validate(row)

    async def delete_department(self, department: OrgDepartmentRecord) -> None:
        async with self.session() as db:
            params = {"tenant": department.tenant_id, "department": department.id}
            await db.execute(
                "DELETE FROM agent_permissions p USING agents a "
                "WHERE p.agent_id = a.id AND a.tenant_id = %(tenant)s "
                "AND p.scope_type = 'department' AND p.scope_id = %(department)s",
                params,
            )
            await db.execute(
                "DELETE FROM local_department_memberships "
                "WHERE tenant_id = %(tenant)s AND department_id = %(department)s",
                params,
            )
            await db.execute(
                "DELETE FROM local_departments WHERE tenant_id = %(tenant)s AND id = %(department)s", params
            )

    async def merge_preview(
        self, source: OrgDepartmentRecord, destination: OrgDepartmentRecord
    ) -> DepartmentMergeState:
        async with self.session() as db:
            rows = await db.fetchall(
                "WITH members AS (SELECT user_id, bool_or(department_id = %(source)s) AS source, "
                "bool_or(department_id = %(destination)s) AS destination FROM local_department_memberships "
                "WHERE tenant_id = %(tenant)s AND department_id IN (%(source)s, %(destination)s) GROUP BY user_id), "
                "grants AS (SELECT a.id, bool_or(p.scope_id = %(source)s) AS source, "
                "bool_or(p.scope_id = %(destination)s) AS destination FROM agent_permissions p "
                "JOIN agents a ON a.id = p.agent_id WHERE a.tenant_id = %(tenant)s AND a.access_mode = 'custom' "
                f"AND p.scope_type = 'department' AND p.access_level = '{PermissionAccessLevel.USE}' "
                "AND p.scope_id IN (%(source)s, %(destination)s) GROUP BY a.id) "
                "SELECT user_id AS id, source, destination, true AS membership FROM members "
                "UNION ALL SELECT id, source, destination, false AS membership FROM grants",
                {"tenant": source.tenant_id, "source": source.id, "destination": destination.id},
            )
            return DepartmentMergeState(
                source=source,
                destination=destination,
                source_members=frozenset(
                    uuid_from_row(row["id"]) for row in rows if row["membership"] and row["source"]
                ),
                destination_members=frozenset(
                    uuid_from_row(row["id"]) for row in rows if row["membership"] and row["destination"]
                ),
                source_grants=frozenset(
                    uuid_from_row(row["id"]) for row in rows if not row["membership"] and row["source"]
                ),
                destination_grants=frozenset(
                    uuid_from_row(row["id"]) for row in rows if not row["membership"] and row["destination"]
                ),
            )

    async def merge_departments(self, source: OrgDepartmentRecord, destination: OrgDepartmentRecord) -> None:
        async with self.session() as db:
            params = {"tenant": source.tenant_id, "source": source.id, "destination": destination.id}
            await db.execute(
                "INSERT INTO local_department_memberships (user_id, tenant_id, department_id) "
                "SELECT user_id, tenant_id, %(destination)s FROM local_department_memberships "
                "WHERE tenant_id = %(tenant)s AND department_id = %(source)s "
                "ON CONFLICT (user_id, department_id) DO NOTHING",
                params,
            )
            await db.execute(
                "INSERT INTO agent_permissions (id, agent_id, scope_type, scope_id, access_level) "
                f"SELECT gen_random_uuid(), a.id, 'department', %(destination)s, '{PermissionAccessLevel.USE}' FROM agent_permissions p "
                "JOIN agents a ON a.id = p.agent_id WHERE a.tenant_id = %(tenant)s AND a.access_mode = 'custom' "
                f"AND p.scope_type = 'department' AND p.scope_id = %(source)s AND p.access_level = '{PermissionAccessLevel.USE}' "
                "ON CONFLICT (agent_id, scope_id) WHERE scope_type = 'department' DO NOTHING",
                params,
            )
            await self.delete_department(source)

    async def has_agent_access(self, user_id: UUID, agent_id: UUID) -> bool:
        async with self.session() as db:
            return bool(
                await db.fetchval(
                    "SELECT 1 FROM users u JOIN local_department_memberships m "
                    "ON m.user_id = u.id AND m.tenant_id = u.tenant_id "
                    "JOIN local_departments d ON d.id = m.department_id AND d.tenant_id = m.tenant_id "
                    "JOIN agent_permissions p ON p.scope_type = 'department' AND p.scope_id = d.id "
                    f"AND p.access_level = '{PermissionAccessLevel.USE}' JOIN agents a ON a.id = p.agent_id AND a.tenant_id = u.tenant_id "
                    "WHERE u.id = %(user)s AND u.is_active IS TRUE AND a.id = %(agent)s "
                    "AND a.access_mode = 'custom' LIMIT 1",
                    {"user": user_id, "agent": agent_id},
                )
            )

    async def accessible_agent_ids(self, user_id: UUID, agent_ids: Sequence[UUID]) -> set[UUID]:
        """Batched ``has_agent_access``: the subset of ``agent_ids`` the user reaches through a department."""
        return {agent_id for _, agent_id in await self.accessible_agent_pairs([user_id], agent_ids)}

    async def accessible_agent_pairs(
        self, user_ids: Sequence[UUID], agent_ids: Sequence[UUID]
    ) -> set[tuple[UUID, UUID]]:
        """Batched ``has_agent_access`` over users and agents: every (user, agent) reached through a department.

        The cross product of the two lists is searched, so callers look up only the pairs they asked about.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT DISTINCT u.id AS user_id, a.id AS agent_id FROM users u JOIN local_department_memberships m "
                "ON m.user_id = u.id AND m.tenant_id = u.tenant_id "
                "JOIN local_departments d ON d.id = m.department_id AND d.tenant_id = m.tenant_id "
                "JOIN agent_permissions p ON p.scope_type = 'department' AND p.scope_id = d.id "
                f"AND p.access_level = '{PermissionAccessLevel.USE}' JOIN agents a ON a.id = p.agent_id AND a.tenant_id = u.tenant_id "
                "WHERE u.id = ANY(%(users)s) AND u.is_active IS TRUE AND a.id = ANY(%(ids)s) "
                "AND a.access_mode = 'custom'",
                {"users": list(user_ids), "ids": list(agent_ids)},
            )
            return {(uuid_from_row(row["user_id"]), uuid_from_row(row["agent_id"])) for row in rows}

    async def accessible_user_ids(self, agent_id: UUID) -> set[UUID]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT DISTINCT u.id FROM users u JOIN local_department_memberships m "
                "ON m.user_id = u.id AND m.tenant_id = u.tenant_id "
                "JOIN local_departments d ON d.id = m.department_id AND d.tenant_id = m.tenant_id "
                "JOIN agent_permissions p ON p.scope_type = 'department' AND p.scope_id = d.id "
                f"AND p.access_level = '{PermissionAccessLevel.USE}' JOIN agents a ON a.id = p.agent_id AND a.tenant_id = u.tenant_id "
                "WHERE a.id = %(agent)s AND a.access_mode = 'custom' AND u.is_active IS TRUE",
                {"agent": agent_id},
            )
            return {uuid_from_row(row["id"]) for row in rows}


org_department_dao = OrgDepartmentDAO()
