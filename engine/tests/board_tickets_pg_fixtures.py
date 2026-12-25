"""Board tickets and comments on real PostgreSQL: the people scenario of the board people tests with the ticket routes
mounted beside the people routes, columns on Roadmap and a column on a board of each other kind, and every kind of caller.

Opt-in like the people scenario: it needs ``MARACLAW_TEST_POSTGRES_DSN``. The pool holds eight connections, so requests
really overlap.
"""

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Final, Literal
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient, Response

from app.api import board_members, board_tickets
from app.core.json_types import int_from_row, is_str_dict, str_from_row, str_from_row_opt, uuid_from_row
from app.core.security import create_access_token
from app.dao.identity_dao import identity_dao
from app.dao.user_dao import user_dao
from app.db.connection import Row
from app.db.session import bind_crud_connection
from app.services import board_writes
from app.services.board_positions import generate_key_between, generate_n_keys_between
from board_members_pg_fixtures import PeopleScenario, people_scenario
from board_page_fixtures import add_board, add_column, add_member, add_ticket
from password_fixtures import SEEDED_PASSWORD_HASH

__all__ = ["people_scenario"]

CALLERS: Final = (
    "oa",
    "ba",
    "bm",
    "plain",
    "foreign_oa",
    "foreign_member",
    "pa",
    "pa_identity",
    "loner",
)
"""Everyone the permission cells are tried with: the organization admin, the board's admin and member, a member of the
organization who is not on the board, an admin and a member of the other organization, a platform admin by role and by
identity, and a person with no organization."""


REACH: Final = {
    "oa": 200,
    "ba": 200,
    "bm": 200,
    "plain": 404,
    "foreign_oa": 404,
    "foreign_member": 404,
    "pa": 403,
    "pa_identity": 403,
    "loner": 404,
}
"""The status each of the callers gets from a read or an edit of something on Roadmap that anyone who reaches it may do."""

COUNTS: Final = {
    "board_tickets": "SELECT count(*) FROM board_tickets",
    "board_comments": "SELECT count(*) FROM board_comments",
    "board_mentions": "SELECT count(*) FROM board_mentions",
}


@dataclass
class Tickets:
    """The people scenario with the ticket routes behind it.

    Roadmap holds the columns ``todo``, ``doing`` and ``done``; Ops (which only the organization admin reaches) holds
    ``ops_column`` and Other's board ``foreign_board`` holds ``foreign_column``.
    """

    s: PeopleScenario
    todo: UUID
    doing: UUID
    done: UUID
    ops_column: UUID
    foreign_board: UUID
    foreign_column: UUID

    @property
    def roadmap(self) -> UUID:
        return self.s.roadmap

    def id(self, who: str) -> UUID:
        return self.s.id(who)

    async def call(self, who: str, method: str, path: str, body: Mapping[str, object] | None = None) -> Response:
        return await self.s.call(who, method, path, body)

    async def create(self, who: str, column: UUID | None = None, /, **fields: object) -> Response:
        """POST a ticket under a new id (``id`` in ``fields`` overrides it) into ``column`` (To do by default)."""
        body: dict[str, object] = {"id": str(uuid4()), "column_id": str(column or self.todo), "title": "Ship it"}
        body.update({key: str(value) if isinstance(value, UUID) else value for key, value in fields.items()})
        return await self.call(who, "POST", f"/boards/{self.roadmap}/tickets", body)

    async def seed(
        self,
        column: UUID | None = None,
        position: str | None = None,
        *,
        title: str = "Ticket",
        author: UUID | None = None,
        assignee: UUID | None = None,
    ) -> UUID:
        """A ticket inserted by SQL into ``column`` (To do by default): under the key ``position``, else at the bottom."""
        column = column or self.todo
        if position is None:
            last = await self.s.db.fetchval(
                "SELECT max(position) FROM board_tickets WHERE column_id = %(c)s", {"c": column}
            )
            position = generate_key_between(None if last is None else str_from_row(last), None)
        return await add_ticket(self.s.db, column, position, title=title, author=author, assignee=assignee)

    async def row(self, ticket: UUID) -> Row:
        row = await self.s.db.fetchone("SELECT * FROM board_tickets WHERE id = %(id)s", {"id": ticket})
        assert row is not None
        return row

    async def order(self, column: UUID | None = None) -> list[UUID]:
        """The ticket ids of the column in the order the database sorts them."""
        rows = await self.s.db.fetchall(
            "SELECT id FROM board_tickets WHERE column_id = %(c)s ORDER BY position, id", {"c": column or self.todo}
        )
        return [uuid_from_row(row["id"]) for row in rows]

    async def positions(self, column: UUID | None = None) -> list[str]:
        rows = await self.s.db.fetchall(
            "SELECT position FROM board_tickets WHERE column_id = %(c)s ORDER BY position", {"c": column or self.todo}
        )
        return [str_from_row(row["position"]) for row in rows]

    async def version(self) -> int:
        return await self.s.version()

    async def count(self, table: Literal["board_tickets", "board_comments", "board_mentions"]) -> int:
        return int_from_row(await self.s.db.fetchval(COUNTS[table]))

    async def fill(self, count: int, column: UUID | None = None) -> None:
        """``count`` tickets inserted by SQL at the bottom of ``column`` (To do by default), under keys that follow its last."""
        column = column or self.todo
        last = await self.s.db.fetchval(
            "SELECT max(position) FROM board_tickets WHERE column_id = %(c)s", {"c": column}
        )
        keys = generate_n_keys_between(str_from_row_opt(last), None, count)
        await self.s.db.execute(
            "WITH board AS (UPDATE boards SET last_ticket_number = last_ticket_number + cardinality(%(keys)s::text[]) "
            "WHERE id = (SELECT board_id FROM board_columns WHERE id = %(column)s) "
            "RETURNING id, tenant_id, last_ticket_number - cardinality(%(keys)s::text[]) AS used) "
            "INSERT INTO board_tickets (id, tenant_id, board_id, column_id, number, title, position, author_name) "
            "SELECT gen_random_uuid(), b.tenant_id, b.id, %(column)s, b.used + u.n, 'Ticket ' || u.n, u.k, 'Ana' "
            "FROM unnest(%(keys)s::text[]) WITH ORDINALITY AS u(k, n), board AS b",
            {"keys": keys, "column": column},
        )

    async def duplicate_places(self) -> int:
        """How many tickets share a column and a key with another: 0, which the unique key of the column keeps so."""
        return int_from_row(
            await self.s.db.fetchval("SELECT count(*) - count(DISTINCT (column_id, position)) FROM board_tickets")
        )

    async def move(
        self, who: str, ticket: UUID, column: UUID, after: UUID | None = None, *, version: int = 1
    ) -> Response:
        """POST a move of ``ticket`` to ``column``: to the top of it, or right after the ticket ``after``."""
        body = {
            "to_column_id": str(column),
            "after_id": None if after is None else str(after),
            "expected_version": version,
        }
        return await self.call(who, "POST", f"/boards/{self.roadmap}/tickets/{ticket}/move", body)

    async def notified(self, who: str) -> list[Row]:
        return await self.s.db.fetchall(
            "SELECT type, title, link, ref_id FROM notifications WHERE user_id = %(u)s ORDER BY created_at",
            {"u": self.id(who)},
        )


def detail(response: Response) -> dict[str, object]:
    """The body of a typed refusal: ``{code, message, ...}``."""
    body = response.json()["detail"]
    assert is_str_dict(body)
    return body


async def add_caller(
    s: PeopleScenario,
    name: str,
    *,
    role: str = "member",
    tenant: UUID | None = None,
    platform_admin: bool = False,
) -> UUID:
    """A person with a real identity, user row and bearer token, known to the scenario by ``name``."""
    identity = await identity_dao.create(
        obj_in={
            "email": f"{name}@{uuid4().hex[:6]}.test",
            "email_verified": True,
            "password_hash": SEEDED_PASSWORD_HASH,
            "is_platform_admin": platform_admin,
        }
    )
    user = await user_dao.create(
        obj_in={
            "identity_id": identity.id,
            "tenant_id": tenant,
            "display_name": name,
            "role": role,
            "quota_max_agents": 2,
        }
    )
    user.identity = identity
    s.people[name] = user
    s.tokens[user.id] = await create_access_token(str(user.id), user.role)
    return user.id


async def add_caller_on_board(t: Tickets, name: str) -> UUID:
    """A person of Acme with a real token who is a member of Roadmap."""
    user = await add_caller(t.s, name, tenant=t.s.acme)
    await add_member(t.s.db, t.roadmap, user)
    return user


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits a write made before trying again after another took its key: a write that holds the board row has none."""
    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(board_writes, "sleep", record)
    return waits


@pytest.fixture
async def tickets(people_scenario: PeopleScenario) -> AsyncIterator[Tickets]:
    s = people_scenario
    app = FastAPI()
    for router in (board_members.router, board_tickets.router):
        app.include_router(router, prefix="/api", dependencies=[Depends(bind_crud_connection)])
    await add_caller(s, "foreign_member", tenant=s.other)
    await add_caller(s, "pa", role="platform_admin", tenant=s.acme)
    await add_caller(s, "pa_identity", tenant=s.acme, platform_admin=True)
    await add_caller(s, "loner")
    todo = await add_column(s.db, s.roadmap, "To do", "a0")
    doing = await add_column(s.db, s.roadmap, "Doing", "a1")
    done = await add_column(s.db, s.roadmap, "Done", "a2")
    foreign_board = await add_board(s.db, s.other, "Elsewhere")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://tickets.test") as client:
        s.client = client
        yield Tickets(
            s=s,
            todo=todo,
            doing=doing,
            done=done,
            ops_column=await add_column(s.db, s.ops, "Backlog", "a0"),
            foreign_board=foreign_board,
            foreign_column=await add_column(s.db, foreign_board, "Backlog", "a0"),
        )
