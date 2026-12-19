"""A keyset position in one column of a board, and one page of its tickets read from it."""

from dataclasses import dataclass
from typing import ClassVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.records.board import BoardTicketRecord


class BoardTicketPosition(BaseModel):
    """The position key and id of the last ticket a client saw; the id orders tickets that share a key."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    position: str = Field(pattern=r"^[0-9A-Za-z]+$")
    id: UUID


@dataclass(frozen=True, slots=True)
class BoardTicketWindow:
    """One page to read: the board and its column, where to start after (None for the top) and the size."""

    board_id: UUID
    column_id: UUID
    after: BoardTicketPosition | None
    limit: int


@dataclass(frozen=True, slots=True)
class BoardTicketPage:
    """At most ``limit`` tickets; ``next_position`` is the last kept one's position when more follow, else None."""

    items: list[BoardTicketRecord]
    next_position: BoardTicketPosition | None
