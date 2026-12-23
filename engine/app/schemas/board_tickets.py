"""Tickets and comments at the HTTP boundary: the bodies the routes take, and the tickets, comments and pages they answer.

Every text is plain: stored and returned as sent, never rendered and never read for ``@...`` (a client sends the
mentions it resolved, as ``MentionRefIn`` refs, beside the text). A title or a comment arrives trimmed.
"""

from datetime import datetime
from typing import ClassVar, Final, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.domain.boards import (
    MAX_COMMENT_LENGTH,
    MAX_TICKET_DESCRIPTION_LENGTH,
    MAX_TICKET_TITLE_LENGTH,
    BoardCommentAuthorKind,
    BoardMentionKind,
    BoardTicketPriority,
    BoardTicketType,
)
from app.schemas.board_members import MAX_PAGE_CURSOR_LENGTH
from app.schemas.board_mentions import MentionRefIn

MAX_RAW_MENTIONS: Final = 100
"""Refs one request may carry. It sits above ``MAX_MENTIONS_PER_TEXT``, which counts distinct ones and answers with the
typed 422 ``too_many_mentions``: a bound at that number would answer with the schema's 422 instead."""


def _trimmed(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


def _plain(value: str | None) -> str | None:
    """PostgreSQL text cannot hold NUL, so a text that has one is refused here instead of failing in the database."""
    if value is not None and "\x00" in value:
        raise ValueError("Text cannot contain a NUL character")
    return value


class BoardTicketCreate(BaseModel):
    """A new ticket under an id the client made, so a retry after a lost answer cannot create it twice.

    ``after_id`` places it: left out, the ticket goes to the bottom of its column; null, to the top; an id, right
    after that ticket of the column.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    id: UUID
    column_id: UUID
    title: str = Field(min_length=1, max_length=MAX_TICKET_TITLE_LENGTH)
    description: str = Field("", max_length=MAX_TICKET_DESCRIPTION_LENGTH)
    type: BoardTicketType = BoardTicketType.TASK
    priority: BoardTicketPriority = BoardTicketPriority.MEDIUM
    assignee_id: UUID | None = None
    after_id: UUID | None = None
    mentions: list[MentionRefIn] = Field(default_factory=list, max_length=MAX_RAW_MENTIONS)

    @field_validator("title", mode="before")
    @classmethod
    def trim_title(cls, value: object) -> object:
        return _trimmed(value)

    @field_validator("title", "description")
    @classmethod
    def plain_text(cls, value: str | None) -> str | None:
        return _plain(value)


class BoardTicketPatch(BaseModel):
    """An edit of a ticket, saved against the version the client read. Only the fields that are sent change.

    Only ``assignee_id`` can be null, which clears the assignee. ``mentions`` are all the refs of the new description,
    so a description sent without them mentions nobody, and ``mentions`` sent without a ``description`` is refused: the
    refs belong to the text they were resolved in.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    title: str | None = Field(None, min_length=1, max_length=MAX_TICKET_TITLE_LENGTH)
    description: str | None = Field(None, max_length=MAX_TICKET_DESCRIPTION_LENGTH)
    type: BoardTicketType | None = None
    priority: BoardTicketPriority | None = None
    assignee_id: UUID | None = None
    mentions: list[MentionRefIn] = Field(default_factory=list, max_length=MAX_RAW_MENTIONS)

    @field_validator("title", mode="before")
    @classmethod
    def trim_title(cls, value: object) -> object:
        return _trimmed(value)

    @field_validator("title", "description")
    @classmethod
    def plain_text(cls, value: str | None) -> str | None:
        return _plain(value)

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        sent = self.model_fields_set
        required = {"title": self.title, "description": self.description, "type": self.type, "priority": self.priority}
        if any(name in sent and value is None for name, value in required.items()):
            raise ValueError("title, description, type and priority cannot be null")
        if "mentions" in sent and "description" not in sent:
            raise ValueError("mentions are the refs of a description: send the description with them")
        if not sent & {*required, "assignee_id"}:
            raise ValueError("Send at least one of title, description, type, priority and assignee_id")
        return self


class BoardTicketMove(BaseModel):
    """Where a ticket goes: a column of its board and the ticket it follows there (null for the top of the column)."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    to_column_id: UUID
    after_id: UUID | None
    expected_version: int = Field(ge=1)


class BoardCommentCreate(BaseModel):
    """A new comment under an id the client made, as for a ticket."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    id: UUID
    body: str = Field(min_length=1, max_length=MAX_COMMENT_LENGTH)
    mentions: list[MentionRefIn] = Field(default_factory=list, max_length=MAX_RAW_MENTIONS)

    @field_validator("body", mode="before")
    @classmethod
    def trim_body(cls, value: object) -> object:
        return _trimmed(value)

    @field_validator("body")
    @classmethod
    def plain_text(cls, value: str | None) -> str | None:
        return _plain(value)


class BoardCommentPatch(BaseModel):
    """The new body of a comment and all the refs it carries; a body sent without refs mentions nobody."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=MAX_COMMENT_LENGTH)
    mentions: list[MentionRefIn] = Field(default_factory=list, max_length=MAX_RAW_MENTIONS)

    @field_validator("body", mode="before")
    @classmethod
    def trim_body(cls, value: object) -> object:
        return _trimmed(value)

    @field_validator("body")
    @classmethod
    def plain_text(cls, value: str | None) -> str | None:
        return _plain(value)


class BoardTicketAssigneeOut(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    id: UUID
    display_name: str
    avatar_url: str | None


class BoardMentionOut(BaseModel):
    """A mention of a text as it is shown: a person labelled by email, an agent by name."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    kind: BoardMentionKind
    id: UUID
    label: str


class BoardTicketCardOut(BaseModel):
    """A ticket as a column lists it: no description, no mentions. The position key is never shown."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    id: UUID
    column_id: UUID
    number: int
    type: BoardTicketType
    priority: BoardTicketPriority
    title: str
    assignee: BoardTicketAssigneeOut | None
    author_name: str
    version: int
    created_at: datetime
    updated_at: datetime


class BoardTicketOut(BaseModel):
    """A whole ticket. ``number`` counts the tickets of its board from 1 and stays. ``author_id`` is None once the author left; ``author_name`` is the name they wrote it under."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    id: UUID
    board_id: UUID
    column_id: UUID
    number: int
    type: BoardTicketType
    priority: BoardTicketPriority
    title: str
    description: str
    assignee: BoardTicketAssigneeOut | None
    author_id: UUID | None
    author_name: str
    author_avatar_url: str | None = None
    mentions: list[BoardMentionOut]
    version: int
    created_at: datetime
    updated_at: datetime


class BoardTicketWriteOut(BoardTicketOut):
    """A ticket as a write answers it, with the board version that write moved the board to."""

    board_version: int


class BoardTicketMoveOut(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    ticket: BoardTicketOut
    board_version: int


class BoardTicketsPageOut(BaseModel):
    """One page of a column. ``board_version`` is the version the board had when the page was read, never a newer one."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    items: list[BoardTicketCardOut]
    next_cursor: str | None = Field(max_length=MAX_PAGE_CURSOR_LENGTH)
    board_version: int


class BoardVersionOut(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    version: int


class BoardCommentOut(BaseModel):
    """A comment. ``updated_at`` is the last edit, or the time it was written; ``edited`` says which."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    id: UUID
    ticket_id: UUID
    body: str
    author_kind: BoardCommentAuthorKind
    author_user_id: UUID | None
    author_agent_id: UUID | None
    author_name: str
    author_avatar_url: str | None = None
    mentions: list[BoardMentionOut]
    created_at: datetime
    updated_at: datetime
    edited: bool


class BoardCommentWriteOut(BoardCommentOut):
    """A comment as a write answers it, with the board version that write moved the board to."""

    board_version: int


class BoardCommentsPageOut(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    items: list[BoardCommentOut]
    next_cursor: str | None = Field(max_length=MAX_PAGE_CURSOR_LENGTH)
