"""A keyset position among the people of a board, the windows to read from it and one page of each."""

from dataclasses import dataclass
from typing import ClassVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class BoardPersonPosition(BaseModel):
    """The name and id of the last person a client saw; the id orders people who share a name."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    display_name: str
    user_id: UUID


@dataclass(frozen=True, slots=True)
class BoardMemberWindow:
    """One page of the people on a board: where to start after (None for the top) and the size."""

    board_id: UUID
    tenant_id: UUID
    after: BoardPersonPosition | None
    limit: int


@dataclass(frozen=True, slots=True)
class BoardCandidateWindow:
    """One page of the people a board could take: the text their name or email must contain (None for any), whether
    people already on the board are listed too, where to start after and the size."""

    board_id: UUID
    tenant_id: UUID
    search: str | None
    include_members: bool
    after: BoardPersonPosition | None
    limit: int


@dataclass(frozen=True, slots=True)
class BoardPersonPage[T]:
    """At most ``limit`` people; ``next_position`` is the last kept one's position when more follow, else None."""

    items: list[T]
    next_position: BoardPersonPosition | None
