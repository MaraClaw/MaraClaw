"""DAO for org_members table"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import ClassVar, Final, final
from uuid import UUID

from app.core.json_types import (
    str_from_row,
    str_from_row_opt,
    uuid_from_row,
    uuid_from_row_opt,
)
from app.dao.base import BaseDAO
from app.dao.org_member_page import OrgMemberPage, OrgMemberPosition, PermissionCandidateWindow
from app.records.org import OrgMemberRecord

_COLUMNS = (
    "id",
    "open_id",
    "unionid",
    "external_id",
    "provider_id",
    "name",
    "name_translit_full",
    "name_translit_initial",
    "email",
    "avatar_url",
    "title",
    "phone",
    "status",
    "tenant_id",
    "user_id",
)
_CANDIDATE_SEARCH: Final = (
    "strpos(lower(name), lower(%(search)s::text)) > 0 "
    "OR strpos(lower(email), lower(%(search)s::text)) > 0 "
    "OR strpos(lower(name_translit_full), lower(%(search)s::text)) > 0 "
    "OR strpos(lower(name_translit_initial), lower(%(search)s::text)) > 0 "
    "OR EXISTS (SELECT 1 FROM users u JOIN identities i ON i.id = u.identity_id "
    "WHERE u.id = org_members.user_id AND strpos(lower(i.email), lower(%(search)s::text)) > 0)"
)
"""A literal, case-insensitive piece of what a candidate is shown by: ``%``, ``_`` and the backslash match themselves.

A record linked without an address is shown with its account's email, so that one is searched too.
"""


@final
class OrgMemberDAO(BaseDAO[OrgMemberRecord]):
    """DAO for OrgMember records."""

    table: ClassVar[str] = "org_members"
    columns: ClassVar[tuple[str, ...]] = _COLUMNS
    record_factory = staticmethod(OrgMemberRecord.from_row)

    async def find_unbound_by_email(self, email: str, tenant_id: UUID) -> OrgMemberRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM org_members "
                "WHERE email = %(email)s AND tenant_id = %(tenant_id)s AND user_id IS NULL LIMIT 1",
                {"email": email, "tenant_id": tenant_id},
            )
            return OrgMemberRecord.from_row(row) if row is not None else None

    async def find_unbound_by_phone(self, phone: str, tenant_id: UUID) -> OrgMemberRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM org_members "
                "WHERE phone = %(phone)s AND tenant_id = %(tenant_id)s AND user_id IS NULL LIMIT 1",
                {"phone": phone, "tenant_id": tenant_id},
            )
            return OrgMemberRecord.from_row(row) if row is not None else None

    async def get_by_user_and_provider(
        self,
        user_id: UUID,
        tenant_id: UUID,
        provider_id: UUID,
    ) -> OrgMemberRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM org_members "
                "WHERE user_id = %(user_id)s AND tenant_id = %(tenant_id)s "
                "AND provider_id = %(provider_id)s LIMIT 1",
                {"user_id": user_id, "tenant_id": tenant_id, "provider_id": provider_id},
            )
            return OrgMemberRecord.from_row(row) if row is not None else None

    async def find_unbound_by_email_and_provider(
        self,
        email: str,
        tenant_id: UUID,
        provider_id: UUID,
    ) -> OrgMemberRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM org_members "
                "WHERE email = %(email)s AND tenant_id = %(tenant_id)s "
                "AND provider_id = %(provider_id)s AND user_id IS NULL LIMIT 1",
                {"email": email, "tenant_id": tenant_id, "provider_id": provider_id},
            )
            return OrgMemberRecord.from_row(row) if row is not None else None

    async def find_unbound_by_phone_and_provider(
        self,
        phone: str,
        tenant_id: UUID,
        provider_id: UUID,
    ) -> OrgMemberRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM org_members "
                "WHERE phone = %(phone)s AND tenant_id = %(tenant_id)s "
                "AND provider_id = %(provider_id)s AND user_id IS NULL LIMIT 1",
                {"phone": phone, "tenant_id": tenant_id, "provider_id": provider_id},
            )
            return OrgMemberRecord.from_row(row) if row is not None else None

    async def get_by_user_and_tenant_and_provider(
        self,
        user_id: UUID,
        tenant_id: UUID,
        provider_id: UUID,
    ) -> Sequence[OrgMemberRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM org_members "
                "WHERE user_id = %(user_id)s AND tenant_id = %(tenant_id)s "
                "AND provider_id = %(provider_id)s",
                {"user_id": user_id, "tenant_id": tenant_id, "provider_id": provider_id},
            )
            return [OrgMemberRecord.from_row(row) for row in rows]

    async def update_fields(self, member_id: UUID, fields: Mapping[str, object]) -> OrgMemberRecord | None:
        """Update selected columns for one org member."""
        member = await self.get(member_id)
        if member is None:
            return None
        return await self.update(db_obj=member, obj_in=fields)

    async def find_active_by_provider_field(
        self,
        provider_id: UUID,
        field: str,
        value: str,
    ) -> OrgMemberRecord | None:
        """Find an active org member by provider and one identity field."""
        if field not in {"unionid", "open_id", "external_id"}:
            raise ValueError(f"unsupported identity field: {field}")
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM org_members "
                f"WHERE provider_id = %(provider_id)s AND status = 'active' AND {field} = %(value)s "
                "LIMIT 1",
                {"provider_id": provider_id, "value": value},
            )
            return OrgMemberRecord.from_row(row) if row is not None else None

    async def list_by_user_and_provider(
        self,
        user_id: UUID,
        provider_id: UUID,
    ) -> Sequence[OrgMemberRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM org_members "
                "WHERE user_id = %(user_id)s AND provider_id = %(provider_id)s",
                {"user_id": user_id, "provider_id": provider_id},
            )
            return [OrgMemberRecord.from_row(row) for row in rows]

    async def find_active_by_any_ids(
        self,
        *,
        provider_id: UUID,
        unionid: str | None = None,
        open_id: str | None = None,
        external_id: str | None = None,
    ) -> OrgMemberRecord | None:
        """Find active member matching any of the provided identity fields.

        Prefers rows already linked to a platform user, then the lowest member ID.
        """
        or_parts: list[str] = []
        params: dict[str, object] = {"provider_id": provider_id}
        if unionid not in (None, ""):
            or_parts.append("unionid = %(unionid)s")
            params["unionid"] = unionid
        if open_id not in (None, ""):
            or_parts.append("open_id = %(open_id)s")
            params["open_id"] = open_id
        if external_id not in (None, ""):
            or_parts.append("external_id = %(external_id)s")
            params["external_id"] = external_id
        if not or_parts:
            return None
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM org_members "
                "WHERE provider_id = %(provider_id)s AND status = 'active' "
                f"AND ({' OR '.join(or_parts)}) "
                "ORDER BY (user_id IS NOT NULL) DESC, id ASC "
                "LIMIT 1",
                params,
            )
            return OrgMemberRecord.from_row(row) if row is not None else None

    async def find_related_to_agent_by_name(self, agent_id: UUID, name: str) -> OrgMemberRecord | None:
        """Find an org member linked to an agent via agent_relationships by display name."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list('m')} FROM org_members m "
                "JOIN agent_relationships r ON r.member_id = m.id "
                "WHERE r.agent_id = %(agent_id)s AND m.name = %(name)s LIMIT 1",
                {"agent_id": agent_id, "name": name},
            )
            return OrgMemberRecord.from_row(row) if row is not None else None

    async def names_for_ids(self, member_ids: Sequence[UUID]) -> dict[UUID, str]:
        if not member_ids:
            return {}
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id, name FROM org_members WHERE id = ANY(%(ids)s)",
                {"ids": list(member_ids)},
            )
            return {uuid_from_row(row["id"]): str_from_row(row.get("name")) for row in rows}

    async def get_user_id(self, member_id: UUID) -> UUID | None:
        async with self.session() as db:
            return uuid_from_row_opt(
                await db.fetchval(
                    "SELECT user_id FROM org_members WHERE id = %(id)s",
                    {"id": member_id},
                )
            )

    async def unbind_user_from_tenant(self, user_id: UUID, tenant_id: UUID) -> None:
        """Drop identity links when a member leaves this organization."""
        async with self.session() as db:
            await db.execute(
                "UPDATE org_members SET user_id = NULL " + "WHERE user_id = %(user_id)s AND tenant_id = %(tenant_id)s",
                {"user_id": user_id, "tenant_id": tenant_id},
            )

    async def get_active_by_user_and_tenant(self, user_id: UUID, tenant_id: UUID) -> OrgMemberRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM org_members "
                "WHERE user_id = %(user_id)s AND tenant_id = %(tenant_id)s AND status = 'active' LIMIT 1",
                {"user_id": user_id, "tenant_id": tenant_id},
            )
            return OrgMemberRecord.from_row(row) if row is not None else None

    async def list_active_filtered(
        self,
        *,
        tenant_id: UUID | None = None,
        provider_id: UUID | None = None,
        search: str | None = None,
        limit: int = 100,
    ) -> list[tuple[OrgMemberRecord, str | None, str | None]]:
        """Search active identities with provider labels for contacts and OKR owners."""
        params: dict[str, object] = {"limit": limit}
        clauses = ["m.status = 'active'"]
        if tenant_id is not None:
            clauses.append("m.tenant_id = %(tenant_id)s")
            params["tenant_id"] = tenant_id
        if provider_id is not None:
            clauses.append("m.provider_id = %(provider_id)s")
            params["provider_id"] = provider_id
        if search not in (None, ""):
            params["search"] = f"%{search}%"
            clauses.append(
                "(m.name ILIKE %(search)s OR m.name_translit_full ILIKE %(search)s "
                "OR m.name_translit_initial ILIKE %(search)s)"
            )
        where = " AND ".join(clauses)
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('m')}, "
                "p.name AS provider_name, p.provider_type AS provider_type "
                "FROM org_members m "
                "LEFT JOIN identity_providers p ON p.id = m.provider_id "
                f"WHERE {where} ORDER BY m.name LIMIT %(limit)s",
                params,
            )
            return [
                (
                    OrgMemberRecord.from_row(row),
                    str_from_row_opt(row.get("provider_name")),
                    str_from_row_opt(row.get("provider_type")),
                )
                for row in rows
            ]

    async def list_permission_candidates(self, window: PermissionCandidateWindow) -> OrgMemberPage:
        """Active org members for the agent permission candidate picker by name, then id, one per person.

        Someone linked through several identity providers has a member record for each: the first by name among those
        the search matches stands for them, so a page counts people. Unlinked records stay separate. The seek runs over
        the records already chosen: inside the choice, a person's later record would list them again on a later page.
        One row past the page decides ``next_position``.
        """
        params: dict[str, object] = {"tenant_id": window.tenant_id, "lookahead": window.limit + 1}
        search_sql = seek_sql = ""
        if window.search is not None:
            params["search"] = window.search
            search_sql = f" AND ({_CANDIDATE_SEARCH})"
        if window.after is not None:
            params.update(after_name=window.after.name, after_id=window.after.id)
            seek_sql = " AND (name, id) > (%(after_name)s::text, %(after_id)s)"
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM ("
                f"SELECT {self._select_list()}, "
                "row_number() OVER (PARTITION BY COALESCE(user_id, id) ORDER BY name, id) AS record_rank "
                "FROM org_members "
                f"WHERE tenant_id = %(tenant_id)s AND status = 'active'{search_sql}"
                f") people WHERE record_rank = 1{seek_sql} ORDER BY name, id LIMIT %(lookahead)s",
                params,
            )
        members = [OrgMemberRecord.from_row(row) for row in rows]
        kept = members[: window.limit]
        last = kept[-1] if len(members) > window.limit else None
        return OrgMemberPage(kept, None if last is None else OrgMemberPosition(name=last.name, id=last.id))

    async def list_relationship_candidates(
        self,
        *,
        tenant_id: UUID,
        search: str | None = None,
        allowed_user_ids: Sequence[UUID] | None = None,
        limit: int = 200,
    ) -> list[tuple[OrgMemberRecord, str | None, str | None, UUID | None]]:
        """Active org members eligible for agent human relationships.

        Returns (member, provider_name, provider_type, linked_user_id) tuples.
        linked_user_id is only set when the platform user is active in the same tenant. The member's avatar is that
        user's, never the photo the identity provider sent.
        """
        params: dict[str, object] = {"tenant_id": tenant_id, "limit": limit}
        search_sql = ""
        if search not in (None, ""):
            params["search"] = f"%{search}%"
            search_sql = (
                " AND ("
                "m.name ILIKE %(search)s OR m.name_translit_full ILIKE %(search)s "
                "OR m.name_translit_initial ILIKE %(search)s OR m.email ILIKE %(search)s"
                ")"
            )
        allowed_sql = ""
        if allowed_user_ids is not None:
            params["allowed_user_ids"] = list(allowed_user_ids)
            allowed_sql = " AND (m.user_id IS NULL OR lu.id = ANY(%(allowed_user_ids)s))"
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('m')}, "
                "p.name AS provider_name, p.provider_type AS provider_type, "
                "lu.id AS linked_user_id, lu.avatar_url AS linked_avatar_url "
                "FROM org_members m "
                "LEFT JOIN identity_providers p ON p.id = m.provider_id "
                "LEFT JOIN users lu ON lu.id = m.user_id "
                "AND lu.tenant_id = %(tenant_id)s AND lu.is_active IS TRUE "
                "WHERE m.tenant_id = %(tenant_id)s AND m.status = 'active' "
                "AND (m.user_id IS NULL OR lu.id IS NOT NULL)"
                f"{search_sql}{allowed_sql} "
                "ORDER BY m.name LIMIT %(limit)s",
                params,
            )
            return [
                (
                    replace(OrgMemberRecord.from_row(row), avatar_url=str_from_row(row["linked_avatar_url"]) or None),
                    str_from_row_opt(row.get("provider_name")),
                    str_from_row_opt(row.get("provider_type")),
                    uuid_from_row_opt(row.get("linked_user_id")),
                )
                for row in rows
            ]


org_member_dao = OrgMemberDAO()
