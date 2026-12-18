"""A keyset position in one company's department directory, and one page read from it."""

from dataclasses import dataclass
from typing import ClassVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.records.org_department import OrgDepartmentRecord


class DepartmentPosition(BaseModel):
    """The name and id of the last department a client saw; the id orders departments whose names fold alike."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(max_length=100)
    id: UUID


@dataclass(frozen=True, slots=True)
class DepartmentWindow:
    """One page to read: the company, a literal name fragment (None for all), where to start after, and the size."""

    tenant_id: UUID
    search: str | None
    after: DepartmentPosition | None
    limit: int


@dataclass(frozen=True, slots=True)
class DepartmentPage:
    """At most ``limit`` departments; ``next_position`` is the last kept one's position when more follow, else None."""

    items: list[OrgDepartmentRecord]
    next_position: DepartmentPosition | None
