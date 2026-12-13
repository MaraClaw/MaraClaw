"""DAO for invitation_codes table"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, final
from uuid import UUID

from app.core.json_types import int_from_row, uuid_from_row
from app.dao.base import BaseDAO
from app.records.invitation import InvitationCodeRecord

_COLUMNS = (
    "id",
    "code",
    "tenant_id",
    "max_uses",
    "used_count",
    "is_active",
    "created_by",
    "created_at",
    "expires_at",
    "invited_email",
    "redeemed_at",
    "redeemed_by",
)

# Unexpired, active, org-owned, and bound to the presented (normalized) recipient. A missing email matches nothing.
_REDEEMABLE = (
    "WHERE code = %(code)s AND is_active IS TRUE AND tenant_id IS NOT NULL AND expires_at > now() "
    "AND invited_email = %(email)s"
)


@dataclass(frozen=True, slots=True)
class InvitationPagePosition:
    """A row's place in the (created_at, id) order, at the microsecond precision the column stores."""

    created_at: datetime
    id: UUID


@dataclass(frozen=True, slots=True)
class InvitationPage:
    """One batch of history; ``next_position`` is the last row's position when more rows follow, else None."""

    items: Sequence[InvitationCodeRecord]
    next_position: InvitationPagePosition | None


def _position(row: Mapping[str, object]) -> InvitationPagePosition:
    created_at = row["created_at"]
    if not isinstance(created_at, datetime):
        raise TypeError(f"expected datetime, got {type(created_at)!r}")
    return InvitationPagePosition(created_at, uuid_from_row(row["id"]))


def _page(rows: Sequence[Mapping[str, object]], limit: int) -> InvitationPage:
    """Cut a limit + 1 read to ``limit`` rows; the extra row only tells whether a next batch exists."""
    kept = rows[:limit]
    return InvitationPage(
        [InvitationCodeRecord.from_row(row) for row in kept], _position(kept[-1]) if len(rows) > limit else None
    )


def _search_filter(params: dict[str, object], search: str | None) -> str:
    """Case-insensitive substring match on the code. The leading wildcard cannot use a B-tree index."""
    if search in (None, ""):
        return ""
    params["search"] = f"%{search}%"
    return " AND code ILIKE %(search)s"


@final
class InvitationCodeDAO(BaseDAO[InvitationCodeRecord]):
    """DAO for InvitationCode records."""

    table: ClassVar[str] = "invitation_codes"
    columns: ClassVar[tuple[str, ...]] = _COLUMNS
    record_factory = staticmethod(InvitationCodeRecord.from_row)

    async def get_active_by_code(self, code: str, *, email: str | None = None) -> InvitationCodeRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM invitation_codes {_REDEEMABLE} LIMIT 1",
                {"code": code, "email": email},
            )
            return InvitationCodeRecord.from_row(row) if row is not None else None

    async def lock_redeemable(self, code: str, *, email: str | None) -> InvitationCodeRecord | None:
        """Row-lock a code that can still be redeemed by ``email`` (normalized)."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM invitation_codes {_REDEEMABLE} "
                "AND used_count < max_uses FOR UPDATE",
                {"code": code, "email": email},
            )
            return InvitationCodeRecord.from_row(row) if row is not None else None

    async def consume(self, code: str, *, user_id: UUID | None, email: str | None) -> bool:
        """Atomically spend one use; False when it is expired, revoked, exhausted or bound elsewhere."""
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE invitation_codes SET used_count = used_count + 1, redeemed_at = now(), "
                f"redeemed_by = %(user)s {_REDEEMABLE} AND used_count < max_uses RETURNING id",
                {"code": code, "email": email, "user": user_id},
            )
            return row is not None

    async def get_for_tenant(self, code_id: UUID, tenant_id: UUID) -> InvitationCodeRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM invitation_codes "
                "WHERE id = %(id)s AND tenant_id = %(tenant_id)s LIMIT 1",
                {"id": code_id, "tenant_id": tenant_id},
            )
            return InvitationCodeRecord.from_row(row) if row is not None else None

    async def count_for_tenant(self, tenant_id: UUID, *, search: str | None = None) -> int:
        params: dict[str, object] = {"tenant_id": tenant_id}
        search_sql = _search_filter(params, search)
        async with self.session() as db:
            value = await db.fetchval(
                f"SELECT COUNT(*) FROM invitation_codes WHERE tenant_id = %(tenant_id)s{search_sql}",
                params,
            )
            return int_from_row(value)

    async def list_for_tenant(
        self,
        tenant_id: UUID,
        *,
        search: str | None = None,
        offset: int = 0,
        limit: int = 20,
    ) -> Sequence[InvitationCodeRecord]:
        params: dict[str, object] = {
            "tenant_id": tenant_id,
            "offset": offset,
            "limit": limit,
        }
        search_sql = _search_filter(params, search)
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM invitation_codes "
                f"WHERE tenant_id = %(tenant_id)s{search_sql} "
                "ORDER BY created_at DESC NULLS LAST OFFSET %(offset)s LIMIT %(limit)s",
                params,
            )
            return [InvitationCodeRecord.from_row(row) for row in rows]

    async def list_page_for_tenant(
        self,
        tenant_id: UUID,
        *,
        search: str | None = None,
        before: InvitationPagePosition | None = None,
        limit: int,
    ) -> InvitationPage:
        """Seek the next newest-first batch of at most ``limit`` rows strictly older than ``before``.

        The seek is a straight ``(created_at, id)`` comparison, so tied timestamps neither repeat nor vanish across
        a boundary, and there is no count: ``next_position`` comes from reading one row past the batch.
        """
        params: dict[str, object] = {"tenant_id": tenant_id, "limit": limit + 1}
        search_sql = _search_filter(params, search)
        seek_sql = ""
        if before is not None:
            params.update(before_created_at=before.created_at, before_id=before.id)
            seek_sql = " AND (created_at, id) < (%(before_created_at)s, %(before_id)s)"
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM invitation_codes "
                f"WHERE tenant_id = %(tenant_id)s{search_sql}{seek_sql} "
                "ORDER BY created_at DESC, id DESC LIMIT %(limit)s",
                params,
            )
            return _page(rows, limit)

    async def newest_position_for_tenant(self, tenant_id: UUID) -> InvitationPagePosition | None:
        async with self.session() as db:
            row = await db.fetchone(
                "SELECT created_at, id FROM invitation_codes WHERE tenant_id = %(tenant_id)s "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                {"tenant_id": tenant_id},
            )
            return _position(row) if row is not None else None

    async def list_export_batch(
        self,
        tenant_id: UUID,
        *,
        through: InvitationPagePosition,
        after: InvitationPagePosition | None = None,
        limit: int,
    ) -> InvitationPage:
        """Seek the next oldest-first batch of at most ``limit`` rows after ``after``, up to and including ``through``.

        ``through`` is the newest position when the export began, so rows created later are not part of it.
        """
        params: dict[str, object] = {
            "tenant_id": tenant_id,
            "through_created_at": through.created_at,
            "through_id": through.id,
            "limit": limit + 1,
        }
        seek_sql = ""
        if after is not None:
            params.update(after_created_at=after.created_at, after_id=after.id)
            seek_sql = " AND (created_at, id) > (%(after_created_at)s, %(after_id)s)"
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM invitation_codes "
                "WHERE tenant_id = %(tenant_id)s AND (created_at, id) <= (%(through_created_at)s, %(through_id)s)"
                f"{seek_sql} ORDER BY created_at ASC, id ASC LIMIT %(limit)s",
                params,
            )
            return _page(rows, limit)


invitation_code_dao = InvitationCodeDAO()
