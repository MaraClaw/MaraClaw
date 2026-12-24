"""DAO for users table"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, final, override
from uuid import UUID, uuid4

from app.core.cache_contracts import SessionCacheObservation
from app.core.domain.avatars import UserAvatar
from app.core.domain.users import UserRole
from app.core.json_types import (
    int_from_row,
    str_from_row,
    str_from_row_opt,
    uuid_from_row,
    uuid_from_row_opt,
    uuid_list_from_rows,
)
from app.core.session_cache import (
    bump_user_session,
    bump_user_sessions,
    lookup_cached_user,
    set_cached_user,
)
from app.core.single_flight import SingleFlight
from app.dao.avatar_dao import builtin_avatar_url
from app.dao.base import BaseDAO, as_uuid
from app.dao.board_release_sql import release_user_from_boards
from app.dao.mention_patterns import like_patterns
from app.dao.projection_contracts import UserGenerationsProjection, UserNameAvatarProjection
from app.records.identity import IdentityRecord
from app.records.user import UserRecord

_USER_COLUMNS = (
    "id",
    "identity_id",
    "tenant_id",
    "display_name",
    "avatar_url",
    "title",
    "timezone",
    "role",
    "is_active",
    "registration_source",
    "created_at",
    "updated_at",
    "quota_message_limit",
    "quota_message_period",
    "quota_messages_used",
    "quota_period_start",
    "quota_max_agents",
    "quota_agent_ttl_hours",
    "is_genesis",
)

_IDENTITY_COLUMNS = (
    "id",
    "email",
    "phone",
    "password_hash",
    "is_active",
    "is_platform_admin",
    "email_verified",
    "must_change_password",
    "created_at",
    "updated_at",
)

_USER_PAGE_ROLE_RANK = f"CASE WHEN u.role IN ('{UserRole.MEMBER}', '{UserRole.AGENT_ADMIN}') THEN 1 ELSE 0 END"


@dataclass(frozen=True, slots=True)
class UserPagePosition:
    role_rank: int
    created_at: datetime | None
    user_id: UUID


@dataclass(frozen=True, slots=True)
class UserPageFilter:
    """Optional page restrictions: eligible_roles requires a listed role, an active membership and an active identity."""

    eligible_roles: tuple[str, ...] | None = None
    exclude_user_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class DirectoryPagePosition:
    display_name: str
    user_id: UUID


@dataclass(frozen=True, slots=True)
class FreshPrincipal:
    """A membership with its identity and both revocation counters, read together in one statement.

    Only ``UserDAO.get_fresh_principal`` builds it, and it never reaches a cache. ``UserRecord`` stays the snapshot
    shape without counters, so a cached principal cannot stand in for one. ``generations`` is ``None`` when the
    membership has no identity row to count.
    """

    user: UserRecord
    generations: UserGenerationsProjection | None


_DIRECTORY_SEARCH_SQL = (
    "("
    + " OR ".join(
        f"{expression} ILIKE %(search)s ESCAPE E'\\\\'"
        for expression in ("u.display_name", "i.email", "u.title", "u.role::text")
    )
    + ")"
)


def _user_record_from_row(row: Mapping[str, object]) -> UserRecord:
    return UserRecord.from_row(row)


def _user_from_joined_row(row: Mapping[str, object]) -> UserRecord:
    identity = None
    if row.get("i_id") is not None:
        identity = IdentityRecord.from_row(
            {
                "id": row["i_id"],
                "email": row.get("i_email"),
                "phone": row.get("i_phone"),
                "password_hash": row.get("i_password_hash"),
                "is_active": row.get("i_is_active"),
                "is_platform_admin": row.get("i_is_platform_admin"),
                "email_verified": row.get("i_email_verified"),
                "must_change_password": row.get("i_must_change_password"),
                "created_at": row.get("i_created_at"),
                "updated_at": row.get("i_updated_at"),
            }
        )
    user_row = {col: row.get(col) for col in _USER_COLUMNS}
    return UserRecord.from_row(user_row, identity=identity)


_loads: SingleFlight[tuple[UUID, SessionCacheObservation], UserRecord | None] = SingleFlight()


@final
class UserDAO(BaseDAO[UserRecord]):
    """DAO for User records handling tenant-scoped members."""

    table: ClassVar[str] = "users"
    columns: ClassVar[tuple[str, ...]] = _USER_COLUMNS
    update_side_effects: ClassVar[Mapping[str, str]] = {
        "is_active": (
            "membership_generation = membership_generation + "
            "CASE WHEN is_active AND NOT %(is_active)s THEN 1 ELSE 0 END"
        )
    }
    record_factory = staticmethod(_user_record_from_row)

    @override
    async def create(self, *, obj_in: Mapping[str, object]) -> UserRecord:
        user_id = uuid_from_row(obj_in["id"]) if "id" in obj_in else uuid4()
        avatar_url = builtin_avatar_url(UserAvatar.for_id(user_id))
        return await super().create(obj_in={"avatar_url": avatar_url, **obj_in, "id": user_id})

    def _identity_select(self) -> str:
        return ", ".join(f"i.{col} AS i_{col}" for col in _IDENTITY_COLUMNS)

    async def get_by_identity_and_tenant(self, identity_id: UUID, tenant_id: UUID | None) -> UserRecord | None:
        async with self.session() as db:
            if tenant_id is not None:
                row = await db.fetchone(
                    f"SELECT {self._select_list()} FROM users "
                    "WHERE identity_id = %(identity_id)s AND tenant_id = %(tenant_id)s LIMIT 1",
                    {"identity_id": identity_id, "tenant_id": tenant_id},
                )
            else:
                row = await db.fetchone(
                    f"SELECT {self._select_list()} FROM users "
                    "WHERE identity_id = %(identity_id)s AND tenant_id IS NULL LIMIT 1",
                    {"identity_id": identity_id},
                )
            return UserRecord.from_row(row) if row is not None else None

    async def get_by_identity_id(self, identity_id: UUID, include_identity: bool = False) -> Sequence[UserRecord]:
        async with self.session() as db:
            if include_identity:
                rows = await db.fetchall(
                    f"SELECT {self._select_list('u')}, {self._identity_select()} "
                    "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                    "WHERE u.identity_id = %(identity_id)s",
                    {"identity_id": identity_id},
                )
                return [_user_from_joined_row(row) for row in rows]
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM users WHERE identity_id = %(identity_id)s",
                {"identity_id": identity_id},
            )
            return [UserRecord.from_row(row) for row in rows]

    async def get_by_email_and_tenant(
        self, email: str, tenant_id: UUID | None, exclude_user_id: UUID | None = None
    ) -> UserRecord | None:
        params: dict[str, object] = {"email": email, "tenant_id": tenant_id}
        exclude_sql = ""
        if exclude_user_id is not None:
            exclude_sql = " AND u.id <> %(exclude_user_id)s"
            params["exclude_user_id"] = exclude_user_id
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list('u')} FROM users u "
                "JOIN identities i ON i.id = u.identity_id "
                "WHERE i.email = %(email)s AND u.tenant_id IS NOT DISTINCT FROM %(tenant_id)s"
                f"{exclude_sql} LIMIT 1",
                params,
            )
            return UserRecord.from_row(row) if row is not None else None

    async def get_by_phone_and_tenant(
        self, phone: str, tenant_id: UUID | None, exclude_user_id: UUID | None = None
    ) -> UserRecord | None:
        params: dict[str, object] = {"phone": phone, "tenant_id": tenant_id}
        exclude_sql = ""
        if exclude_user_id is not None:
            exclude_sql = " AND u.id <> %(exclude_user_id)s"
            params["exclude_user_id"] = exclude_user_id
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list('u')} FROM users u "
                "JOIN identities i ON i.id = u.identity_id "
                "WHERE i.phone = %(phone)s AND u.tenant_id IS NOT DISTINCT FROM %(tenant_id)s"
                f"{exclude_sql} LIMIT 1",
                params,
            )
            return UserRecord.from_row(row) if row is not None else None

    async def get_with_identity(self, user_id: UUID, *, fresh: bool = False) -> UserRecord | None:
        try:
            uid = as_uuid(user_id)
        except TypeError, ValueError:
            uid = None
        if uid is None or fresh:
            return await self._load_with_identity(user_id, None, fresh)
        lookup = await lookup_cached_user(uid, find_identity=self._identity_id_of)
        if lookup.user is not None:
            return lookup.user
        observed = lookup.observation
        if observed is not None:
            return await _loads.run((uid, observed), lambda: self._load_with_identity(user_id, observed, fresh))
        return await self._load_with_identity(user_id, None, fresh)

    async def _load_with_identity(
        self, user_id: UUID, observed: SessionCacheObservation | None, fresh: bool
    ) -> UserRecord | None:
        # Generations are observed before the row and the fill is written after the connection is back in the pool,
        # so no Redis call runs while a checkout is held.
        row = await self._fetch_with_identity(user_id)
        user = _user_from_joined_row(row) if row is not None else None
        if user is not None and not fresh:
            await set_cached_user(user, observed=observed)
        return user

    async def _fetch_with_identity(self, user_id: UUID, extra_columns: str = "") -> Mapping[str, object] | None:
        """The membership joined to its identity row (all of its columns), and ``extra_columns`` when given."""
        async with self.read_session() as db:
            return await db.fetchone(
                f"SELECT {self._select_list('u')}, {self._identity_select()}{extra_columns} "
                "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                "WHERE u.id = %(user_id)s LIMIT 1",
                {"user_id": user_id},
            )

    async def get_fresh_principal(self, user_id: UUID) -> FreshPrincipal | None:
        """The membership, its identity and both revocation counters from one SQL statement, never from a cache.

        What ``get_with_identity(fresh=True)`` and ``get_generations`` read in two statements, from one snapshot. It
        fills no session snapshot, and the counters stay beside the record rather than on it.
        """
        row = await self._fetch_with_identity(
            user_id,
            ", i.auth_generation AS i_auth_generation, u.membership_generation AS u_membership_generation",
        )
        if row is None:
            return None
        generations: UserGenerationsProjection | None = None
        if row.get("i_id") is not None:
            generations = {
                "auth_generation": int_from_row(row["i_auth_generation"]),
                "membership_generation": int_from_row(row["u_membership_generation"]),
            }
        return FreshPrincipal(_user_from_joined_row(row), generations)

    async def get_bearer_principal(self, user_id: UUID, *, fresh: bool) -> FreshPrincipal | None:
        """The fresh principal of a bearer check; without ``fresh`` its user also serves later reads of the request."""
        principal = await self.get_fresh_principal(user_id)
        if principal is not None and not fresh:
            await set_cached_user(principal.user)
        return principal

    async def _identity_id_of(self, user_id: UUID) -> UUID | None:
        async with self.read_session() as db:
            return uuid_from_row_opt(
                await db.fetchval("SELECT identity_id FROM users WHERE id = %(id)s", {"id": user_id})
            )

    async def charge_message_quota(self, user_id: UUID) -> int | None:
        """Atomically reset an elapsed period and admit one message below the limit."""
        reset_period = """
            quota_message_period <> 'permanent'
            AND (
                quota_period_start IS NULL
                OR now() >= quota_period_start + CASE quota_message_period
                    WHEN 'daily' THEN interval '1 day'
                    WHEN 'weekly' THEN interval '7 days'
                    WHEN 'monthly' THEN interval '30 days'
                END
            )
        """
        async with self.session() as db:
            row = await db.fetchone(
                f"""
                UPDATE users
                SET quota_messages_used = CASE WHEN {reset_period} THEN 0 ELSE quota_messages_used END + 1,
                    quota_period_start = CASE WHEN {reset_period} THEN now() ELSE quota_period_start END
                WHERE id = %(id)s
                    AND CASE WHEN {reset_period} THEN 0 ELSE quota_messages_used END < quota_message_limit
                RETURNING quota_messages_used
                """,
                {"id": user_id},
            )
            return int_from_row(row["quota_messages_used"]) if row is not None else None

    async def get_membership_generation(self, user_id: UUID) -> int | None:
        """Read the revocation counter from SQL; never from the session snapshot, which does not carry it."""
        async with self.read_session() as db:
            row = await db.fetchone(
                "SELECT membership_generation FROM users WHERE id = %(user_id)s", {"user_id": user_id}
            )
            return int_from_row(row["membership_generation"]) if row is not None else None

    async def get_generations(self, user_id: UUID, identity_id: UUID) -> UserGenerationsProjection | None:
        """Both revocation counters from SQL in one statement; None unless the membership still has this identity."""
        async with self.read_session() as db:
            row = await db.fetchone(
                "SELECT i.auth_generation, u.membership_generation FROM users u "
                "JOIN identities i ON i.id = u.identity_id "
                "WHERE u.id = %(user_id)s AND i.id = %(identity_id)s",
                {"user_id": user_id, "identity_id": identity_id},
            )
            if row is None:
                return None
            return {
                "auth_generation": int_from_row(row["auth_generation"]),
                "membership_generation": int_from_row(row["membership_generation"]),
            }

    async def get_mint_generations(
        self, user_id: UUID, identity_id: UUID | None = None
    ) -> UserGenerationsProjection | None:
        """Both revocation counters for a new token, in one statement; None without an identity to count.

        With ``identity_id`` the subject may have no membership yet, which counts from 0.
        """
        async with self.read_session() as db:
            if identity_id is None:
                row = await db.fetchone(
                    "SELECT i.auth_generation, u.membership_generation "
                    "FROM users u JOIN identities i ON i.id = u.identity_id "
                    "WHERE u.id = %(user_id)s",
                    {"user_id": user_id},
                )
            else:
                row = await db.fetchone(
                    "SELECT i.auth_generation, COALESCE(u.membership_generation, 0) AS membership_generation "
                    "FROM identities i LEFT JOIN users u ON u.id = %(user_id)s "
                    "WHERE i.id = %(identity_id)s",
                    {"user_id": user_id, "identity_id": identity_id},
                )
            if row is None:
                return None
            return {
                "auth_generation": int_from_row(row["auth_generation"]),
                "membership_generation": int_from_row(row["membership_generation"]),
            }

    @override
    async def update(self, *, db_obj: UserRecord, obj_in: Mapping[str, object]) -> UserRecord:
        if not {"tenant_id", "role", "is_active", "identity_id"}.intersection(obj_in):
            updated = await super().update(db_obj=db_obj, obj_in=obj_in)
            await bump_user_session(updated.id)
            return updated
        from app.core.acl_locks import invalidate_tenant_agents, lock_tenants, lock_user
        from app.db.session import optional_connection_ctx

        async with optional_connection_ctx() as db:
            target: object = obj_in.get("tenant_id", db_obj.tenant_id)
            target_tenant = uuid_from_row(target) if target is not None else None
            if db is not None:
                await lock_tenants(db, (db_obj.tenant_id, target_tenant))
                await lock_user(db, db_obj.id, db_obj.tenant_id)
                if "is_active" in obj_in or target_tenant != db_obj.tenant_id:
                    await db.execute(
                        "DELETE FROM tenant_suspended_memberships WHERE user_id = %(id)s", {"id": db_obj.id}
                    )
                if target_tenant != db_obj.tenant_id or (
                    "role" in obj_in and obj_in["role"] not in (UserRole.MEMBER, UserRole.AGENT_ADMIN)
                ):
                    await db.execute(
                        "DELETE FROM local_department_memberships WHERE user_id = %(id)s", {"id": db_obj.id}
                    )
                if db_obj.tenant_id is not None and target_tenant != db_obj.tenant_id:
                    await release_user_from_boards(db, db_obj.id, db_obj.tenant_id)
            updated = await super().update(db_obj=db_obj, obj_in=obj_in)
            await bump_user_session(updated.id)
            if db is not None and {"tenant_id", "role", "is_active"}.intersection(obj_in):
                for tenant_id in {db_obj.tenant_id, updated.tenant_id}:
                    await invalidate_tenant_agents(db, tenant_id)
            return updated

    @override
    async def delete(self, *, record_id: UUID) -> UserRecord | None:
        from app.core.acl_locks import invalidate_tenant_agents, lock_tenants, lock_user
        from app.db.session import optional_connection_ctx

        async with optional_connection_ctx() as db:
            user = await self.get(record_id)
            if user is None:
                return None
            if db is not None:
                await lock_tenants(db, (user.tenant_id,))
                await lock_user(db, record_id, user.tenant_id)
                await invalidate_tenant_agents(db, user.tenant_id)
            deleted = await super().delete(record_id=record_id)
            if deleted is not None:
                await bump_user_session(deleted.id)
            return deleted

    async def get_representative_user_for_identity(self, identity_id: UUID) -> UserRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM users "
                "WHERE identity_id = %(identity_id)s "
                "ORDER BY created_at DESC NULLS LAST LIMIT 1",
                {"identity_id": identity_id},
            )
            return UserRecord.from_row(row) if row is not None else None

    async def list_active_ids_for_tenant(self, tenant_id: UUID) -> Sequence[UUID]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id FROM users WHERE tenant_id = %(tenant_id)s AND is_active IS TRUE",
                {"tenant_id": tenant_id},
            )
            return uuid_list_from_rows(rows)

    async def clear_suspension_mark(self, user: UserRecord) -> UserRecord | None:
        from app.core.acl_locks import lock_tenants, lock_user

        async with self.session() as db:
            await lock_tenants(db, (user.tenant_id,))
            await lock_user(db, user.id, user.tenant_id)
            current = await self.get_with_identity(user.id, fresh=True)
            await db.execute("DELETE FROM tenant_suspended_memberships WHERE user_id = %(id)s", {"id": user.id})
            return current

    async def count_suspended_for_tenant(self, tenant_id: UUID) -> int:
        async with self.session() as db:
            count = await db.fetchval(
                "SELECT COUNT(*) FROM tenant_suspended_memberships s JOIN users u ON u.id = s.user_id "
                "WHERE s.tenant_id = %(tenant_id)s AND u.tenant_id = s.tenant_id "
                f"AND u.is_active IS FALSE AND u.role <> '{UserRole.PLATFORM_ADMIN}'",
                {"tenant_id": tenant_id},
            )
            return int_from_row(count)

    async def deactivate_for_tenant(self, tenant_id: UUID) -> int:
        """Deactivate org members. Does not flip ``identities.is_active``."""
        async with self.session() as db:
            from app.core.acl_locks import invalidate_tenant_agents, lock_tenants

            await lock_tenants(db, (tenant_id,))
            rows = await db.fetchall(
                "UPDATE users SET is_active = FALSE, membership_generation = membership_generation + 1, "
                "updated_at = now() WHERE tenant_id = %(tenant_id)s AND is_active IS TRUE "
                "AND role <> %(platform_admin)s RETURNING id",
                {"tenant_id": tenant_id, "platform_admin": UserRole.PLATFORM_ADMIN},
            )
            await db.execute(
                "INSERT INTO tenant_suspended_memberships (tenant_id, user_id) "
                "SELECT %(tenant_id)s, unnest(%(ids)s::uuid[]) ON CONFLICT DO NOTHING",
                {"tenant_id": tenant_id, "ids": [row["id"] for row in rows]},
            )
            await invalidate_tenant_agents(db, tenant_id)
            await bump_user_sessions([row["id"] for row in rows])
            return len(rows)

    async def reactivate_for_tenant(self, tenant_id: UUID, *, limit: int | None = None) -> int:
        """Restore members deactivated with the tenant. Does not touch platform admins.

        ``limit`` is how many marked inactive memberships may come back (``None``: all). A capped company passes its
        free account slots under the tenant lock. Every mark is consumed, including memberships that cannot fit.
        Organization admins come first (genesis first), then recency, oldest account and id.
        """
        async with self.session() as db:
            from app.core.acl_locks import invalidate_tenant_agents, lock_tenants

            await lock_tenants(db, (tenant_id,))
            rows = await db.fetchall(
                "UPDATE users SET is_active = TRUE, updated_at = now() WHERE id IN ("
                "SELECT id FROM users WHERE tenant_id = %(tenant_id)s AND is_active IS FALSE "
                "AND role <> %(platform_admin)s "
                "AND EXISTS (SELECT 1 FROM tenant_suspended_memberships s "
                "WHERE s.tenant_id = %(tenant_id)s AND s.user_id = users.id) "
                f"ORDER BY (role = '{UserRole.ORG_ADMIN}') DESC, is_genesis DESC, updated_at DESC, created_at ASC, id "
                "LIMIT %(limit)s FOR UPDATE) RETURNING id",
                {"tenant_id": tenant_id, "platform_admin": UserRole.PLATFORM_ADMIN, "limit": limit},
            )
            await db.execute(
                "DELETE FROM tenant_suspended_memberships WHERE tenant_id = %(tenant_id)s", {"tenant_id": tenant_id}
            )
            await invalidate_tenant_agents(db, tenant_id)
            await bump_user_sessions([row["id"] for row in rows])
            return len(rows)

    async def list_active_for_tenant(
        self,
        tenant_id: UUID,
        *,
        exclude_user_id: UUID | None = None,
        include_identity: bool = False,
        order_by_display_name: bool = False,
    ) -> Sequence[UserRecord]:
        params: dict[str, object] = {"tenant_id": tenant_id}
        exclude_sql = ""
        if exclude_user_id is not None:
            exclude_sql = " AND u.id <> %(exclude_id)s"
            params["exclude_id"] = exclude_user_id
        order_sql = " ORDER BY u.display_name" if order_by_display_name else ""
        async with self.session() as db:
            if include_identity:
                rows = await db.fetchall(
                    f"SELECT {self._select_list('u')}, {self._identity_select()} "
                    "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                    f"WHERE u.tenant_id = %(tenant_id)s AND u.is_active IS TRUE{exclude_sql}{order_sql}",
                    params,
                )
                return [_user_from_joined_row(row) for row in rows]
            rows = await db.fetchall(
                f"SELECT {self._select_list('u')} FROM users u "
                f"WHERE u.tenant_id = %(tenant_id)s AND u.is_active IS TRUE{exclude_sql}{order_sql}",
                params,
            )
            return [UserRecord.from_row(row) for row in rows]

    async def find_active_by_mention_names(
        self, tokens: Collection[str], *, tenant_id: UUID | None, exclude_user_id: UUID | None
    ) -> dict[str, UserRecord]:
        """Active members that lowercased @mention tokens name, keyed by ``(display_name or "User").lower()``.

        One query whatever the roster size, with no identity join: an empty display name is the literal ``User``
        because the email fallback never ran. ILIKE returns a superset of the candidates (``mention_patterns``) and
        the exact rule stays that key in ``tokens``. Same-named members resolve to the oldest, then the lowest id.
        ``tenant_id=None`` keeps the database-wide scope and ``exclude_user_id`` is the author.
        """
        wanted = frozenset(tokens)
        if not wanted:
            return {}
        name_match = "u.display_name ILIKE ANY(%(patterns)s)"
        if "user" in wanted:
            name_match += " OR u.display_name = ''"
        clauses = ["u.is_active IS TRUE", f"({name_match})"]
        params: dict[str, object] = {"patterns": like_patterns(wanted)}
        if tenant_id is not None:
            clauses.append("u.tenant_id = %(tenant_id)s")
            params["tenant_id"] = tenant_id
        if exclude_user_id is not None:
            clauses.append("u.id <> %(exclude_user_id)s")
            params["exclude_user_id"] = exclude_user_id
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('u')} FROM users u WHERE {' AND '.join(clauses)} "
                "ORDER BY u.created_at ASC, u.id ASC",
                params,
            )
        found: dict[str, UserRecord] = {}
        for row in rows:
            key = (str_from_row(row["display_name"]) or "User").lower()
            if key in wanted and key not in found:
                found[key] = UserRecord.from_row(row)
        return found

    async def display_name_for_id(self, user_id: UUID) -> str | None:
        from app.core.row_memo import memo_get, memo_set
        from app.services.openclaw_hot_cache import get_cached_display_name, set_cached_display_name

        memo = memo_get("user_display", user_id)
        if isinstance(memo, str):
            return memo or None
        cached = get_cached_display_name(user_id)
        if cached is not None:
            return cached or None
        async with self.session() as db:
            name = str_from_row_opt(
                await db.fetchval(
                    "SELECT COALESCE(NULLIF(u.display_name, ''), NULLIF(i.email, ''), 'User') "
                    "FROM users u LEFT JOIN identities i ON i.id = u.identity_id WHERE u.id = %(id)s",
                    {"id": user_id},
                )
            )
        store = name or ""
        memo_set("user_display", user_id, store)
        set_cached_display_name(user_id, store)
        return name

    async def first_by_role(self, role: UserRole) -> UserRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM users WHERE role = %(role)s "
                "ORDER BY created_at ASC NULLS LAST LIMIT 1",
                {"role": role.value},
            )
            return UserRecord.from_row(row) if row is not None else None

    async def first_org_admin_for_tenant(self, tenant_id: UUID) -> UserRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM users "
                f"WHERE tenant_id = %(tenant_id)s AND role = '{UserRole.ORG_ADMIN}' "
                "ORDER BY created_at ASC NULLS LAST LIMIT 1",
                {"tenant_id": tenant_id},
            )
            return UserRecord.from_row(row) if row is not None else None

    async def count_by_role(self, role: UserRole) -> int:
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT COUNT(*) FROM users WHERE role = %(role)s",
                {"role": role.value},
            )
            return int_from_row(value)

    async def list_by_role(self, role: UserRole, *, include_identity: bool = True) -> Sequence[UserRecord]:
        async with self.session() as db:
            if include_identity:
                rows = await db.fetchall(
                    f"SELECT {self._select_list('u')}, {self._identity_select()} "
                    "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                    "WHERE u.role = %(role)s ORDER BY u.created_at ASC NULLS LAST",
                    {"role": role.value},
                )
                return [_user_from_joined_row(row) for row in rows]
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM users WHERE role = %(role)s ORDER BY created_at ASC NULLS LAST",
                {"role": role.value},
            )
            return [UserRecord.from_row(row) for row in rows]

    async def list_active_platform_admins(self) -> Sequence[UserRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('u')}, {self._identity_select()} "
                "FROM users u JOIN identities i ON i.id = u.identity_id "
                "WHERE u.role = %(role)s AND u.is_active IS TRUE AND i.is_active IS TRUE "
                "ORDER BY u.created_at ASC NULLS LAST, u.id ASC",
                {"role": UserRole.PLATFORM_ADMIN},
            )
            return [_user_from_joined_row(row) for row in rows]

    async def list_org_admins_for_tenant(
        self, tenant_id: UUID, *, include_identity: bool = True
    ) -> Sequence[UserRecord]:
        async with self.session() as db:
            if include_identity:
                rows = await db.fetchall(
                    f"SELECT {self._select_list('u')}, {self._identity_select()} "
                    "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                    f"WHERE u.tenant_id = %(tenant_id)s AND u.role = '{UserRole.ORG_ADMIN}' "
                    "ORDER BY u.created_at ASC NULLS LAST",
                    {"tenant_id": tenant_id},
                )
                return [_user_from_joined_row(row) for row in rows]
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM users "
                f"WHERE tenant_id = %(tenant_id)s AND role = '{UserRole.ORG_ADMIN}' "
                "ORDER BY created_at ASC NULLS LAST",
                {"tenant_id": tenant_id},
            )
            return [UserRecord.from_row(row) for row in rows]

    async def count_active_by_role(self, role: UserRole, *, tenant_id: UUID | None = None) -> int:
        params: dict[str, object] = {"role": role.value}
        tenant_sql = ""
        if tenant_id is not None:
            tenant_sql = " AND tenant_id = %(tenant_id)s"
            params["tenant_id"] = tenant_id
        async with self.session() as db:
            value = await db.fetchval(
                f"SELECT COUNT(*) FROM users WHERE role = %(role)s AND is_active IS TRUE{tenant_sql}",
                params,
            )
            return int_from_row(value)

    async def deactivate_unless_last_active(
        self, user_id: UUID, *, role: UserRole, tenant_id: UUID | None = None
    ) -> UserRecord | None:
        """Deactivate ``user_id`` only when another active peer of ``role`` exists."""
        params: dict[str, object] = {"user_id": user_id, "role": role.value}
        tenant_sql = ""
        if tenant_id is not None:
            tenant_sql = " AND tenant_id = %(tenant_id)s"
            params["tenant_id"] = tenant_id
        async with self.session() as db:
            from app.core.acl_locks import invalidate_tenant_agents, lock_tenants, lock_user

            subject = await self.get(user_id)
            if subject is None:
                return None
            await lock_tenants(db, (subject.tenant_id,))
            await lock_user(db, user_id, subject.tenant_id)
            row = await db.fetchone(
                "UPDATE users SET is_active = FALSE, membership_generation = membership_generation + 1, "
                "updated_at = now() WHERE id = %(user_id)s AND is_active IS TRUE AND ("
                f"SELECT COUNT(*) FROM users WHERE role = %(role)s AND is_active IS TRUE{tenant_sql}"
                f") > 1 RETURNING {self._select_list()}",
                params,
            )
            user = UserRecord.from_row(row) if row is not None else None
            await db.execute("DELETE FROM tenant_suspended_memberships WHERE user_id = %(id)s", {"id": user_id})
            if user is not None:
                await bump_user_session(user.id)
                await invalidate_tenant_agents(db, user.tenant_id)
            return user

    async def list_identity_ids_for_tenant(self, tenant_id: UUID) -> list[UUID]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT DISTINCT identity_id FROM users WHERE tenant_id = %(tenant_id)s AND identity_id IS NOT NULL",
                {"tenant_id": tenant_id},
            )
            return uuid_list_from_rows(rows, "identity_id")

    async def genesis_platform_admin(self) -> UserRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM users WHERE role = '{UserRole.PLATFORM_ADMIN}' AND is_genesis IS TRUE LIMIT 1",
            )
            return UserRecord.from_row(row) if row is not None else None

    async def genesis_org_admin_for_tenant(self, tenant_id: UUID) -> UserRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM users "
                f"WHERE tenant_id = %(tenant_id)s AND role = '{UserRole.ORG_ADMIN}' AND is_genesis IS TRUE LIMIT 1",
                {"tenant_id": tenant_id},
            )
            return UserRecord.from_row(row) if row is not None else None

    async def display_names_for_ids(self, user_ids: Sequence[UUID]) -> dict[UUID, str]:
        if not user_ids:
            return {}
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT u.id, COALESCE(NULLIF(u.display_name, ''), NULLIF(i.email, ''), 'User') AS display_name "
                "FROM users u LEFT JOIN identities i ON i.id = u.identity_id WHERE u.id = ANY(%(ids)s)",
                {"ids": list(user_ids)},
            )
            return {uuid_from_row(row["id"]): str_from_row(row.get("display_name")) for row in rows}

    async def list_id_name_avatar_for_tenant(self, tenant_id: UUID) -> Sequence[UserNameAvatarProjection]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT u.id, COALESCE(NULLIF(u.display_name, ''), NULLIF(i.email, ''), 'User') AS display_name, "
                "u.avatar_url FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                "WHERE u.tenant_id = %(tenant_id)s",
                {"tenant_id": tenant_id},
            )
            return [
                UserNameAvatarProjection(
                    id=uuid_from_row(row["id"]),
                    display_name=str_from_row(row["display_name"]),
                    avatar_url=str_from_row_opt(row.get("avatar_url")),
                )
                for row in rows
            ]

    async def exists(self, user_id: UUID) -> bool:
        async with self.session() as db:
            value = await db.fetchval("SELECT 1 FROM users WHERE id = %(id)s LIMIT 1", {"id": user_id})
            return value is not None

    async def list_for_tenant_ordered(self, tenant_id: UUID, *, include_identity: bool = True) -> Sequence[UserRecord]:
        params: dict[str, object] = {"tenant_id": tenant_id}
        async with self.session() as db:
            if include_identity:
                rows = await db.fetchall(
                    f"SELECT {self._select_list('u')}, {self._identity_select()} "
                    "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                    "WHERE u.tenant_id = %(tenant_id)s ORDER BY u.created_at ASC",
                    params,
                )
                return [_user_from_joined_row(row) for row in rows]
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM users WHERE tenant_id = %(tenant_id)s ORDER BY created_at ASC",
                params,
            )
            return [UserRecord.from_row(row) for row in rows]

    async def count_admins_for_tenant(self, tenant_id: UUID) -> int:
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT COUNT(*) FROM users WHERE tenant_id = %(tenant_id)s AND role = ANY(%(roles)s)",
                {"tenant_id": tenant_id, "roles": [UserRole.ORG_ADMIN, UserRole.PLATFORM_ADMIN]},
            )
            return int_from_row(value)

    async def list_for_tenant_page(
        self,
        tenant_id: UUID,
        *,
        search: str = "",
        after: UserPagePosition | None = None,
        limit: int = 50,
        filters: UserPageFilter | None = None,
    ) -> Sequence[UserRecord]:
        """Fetch at most limit + 1 identity-backed rows, including one lookahead."""
        params: dict[str, object] = {"tenant_id": tenant_id, "limit": limit + 1}
        clauses = ["u.tenant_id = %(tenant_id)s"]
        if filters is not None and filters.eligible_roles is not None:
            params["eligible_roles"] = list(filters.eligible_roles)
            clauses.extend(
                ["u.role::text = ANY(%(eligible_roles)s::text[])", "u.is_active IS TRUE", "i.is_active IS TRUE"]
            )
        if filters is not None and filters.exclude_user_id is not None:
            params["exclude_user_id"] = filters.exclude_user_id
            clauses.append("u.id <> %(exclude_user_id)s")
        if search:
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params["search"] = f"%{escaped}%"
            clauses.append(
                "(u.display_name ILIKE %(search)s ESCAPE E'\\\\' OR i.email ILIKE %(search)s ESCAPE E'\\\\')"
            )
        if after is not None:
            params.update({"role_rank": after.role_rank, "user_id": after.user_id})
            if after.created_at is None:
                same_role_seek = "u.created_at IS NULL AND u.id > %(user_id)s"
            else:
                params["created_at"] = after.created_at
                same_role_seek = (
                    "u.created_at IS NULL OR u.created_at > %(created_at)s "
                    "OR (u.created_at = %(created_at)s AND u.id > %(user_id)s)"
                )
            clauses.append(
                f"({_USER_PAGE_ROLE_RANK} > %(role_rank)s OR "
                f"({_USER_PAGE_ROLE_RANK} = %(role_rank)s AND ({same_role_seek})))"
            )
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('u')}, {self._identity_select()} "
                "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                f"WHERE {' AND '.join(clauses)} "
                f"ORDER BY {_USER_PAGE_ROLE_RANK} ASC, u.created_at ASC NULLS LAST, u.id ASC LIMIT %(limit)s",
                params,
            )
            return [_user_from_joined_row(row) for row in rows]

    async def list_directory_page(
        self,
        tenant_id: UUID,
        *,
        search: str = "",
        after: DirectoryPagePosition | None = None,
        limit: int = 50,
    ) -> Sequence[UserRecord]:
        """Fetch at most limit + 1 active members ordered by display name, then id, including one lookahead.

        ``search`` is matched as a literal case-insensitive substring. The seek comparison and ORDER BY use the
        same column expressions, so both follow the column collation.
        """
        params: dict[str, object] = {"tenant_id": tenant_id, "limit": limit + 1}
        clauses = ["u.tenant_id = %(tenant_id)s", "u.is_active IS TRUE"]
        if search:
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params["search"] = f"%{escaped}%"
            clauses.append(_DIRECTORY_SEARCH_SQL)
        if after is not None:
            params.update({"after_name": after.display_name, "after_id": after.user_id})
            clauses.append("(u.display_name, u.id) > (%(after_name)s, %(after_id)s)")
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('u')}, {self._identity_select()} "
                "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY u.display_name ASC, u.id ASC LIMIT %(limit)s",
                params,
            )
            return [_user_from_joined_row(row) for row in rows]

    async def find_by_email_or_display_name(
        self, name: str, *, tenant_id: UUID | None = None, include_identity: bool = True
    ) -> UserRecord | None:
        params: dict[str, object] = {"name": name, "tenant_id": tenant_id}
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('u')}, {self._identity_select()} "
                "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                "WHERE (lower(i.email) = lower(%(name)s) OR u.display_name = %(name)s) "
                "AND u.tenant_id IS NOT DISTINCT FROM %(tenant_id)s LIMIT 2",
                params,
            )
            if len(rows) != 1:
                return None
            row = rows[0]
            return _user_from_joined_row(row) if include_identity else UserRecord.from_row(row)

    async def list_display_names_for_tenant(self, tenant_id: UUID, *, limit: int = 20) -> list[str]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT u.display_name, i.email FROM users u "
                "LEFT JOIN identities i ON i.id = u.identity_id "
                "WHERE u.tenant_id = %(tenant_id)s AND u.is_active IS TRUE "
                "ORDER BY u.display_name NULLS LAST LIMIT %(limit)s",
                {"tenant_id": tenant_id, "limit": limit},
            )
            return [str_from_row(row.get("display_name")) or str_from_row(row.get("email")) or "User" for row in rows]

    async def labels_for_ids(self, user_ids: Sequence[UUID]) -> dict[UUID, str | None]:
        """Map user id to a presentation label for batch enrichment."""
        if not user_ids:
            return {}
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT u.id, COALESCE(NULLIF(u.display_name, ''), NULLIF(i.email, ''), 'User') AS label "
                "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                "WHERE u.id = ANY(%(ids)s)",
                {"ids": list(user_ids)},
            )
            return {uuid_from_row(row["id"]): str_from_row_opt(row.get("label")) for row in rows}

    async def list_active_admin_ids_for_tenant(self, tenant_id: UUID) -> Sequence[UUID]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id FROM users WHERE tenant_id = %(tenant_id)s AND is_active IS TRUE "
                f"AND role IN ('{UserRole.PLATFORM_ADMIN}', '{UserRole.ORG_ADMIN}')",
                {"tenant_id": tenant_id},
            )
            return uuid_list_from_rows(rows)

    async def list_active_admins_for_tenant(self, tenant_id: UUID) -> Sequence[UserRecord]:
        """Active platform/org admins with identity loaded."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('u')}, {self._identity_select()} "
                "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                "WHERE u.tenant_id = %(tenant_id)s AND u.is_active IS TRUE "
                f"AND u.role IN ('{UserRole.PLATFORM_ADMIN}', '{UserRole.ORG_ADMIN}')",
                {"tenant_id": tenant_id},
            )
            return [_user_from_joined_row(row) for row in rows]

    async def get_many_with_identity(self, user_ids: Sequence[UUID]) -> dict[UUID, UserRecord]:
        if not user_ids:
            return {}
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list('u')}, {self._identity_select()} "
                "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                "WHERE u.id = ANY(%(ids)s)",
                {"ids": list(user_ids)},
            )
            return {uuid_from_row(row["id"]): _user_from_joined_row(row) for row in rows}

    async def count_active(self, *, tenant_id: UUID | None = None) -> int:
        params: dict[str, object] = {}
        tenant_sql = ""
        if tenant_id is not None:
            tenant_sql = " AND tenant_id = %(tenant_id)s"
            params["tenant_id"] = tenant_id
        async with self.session() as db:
            value = await db.fetchval(
                f"SELECT COUNT(*) FROM users WHERE is_active IS TRUE{tenant_sql}",
                params or None,
            )
            return int_from_row(value)

    async def count_for_tenant(self, tenant_id: UUID, *, is_active: bool | None = None) -> int:
        clauses = ["tenant_id = %(tenant_id)s"]
        if is_active is True:
            clauses.append("is_active IS TRUE")
        elif is_active is False:
            clauses.append("is_active IS FALSE")
        async with self.session() as db:
            value = await db.fetchval(
                f"SELECT COUNT(*) FROM users WHERE {' AND '.join(clauses)}",
                {"tenant_id": tenant_id},
            )
            return int_from_row(value)

    async def first_org_admin_email(self, tenant_id: UUID) -> str | None:
        async with self.session() as db:
            return str_from_row_opt(
                await db.fetchval(
                    "SELECT i.email FROM users u JOIN identities i ON i.id = u.identity_id "
                    f"WHERE u.tenant_id = %(tenant_id)s AND u.role = '{UserRole.ORG_ADMIN}' "
                    "ORDER BY u.created_at ASC NULLS LAST LIMIT 1",
                    {"tenant_id": tenant_id},
                )
            )

    async def count_created_before(self, before: datetime) -> int:
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT COUNT(*) FROM users WHERE created_at < %(before)s",
                {"before": before},
            )
            return int_from_row(value)

    async def counts_by_created_day(self, start: datetime, end: datetime) -> dict[str, int]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT DATE(created_at) AS d, COUNT(*) AS c FROM users "
                "WHERE created_at >= %(start)s AND created_at <= %(end)s GROUP BY d",
                {"start": start, "end": end},
            )
            counts: dict[str, int] = {}
            for row in rows:
                counts[str(row["d"])] = int_from_row(row.get("c"))
            return counts

    async def fallback_tenant_for_identity(self, identity_id: UUID, *, exclude_tenant_id: UUID) -> UUID | None:
        async with self.session() as db:
            value: object = await db.fetchval(
                "SELECT tenant_id FROM users "
                "WHERE identity_id = %(identity_id)s AND tenant_id IS DISTINCT FROM %(exclude)s "
                "LIMIT 1",
                {"identity_id": identity_id, "exclude": exclude_tenant_id},
            )
        return uuid_from_row_opt(value)


user_dao = UserDAO()
