"""A keyset position among a company's member records, the permission candidates to read from it, and one page."""

from dataclasses import dataclass
from typing import ClassVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.records.org import OrgMemberRecord


class OrgMemberPosition(BaseModel):
    """The name and id of the last record a page held; the id orders records that share a name."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(max_length=100)
    id: UUID


@dataclass(frozen=True, slots=True)
class PermissionCandidateWindow:
    """One page to read: the company, a literal piece of a name or an email (None for everyone), where to start after,
    and the size."""

    tenant_id: UUID
    search: str | None
    after: OrgMemberPosition | None
    limit: int


@dataclass(frozen=True, slots=True)
class OrgMemberPage:
    """At most ``limit`` records; ``next_position`` is the last kept one's position when more follow, else None."""

    items: list[OrgMemberRecord]
    next_position: OrgMemberPosition | None
