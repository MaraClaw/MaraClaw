"""A person on a board and a person a board could take, as the people routes read them: the board row joined to the user
and identity rows, so a list needs one query."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from pydantic import TypeAdapter

from app.core.domain.boards import BoardRole


@dataclass(frozen=True, slots=True)
class BoardPerson:
    """A person on a board and the role they hold there; ``is_active`` says whether they can act now (an active user
    whose identity, when they have one, is active too)."""

    user_id: UUID
    email: str | None
    display_name: str
    avatar_url: str | None
    role: BoardRole
    is_active: bool

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> BoardPerson:
        return _PERSON.validate_python(dict(row))


@dataclass(frozen=True, slots=True)
class BoardCandidate:
    """A person a board could take, and the role they hold on it already (None when they are not on it)."""

    user_id: UUID
    email: str | None
    display_name: str
    avatar_url: str | None
    board_role: BoardRole | None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> BoardCandidate:
        return _CANDIDATE.validate_python(dict(row))


_PERSON: Final = TypeAdapter(BoardPerson)
_CANDIDATE: Final = TypeAdapter(BoardCandidate)
