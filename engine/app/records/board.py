"""Kanban boards: a board, the people on it, its columns and tickets, the comments on a ticket and the mentions in them."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final
from uuid import UUID

from pydantic import TypeAdapter

from app.core.domain.boards import (
    BoardCommentAuthorKind,
    BoardMentionKind,
    BoardRole,
    BoardTicketPriority,
    BoardTicketType,
)


@dataclass(frozen=True, slots=True)
class BoardRecord:
    """One board of a company. ``version`` moves one step on every write to the board or to anything on it.

    ``key`` and a ticket's number make the ticket's name, ROAD-12; it stays when the board is renamed.
    """

    id: UUID
    tenant_id: UUID
    name: str
    key: str
    version: int
    created_by: UUID | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> BoardRecord:
        return _BOARD.validate_python(dict(row))


@dataclass(frozen=True, slots=True)
class BoardMemberRecord:
    """A person on a board; an organization admin reaches every board of the organization without one."""

    board_id: UUID
    user_id: UUID
    tenant_id: UUID
    role: BoardRole
    created_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> BoardMemberRecord:
        return _MEMBER.validate_python(dict(row))


@dataclass(frozen=True, slots=True)
class BoardColumnRecord:
    """A column of a board; ``position`` is a fractional key that sorts bytewise among the board's columns."""

    id: UUID
    tenant_id: UUID
    board_id: UUID
    name: str
    position: str
    created_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> BoardColumnRecord:
        return _COLUMN.validate_python(dict(row))


@dataclass(frozen=True, slots=True)
class BoardTicketRecord:
    """A ticket in one column of a board; ``position`` is a fractional key that sorts bytewise within the column.

    ``number`` counts the tickets of the board from 1 and is never used again. ``author_name`` is the name the author
    had when they wrote it, kept after the author is deleted.
    """

    id: UUID
    tenant_id: UUID
    board_id: UUID
    column_id: UUID
    number: int
    type: BoardTicketType
    priority: BoardTicketPriority
    title: str
    description: str
    position: str
    version: int
    author_id: UUID | None
    author_name: str
    assignee_id: UUID | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> BoardTicketRecord:
        return _TICKET.validate_python(dict(row))


@dataclass(frozen=True, slots=True)
class BoardCommentRecord:
    """A comment on a ticket, written by a person or by an agent run; the author's name is the one they had then."""

    id: UUID
    tenant_id: UUID
    board_id: UUID
    ticket_id: UUID
    author_kind: BoardCommentAuthorKind
    author_user_id: UUID | None
    author_agent_id: UUID | None
    author_name: str
    body: str
    created_at: datetime
    edited_at: datetime | None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> BoardCommentRecord:
        return _COMMENT.validate_python(dict(row))


@dataclass(frozen=True, slots=True)
class BoardMentionRecord:
    """One @ mention of a person or an agent, in a ticket's description or in one of its comments.

    ``source_id`` is the comment, or the ticket for a mention in its description; the database generates it.
    """

    id: UUID
    tenant_id: UUID
    board_id: UUID
    ticket_id: UUID
    comment_id: UUID | None
    source_id: UUID
    target_kind: BoardMentionKind
    target_id: UUID
    created_by: UUID | None
    created_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> BoardMentionRecord:
        return _MENTION.validate_python(dict(row))


_BOARD: Final = TypeAdapter(BoardRecord)
_MEMBER: Final = TypeAdapter(BoardMemberRecord)
_COLUMN: Final = TypeAdapter(BoardColumnRecord)
_TICKET: Final = TypeAdapter(BoardTicketRecord)
_COMMENT: Final = TypeAdapter(BoardCommentRecord)
_MENTION: Final = TypeAdapter(BoardMentionRecord)
