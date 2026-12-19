"""Board mentions at the HTTP boundary: the ref a client sends with a text, and the picker's query and candidates."""

from enum import StrEnum
from typing import ClassVar, Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.core.domain.boards import BoardMentionKind

MAX_MENTION_SEARCH_LENGTH: Final = 100
"""Characters in a candidate search."""
MAX_MENTION_CURSOR_LENGTH: Final = 2048
"""Characters in a candidate cursor: an encrypted position that carries the last label shown."""
DEFAULT_MENTION_CANDIDATES: Final = 20
MAX_MENTION_CANDIDATES: Final = 50


class MentionRefIn(BaseModel):
    """One mention as the picker resolved it. The server never reads ``@...`` out of a text: only these refs count."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    kind: BoardMentionKind
    id: UUID


class MentionKindFilter(StrEnum):
    """Which candidates a picker asks for; ``all`` lists the people first and the agents after them."""

    USER = "user"
    AGENT = "agent"
    ALL = "all"


class MentionCandidateOut(BaseModel):
    """Someone or something a text may mention: a person, labelled by email, or an agent, labelled by name."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, from_attributes=True)

    kind: BoardMentionKind
    id: UUID
    label: str
    avatar_url: str | None


class MentionCandidatesOut(BaseModel):
    """One page of candidates; ``next_cursor`` is None on the last page."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    items: list[MentionCandidateOut]
    next_cursor: str | None = Field(min_length=1, max_length=MAX_MENTION_CURSOR_LENGTH)
