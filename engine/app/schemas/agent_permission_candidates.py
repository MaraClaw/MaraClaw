"""The people an agent can be shared with or handed over to, one page at a time."""

from typing import ClassVar, Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

MAX_CANDIDATE_CURSOR_LENGTH: Final = 1024
"""Characters a page cursor may have: an encrypted name and id, as long as a department page's."""
MAX_CANDIDATE_SEARCH_LENGTH: Final = 100


class PermissionCandidateOut(BaseModel):
    """An account of the agent's company, under the name and the email of its member record where that has them."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    id: UUID
    name: str
    username: str
    email: str | None
    title: str | None
    avatar_url: str | None


class PermissionCandidatesPageOut(BaseModel):
    """A page may hold fewer people than asked for, even none, while ``next_cursor`` continues."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    items: list[PermissionCandidateOut]
    next_cursor: str | None = Field(min_length=1, max_length=MAX_CANDIDATE_CURSOR_LENGTH)
