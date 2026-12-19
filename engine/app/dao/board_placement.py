"""Where a ticket goes in a column, as the database sees its neighbors: the question a placement asks and its answer."""

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID


class PlaceAt(StrEnum):
    """The top of a column, its bottom, or the place right after one of its tickets."""

    TOP = "top"
    BOTTOM = "bottom"
    AFTER = "after"


@dataclass(frozen=True, slots=True)
class PlacementQuery:
    """A place in one column of one board.

    ``anchor_id`` is the ticket the place follows (for ``AFTER``). ``moving_id`` is the ticket being moved, which is
    never counted among the neighbors, wherever it sits now; a create has none.
    """

    board_id: UUID
    column_id: UUID
    at: PlaceAt
    anchor_id: UUID | None = None
    moving_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class Placement:
    """What the column holds around the place: ``column_found`` says it is a column of the board, ``anchor_found``
    that the anchor is another ticket of that column. ``lower`` and ``upper`` are the keys of the tickets just before
    and after the place (None at an end), the two keys a new key goes between."""

    column_found: bool
    anchor_found: bool
    lower: str | None
    upper: str | None
