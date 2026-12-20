"""A person on a board and a person a board could take, as the people routes read them: the board row joined to the user
and identity rows, so a list needs one query. Also what a ticket shows of the people it names: its assignee and the label
of each mention."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from pydantic import TypeAdapter

from app.core.domain.boards import BoardMentionKind, BoardRole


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


@dataclass(frozen=True, slots=True)
class BoardAssignee:
    """The person a ticket is assigned to, as a card shows them."""

    id: UUID
    display_name: str
    avatar_url: str | None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> BoardAssignee:
        return _ASSIGNEE.validate_python(dict(row))


@dataclass(frozen=True, slots=True)
class BoardMentionLabel:
    """One person or agent a text mentions and how it names them: a person by email (their name without one)."""

    source_id: UUID
    kind: BoardMentionKind
    id: UUID
    label: str

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> BoardMentionLabel:
        return _MENTION_LABEL.validate_python(dict(row))


_PERSON: Final = TypeAdapter(BoardPerson)
_CANDIDATE: Final = TypeAdapter(BoardCandidate)
_ASSIGNEE: Final = TypeAdapter(BoardAssignee)
_MENTION_LABEL: Final = TypeAdapter(BoardMentionLabel)
