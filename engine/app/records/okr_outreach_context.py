"""What an OKR outreach batch reads about its targets: identities, recent talk and the company's objectives."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from uuid import UUID

from pydantic import TypeAdapter


class Channel(StrEnum):
    """How a person is reached: their external channel (Feishu, DingTalk, ...) first, else the platform, else not."""

    EXTERNAL = "external"
    PLATFORM = "platform"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class OkrPeriod:
    start: date
    end: date


@dataclass(frozen=True, slots=True)
class OutreachMember:
    id: UUID
    name: str
    user_id: UUID | None
    open_id: str | None
    external_id: str | None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> OutreachMember:
        return _MEMBER_ADAPTER.validate_python(dict(row))


@dataclass(frozen=True, slots=True)
class RecentMessage:
    role: str
    content: str
    created_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> RecentMessage:
        return _MESSAGE_ADAPTER.validate_python(dict(row))


@dataclass(frozen=True, slots=True)
class CompanyKeyResult:
    title: str
    target_value: float
    unit: str | None


@dataclass(frozen=True, slots=True)
class CompanyObjective:
    title: str
    description: str | None
    key_results: tuple[CompanyKeyResult, ...]


_MEMBER_ADAPTER = TypeAdapter(OutreachMember)
_MESSAGE_ADAPTER = TypeAdapter(RecentMessage)
