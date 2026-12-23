"""Kanban boards: the boards of a company, the people on them, their columns, tickets, comments and mentions."""

from collections.abc import Mapping, Sequence
from typing import ClassVar, Final, final
from uuid import UUID

from app.core.domain.boards import BoardMentionKind, BoardRole
from app.core.domain.users import UserRole
from app.core.json_types import (
    int_from_row,
    json_as_bool,
    str_from_row,
    str_from_row_opt,
    uuid_from_row,
    uuid_from_row_opt,
    uuid_list_from_rows,
)
from app.dao.agent_dao import VISIBLE_TO_USER_SQL
from app.dao.base import BaseDAO
from app.dao.board_comment_page import BoardCommentPage, BoardCommentPosition, BoardCommentWindow
from app.dao.board_member_page import BoardCandidateWindow, BoardMemberWindow, BoardPersonPage, BoardPersonPosition
from app.dao.board_mention_page import (
    MentionCandidate,
    MentionCandidateWindow,
    MentionSource,
    MentionTargets,
)
from app.dao.board_page import BoardTicketPage, BoardTicketPosition, BoardTicketWindow
from app.dao.board_placement import PlaceAt, Placement, PlacementQuery
from app.db.session import connection_ctx
from app.records.board import (
    BoardColumnRecord,
    BoardCommentRecord,
    BoardMemberRecord,
    BoardMentionRecord,
    BoardRecord,
    BoardTicketRecord,
)
from app.records.board_person import BoardAssignee, BoardCandidate, BoardMentionLabel, BoardPerson

_MEMBER_COLUMNS: Final = "board_id, user_id, tenant_id, role, created_at"
_PEOPLE_COLUMNS: Final = "u.id AS user_id, i.email, u.display_name, u.avatar_url"
_BOARD_PEOPLE: Final = (
    f"SELECT {_PEOPLE_COLUMNS}, m.role, (u.is_active IS TRUE AND COALESCE(i.is_active, TRUE)) AS is_active "
    "FROM board_members m JOIN users u ON u.id = m.user_id LEFT JOIN identities i ON i.id = u.identity_id "
    "WHERE m.board_id = %(board)s AND m.tenant_id = %(tenant)s "
)
"""The head of a query over the people on one board of one company: a row on the board joined to the user and identity.

``is_active`` is whether the person can act now: an active user whose identity, when they have one, is active too.
"""
_ELIGIBLE_USER: Final = (
    "u.tenant_id = %(tenant)s AND u.is_active IS TRUE "
    f"AND u.role IN ('{UserRole.MEMBER}', '{UserRole.AGENT_ADMIN}') "
    "AND (i.id IS NULL OR (i.is_active IS TRUE AND i.is_platform_admin IS NOT TRUE))"
)
"""The people a board may take, as a condition over ``users u`` and ``identities i`` (left joined).

Active members of the company with a live identity, if any, who are neither its organization admins nor platform admins,
by role or by identity: those reach every board of their company, or none, with no row of their own.
"""
_PEOPLE_SEEK: Final = "AND (u.display_name, u.id) > (%(after_name)s::text, %(after_id)s) "
_EDITABLE_TICKET_COLUMNS: Final = frozenset(
    {"title", "description", "type", "priority", "assignee_id", "column_id", "position"}
)
_ACCESS_SET: Final = (
    "FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
    "WHERE u.tenant_id = %(tenant_id)s AND u.is_active IS TRUE "
    f"AND u.role <> '{UserRole.PLATFORM_ADMIN}' AND i.is_platform_admin IS NOT TRUE "
    f"AND (u.role = '{UserRole.ORG_ADMIN}' OR EXISTS ("
    "SELECT 1 FROM board_members m WHERE m.board_id = %(board_id)s AND m.user_id = u.id))"
)
"""The people a text on a board may mention, as the tail of a query over ``users u`` and ``identities i``.

It is ``services/board_access.board_access`` as a set: an active member of the organization who is no platform admin
(by role or by identity) and either its organization admin or a person with a row on the board.
"""
_PERSON_LABEL: Final = "COALESCE(NULLIF(i.email, ''), u.display_name)"
_PERSON_SEARCH: Final = "(i.email ILIKE %(search)s ESCAPE E'\\\\' OR u.display_name ILIKE %(search)s ESCAPE E'\\\\')"
_MENTIONABLE_AGENT: Final = f"a.is_system IS NOT TRUE AND {VISIBLE_TO_USER_SQL}"
_AGENT_SEARCH: Final = "a.name ILIKE %(search)s ESCAPE E'\\\\'"
_PLACEMENT_HEAD: Final = (
    "WITH anchor AS (SELECT position FROM board_tickets WHERE id = %(anchor)s::uuid AND board_id = %(board)s "
    "AND column_id = %(column)s AND id IS DISTINCT FROM %(moving)s::uuid) "
    "SELECT EXISTS (SELECT 1 FROM board_columns WHERE id = %(column)s AND board_id = %(board)s) AS column_found, "
    "EXISTS (SELECT 1 FROM anchor) AS anchor_found, "
)
_OTHER_TICKETS: Final = "FROM board_tickets WHERE column_id = %(column)s AND id IS DISTINCT FROM %(moving)s::uuid"
_PLACEMENT_NEIGHBORS: Final = {
    PlaceAt.TOP: f"NULL::text AS lower_key, (SELECT min(position) {_OTHER_TICKETS}) AS upper_key",
    PlaceAt.BOTTOM: f"(SELECT max(position) {_OTHER_TICKETS}) AS lower_key, NULL::text AS upper_key",
    PlaceAt.AFTER: (
        "(SELECT position FROM anchor) AS lower_key, "
        f"(SELECT min(position) {_OTHER_TICKETS} AND position > (SELECT position FROM anchor)) AS upper_key"
    ),
}
"""The neighbors of a place in a column, by where it is: the keys just before and after it among the other tickets."""


def _contains_pattern(fragment: str) -> str:
    """``fragment`` as an ILIKE pattern for text that contains it: ``%``, ``_`` and the backslash match themselves."""
    return "%" + fragment.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _candidate(kind: BoardMentionKind, row: Mapping[str, object]) -> MentionCandidate:
    return MentionCandidate(
        kind, uuid_from_row(row["id"]), str_from_row(row["label"]), str_from_row(row["avatar_url"]) or None
    )


@final
class BoardDAO(BaseDAO[BoardRecord]):
    """The boards of a company. A board's ``version`` moves only through ``bump_version``, never through ``update``."""

    table: ClassVar[str] = "boards"
    columns: ClassVar[tuple[str, ...]] = (
        "id",
        "tenant_id",
        "name",
        "key",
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

    async def take_ticket_number(self, board_id: UUID, tenant_id: UUID) -> int | None:
        """Give out the board's next ticket number, from 1; None when the company has no such board.

        A number given out is never given again, even after its ticket is deleted. The caller holds the board row
        (``bump_version``), and a rollback gives the number back.
        """
        async with self.session() as db:
            row = await db.fetchone(
                f"UPDATE {self.table} SET last_ticket_number = last_ticket_number + 1 "
                "WHERE id = %(id)s AND tenant_id = %(tenant)s RETURNING last_ticket_number",
                {"id": board_id, "tenant": tenant_id},
            )
            return int_from_row(row["last_ticket_number"]) if row is not None else None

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


def _person_page[T: (BoardPerson, BoardCandidate)](found: list[T], limit: int) -> BoardPersonPage[T]:
    """The first ``limit`` of the rows read with one more than ``limit``: that extra row only says another page follows."""
    kept = found[:limit]
    last = kept[-1] if len(found) > limit else None
    position = None if last is None else BoardPersonPosition(display_name=last.display_name, user_id=last.user_id)
    return BoardPersonPage(kept, position)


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

    async def list_for_board(self, board_id: UUID) -> list[BoardMemberRecord]:
        """Every row of the board, admins and members, in no particular order; a board holds at most 200."""
        async with connection_ctx() as db:
            rows = await db.fetchall(
                f"SELECT {_MEMBER_COLUMNS} FROM board_members WHERE board_id = %(board)s", {"board": board_id}
            )
            return [BoardMemberRecord.from_row(row) for row in rows]

    async def get_person(self, board_id: UUID, tenant_id: UUID, user_id: UUID) -> BoardPerson | None:
        """The person on the company's board as the people list shows them; None when they are not on it."""
        async with connection_ctx() as db:
            row = await db.fetchone(
                _BOARD_PEOPLE + "AND m.user_id = %(user)s", {"board": board_id, "tenant": tenant_id, "user": user_id}
            )
            return BoardPerson.from_row(row) if row is not None else None

    async def list_admins(self, board_id: UUID, tenant_id: UUID) -> list[BoardPerson]:
        """The board's admins by name, then id."""
        async with connection_ctx() as db:
            rows = await db.fetchall(
                _BOARD_PEOPLE + f"AND m.role = '{BoardRole.ADMIN}' ORDER BY u.display_name, u.id",
                {"board": board_id, "tenant": tenant_id},
            )
            return [BoardPerson.from_row(row) for row in rows]

    async def list_page(self, window: BoardMemberWindow) -> BoardPersonPage[BoardPerson]:
        """The people on the board by name, then id, strictly after ``window.after``; inactive ones are listed too.

        One row more than ``window.limit`` is read to know whether another page follows. The seek is the position
        itself, never an OFFSET, so a page costs the same however deep it is and a cursor stays valid while people
        join or leave around it.
        """
        params: dict[str, object] = {
            "board": window.board_id,
            "tenant": window.tenant_id,
            "lookahead": window.limit + 1,
        }
        seek = ""
        if window.after is not None:
            params.update(after_name=window.after.display_name, after_id=window.after.user_id)
            seek = _PEOPLE_SEEK
        async with connection_ctx() as db:
            rows = await db.fetchall(_BOARD_PEOPLE + seek + "ORDER BY u.display_name, u.id LIMIT %(lookahead)s", params)
        return _person_page([BoardPerson.from_row(row) for row in rows], window.limit)

    async def list_candidates_page(self, window: BoardCandidateWindow) -> BoardPersonPage[BoardCandidate]:
        """The people the company's board may take by name, then id, strictly after ``window.after``.

        People already on the board are left out unless ``window.include_members``; the others carry the role they
        hold there. ``window.search`` is a literal, case-insensitive piece of a name or an email: ``%``, ``_`` and the
        backslash match themselves. Paged as ``list_page`` is.
        """
        params: dict[str, object] = {
            "board": window.board_id,
            "tenant": window.tenant_id,
            "lookahead": window.limit + 1,
        }
        conditions = "" if window.include_members else "AND m.user_id IS NULL "
        if window.search is not None:
            params["search"] = window.search
            conditions += (
                "AND (strpos(lower(u.display_name), lower(%(search)s::text)) > 0 "
                "OR strpos(lower(i.email), lower(%(search)s::text)) > 0) "
            )
        if window.after is not None:
            params.update(after_name=window.after.display_name, after_id=window.after.user_id)
            conditions += _PEOPLE_SEEK
        async with connection_ctx() as db:
            rows = await db.fetchall(
                f"SELECT {_PEOPLE_COLUMNS}, m.role AS board_role FROM users u "
                "LEFT JOIN identities i ON i.id = u.identity_id "
                "LEFT JOIN board_members m ON m.board_id = %(board)s AND m.user_id = u.id "
                f"WHERE {_ELIGIBLE_USER} {conditions}ORDER BY u.display_name, u.id LIMIT %(lookahead)s",
                params,
            )
        return _person_page([BoardCandidate.from_row(row) for row in rows], window.limit)

    async def eligible_users(self, tenant_id: UUID, user_ids: Sequence[UUID]) -> set[UUID]:
        """Which of these people a board of the company may take."""
        async with connection_ctx() as db:
            rows = await db.fetchall(
                "SELECT u.id FROM users u LEFT JOIN identities i ON i.id = u.identity_id "
                f"WHERE u.id = ANY(%(ids)s::uuid[]) AND {_ELIGIBLE_USER}",
                {"tenant": tenant_id, "ids": list(user_ids)},
            )
            return {uuid_from_row(row["id"]) for row in rows}

    async def set_admins(self, board_id: UUID, tenant_id: UUID, admin_ids: Sequence[UUID]) -> None:
        """Make exactly these people the board's admins.

        Each gets an admin row, a new one when they had none; every other admin becomes a member and stays on the board.
        """
        params: dict[str, object] = {
            "board": board_id,
            "tenant": tenant_id,
            "ids": list(admin_ids),
            "admin": BoardRole.ADMIN.value,
            "member": BoardRole.MEMBER.value,
        }
        async with connection_ctx() as db:
            await db.execute(
                "INSERT INTO board_members (board_id, user_id, tenant_id, role) "
                "SELECT %(board)s, id, %(tenant)s, %(admin)s FROM unnest(%(ids)s::uuid[]) AS id "
                "ON CONFLICT (board_id, user_id) DO UPDATE SET role = EXCLUDED.role",
                params,
            )
            await db.execute(
                "UPDATE board_members SET role = %(member)s "
                "WHERE board_id = %(board)s AND role = %(admin)s AND user_id <> ALL(%(ids)s::uuid[])",
                params,
            )

    async def unassign_tickets(self, board_id: UUID, tenant_id: UUID, user_id: UUID) -> None:
        """Clear the person from every ticket of the board they were assigned to; the tickets keep their version."""
        async with connection_ctx() as db:
            await db.execute(
                "UPDATE board_tickets SET assignee_id = NULL "
                "WHERE board_id = %(board)s AND tenant_id = %(tenant)s AND assignee_id = %(user)s",
                {"board": board_id, "tenant": tenant_id, "user": user_id},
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

    async def get_in_board(self, column_id: UUID, board_id: UUID) -> BoardColumnRecord | None:
        """The column when it belongs to this board; a column of another board looks missing."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM {self.table} WHERE id = %(id)s AND board_id = %(board)s",
                {"id": column_id, "board": board_id},
            )
            return self._from_row(row) if row is not None else None

    async def renumber(self, board_id: UUID, keys: Sequence[tuple[UUID, str]]) -> None:
        """Give each of these columns of the board its key in one statement, so columns may swap or shift places.

        The key is unique per board, so the check waits for the end of the statement instead of failing on a column
        that has not moved yet.
        """
        async with self.session() as db:
            await db.execute("SET CONSTRAINTS uq_board_columns_board_position DEFERRED")
            await db.execute(
                f"UPDATE {self.table} AS c SET position = k.position "
                "FROM unnest(%(ids)s::uuid[], %(keys)s::text[]) AS k(id, position) "
                "WHERE c.id = k.id AND c.board_id = %(board)s",
                {"board": board_id, "ids": [column for column, _ in keys], "keys": [key for _, key in keys]},
            )
            await db.execute("SET CONSTRAINTS uq_board_columns_board_position IMMEDIATE")

    async def ticket_ids(self, column_id: UUID) -> list[UUID]:
        """The tickets in the column in the order they are shown: key, then id."""
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id FROM board_tickets WHERE column_id = %(column)s ORDER BY position, id", {"column": column_id}
            )
            return [uuid_from_row(row["id"]) for row in rows]

    async def last_ticket_position(self, column_id: UUID) -> str | None:
        """The key of the last ticket in the column; None when it holds none."""
        async with self.session() as db:
            return str_from_row_opt(
                await db.fetchval(
                    "SELECT max(position) FROM board_tickets WHERE column_id = %(column)s", {"column": column_id}
                )
            )

    async def append_tickets(self, board_id: UUID, column_id: UUID, moves: Sequence[tuple[UUID, str]]) -> None:
        """Move these tickets of the board into the column under their new keys, each one version up, in one statement."""
        async with self.session() as db:
            await db.execute(
                "UPDATE board_tickets AS t SET column_id = %(column)s, position = k.position, "
                "version = t.version + 1, updated_at = now() "
                "FROM unnest(%(ids)s::uuid[], %(keys)s::text[]) AS k(id, position) "
                "WHERE t.id = k.id AND t.board_id = %(board)s",
                {
                    "board": board_id,
                    "column": column_id,
                    "ids": [ticket for ticket, _ in moves],
                    "keys": [key for _, key in moves],
                },
            )


@final
class BoardTicketDAO(BaseDAO[BoardTicketRecord]):
    """The tickets of a board. A ticket's ``version`` moves only through ``update_if_version``, never through ``update``."""

    table: ClassVar[str] = "board_tickets"
    columns: ClassVar[tuple[str, ...]] = (
        "id",
        "tenant_id",
        "board_id",
        "column_id",
        "number",
        "type",
        "priority",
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

    async def lock_in_board(self, ticket_id: UUID, board_id: UUID) -> BoardTicketRecord | None:
        """The ticket as it stands now when it sits on this board, locked until the transaction ends.

        The read is the lock's: a writer that waited for the row gets its latest version, never the one before.
        """
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM {self.table} WHERE id = %(id)s AND board_id = %(board)s FOR UPDATE",
                {"id": ticket_id, "board": board_id},
            )
            return self._from_row(row) if row is not None else None

    async def insert(self, obj_in: Mapping[str, object]) -> BoardTicketRecord | None:
        """Insert a ticket; None when a ticket with this id already exists, whichever board or company holds it.

        Another ticket under the same key of the same column raises ``UniqueViolationError`` instead.
        """
        insert_sql, params = self._insert_statement(obj_in)
        async with self.session() as db:
            row = await db.fetchone(f"{insert_sql} ON CONFLICT (id) DO NOTHING RETURNING {self._select_list()}", params)
            return self._from_row(row) if row is not None else None

    async def delete_in_board(self, ticket_id: UUID, board_id: UUID) -> bool:
        """Delete the ticket with its comments and mentions when it sits on this board; whether there was one."""
        async with self.session() as db:
            row = await db.fetchone(
                f"DELETE FROM {self.table} WHERE id = %(id)s AND board_id = %(board)s RETURNING id",
                {"id": ticket_id, "board": board_id},
            )
            return row is not None

    async def placement(self, query: PlacementQuery) -> Placement:
        """The keys around a place in a column, and whether the column and the anchor are what the caller named.

        The ticket being moved is never its own neighbor. An anchor counts only when it is another ticket of this very
        column of this board; any other (another column, board or company, the moving ticket itself) is not found.
        """
        params = {
            "board": query.board_id,
            "column": query.column_id,
            "anchor": query.anchor_id,
            "moving": query.moving_id,
        }
        async with self.session() as db:
            row = await db.fetchone(_PLACEMENT_HEAD + _PLACEMENT_NEIGHBORS[query.at], params)
        if row is None:
            raise RuntimeError("A placement read returned no row")
        return Placement(
            column_found=json_as_bool(row["column_found"]),
            anchor_found=json_as_bool(row["anchor_found"]),
            lower=str_from_row_opt(row["lower_key"]),
            upper=str_from_row_opt(row["upper_key"]),
        )

    async def renumber(self, board_id: UUID, column_id: UUID, keys: Sequence[tuple[UUID, str]]) -> None:
        """Give each of these tickets of the column its key in one statement, so tickets may swap or shift places.

        The key is unique per column, so the check waits for the end of the statement instead of failing on a ticket
        that has not moved yet. The tickets keep their version: keys are never shown to a client.
        """
        async with self.session() as db:
            await db.execute("SET CONSTRAINTS uq_board_tickets_column_position DEFERRED")
            await db.execute(
                f"UPDATE {self.table} AS t SET position = k.position "
                "FROM unnest(%(ids)s::uuid[], %(keys)s::text[]) AS k(id, position) "
                "WHERE t.id = k.id AND t.board_id = %(board)s AND t.column_id = %(column)s",
                {
                    "board": board_id,
                    "column": column_id,
                    "ids": [ticket for ticket, _ in keys],
                    "keys": [key for _, key in keys],
                },
            )
            await db.execute("SET CONSTRAINTS uq_board_tickets_column_position IMMEDIATE")

    async def assignees(self, tenant_id: UUID, user_ids: Sequence[UUID]) -> dict[UUID, BoardAssignee]:
        """The people among ``user_ids`` who belong to this company, as a card shows an assignee."""
        if not user_ids:
            return {}
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id, display_name, avatar_url FROM users WHERE tenant_id = %(tenant)s AND id = ANY(%(ids)s)",
                {"tenant": tenant_id, "ids": list(user_ids)},
            )
        return {assignee.id: assignee for assignee in map(BoardAssignee.from_row, rows)}

    async def author_avatar(self, ticket_id: UUID, board_id: UUID) -> str | None:
        """The avatar of the person who wrote the ticket, None once they are not in its company or have none."""
        async with self.session() as db:
            url = await db.fetchval(
                f"SELECT u.avatar_url FROM {self.table} t JOIN users u ON u.id = t.author_id AND u.tenant_id = t.tenant_id "
                "WHERE t.id = %(ticket)s AND t.board_id = %(board)s",
                {"ticket": ticket_id, "board": board_id},
            )
        return str_from_row(url) or None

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

        ``changes`` may set ``title``, ``description``, ``type``, ``priority``, ``assignee_id`` (None clears it),
        ``column_id`` and ``position``; any other column raises ValueError. None means nothing matched: the ticket is gone, sits on another board or has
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

    async def get_in_ticket(self, comment_id: UUID, ticket_id: UUID, board_id: UUID) -> BoardCommentRecord | None:
        """The comment when it is on this ticket of this board; any other looks missing."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM {self.table} "
                "WHERE id = %(id)s AND ticket_id = %(ticket)s AND board_id = %(board)s",
                {"id": comment_id, "ticket": ticket_id, "board": board_id},
            )
            return self._from_row(row) if row is not None else None

    async def insert(self, obj_in: Mapping[str, object]) -> BoardCommentRecord | None:
        """Insert a comment; None when a comment with this id already exists, whichever ticket or company holds it."""
        insert_sql, params = self._insert_statement(obj_in)
        async with self.session() as db:
            row = await db.fetchone(f"{insert_sql} ON CONFLICT (id) DO NOTHING RETURNING {self._select_list()}", params)
            return self._from_row(row) if row is not None else None

    async def edit(self, comment_id: UUID, ticket_id: UUID, board_id: UUID, body: str) -> BoardCommentRecord | None:
        """Give the comment a new body and stamp the edit; None when it is not on this ticket of this board."""
        async with self.session() as db:
            row = await db.fetchone(
                f"UPDATE {self.table} SET body = %(body)s, edited_at = now() "
                "WHERE id = %(id)s AND ticket_id = %(ticket)s AND board_id = %(board)s "
                f"RETURNING {self._select_list()}",
                {"id": comment_id, "ticket": ticket_id, "board": board_id, "body": body},
            )
            return self._from_row(row) if row is not None else None

    async def delete_in_ticket(self, comment_id: UUID, ticket_id: UUID, board_id: UUID) -> bool:
        """Delete the comment with its mentions when it is on this ticket of this board; whether there was one."""
        async with self.session() as db:
            row = await db.fetchone(
                f"DELETE FROM {self.table} WHERE id = %(id)s AND ticket_id = %(ticket)s AND board_id = %(board)s "
                "RETURNING id",
                {"id": comment_id, "ticket": ticket_id, "board": board_id},
            )
            return row is not None

    async def list_page(self, window: BoardCommentWindow) -> BoardCommentPage:
        """The ticket's comments oldest first in ``(created_at, id)`` order, strictly after ``window.after``.

        One row more than ``window.limit`` is read, as for tickets, and the seek is the position itself.
        """
        params: dict[str, object] = {
            "board": window.board_id,
            "ticket": window.ticket_id,
            "lookahead": window.limit + 1,
        }
        seek = ""
        if window.after is not None:
            params.update(after_at=window.after.created_at, after_id=window.after.id)
            seek = "AND (created_at, id) > (%(after_at)s::timestamptz, %(after_id)s) "
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM {self.table} "
                f"WHERE board_id = %(board)s AND ticket_id = %(ticket)s {seek}"
                "ORDER BY created_at, id LIMIT %(lookahead)s",
                params,
            )
        comments = [self._from_row(row) for row in rows]
        kept = comments[: window.limit]
        last = kept[-1] if len(comments) > window.limit else None
        return BoardCommentPage(
            kept, None if last is None else BoardCommentPosition(created_at=last.created_at, id=last.id)
        )

    async def latest(self, ticket_id: UUID, board_id: UUID, limit: int) -> list[BoardCommentRecord]:
        """The ticket's newest comments, newest first: ``limit`` of them, and one more when there are older ones."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM {self.table} WHERE board_id = %(board)s AND ticket_id = %(ticket)s "
                "ORDER BY created_at DESC, id DESC LIMIT %(lookahead)s",
                {"board": board_id, "ticket": ticket_id, "lookahead": limit + 1},
            )
        return [self._from_row(row) for row in rows]


@final
class BoardMentionDAO(BaseDAO[BoardMentionRecord]):
    """The @ mentions in tickets and comments, and who and what a text on a board may mention.

    ``create`` takes ``ticket_id`` and ``comment_id``, never ``source_id``. The mention service writes the ledger only
    through ``replace_for_source``. Every query is scoped by the company, and the candidate lists order by label
    ignoring case (folded by the database on both sides of the seek), then id.
    """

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

    async def mentionable_users(self, board_id: UUID, tenant_id: UUID, user_ids: Sequence[UUID]) -> set[UUID]:
        """The people among ``user_ids`` who are in the board's access set: the only ones a text on it may mention."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT u.id {_ACCESS_SET} AND u.id = ANY(%(ids)s)",
                {"ids": list(user_ids), "board_id": board_id, "tenant_id": tenant_id},
            )
        return set(uuid_list_from_rows(rows))

    async def mentionable_agents(self, tenant_id: UUID, viewer_id: UUID, agent_ids: Sequence[UUID]) -> set[UUID]:
        """The agents among ``agent_ids`` that ``viewer_id`` sees in this company, system agents left out."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT a.id FROM agents a WHERE a.id = ANY(%(ids)s) AND {_MENTIONABLE_AGENT}",
                {"ids": list(agent_ids), "tenant_id": tenant_id, "user_id": viewer_id},
            )
        return set(uuid_list_from_rows(rows))

    async def targets(self, tenant_id: UUID, source_id: UUID) -> MentionTargets:
        """Who and what the text ``source_id`` (a ticket or one of its comments) mentions now, each in ascending id order."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT target_kind, target_id FROM {self.table} "
                "WHERE tenant_id = %(tenant_id)s AND source_id = %(source_id)s ORDER BY target_id",
                {"tenant_id": tenant_id, "source_id": source_id},
            )
        found = [(BoardMentionKind(str_from_row(row["target_kind"])), uuid_from_row(row["target_id"])) for row in rows]
        return MentionTargets(
            users=tuple(target for kind, target in found if kind is BoardMentionKind.USER),
            agents=tuple(target for kind, target in found if kind is BoardMentionKind.AGENT),
        )

    async def agent_mentioners(self, tenant_id: UUID, ticket_id: UUID, agent_id: UUID) -> list[UUID | None]:
        """Who made each mention of the agent on this ticket, in its description or in any of its comments, oldest first.

        A mention keeps no author once that person is deleted: its entry is None. An agent not mentioned there has none.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT created_by FROM {self.table} WHERE tenant_id = %(tenant_id)s AND ticket_id = %(ticket_id)s "
                "AND target_kind = 'agent' AND target_id = %(agent_id)s ORDER BY created_at, id",
                {"tenant_id": tenant_id, "ticket_id": ticket_id, "agent_id": agent_id},
            )
        return [uuid_from_row_opt(row["created_by"]) for row in rows]

    async def labels_for_sources(
        self, board_id: UUID, tenant_id: UUID, source_ids: Sequence[UUID]
    ) -> dict[UUID, list[BoardMentionLabel]]:
        """The mentions of these texts of the board, as they are shown: people first, then agents, each by label.

        A person is labelled by email, as the picker does, and an agent by name. A target that no longer exists is left
        out. A text that mentions nobody has no key in the answer.
        """
        params = {"board_id": board_id, "tenant_id": tenant_id, "sources": list(source_ids)}
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT m.source_id, m.target_kind AS kind, m.target_id AS id, {_PERSON_LABEL} AS label "
                f"FROM {self.table} m JOIN users u ON u.id = m.target_id AND u.tenant_id = m.tenant_id "
                "LEFT JOIN identities i ON i.id = u.identity_id "
                "WHERE m.tenant_id = %(tenant_id)s AND m.board_id = %(board_id)s AND m.source_id = ANY(%(sources)s) "
                "AND m.target_kind = 'user' "
                "UNION ALL "
                f"SELECT m.source_id, m.target_kind, m.target_id, a.name FROM {self.table} m "
                "JOIN agents a ON a.id = m.target_id AND a.tenant_id = m.tenant_id "
                "WHERE m.tenant_id = %(tenant_id)s AND m.board_id = %(board_id)s AND m.source_id = ANY(%(sources)s) "
                "AND m.target_kind = 'agent'",
                params,
            )
        labels = sorted(
            map(BoardMentionLabel.from_row, rows),
            key=lambda label: (label.kind is BoardMentionKind.AGENT, label.label.lower(), label.id),
        )
        grouped: dict[UUID, list[BoardMentionLabel]] = {}
        for label in labels:
            grouped.setdefault(label.source_id, []).append(label)
        return grouped

    async def replace_for_source(self, source: MentionSource, wanted: MentionTargets) -> MentionTargets:
        """Make the source's rows exactly ``wanted``: delete the others, insert the missing ones, answer those added.

        The answer is what the insert returned, so a ref that was already there is never reported, and of two writers
        racing on one ref only the one whose insert won is told it added it.
        """
        kinds = [BoardMentionKind.USER.value] * len(wanted.users) + [BoardMentionKind.AGENT.value] * len(wanted.agents)
        params: dict[str, object] = {
            "tenant_id": source.tenant_id,
            "board_id": source.board_id,
            "ticket_id": source.ticket_id,
            "comment_id": source.comment_id,
            "source_id": source.source_id,
            "created_by": source.created_by,
            "kinds": kinds,
            "ids": [*wanted.users, *wanted.agents],
        }
        async with self.session() as db:
            await db.execute(
                f"DELETE FROM {self.table} WHERE tenant_id = %(tenant_id)s AND source_id = %(source_id)s "
                "AND (target_kind, target_id) NOT IN "
                "(SELECT w.kind, w.id FROM unnest(%(kinds)s::text[], %(ids)s::uuid[]) AS w(kind, id))",
                params,
            )
            rows = await db.fetchall(
                f"INSERT INTO {self.table} "
                "(id, tenant_id, board_id, ticket_id, comment_id, target_kind, target_id, created_by) "
                "SELECT gen_random_uuid(), %(tenant_id)s, %(board_id)s, %(ticket_id)s, %(comment_id)s::uuid, "
                "w.kind, w.id, %(created_by)s FROM unnest(%(kinds)s::text[], %(ids)s::uuid[]) AS w(kind, id) "
                "ON CONFLICT (source_id, target_kind, target_id) DO NOTHING RETURNING target_kind, target_id",
                params,
            )
        added = sorted(
            (BoardMentionKind(str_from_row(row["target_kind"])), uuid_from_row(row["target_id"])) for row in rows
        )
        return MentionTargets(
            users=tuple(target for kind, target in added if kind is BoardMentionKind.USER),
            agents=tuple(target for kind, target in added if kind is BoardMentionKind.AGENT),
        )

    async def list_user_candidates(self, window: MentionCandidateWindow) -> list[MentionCandidate]:
        """The board's access set, labelled by email, strictly after ``window.after``; ``window.search`` is literal.

        It matches the email or the display name. The order and the seek fold the label in the database, so they never
        disagree, and the page costs the same however deep it is.
        """
        params: dict[str, object] = {"board_id": window.board_id, "tenant_id": window.tenant_id, "limit": window.limit}
        search = seek = ""
        if window.search is not None:
            params["search"] = _contains_pattern(window.search)
            search = f" AND {_PERSON_SEARCH}"
        if window.after is not None:
            params.update(after_label=window.after.label, after_id=window.after.id)
            seek = f" AND (lower({_PERSON_LABEL}), u.id) > (lower(%(after_label)s), %(after_id)s)"
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT u.id, {_PERSON_LABEL} AS label, u.avatar_url {_ACCESS_SET}{search}{seek} "
                f"ORDER BY lower({_PERSON_LABEL}), u.id LIMIT %(limit)s",
                params,
            )
        return [_candidate(BoardMentionKind.USER, row) for row in rows]

    async def list_agent_candidates(self, window: MentionCandidateWindow) -> list[MentionCandidate]:
        """The agents ``window.viewer_id`` sees, labelled by name, strictly after ``window.after``; the search is literal."""
        params: dict[str, object] = {"tenant_id": window.tenant_id, "user_id": window.viewer_id, "limit": window.limit}
        search = seek = ""
        if window.search is not None:
            params["search"] = _contains_pattern(window.search)
            search = f" AND {_AGENT_SEARCH}"
        if window.after is not None:
            params.update(after_label=window.after.label, after_id=window.after.id)
            seek = " AND (lower(a.name), a.id) > (lower(%(after_label)s), %(after_id)s)"
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT a.id, a.name AS label, a.avatar_url FROM agents a WHERE {_MENTIONABLE_AGENT}{search}{seek} "
                "ORDER BY lower(a.name), a.id LIMIT %(limit)s",
                params,
            )
        return [_candidate(BoardMentionKind.AGENT, row) for row in rows]


board_dao = BoardDAO()
board_member_dao = BoardMemberDAO()
board_column_dao = BoardColumnDAO()
board_ticket_dao = BoardTicketDAO()
board_comment_dao = BoardCommentDAO()
board_mention_dao = BoardMentionDAO()
