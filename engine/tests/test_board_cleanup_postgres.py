"""Board rows when a user changes company, a company is deleted and an agent is deleted, on real PostgreSQL.

A user changes company in place (``users.tenant_id`` is rewritten), so the move itself has to release them from the old
company's boards. Deactivation, suspension and a role change inside the company keep every row.
"""

import os
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from psycopg.conninfo import make_conninfo

from app.core import access_cache
from app.core.domain.users import UserRole
from app.core.json_types import int_from_row, str_from_row, uuid_from_row_opt
from app.dao.agent_dao import agent_dao
from app.dao.tenant_dao import tenant_dao
from app.dao.user_dao import user_dao
from app.db.connection import DbConnection
from app.db.pool import close_pool, init_pool
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.company_admission import AdmissionMethod, CompanyAdmissionRecord
from app.services import tenant_lifecycle
from app.services.company_admission_apply import apply_approved_admission
from app.services.org_membership import transfer_user_to_org
from board_page_fixtures import (
    BoardStore,
    add_agent,
    add_board,
    add_column,
    add_comment,
    add_dispatch,
    add_member,
    add_mention,
    add_ticket,
    add_user,
    board_store,
)
from test_bootstrap_postgres import schema_db

__all__ = ["board_store", "schema_db"]

BOARD_TABLES = {
    "boards",
    "board_members",
    "board_columns",
    "board_tickets",
    "board_comments",
    "board_mentions",
    "board_agent_dispatches",
}

# The tables whose rows can name a user: a release has to reach every one of them.
USER_TABLES = BOARD_TABLES - {"board_columns"}

_TALLY = (
    "SELECT 'boards' AS name, count(*) AS total FROM boards WHERE tenant_id = %(tenant)s "
    "UNION ALL SELECT 'board_members', count(*) FROM board_members WHERE tenant_id = %(tenant)s "
    "UNION ALL SELECT 'board_columns', count(*) FROM board_columns WHERE tenant_id = %(tenant)s "
    "UNION ALL SELECT 'board_tickets', count(*) FROM board_tickets WHERE tenant_id = %(tenant)s "
    "UNION ALL SELECT 'board_comments', count(*) FROM board_comments WHERE tenant_id = %(tenant)s "
    "UNION ALL SELECT 'board_mentions', count(*) FROM board_mentions WHERE tenant_id = %(tenant)s "
    "UNION ALL SELECT 'board_agent_dispatches', count(*) FROM board_agent_dispatches WHERE tenant_id = %(tenant)s"
)

# Every row of one company that names the user: as a member, an assignee, an author, a creator or a mention target.
_NAMING = (
    "SELECT 'boards' AS name, to_jsonb(r)::text AS data FROM boards r "
    "WHERE r.tenant_id = %(tenant)s AND r.created_by = %(user)s "
    "UNION ALL SELECT 'board_members', to_jsonb(r)::text FROM board_members r "
    "WHERE r.tenant_id = %(tenant)s AND r.user_id = %(user)s "
    "UNION ALL SELECT 'board_tickets', to_jsonb(r)::text FROM board_tickets r "
    "WHERE r.tenant_id = %(tenant)s AND (r.assignee_id = %(user)s OR r.author_id = %(user)s) "
    "UNION ALL SELECT 'board_comments', to_jsonb(r)::text FROM board_comments r "
    "WHERE r.tenant_id = %(tenant)s AND r.author_user_id = %(user)s "
    "UNION ALL SELECT 'board_mentions', to_jsonb(r)::text FROM board_mentions r "
    "WHERE r.tenant_id = %(tenant)s AND (r.created_by = %(user)s OR (r.target_kind = 'user' AND r.target_id = %(user)s)) "
    "UNION ALL SELECT 'board_agent_dispatches', to_jsonb(r)::text FROM board_agent_dispatches r "
    "WHERE r.tenant_id = %(tenant)s AND r.created_by = %(user)s "
    "ORDER BY 1, 2"
)

_AGENT_ROWS = (
    "SELECT (SELECT count(*) FROM board_mentions WHERE target_kind = 'agent' AND target_id = %(agent)s) AS mentions, "
    "(SELECT count(*) FROM board_agent_dispatches WHERE agent_id = %(agent)s) AS dispatches"
)


@dataclass(frozen=True, slots=True)
class Seeded:
    """One board and the rows around its user: every kind of place a release has to reach."""

    board: UUID
    assigned: UUID  # a ticket the user is assigned to
    written: UUID  # a ticket the user wrote
    comment: UUID  # the user's comment
    agent_comment: UUID  # the agent's comment on the same ticket


@dataclass(frozen=True, slots=True)
class World:
    """The company ``mover`` leaves (the default organization) with a board naming ``mover`` and another naming
    ``twin``, the company they join, and a third company whose own board also names ``mover``."""

    db: DbConnection
    source: UUID
    target: UUID
    elsewhere: UUID
    mover: UUID
    twin: UUID
    bystander: UUID
    agent: UUID
    foreign_agent: UUID
    mover_rows: Seeded


type Move = Callable[[World], Awaitable[None]]


async def seed_rows(db: DbConnection, tenant: UUID, name: str, user: UUID, other: UUID, agent: UUID) -> Seeded:
    """A board of ``tenant`` named ``name`` that ``user`` created, administers, is assigned on, wrote on, commented on,
    was mentioned on, mentioned others on and started an agent run on, beside ``other`` and ``agent``."""
    board = await add_board(db, tenant, name, created_by=user)
    await add_member(db, board, user, "admin")
    await add_member(db, board, other)
    column = await add_column(db, board, "To do", "a0")
    assigned = await add_ticket(db, column, "a0", author=other, assignee=user)
    written = await add_ticket(db, column, "a1", author=user, assignee=other)
    comment = await add_comment(db, assigned, user=user)
    agent_comment = await add_comment(db, assigned, agent=agent)
    _ = await add_mention(db, written, "user", user, by=other)
    _ = await add_mention(db, assigned, "user", other, comment=comment, by=user)
    _ = await add_mention(db, assigned, "agent", agent, comment=comment, by=user)
    _ = await add_dispatch(db, assigned, agent, source=comment, by=user)
    return Seeded(board, assigned, written, comment, agent_comment)


@pytest.fixture
async def world(board_store: BoardStore, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    db = board_store.db
    schema = str_from_row(await db.fetchval("SELECT current_schema()"))
    await init_pool(
        conninfo=make_conninfo(os.environ["BOOTSTRAP_TEST_DATABASE_URL"], options=f"-csearch_path={schema}"),
        min_size=1,
        max_size=4,
    )

    async def no_invalidation(bumps: Collection[UUID], drops: Collection[UUID]) -> None:
        return None

    monkeypatch.setattr(access_cache, "_invalidate_now", no_invalidation)
    source, target, elsewhere = board_store.tenant, board_store.other, uuid4()
    await db.execute("UPDATE tenants SET is_default_end_user_org = TRUE WHERE id = %s", (source,))
    await db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%s, 'Elsewhere', 'elsewhere', 'ultra')", (elsewhere,)
    )
    mover = await add_user(db, source, "Mia")
    twin = await add_user(db, source, "Tess")
    bystander = await add_user(db, source, "Ben")
    stranger = await add_user(db, elsewhere, "Sam")
    agent = await add_agent(db, source, bystander)
    foreign_agent = await add_agent(db, elsewhere, stranger)
    mover_rows = await seed_rows(db, source, "Mia's board", mover, bystander, agent)
    _ = await seed_rows(db, source, "Tess's board", twin, bystander, agent)
    # Another company's board that names the mover too: a row the API never writes, but the schema allows.
    _ = await seed_rows(db, elsewhere, "Mia's board elsewhere", mover, stranger, foreign_agent)
    try:
        yield World(db, source, target, elsewhere, mover, twin, bystander, agent, foreign_agent, mover_rows)
    finally:
        await close_pool()


async def tally(db: DbConnection, tenant: UUID) -> dict[str, int]:
    """The number of rows each board table holds for one company."""
    rows = await db.fetchall(_TALLY, {"tenant": tenant})
    return {str_from_row(row["name"]): int_from_row(row["total"]) for row in rows}


async def naming(db: DbConnection, user: UUID, tenant: UUID) -> list[tuple[str, str]]:
    """Every row of ``tenant``'s boards that names ``user``, as (table, row as JSON), in a fixed order."""
    rows = await db.fetchall(_NAMING, {"tenant": tenant, "user": user})
    return [(str_from_row(row["name"]), str_from_row(row["data"])) for row in rows]


async def company_of(db: DbConnection, user: UUID) -> UUID | None:
    return uuid_from_row_opt(await db.fetchval("SELECT tenant_id FROM users WHERE id = %s", (user,)))


async def transfer(world: World) -> None:
    user = await user_dao.get_with_identity(world.mover, fresh=True)
    target = await tenant_dao.get(world.target, fresh=True)
    assert user is not None
    assert target is not None
    _ = await transfer_user_to_org(user, target)


async def admission(world: World) -> None:
    request = CompanyAdmissionRecord(
        id=uuid4(),
        applicant_user_id=world.mover,
        target_tenant_id=world.target,
        method=AdmissionMethod.SSO,
        created_at=datetime.now(UTC),
        source_tenant_id=world.source,
    )
    async with connection_ctx() as db:
        _ = await apply_approved_admission(db, request, frozenset())


moves = pytest.mark.parametrize("move", [transfer, admission], ids=["transfer", "admission"])


@moves
async def test_a_user_who_changes_company_is_released_from_the_boards_they_leave(world: World, move: Move):
    # Given a user who is a member, an assignee, an author, a creator and a mention target on a board of their company.
    db = world.db
    before = await tally(db, world.source)
    assert {name for name, _ in await naming(db, world.mover, world.source)} == USER_TABLES

    # When they move to another company.
    await move(world)

    # Then they are in the other company, and no row of the old company's boards names them.
    assert await company_of(db, world.mover) == world.target
    assert await naming(db, world.mover, world.source) == []
    # Only their membership and the mention of them are gone: every board, ticket, comment and run stays.
    assert await tally(db, world.source) == before | {
        "board_members": before["board_members"] - 1,
        "board_mentions": before["board_mentions"] - 1,
    }
    # And the history still reads: the author names stay, the references to the person do not.
    rows = world.mover_rows
    assert await db.fetchone(
        "SELECT author_id, author_name, assignee_id FROM board_tickets WHERE id = %s", (rows.written,)
    ) == {"author_id": None, "author_name": "Ana", "assignee_id": world.bystander}
    assert await db.fetchone("SELECT author_id, assignee_id FROM board_tickets WHERE id = %s", (rows.assigned,)) == {
        "author_id": world.bystander,
        "assignee_id": None,
    }
    assert await db.fetchone(
        "SELECT author_kind, author_user_id, author_name, body FROM board_comments WHERE id = %s", (rows.comment,)
    ) == {"author_kind": "user", "author_user_id": None, "author_name": "Ana", "body": "Looks good"}
    assert await db.fetchone("SELECT created_by FROM boards WHERE id = %s", (rows.board,)) == {"created_by": None}


@moves
async def test_a_move_leaves_every_other_user_and_company_as_it_was(world: World, move: Move):
    # Given another user of the same company and a company that also has rows naming the mover.
    db = world.db
    twin_before = await naming(db, world.twin, world.source)
    elsewhere_before = await naming(db, world.mover, world.elsewhere)
    elsewhere_total = await tally(db, world.elsewhere)
    assert {name for name, _ in twin_before} == USER_TABLES
    assert {name for name, _ in elsewhere_before} == USER_TABLES

    # When the mover changes company.
    await move(world)

    # Then the other user's rows and the other company's rows are exactly as they were.
    assert await naming(db, world.twin, world.source) == twin_before
    assert await naming(db, world.mover, world.elsewhere) == elsewhere_before
    assert await tally(db, world.elsewhere) == elsewhere_total


@pytest.mark.parametrize("change", ["promote", "reassign"])
async def test_a_role_change_inside_the_company_keeps_the_boards(world: World, change: str):
    # Given a member of a company with boards.
    db = world.db
    before = (await tally(db, world.source), await naming(db, world.mover, world.source))
    user = await user_dao.get_with_identity(world.mover, fresh=True)
    assert user is not None
    fields = (
        {"role": UserRole.ORG_ADMIN}
        if change == "promote"
        else {"tenant_id": world.source, "role": UserRole.AGENT_ADMIN}
    )

    # When their role changes and they stay in the company.
    _ = await user_dao.update(db_obj=user, obj_in=fields)

    # Then nothing on any board changed.
    assert await db.fetchval("SELECT role FROM users WHERE id = %s", (world.mover,)) == fields["role"]
    assert (await tally(db, world.source), await naming(db, world.mover, world.source)) == before


@pytest.mark.parametrize("how", ["deactivate", "suspend"])
async def test_deactivating_or_suspending_keeps_the_boards(world: World, how: str, monkeypatch: pytest.MonkeyPatch):
    # Given an ordinary company (the default organization cannot be suspended) and a member of it.
    db = world.db
    await db.execute("UPDATE tenants SET is_default_end_user_org = FALSE WHERE id = %s", (world.source,))
    before = (await tally(db, world.source), await naming(db, world.mover, world.source))

    def no_stops(agents: Sequence[AgentRecord]) -> None:
        return None

    monkeypatch.setattr(tenant_lifecycle, "schedule_container_stops", no_stops)

    # When the member is deactivated, or the whole company is suspended.
    if how == "deactivate":
        user = await user_dao.get_with_identity(world.mover, fresh=True)
        assert user is not None
        _ = await user_dao.update(db_obj=user, obj_in={"is_active": False})
    else:
        tenant = await tenant_dao.get(world.source, fresh=True)
        assert tenant is not None
        _ = await tenant_lifecycle.change_tenant_active(tenant, is_active=False)

    # Then they are inactive in the same company, and every board row is still there.
    assert await db.fetchval("SELECT is_active FROM users WHERE id = %s", (world.mover,)) is False
    assert await company_of(db, world.mover) == world.source
    assert (await tally(db, world.source), await naming(db, world.mover, world.source)) == before


async def test_deleting_a_company_removes_all_of_its_board_data(world: World):
    # Given a company with rows in every board table, one board naming a user of another company, and that company.
    db = world.db
    assert all(total > 0 for total in (await tally(db, world.elsewhere)).values())
    source_before = (await tally(db, world.source), await naming(db, world.mover, world.source))

    # When the company is deleted.
    await tenant_dao.delete_cascade(world.elsewhere)

    # Then none of its board rows is left and the other company's boards are as they were.
    assert await tally(db, world.elsewhere) == dict.fromkeys(BOARD_TABLES, 0)
    assert (await tally(db, world.source), await naming(db, world.mover, world.source)) == source_before


async def test_deleting_an_agent_removes_its_mentions_and_runs_and_keeps_what_it_wrote(world: World):
    # Given an agent that was mentioned and run on two boards, that commented, and another company's agent.
    db = world.db
    before = await tally(db, world.source)
    assert await db.fetchone(_AGENT_ROWS, {"agent": world.agent}) == {"mentions": 2, "dispatches": 2}
    foreign_before = await db.fetchone(_AGENT_ROWS, {"agent": world.foreign_agent})
    assert foreign_before == {"mentions": 1, "dispatches": 1}

    # When the agent is deleted.
    await agent_dao.delete_with_related(world.agent)

    # Then its mentions and runs are gone, every board, ticket and comment stays, the comment keeps its author's name
    # and kind with no agent behind it, and the other agent's rows are untouched.
    assert await db.fetchone(_AGENT_ROWS, {"agent": world.agent}) == {"mentions": 0, "dispatches": 0}
    assert await tally(db, world.source) == before | {
        "board_mentions": before["board_mentions"] - 2,
        "board_agent_dispatches": before["board_agent_dispatches"] - 2,
    }
    assert await db.fetchone(
        "SELECT author_kind, author_agent_id, author_name FROM board_comments WHERE id = %s",
        (world.mover_rows.agent_comment,),
    ) == {"author_kind": "agent", "author_agent_id": None, "author_name": "Ana"}
    assert await db.fetchone(_AGENT_ROWS, {"agent": world.foreign_agent}) == foreign_before
