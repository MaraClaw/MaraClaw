"""One page of the tracked OKR roster for a day: each member's report, or a missing placeholder."""

from datetime import date
from typing import ClassVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.core.domain.okr import MemberType
from app.dao.okr_dao import DailyRosterPosition, DailyRosterRow, DailyRosterScope, member_daily_report_dao
from app.dao.okr_settings_dao import okr_settings_dao
from app.schemas.okr import MemberDailyReportOut, MemberDailyReportPageOut, MemberDailyReportPageQuery
from app.services.page_cursor import decode_cursor, encode_cursor


class DailyPageCursor(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    group_label: str
    name_key: str
    member_type: MemberType
    member_id: UUID


def _scope(tenant_id: UUID, report_date: date) -> str:
    """A position is valid only for this company and day."""
    return f"okr-daily:{tenant_id}:{report_date.isoformat()}"


def _item(row: DailyRosterRow, report_date: date) -> MemberDailyReportOut:
    report = row.report
    return MemberDailyReportOut(
        id=f"{row.position.member_type}:{row.position.member_id}:{report_date.isoformat()}",
        member_type=row.position.member_type,
        member_id=str(row.position.member_id),
        display_name=row.display_name,
        avatar_url=row.avatar_url,
        group_label=row.position.group_label,
        report_date=report_date.isoformat(),
        content=report.content if report else "",
        status=report.status if report else "missing",
        submitted_at=report.submitted_at.isoformat() if report and report.submitted_at else None,
        updated_at=report.updated_at.isoformat() if report and report.updated_at else None,
    )


async def read_daily_page(tenant_id: UUID, query: MemberDailyReportPageQuery) -> MemberDailyReportPageOut:
    """Read one window of the roster and resolve its reports; a rejected cursor reads nothing."""
    scope = _scope(tenant_id, query.report_date)
    cursor = decode_cursor(query.cursor, scope, DailyPageCursor)
    settings = await okr_settings_dao.get_by_tenant(tenant_id)
    if settings is None or settings.okr_agent_id is None:
        return MemberDailyReportPageOut(items=[], next_cursor=None)
    after = (
        None
        if cursor is None
        else DailyRosterPosition(cursor.group_label, cursor.name_key, cursor.member_type, cursor.member_id)
    )
    rows = await member_daily_report_dao.list_roster_page(
        DailyRosterScope(tenant_id, settings.okr_agent_id, query.report_date), limit=query.limit, after=after
    )
    page = rows[: query.limit]
    next_cursor = (
        encode_cursor(scope, DailyPageCursor.model_validate(page[-1].position, from_attributes=True))
        if len(rows) > query.limit
        else None
    )
    return MemberDailyReportPageOut(items=[_item(row, query.report_date) for row in page], next_cursor=next_cursor)
