"""Kanban boards: the boards of a company, the people on them, their columns, tickets, comments and mentions."""

from collections.abc import Mapping
from typing import ClassVar, Final, final
from uuid import UUID

from app.core.domain.boards import BoardRole
from app.core.json_types import int_from_row
from app.dao.base import BaseDAO
from app.dao.board_page import BoardTicketPage, BoardTicketPosition, BoardTicketWindow
from app.db.session import connection_ctx
from app.records.board import (
    BoardColumnRecord,
    BoardCommentRecord,
    BoardMemberRecord,
    BoardMentionRecord,
    BoardRecord,
    BoardTicketRecord,
)

_MEMBER_COLUMNS: Final = "board_id, user_id, tenant_id, role, created_at"
_EDITABLE_TICKET_COLUMNS: Final = frozenset({"title", "description", "assignee_id", "column_id", "position"})


@final
class BoardDAO(BaseDAO[BoardRecord]):
    """The boards of a company. A board's ``version`` moves only through ``bump_version``, never through ``update``."""

    table: ClassVar[str] = "boards"
    columns: ClassVar[tuple[str, ...]] = (
        "id",
        "tenant_id",
        "name",
        "version",
        "created_by",
        "created_at",
        "updated_at",
    )
    record_factory = staticmethod(BoardRecord.from_row)

    async def get_for_tenant(self, board_id: UUID, tenant_id: UUID) -> BoardRecord | None:
        """The board of this company; a missing board and another company's look the same to the caller."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM {self.table} WHERE id = %(id)s AND tenant_id = %(tenant)s",
                {"id": board_id, "tenant": tenant_id},
            )
            return self._from_row(row) if row is not None else None

    async def list_for_tenant(self, tenant_id: UUID) -> list[BoardRecord]:
        """Every board of the company by name ignoring case; a company holds at most the few its tier allows."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM {self.table} WHERE tenant_id = %(tenant)s ORDER BY lower(name), id",
                {"tenant": tenant_id},
            )
            return [self._from_row(row) for row in rows]

    async def count_for_tenant(self, tenant_id: UUID) -> int:
        async with self.session() as db:
            return int_from_row(
                await db.fetchval(
                    f"SELECT count(*) FROM {self.table} WHERE tenant_id = %(tenant)s", {"tenant": tenant_id}
                )
            )

    async def bump_version(self, board_id: UUID, tenant_id: UUID) -> int | None:
        """Move the board one version forward and answer the new one; None when the company has no such board.

        The row stays locked until the caller's transaction ends, so a writer that bumps first serializes the writers
        behind it on this board.
        """
        async with self.session() as db:
            row = await db.fetchone(
                f"UPDATE {self.table} SET version = version + 1, updated_at = now() "
                "WHERE id = %(id)s AND tenant_id = %(tenant)s RETURNING version",
                {"id": board_id, "tenant": tenant_id},
            )
            return int_from_row(row["version"]) if row is not None else None

    async def rename(self, board_id: UUID, tenant_id: UUID, name: str) -> BoardRecord | None:
        """Give the company's board a new name and move it one version forward; None when the company has no such board.

        A name another board of the company already holds, in any case, raises ``UniqueViolationError``.
        """
        async with self.session() as db:
            row = await db.fetchone(
                f"UPDATE {self.table} SET name = %(name)s, version = version + 1, updated_at = now() "
                f"WHERE id = %(id)s AND tenant_id = %(tenant)s RETURNING {self._select_list()}",
                {"id": board_id, "tenant": tenant_id, "name": name},
            )
            return self._from_row(row) if row is not None else None

    async def delete_for_tenant(self, board_id: UUID, tenant_id: UUID) -> BoardRecord | None:
        """Delete the company's board with everything on it and answer it; None when the company has no such board."""
        async with self.session() as db:
            row = await db.fetchone(
                f"DELETE FROM {self.table} WHERE id = %(id)s AND tenant_id = %(tenant)s RETURNING {self._select_list()}",
                {"id": board_id, "tenant": tenant_id},
            )
            return self._from_row(row) if row is not None else None


@final
class BoardMemberDAO:
    """The people on a board.

    Its key is the board and the person, so this is not a ``BaseDAO``: that class would read, update and delete a
    whole board's members by the board id alone.
    """

    async def get(self, board_id: UUID, user_id: UUID) -> BoardMemberRecord | None:
        async with connection_ctx() as db:
            row = await db.fetchone(
                f"SELECT {_MEMBER_COLUMNS} FROM board_members WHERE board_id = %(board)s AND user_id = %(user)s",
                {"board": board_id, "user": user_id},
            )
            return BoardMemberRecord.from_row(row) if row is not None else None

    async def list_for_user(self, user_id: UUID, tenant_id: UUID) -> list[BoardMemberRecord]:
        """The boards of this company the person is on, with the role they hold on each.

        A board they reach only as an organization admin has no row here, and a row left from another company is
        never answered.
        """
        async with connection_ctx() as db:
            rows = await db.fetchall(
                f"SELECT {_MEMBER_COLUMNS} FROM board_members WHERE user_id = %(user)s AND tenant_id = %(tenant)s",
                {"user": user_id, "tenant": tenant_id},
            )
            return [BoardMemberRecord.from_row(row) for row in rows]

    async def add(self, board_id: UUID, tenant_id: UUID, user_id: UUID, role: BoardRole) -> bool:
        """Put the person on the board; False when they already were, whatever role they hold there."""
        async with connection_ctx() as db:
            row = await db.fetchone(
                "INSERT INTO board_members (board_id, user_id, tenant_id, role) "
                "VALUES (%(board)s, %(user)s, %(tenant)s, %(role)s) "
                "ON CONFLICT (board_id, user_id) DO NOTHING RETURNING user_id",
                {"board": board_id, "user": user_id, "tenant": tenant_id, "role": role.value},
            )
            return row is not None

    async def remove(self, board_id: UUID, user_id: UUID) -> bool:
        """Take the person off the board; False when they were not on it."""
        async with connection_ctx() as db:
            row = await db.fetchone(
                "DELETE FROM board_members WHERE board_id = %(board)s AND user_id = %(user)s RETURNING user_id",
                {"board": board_id, "user": user_id},
            )
            return row is not None

    async def count_for_board(self, board_id: UUID) -> int:
        async with connection_ctx() as db:
            return int_from_row(
                await db.fetchval("SELECT count(*) FROM board_members WHERE board_id = %(board)s", {"board": board_id})
            )


@final
class BoardColumnDAO(BaseDAO[BoardColumnRecord]):
    """The columns of a board."""

    table: ClassVar[str] = "board_columns"
    columns: ClassVar[tuple[str, ...]] = ("id", "tenant_id", "board_id", "name", "position", "created_at")
    record_factory = staticmethod(BoardColumnRecord.from_row)

    async def list_for_board(self, board_id: UUID) -> list[BoardColumnRecord]:
        """The board's columns left to right in bytewise key order; a board holds at most a few dozen."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM {self.table} WHERE board_id = %(board)s ORDER BY position",
                {"board": board_id},
            )
            return [self._from_row(row) for row in rows]


@final
class BoardTicketDAO(BaseDAO[BoardTicketRecord]):
    """The tickets of a board. A ticket's ``version`` moves only through ``update_if_version``, never through ``update``."""

    table: ClassVar[str] = "board_tickets"
    columns: ClassVar[tuple[str, ...]] = (
        "id",
        "tenant_id",
        "board_id",
        "column_id",
        "title",
        "description",
        "position",
        "version",
        "author_id",
        "author_name",
        "assignee_id",
        "created_at",
        "updated_at",
    )
    record_factory = staticmethod(BoardTicketRecord.from_row)

    async def get_in_board(self, ticket_id: UUID, board_id: UUID) -> BoardTicketRecord | None:
        """The ticket when it sits on this board; a ticket of another board looks missing."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM {self.table} WHERE id = %(id)s AND board_id = %(board)s",
                {"id": ticket_id, "board": board_id},
            )
            return self._from_row(row) if row is not None else None

    async def count_for_board(self, board_id: UUID, tenant_id: UUID) -> int:
        async with self.session() as db:
            return int_from_row(
                await db.fetchval(
                    f"SELECT count(*) FROM {self.table} WHERE tenant_id = %(tenant)s AND board_id = %(board)s",
                    {"tenant": tenant_id, "board": board_id},
                )
            )

    async def list_page(self, window: BoardTicketWindow) -> BoardTicketPage:
        """One column in ``(position, id)`` order, strictly after ``window.after``.

        One row more than ``window.limit`` is read: its presence is how a page knows another follows, and it is never
        returned. The seek is the position itself, never an OFFSET, so a page costs the same however deep it is and a
        cursor stays valid while tickets move or are deleted around it.
        """
        params: dict[str, object] = {
            "board": window.board_id,
            "column": window.column_id,
            "lookahead": window.limit + 1,
        }
        seek = ""
        if window.after is not None:
            params.update(after_position=window.after.position, after_id=window.after.id)
            seek = "AND (position, id) > (%(after_position)s::text, %(after_id)s) "
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM {self.table} "
                f"WHERE board_id = %(board)s AND column_id = %(column)s {seek}"
                "ORDER BY position, id LIMIT %(lookahead)s",
                params,
            )
        tickets = [self._from_row(row) for row in rows]
        kept = tickets[: window.limit]
        last = kept[-1] if len(tickets) > window.limit else None
        return BoardTicketPage(kept, None if last is None else BoardTicketPosition(position=last.position, id=last.id))

    async def update_if_version(
        self, ticket_id: UUID, board_id: UUID, expected_version: int, changes: Mapping[str, object]
    ) -> BoardTicketRecord | None:
        """Apply ``changes`` and move the ticket one version forward, only while it is on this board at ``expected_version``.

        ``changes`` may set ``title``, ``description``, ``assignee_id`` (None clears it), ``column_id`` and ``position``;
        any other column raises ValueError. None means nothing matched: the ticket is gone, sits on another board or has
        moved past the version the caller read.
        """
        unknown = changes.keys() - _EDITABLE_TICKET_COLUMNS
        if unknown:
            raise ValueError(f"A ticket update cannot set {sorted(unknown)}")
        assignments = [f"{column} = %({column})s" for column in changes]
        assignments += ["version = version + 1", "updated_at = now()"]
        params: dict[str, object] = {**changes, "ticket": ticket_id, "board": board_id, "expected": expected_version}
        async with self.session() as db:
            row = await db.fetchone(
                f"UPDATE {self.table} SET {', '.join(assignments)} "
                "WHERE id = %(ticket)s AND board_id = %(board)s AND version = %(expected)s "
                f"RETURNING {self._select_list()}",
                params,
            )
            return self._from_row(row) if row is not None else None


@final
class BoardCommentDAO(BaseDAO[BoardCommentRecord]):
    """The comments on tickets."""

    table: ClassVar[str] = "board_comments"
    columns: ClassVar[tuple[str, ...]] = (
        "id",
        "tenant_id",
        "board_id",
        "ticket_id",
        "author_kind",
        "author_user_id",
        "author_agent_id",
        "author_name",
        "body",
        "created_at",
        "edited_at",
    )
    record_factory = staticmethod(BoardCommentRecord.from_row)


@final
class BoardMentionDAO(BaseDAO[BoardMentionRecord]):
    """The @ mentions in tickets and comments. ``create`` takes ``ticket_id`` and ``comment_id``, never ``source_id``."""

    table: ClassVar[str] = "board_mentions"
    columns: ClassVar[tuple[str, ...]] = (
        "id",
        "tenant_id",
        "board_id",
        "ticket_id",
        "comment_id",
        "source_id",
        "target_kind",
        "target_id",
        "created_by",
        "created_at",
    )
    record_factory = staticmethod(BoardMentionRecord.from_row)


board_dao = BoardDAO()
board_member_dao = BoardMemberDAO()
board_column_dao = BoardColumnDAO()
board_ticket_dao = BoardTicketDAO()
board_comment_dao = BoardCommentDAO()
board_mention_dao = BoardMentionDAO()
