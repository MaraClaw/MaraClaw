"""Board people and column HTTP boundaries: the bodies the routes take, and the people, pages and columns they answer."""

from typing import ClassVar, Final, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.domain.boards import MAX_COLUMN_NAME_LENGTH, MAX_MEMBERS_PER_BOARD, BoardRole

MAX_PAGE_CURSOR_LENGTH: Final = 1024
"""Characters a page cursor may have: an encrypted name and id, as long as a department page's."""
MAX_SEARCH_LENGTH: Final = 100


def _trimmed(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


class BoardAdminsSet(BaseModel):
    """The whole admin set of a board: every listed person administers it, every other admin becomes a member."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    user_ids: list[UUID] = Field(max_length=MAX_MEMBERS_PER_BOARD)


class BoardMemberAdd(BaseModel):
    """The person to put on a board; they always join as a member, never as an admin."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    user_id: UUID


class BoardMemberOut(BaseModel):
    """A person on a board; ``is_active`` is False for someone who can no longer act, who stays listed."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    user_id: UUID
    email: str | None
    display_name: str
    avatar_url: str | None
    role: BoardRole
    is_active: bool


class BoardMembersPageOut(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    items: list[BoardMemberOut]
    next_cursor: str | None


class BoardAdminsOut(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    items: list[BoardMemberOut]


class BoardCandidateOut(BaseModel):
    """A person the board could take; ``board_role`` is the role they hold on it already, None when they are not on it."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    user_id: UUID
    email: str | None
    display_name: str
    avatar_url: str | None
    board_role: BoardRole | None


class BoardCandidatesPageOut(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    items: list[BoardCandidateOut]
    next_cursor: str | None


class BoardColumnCreate(BaseModel):
    """A new column: appended at the end, or right after the column ``after_id`` names."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=MAX_COLUMN_NAME_LENGTH)
    after_id: UUID | None = None

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value: object) -> object:
        return _trimmed(value)


class BoardColumnPatch(BaseModel):
    """A rename, a move or both. A sent ``after_id`` moves the column right after that column, or to the first place
    when it is null; an absent one leaves the column where it is."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=MAX_COLUMN_NAME_LENGTH)
    after_id: UUID | None = None

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value: object) -> object:
        return _trimmed(value)

    @model_validator(mode="after")
    def require_a_change(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Send a name, an after_id or both")
        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("A column name cannot be null")
        return self


class BoardColumnOut(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    id: UUID
    name: str


class BoardColumnsOut(BaseModel):
    """The columns of a board, left to right."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    items: list[BoardColumnOut]
