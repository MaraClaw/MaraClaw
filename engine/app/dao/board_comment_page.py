"""A keyset position in the comments of one ticket, and one page of them read from it."""

from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.records.board import BoardCommentRecord


class BoardCommentPosition(BaseModel):
    """The time and id of the last comment a client saw; the id orders comments written at the same instant."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    created_at: datetime
    id: UUID


@dataclass(frozen=True, slots=True)
class BoardCommentWindow:
    """One page to read: the board and its ticket, where to start after (None for the oldest) and the size."""

    board_id: UUID
    ticket_id: UUID
    after: BoardCommentPosition | None
    limit: int


@dataclass(frozen=True, slots=True)
class BoardCommentPage:
    """At most ``limit`` comments, oldest first; ``next_position`` is the last kept one's position when more follow."""

    items: list[BoardCommentRecord]
    next_position: BoardCommentPosition | None
