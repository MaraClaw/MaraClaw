"""Opaque position in the paid-admission review queue, bound to the status that issued it.

The position is the ``(created_at, id)`` of the last request a reviewer was shown, never an offset, so the next page
seeks strictly below it however the queue changed meanwhile: a request decided, or one that arrived, between two reads
neither skips nor repeats a row, and the boundary row itself may have left the status.
"""

from typing import ClassVar
from uuid import UUID

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict

from app.core.domain.approvals import ApprovalStatus
from app.dao.organization_admission_dao import AdmissionSeek
from app.records.organization_admission import OrganizationAdmissionRecord
from app.services.page_cursor import decode_cursor, encode_cursor


class AdmissionPosition(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    created_at: AwareDatetime
    id: UUID


def _scope(status: ApprovalStatus) -> str:
    return f"admissions:{status.value}"


def resume_after(cursor: str | None, offset: int | None, status: ApprovalStatus) -> AdmissionSeek | None:
    """Where a cursor read resumes (``None`` starts at the newest); call only once the reviewer is authorized."""
    if cursor is not None and offset is not None:
        raise HTTPException(400, "A page cursor cannot be combined with an offset")
    position = decode_cursor(cursor, _scope(status), AdmissionPosition)
    return None if position is None else (position.created_at, position.id)


def cursor_after(status: ApprovalStatus, last: OrganizationAdmissionRecord) -> str:
    """The cursor that continues strictly below ``last``, the last request of a page, in the same status."""
    return encode_cursor(_scope(status), AdmissionPosition(created_at=last.created_at, id=last.id))
