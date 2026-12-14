"""DAO for published_pages"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, final
from uuid import UUID

from app.dao.base import BaseDAO
from app.records.published_page import PublishedPageRecord

# One shelf page of at most 100 rows plus the lookahead row that tells the caller another page follows.
_MAX_PAGE_ROWS = 101

_COLUMNS = (
    "id",
    "short_id",
    "agent_id",
    "user_id",
    "tenant_id",
    "source_path",
    "title",
    "view_count",
    "created_at",
)


@dataclass(frozen=True, slots=True)
class PublishedPagePosition:
    """The last row a shelf page returned; the next page starts strictly after it."""

    created_at: datetime
    id: UUID


@final
class PublishedPageDAO(BaseDAO[PublishedPageRecord]):
    table: ClassVar[str] = "published_pages"
    columns: ClassVar[tuple[str, ...]] = _COLUMNS
    record_factory = staticmethod(PublishedPageRecord.from_row)

    async def get_by_short_id(self, short_id: str) -> PublishedPageRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM published_pages WHERE short_id = %(short_id)s",
                {"short_id": short_id},
            )
            return PublishedPageRecord.from_row(row) if row is not None else None

    async def list_for_agent(self, agent_id: UUID) -> Sequence[PublishedPageRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM published_pages "
                "WHERE agent_id = %(agent_id)s ORDER BY created_at DESC",
                {"agent_id": agent_id},
            )
            return [PublishedPageRecord.from_row(row) for row in rows]

    async def list_page_for_agent(
        self, agent_id: UUID, *, limit: int, before: PublishedPagePosition | None = None
    ) -> Sequence[PublishedPageRecord]:
        """Newest first by ``(created_at, id)``, strictly after ``before``, at most ``limit`` rows (capped at 101).

        The id breaks timestamp ties in both the position and ``ix_published_pages_agent_created``, so paging returns
        each row once; the position carries values, so it stays valid after its own row is unpublished.
        """
        params: dict[str, UUID | datetime | int] = {"agent_id": agent_id, "limit": max(1, min(limit, _MAX_PAGE_ROWS))}
        position_filter = ""
        if before is not None:
            position_filter = " AND (created_at, id) < (%(before_created_at)s, %(before_id)s)"
            params.update(before_created_at=before.created_at, before_id=before.id)
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM published_pages WHERE agent_id = %(agent_id)s"
                + position_filter
                + " ORDER BY created_at DESC, id DESC LIMIT %(limit)s",
                params,
            )
            return [PublishedPageRecord.from_row(row) for row in rows]

    async def increment_view_count(self, page_id: UUID) -> None:
        async with self.session() as db:
            await db.execute(
                "UPDATE published_pages SET view_count = COALESCE(view_count, 0) + 1 WHERE id = %(id)s",
                {"id": page_id},
            )


published_page_dao = PublishedPageDAO()
