"""Helpers for the board dispatch tests: the queue's rows as the database holds them, and acceptance in a transaction of its own."""

from datetime import datetime, timedelta
from uuid import UUID

from app.core.json_types import int_from_row
from app.dao.board_dispatch_dao import board_dispatch_dao
from app.db.connection import Row
from app.db.session import connection_ctx
from app.records.board_dispatch import NewDispatches
from board_page_fixtures import add_agent, add_dispatch
from board_tickets_pg_fixtures import Tickets


async def database_now(t: Tickets) -> datetime:
    value = await t.s.db.fetchval("SELECT clock_timestamp()")
    assert isinstance(value, datetime)
    return value


def new_dispatches(
    t: Tickets, ticket: UUID, *agents: UUID, source: UUID | None = None, by: str = "oa"
) -> NewDispatches:
    """What a save of ``by`` queues for ``agents`` it mentioned in ``source``: the ticket's description unless a comment is named."""
    return NewDispatches(t.s.acme, t.roadmap, ticket, source or ticket, t.id(by), tuple(agents))


async def accepted(new: NewDispatches) -> int:
    """Accept in a transaction of its own that commits, as a save does when it succeeds."""
    async with connection_ctx() as db:
        return await board_dispatch_dao.accept(db, new)


async def agents_of_acme(t: Tickets, count: int) -> list[UUID]:
    return [await add_agent(t.s.db, t.s.acme, t.id("oa")) for _ in range(count)]


async def dispatch_row(
    t: Tickets,
    agent: UUID,
    ticket: UUID,
    *,
    attempts: int = 0,
    created_at: datetime | None = None,
    available_at: datetime | None = None,
    **fields: object,
) -> UUID:
    """A queue row inserted by SQL: ``fields`` are those of ``add_dispatch``; the three named columns are set after."""
    dispatch = await add_dispatch(t.s.db, ticket, agent, **fields)
    await t.s.db.execute(
        "UPDATE board_agent_dispatches SET attempts = %(attempts)s, created_at = COALESCE(%(created_at)s::timestamptz, created_at), "
        "available_at = COALESCE(%(available_at)s::timestamptz, available_at) WHERE id = %(id)s",
        {"id": dispatch, "attempts": attempts, "created_at": created_at, "available_at": available_at},
    )
    return dispatch


async def row_of(t: Tickets, dispatch: UUID) -> Row:
    row = await t.s.db.fetchone("SELECT * FROM board_agent_dispatches WHERE id = %(id)s", {"id": dispatch})
    assert row is not None
    return row


async def count(t: Tickets) -> int:
    return int_from_row(await t.s.db.fetchval("SELECT count(*) FROM board_agent_dispatches"))


def robot(agent: UUID) -> dict[str, str]:
    """The mention a save names an agent by."""
    return {"kind": "agent", "id": str(agent)}


async def earlier_runs(
    t: Tickets, agent: UUID, ticket: UUID, how_many: int, *, state: str = "done", age: timedelta = timedelta(hours=1)
) -> None:
    """``how_many`` dispatches of ``agent`` that ended in ``state``, queued ``age`` ago."""
    await t.s.db.execute(
        "INSERT INTO board_agent_dispatches (id, tenant_id, board_id, ticket_id, source_id, agent_id, state, finished_at, "
        "created_at) SELECT gen_random_uuid(), tenant_id, board_id, id, id, %(agent)s, %(state)s, now(), "
        "now() - %(age)s FROM board_tickets, generate_series(1, %(how_many)s) WHERE id = %(ticket)s",
        {"agent": agent, "state": state, "age": age, "how_many": how_many, "ticket": ticket},
    )
