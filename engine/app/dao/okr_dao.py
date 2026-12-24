"""DAO for OKR objectives, key results, progress logs, and reports"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import ClassVar, final
from uuid import UUID

from app.core.domain.okr import MemberType
from app.core.json_types import (
    date_from_row,
    date_from_row_opt,
    datetime_from_row,
    str_from_row,
    str_from_row_opt,
    uuid_from_row,
)
from app.dao.base import BaseDAO
from app.dao.okr_gap_preview import (
    GapPreview,
    GapPreviewScope,
    gap_preview_from_rows,
    gap_preview_params,
    gap_preview_statement,
)
from app.records.okr import (
    CompanyReportRecord,
    MemberDailyReportRecord,
    OKRKeyResultRecord,
    OKRObjectiveRecord,
    OKRProgressLogRecord,
    WorkReportRecord,
)

_OBJECTIVE_COLUMNS = (
    "id",
    "tenant_id",
    "title",
    "description",
    "owner_type",
    "owner_id",
    "period_start",
    "period_end",
    "status",
    "created_at",
    "updated_at",
)

_KR_COLUMNS = (
    "id",
    "objective_id",
    "title",
    "target_value",
    "current_value",
    "unit",
    "focus_ref",
    "status",
    "last_updated_at",
    "created_at",
)

_PROGRESS_COLUMNS = (
    "id",
    "kr_id",
    "previous_value",
    "new_value",
    "source",
    "note",
    "created_at",
)

_WORK_REPORT_COLUMNS = (
    "id",
    "tenant_id",
    "author_type",
    "author_id",
    "report_type",
    "period_date",
    "content",
    "source",
    "created_at",
)

_MEMBER_DAILY_COLUMNS = (
    "id",
    "tenant_id",
    "member_type",
    "member_id",
    "report_date",
    "content",
    "status",
    "source",
    "submitted_at",
    "updated_at",
)

_COMPANY_REPORT_COLUMNS = (
    "id",
    "tenant_id",
    "report_type",
    "period_start",
    "period_end",
    "period_label",
    "content",
    "submitted_count",
    "missing_count",
    "needs_refresh",
    "generated_at",
    "updated_at",
)


# The objectives that cover their owner for a period: this company's, live, inside the period and owned by a person
# or an agent. Every read of who is covered builds on it, so what counts as coverage has one definition.
_COVERING_OWNER_TYPES = ("user", "agent")
_COVERED_OWNERS = (
    "SELECT owner_id FROM okr_objectives "
    "WHERE tenant_id = %(tenant_id)s "
    "AND owner_type = ANY(%(owner_types)s) "
    "AND period_start >= %(period_start)s AND period_end <= %(period_end)s "
    "AND status <> 'archived' AND owner_id IS NOT NULL"
)
_GAP_PREVIEW = gap_preview_statement(_COVERED_OWNERS)


@dataclass(frozen=True, slots=True)
class ObjectivePageScope:
    """The authorized objective collection to which a continuation belongs."""

    tenant_id: UUID
    period_start: date
    period_end: date
    owner_types: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ObjectivePagePosition:
    """Unique ascending position within the objective collection."""

    owner_type: str
    created_at: datetime
    id: UUID


@dataclass(frozen=True, slots=True)
class DailyRosterScope:
    """The tracked roster of one company's OKR agent, read for one report day."""

    tenant_id: UUID
    okr_agent_id: UUID
    report_date: date


@dataclass(frozen=True, slots=True)
class DailyRosterPosition:
    """Unique ascending position within the roster: group, lowered name, then typed identity."""

    group_label: str
    name_key: str
    member_type: MemberType
    member_id: UUID


@dataclass(frozen=True, slots=True)
class DailyRosterRow:
    """One tracked member; `report` is absent when nothing was filed for the day."""

    position: DailyRosterPosition
    display_name: str
    avatar_url: str | None
    report: MemberDailyReportRecord | None


@final
class OKRObjectiveDAO(BaseDAO[OKRObjectiveRecord]):
    """DAO for okr_objectives."""

    table: ClassVar[str] = "okr_objectives"
    columns: ClassVar[tuple[str, ...]] = _OBJECTIVE_COLUMNS
    record_factory = staticmethod(OKRObjectiveRecord.from_row)

    async def list_page(
        self, scope: ObjectivePageScope, *, limit: int, after: ObjectivePagePosition | None = None
    ) -> Sequence[OKRObjectiveRecord]:
        """Fetch one contained, active page plus an unhydrated lookahead row."""
        params: dict[str, object] = {
            "tenant_id": scope.tenant_id,
            "period_start": scope.period_start,
            "period_end": scope.period_end,
            "limit": limit + 1,
        }
        clauses = [
            "tenant_id = %(tenant_id)s",
            "period_start >= %(period_start)s",
            "period_end <= %(period_end)s",
            "status <> 'archived'",
        ]
        if scope.owner_types:
            clauses.append("owner_type = ANY(%(owner_types)s)")
            params["owner_types"] = list(scope.owner_types)
        if after is not None:
            clauses.append("(owner_type, created_at, id) > (%(owner_type)s, %(created_at)s, %(id)s)")
            params.update(owner_type=after.owner_type, created_at=after.created_at, id=after.id)
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM okr_objectives WHERE {' AND '.join(clauses)} "
                "ORDER BY owner_type, created_at, id LIMIT %(limit)s",
                params,
            )
            return [OKRObjectiveRecord.from_row(row) for row in rows]

    async def list_for_period(
        self,
        tenant_id: UUID,
        *,
        period_start: date,
        period_end: date,
        exclude_archived: bool = True,
        owner_types: Sequence[str] | None = None,
    ) -> Sequence[OKRObjectiveRecord]:
        params: dict[str, object] = {
            "tenant_id": tenant_id,
            "period_start": period_start,
            "period_end": period_end,
        }
        clauses = [
            "tenant_id = %(tenant_id)s",
            "period_start >= %(period_start)s",
            "period_end <= %(period_end)s",
        ]
        if exclude_archived:
            clauses.append("status <> 'archived'")
        if owner_types is not None and owner_types:
            clauses.append("owner_type = ANY(%(owner_types)s)")
            params["owner_types"] = list(owner_types)
        where = " AND ".join(clauses)
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM okr_objectives WHERE {where} ORDER BY owner_type, created_at",
                params,
            )
            return [OKRObjectiveRecord.from_row(row) for row in rows]

    async def get_for_tenant(self, objective_id: UUID, tenant_id: UUID) -> OKRObjectiveRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM okr_objectives WHERE id = %(id)s AND tenant_id = %(tenant_id)s",
                {"id": objective_id, "tenant_id": tenant_id},
            )
            return OKRObjectiveRecord.from_row(row) if row is not None else None

    async def earliest_period_start(self, tenant_id: UUID) -> date | None:
        async with self.session() as db:
            return date_from_row_opt(
                await db.fetchval(
                    "SELECT period_start FROM okr_objectives "
                    "WHERE tenant_id = %(tenant_id)s ORDER BY period_start ASC LIMIT 1",
                    {"tenant_id": tenant_id},
                )
            )

    async def company_exists_for_period(self, tenant_id: UUID, *, period_start: date, period_end: date) -> bool:
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT 1 FROM okr_objectives "
                "WHERE tenant_id = %(tenant_id)s AND owner_type = 'company' "
                "AND period_start >= %(period_start)s AND period_end <= %(period_end)s "
                "AND status <> 'archived' LIMIT 1",
                {"tenant_id": tenant_id, "period_start": period_start, "period_end": period_end},
            )
            return value is not None

    async def list_owner_ids_for_period(
        self,
        tenant_id: UUID,
        *,
        period_start: date,
        period_end: date,
        owner_types: Sequence[str] = _COVERING_OWNER_TYPES,
        owner_ids: Sequence[UUID] | None = None,
    ) -> set[UUID]:
        only_owners = " AND owner_id = ANY(%(owner_ids)s)" if owner_ids is not None else ""
        async with self.session() as db:
            rows = await db.fetchall(
                f"{_COVERED_OWNERS}{only_owners}",
                {
                    "tenant_id": tenant_id,
                    "owner_types": list(owner_types),
                    "period_start": period_start,
                    "period_end": period_end,
                    "owner_ids": list(owner_ids) if owner_ids is not None else None,
                },
            )
            return {uuid_from_row(row["owner_id"]) for row in rows if row.get("owner_id") is not None}

    async def gap_preview(self, scope: GapPreviewScope, *, limit: int) -> GapPreview:
        """The tracked people and agents that own no objective in the period: all of them counted, ``limit`` named.

        One statement counts and names the same audience in the database (`okr_gap_preview`), so the rows loaded never
        grow with the team.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                _GAP_PREVIEW, gap_preview_params(scope, owner_types=_COVERING_OWNER_TYPES, limit=limit)
            )
        return gap_preview_from_rows(rows)


@final
class OKRKeyResultDAO(BaseDAO[OKRKeyResultRecord]):
    """DAO for okr_key_results."""

    table: ClassVar[str] = "okr_key_results"
    columns: ClassVar[tuple[str, ...]] = _KR_COLUMNS
    record_factory = staticmethod(OKRKeyResultRecord.from_row)

    async def list_for_objective(self, objective_id: UUID) -> Sequence[OKRKeyResultRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM okr_key_results "
                "WHERE objective_id = %(objective_id)s ORDER BY created_at",
                {"objective_id": objective_id},
            )
            return [OKRKeyResultRecord.from_row(row) for row in rows]

    async def list_for_objectives(self, objective_ids: Sequence[UUID]) -> Sequence[OKRKeyResultRecord]:
        if not objective_ids:
            return list[OKRKeyResultRecord]()
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM okr_key_results "
                "WHERE objective_id = ANY(%(ids)s) ORDER BY created_at",
                {"ids": list(objective_ids)},
            )
            return [OKRKeyResultRecord.from_row(row) for row in rows]

    async def get_with_tenant(
        self, kr_id: UUID, tenant_id: UUID
    ) -> tuple[OKRKeyResultRecord, OKRObjectiveRecord] | None:
        obj_cols = ", ".join(f"o.{c} AS o_{c}" for c in _OBJECTIVE_COLUMNS)
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list('k')}, {obj_cols} "
                "FROM okr_key_results k "
                "JOIN okr_objectives o ON o.id = k.objective_id "
                "WHERE k.id = %(kr_id)s AND o.tenant_id = %(tenant_id)s",
                {"kr_id": kr_id, "tenant_id": tenant_id},
            )
            if row is None:
                return None
            kr = OKRKeyResultRecord.from_row({c: row[c] for c in self.columns})
            obj = OKRObjectiveRecord.from_row({c: row[f"o_{c}"] for c in _OBJECTIVE_COLUMNS})
            return kr, obj


@final
class OKRProgressLogDAO(BaseDAO[OKRProgressLogRecord]):
    """DAO for okr_progress_logs."""

    table: ClassVar[str] = "okr_progress_logs"
    columns: ClassVar[tuple[str, ...]] = _PROGRESS_COLUMNS
    record_factory = staticmethod(OKRProgressLogRecord.from_row)

    async def delete_for_kr(self, kr_id: UUID) -> int:
        async with self.session() as db:
            rows = await db.fetchall(
                "DELETE FROM okr_progress_logs WHERE kr_id = %(kr_id)s RETURNING id",
                {"kr_id": kr_id},
            )
            return len(rows)


@final
class WorkReportDAO(BaseDAO[WorkReportRecord]):
    """DAO for work_reports."""

    table: ClassVar[str] = "work_reports"
    columns: ClassVar[tuple[str, ...]] = _WORK_REPORT_COLUMNS
    record_factory = staticmethod(WorkReportRecord.from_row)

    async def list_for_tenant(
        self,
        tenant_id: UUID,
        *,
        report_type: str | None = None,
        limit: int = 50,
    ) -> Sequence[WorkReportRecord]:
        params: dict[str, object] = {"tenant_id": tenant_id, "limit": limit}
        type_sql = ""
        if report_type not in (None, ""):
            type_sql = " AND report_type = %(report_type)s"
            params["report_type"] = report_type
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM work_reports "
                f"WHERE tenant_id = %(tenant_id)s{type_sql} "
                "ORDER BY period_date DESC, created_at DESC LIMIT %(limit)s",
                params,
            )
            return [WorkReportRecord.from_row(row) for row in rows]


def _roster_key(prefix: str = "") -> str:
    """Byte order matches Python's code-point order; the identity makes every position unique."""
    columns = ("group_label", "name_key", "member_type")
    return ", ".join(f'{prefix}{column} COLLATE "C"' for column in columns) + f", {prefix}member_id"


_TRACKED_ROSTER = (
    "SELECT DISTINCT ON (member_type, member_id) member_type, member_id, display_name, avatar_url, group_label, name_key "
    "FROM ("
    "SELECT 'user'::text AS member_type, COALESCE(m.user_id, m.id) AS member_id, m.name AS display_name, "
    "NULLIF(u.avatar_url, '') AS avatar_url, COALESCE(NULLIF(m.title, ''), 'Members') AS group_label, "
    "lower(m.name) AS name_key "
    "FROM agent_relationships r JOIN org_members m ON m.id = r.member_id "
    "LEFT JOIN users u ON u.id = m.user_id AND u.tenant_id = m.tenant_id "
    "WHERE r.agent_id = %(okr_agent_id)s AND m.status = 'active' "
    "UNION ALL "
    "SELECT 'agent', a.id, a.name, NULLIF(a.avatar_url, ''), 'Digital Employees', lower(a.name) "
    "FROM agent_agent_relationships r JOIN agents a ON a.id = r.target_agent_id "
    "WHERE r.agent_id = %(okr_agent_id)s AND a.is_system IS FALSE AND NOT (a.status = ANY(%(excluded_statuses)s))"
    f') tracked ORDER BY member_type, member_id, {_roster_key()}, display_name COLLATE "C"'
)


@final
class MemberDailyReportDAO(BaseDAO[MemberDailyReportRecord]):
    """DAO for member_daily_reports."""

    table: ClassVar[str] = "member_daily_reports"
    columns: ClassVar[tuple[str, ...]] = _MEMBER_DAILY_COLUMNS
    record_factory = staticmethod(MemberDailyReportRecord.from_row)

    async def list_roster_page(
        self, scope: DailyRosterScope, *, limit: int, after: DailyRosterPosition | None = None
    ) -> Sequence[DailyRosterRow]:
        """Fetch one window of the tracked roster, each member joined to the day's report, plus a lookahead row.

        The roster rules mirror `okr_reporting.list_tracked_okr_members`; a member tracked through several
        relationship rows is one roster entry.
        """
        params: dict[str, object] = {
            "tenant_id": scope.tenant_id,
            "okr_agent_id": scope.okr_agent_id,
            "report_date": scope.report_date,
            "excluded_statuses": ["stopped", "error"],
            "limit": limit + 1,
        }
        keyset = ""
        if after is not None:
            keyset = f"WHERE ({_roster_key()}) > (%(after_group)s, %(after_name)s, %(after_type)s, %(after_id)s) "
            params.update(
                after_group=after.group_label,
                after_name=after.name_key,
                after_type=after.member_type,
                after_id=after.member_id,
            )
        report_columns = ", ".join(f"d.{column} AS d_{column}" for column in _MEMBER_DAILY_COLUMNS)
        async with self.session() as db:
            rows = await db.fetchall(
                f"WITH roster AS ({_TRACKED_ROSTER}) "
                f"SELECT page.member_type, page.member_id, page.display_name, page.avatar_url, page.group_label, "
                f"page.name_key, {report_columns} "
                f"FROM (SELECT * FROM roster {keyset}ORDER BY {_roster_key()} LIMIT %(limit)s) page "
                "LEFT JOIN member_daily_reports d ON d.tenant_id = %(tenant_id)s AND d.report_date = %(report_date)s "
                "AND d.member_type = page.member_type AND d.member_id = page.member_id "
                f"ORDER BY {_roster_key('page.')}",
                params,
            )
            return [
                DailyRosterRow(
                    position=DailyRosterPosition(
                        group_label=str_from_row(row["group_label"]),
                        name_key=str_from_row(row["name_key"]),
                        member_type=MemberType(str_from_row(row["member_type"])),
                        member_id=uuid_from_row(row["member_id"]),
                    ),
                    display_name=str_from_row(row["display_name"]),
                    avatar_url=str_from_row_opt(row["avatar_url"]),
                    report=MemberDailyReportRecord.from_row({c: row[f"d_{c}"] for c in _MEMBER_DAILY_COLUMNS})
                    if row["d_id"] is not None
                    else None,
                )
                for row in rows
            ]

    async def get_for_member_date(
        self,
        tenant_id: UUID,
        *,
        member_type: MemberType,
        member_id: UUID,
        report_date: date,
    ) -> MemberDailyReportRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM member_daily_reports "
                "WHERE tenant_id = %(tenant_id)s AND member_type = %(member_type)s "
                "AND member_id = %(member_id)s AND report_date = %(report_date)s",
                {
                    "tenant_id": tenant_id,
                    "member_type": member_type,
                    "member_id": member_id,
                    "report_date": report_date,
                },
            )
            return MemberDailyReportRecord.from_row(row) if row is not None else None

    async def list_for_date(self, tenant_id: UUID, report_date: date) -> Sequence[MemberDailyReportRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM member_daily_reports "
                "WHERE tenant_id = %(tenant_id)s AND report_date = %(report_date)s",
                {"tenant_id": tenant_id, "report_date": report_date},
            )
            return [MemberDailyReportRecord.from_row(row) for row in rows]

    async def source_watermark(
        self, tenant_id: UUID, start: date, end: date
    ) -> list[tuple[UUID, datetime | None, date]]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id, updated_at, report_date FROM member_daily_reports "
                "WHERE tenant_id = %(tenant_id)s AND report_date BETWEEN %(start)s AND %(end)s ORDER BY id",
                {"tenant_id": tenant_id, "start": start, "end": end},
            )
            return [
                (uuid_from_row(row["id"]), datetime_from_row(row["updated_at"]), date_from_row(row["report_date"]))
                for row in rows
            ]


@final
class CompanyReportDAO(BaseDAO[CompanyReportRecord]):
    """DAO for company_reports."""

    table: ClassVar[str] = "company_reports"
    columns: ClassVar[tuple[str, ...]] = _COMPANY_REPORT_COLUMNS
    record_factory = staticmethod(CompanyReportRecord.from_row)

    async def lock_reporting(self, tenant_id: UUID) -> None:
        """Serialize short reporting transactions, including periods with no row yet."""
        async with self.session() as db:
            await db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%(key)s, 0))",
                {"key": f"okr-reporting:{tenant_id}"},
            )

    async def publish(
        self,
        report: CompanyReportRecord,
        *,
        expected_updated_at: datetime | None,
    ) -> CompanyReportRecord:
        """Publish only if no competing writer changed the snapshotted target."""
        async with self.session() as db:
            row = await db.fetchone(
                "INSERT INTO company_reports "
                "(id, tenant_id, report_type, period_start, period_end, period_label, content, "
                "submitted_count, missing_count, needs_refresh, generated_at, updated_at) VALUES "
                "(%(id)s, %(tenant_id)s, %(report_type)s, %(period_start)s, %(period_end)s, "
                "%(period_label)s, %(content)s, %(submitted_count)s, %(missing_count)s, "
                "%(needs_refresh)s, clock_timestamp(), clock_timestamp()) "
                "ON CONFLICT (tenant_id, report_type, period_start, period_end) DO UPDATE SET "
                "period_label = EXCLUDED.period_label, content = EXCLUDED.content, "
                "submitted_count = EXCLUDED.submitted_count, missing_count = EXCLUDED.missing_count, "
                "needs_refresh = EXCLUDED.needs_refresh, generated_at = EXCLUDED.generated_at, "
                "updated_at = clock_timestamp() "
                "WHERE company_reports.updated_at = %(expected_updated_at)s "
                f"RETURNING {self._select_list()}",
                {
                    "id": report.id,
                    "tenant_id": report.tenant_id,
                    "report_type": report.report_type,
                    "period_start": report.period_start,
                    "period_end": report.period_end,
                    "period_label": report.period_label,
                    "content": report.content,
                    "submitted_count": report.submitted_count,
                    "missing_count": report.missing_count,
                    "needs_refresh": report.needs_refresh,
                    "expected_updated_at": expected_updated_at,
                },
            )
            if row is not None:
                published = CompanyReportRecord.from_row(row)
                await db.execute(
                    "UPDATE company_reports AS parent SET needs_refresh = TRUE, updated_at = clock_timestamp() "
                    "WHERE parent.tenant_id = %(tenant_id)s AND ("
                    "(%(type)s = 'daily' AND parent.report_type = 'weekly' "
                    "AND %(start)s BETWEEN parent.period_start AND parent.period_end) OR "
                    "(parent.report_type = 'monthly' AND ("
                    "(%(type)s = 'weekly' AND %(start)s BETWEEN parent.period_start AND parent.period_end) OR "
                    "(%(type)s = 'daily' AND (%(week_start)s BETWEEN parent.period_start AND parent.period_end "
                    "OR EXISTS (SELECT 1 FROM company_reports AS weekly "
                    "WHERE weekly.tenant_id = parent.tenant_id AND weekly.report_type = 'weekly' "
                    "AND weekly.period_start BETWEEN parent.period_start AND parent.period_end "
                    "AND %(start)s BETWEEN weekly.period_start AND weekly.period_end))))))",
                    {
                        "tenant_id": report.tenant_id,
                        "type": report.report_type,
                        "start": report.period_start,
                        "week_start": report.period_start - timedelta(days=report.period_start.weekday()),
                    },
                )
                return published
            current = await self.get_for_period(
                report.tenant_id,
                report_type=report.report_type,
                period_start=report.period_start,
                period_end=report.period_end,
            )
            if current is None:
                raise RuntimeError("Conflicting company report disappeared during publication")
            return current

    async def get_for_period(
        self,
        tenant_id: UUID,
        *,
        report_type: str,
        period_start: date,
        period_end: date,
    ) -> CompanyReportRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM company_reports "
                "WHERE tenant_id = %(tenant_id)s AND report_type = %(report_type)s "
                "AND period_start = %(period_start)s AND period_end = %(period_end)s",
                {
                    "tenant_id": tenant_id,
                    "report_type": report_type,
                    "period_start": period_start,
                    "period_end": period_end,
                },
            )
            return CompanyReportRecord.from_row(row) if row is not None else None

    async def list_for_tenant(
        self,
        tenant_id: UUID,
        *,
        report_type: str | None = None,
        limit: int = 50,
    ) -> Sequence[CompanyReportRecord]:
        params: dict[str, object] = {"tenant_id": tenant_id, "limit": limit}
        type_sql = ""
        if report_type not in (None, ""):
            type_sql = " AND report_type = %(report_type)s"
            params["report_type"] = report_type
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM company_reports "
                f"WHERE tenant_id = %(tenant_id)s{type_sql} "
                "ORDER BY period_start DESC, updated_at DESC LIMIT %(limit)s",
                params,
            )
            return [CompanyReportRecord.from_row(row) for row in rows]

    async def list_dailies_in_range(
        self, tenant_id: UUID, *, period_start: date, period_end: date
    ) -> Sequence[CompanyReportRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM company_reports "
                "WHERE tenant_id = %(tenant_id)s AND report_type = 'daily' "
                "AND period_start >= %(period_start)s AND period_start <= %(period_end)s "
                "ORDER BY period_start ASC",
                {"tenant_id": tenant_id, "period_start": period_start, "period_end": period_end},
            )
            return [CompanyReportRecord.from_row(row) for row in rows]

    async def list_weeklies_in_range(
        self, tenant_id: UUID, *, period_start: date, period_end: date
    ) -> Sequence[CompanyReportRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM company_reports "
                "WHERE tenant_id = %(tenant_id)s AND report_type = 'weekly' "
                "AND period_start >= %(period_start)s AND period_start <= %(period_end)s "
                "ORDER BY period_start ASC",
                {"tenant_id": tenant_id, "period_start": period_start, "period_end": period_end},
            )
            return [CompanyReportRecord.from_row(row) for row in rows]

    async def mark_needs_refresh_for_day(self, tenant_id: UUID, report_day: date) -> None:
        """Mark daily/weekly/monthly company reports covering report_day as stale."""
        from datetime import timedelta

        week_start = report_day - timedelta(days=report_day.weekday())
        week_end = week_start + timedelta(days=6)
        month_start = report_day.replace(day=1)
        if report_day.month == 12:
            month_end = report_day.replace(month=12, day=31)
        else:
            month_end = report_day.replace(month=report_day.month + 1, day=1) - timedelta(days=1)

        async with self.session() as db:
            await db.execute(
                "UPDATE company_reports SET needs_refresh = TRUE, updated_at = clock_timestamp() "
                "WHERE tenant_id = %(tenant_id)s AND ("
                "  (report_type = 'daily' AND period_start = %(day)s)"
                "  OR (report_type = 'weekly' AND period_start <= %(day)s AND period_end >= %(day)s)"
                "  OR (report_type = 'monthly' AND ("
                "    (period_start = %(month_start)s AND period_end = %(month_end)s)"
                "    OR period_start = date_trunc('month', %(week_start)s::date)::date))"
                ")",
                {
                    "tenant_id": tenant_id,
                    "day": report_day,
                    "week_start": week_start,
                    "week_end": week_end,
                    "month_start": month_start,
                    "month_end": month_end,
                },
            )


okr_objective_dao = OKRObjectiveDAO()
okr_key_result_dao = OKRKeyResultDAO()
okr_progress_log_dao = OKRProgressLogDAO()
work_report_dao = WorkReportDAO()
member_daily_report_dao = MemberDailyReportDAO()
company_report_dao = CompanyReportDAO()
