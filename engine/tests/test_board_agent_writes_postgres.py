"""What an agent's write holds while it waits, on real PostgreSQL, and what it does with a grant that stops holding.

The organization and the agent are locked before the board row and no person's row ever is, so a company move racing the
write cannot deadlock with it. The grant is read again under the board row: a mention taken back while the write queued
for that row refuses the write, which leaves nothing behind and gives the board version back.
"""

import asyncio
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo

from app.core.json_types import str_from_row
from app.dao.board_dao import board_comment_dao
from app.db.connection import DbConnection
from app.db.errors import LockNotAvailableError
from app.services import board_writes
from app.services.board_agent_access import AgentRefusal, AgentRefusedError, Granted, agent_grant
from app.services.board_comments import create_agent_comment
from app.services.board_moves import move_ticket_as_agent
from app.services.board_tickets import patch_ticket_as_agent
from board_agent_pg_fixtures import handed
from board_tickets_pg_fixtures import Tickets, people_scenario, tickets
from test_board_tickets_postgres import Hold, holds, wait_for_a_waiter

__all__ = ["people_scenario", "tickets"]


async def granted(agent: UUID, ticket: UUID) -> Granted:
    verdict = await agent_grant(agent, ticket)
    assert isinstance(verdict, Granted), verdict
    return verdict


async def holds_agent(db: DbConnection, agent: UUID) -> bool:
    """Whether another session holds the agent's row, which this session's ``FOR UPDATE NOWAIT`` cannot take."""
    try:
        _ = await db.fetchone("SELECT 1 FROM agents WHERE id = %(id)s FOR UPDATE NOWAIT", {"id": agent})
    except LockNotAvailableError:
        return True
    return False


@asynccontextmanager
async def second_session(t: Tickets) -> AsyncGenerator[AsyncConnection]:
    """Another session on the scratch schema, in a transaction of its own that the test commits when it chooses."""
    schema = str_from_row(await t.s.db.fetchval("SELECT current_schema()"))
    conninfo = make_conninfo(os.environ["MARACLAW_TEST_POSTGRES_DSN"], options=f"-csearch_path={schema}")
    async with await AsyncConnection.connect(conninfo) as session:
        yield session


async def test_an_agent_write_takes_the_organization_and_the_agent_before_the_board_row(
    tickets: Tickets, monkeypatch: pytest.MonkeyPatch
):
    # Given an agent's comment stopped just before it takes the board row.
    s, hold = tickets.s, Hold()
    agent, ticket = await handed(tickets)
    grant = await granted(agent, ticket)
    hold.before(monkeypatch, board_writes, "lock_board", board_writes.lock_board)
    request = asyncio.create_task(create_agent_comment(grant, "Done"))
    await hold.wait_reached()

    # When another session tries to take each of the rows the write may hold.
    try:
        seen = {
            "organization": await holds(s.db, "tenant", s.acme),
            "agent": await holds_agent(s.db, agent),
            "board": await holds(s.db, "board", s.roadmap),
            "mentioner": await holds(s.db, "user", tickets.id("oa")),
        }
    finally:
        hold.release.set()
    await request

    # Then the organization and the agent are held and the board row is not yet, whoever mentioned the agent is not.
    assert seen == {"organization": True, "agent": True, "board": False, "mentioner": False}


async def test_an_agent_write_holds_the_board_row_with_the_organization_and_the_agent_until_it_commits(
    tickets: Tickets, monkeypatch: pytest.MonkeyPatch
):
    # Given an agent's comment stopped just before it writes its row.
    s, hold = tickets.s, Hold()
    agent, ticket = await handed(tickets)
    grant = await granted(agent, ticket)
    hold.before(monkeypatch, board_comment_dao, "insert", board_comment_dao.insert)
    request = asyncio.create_task(create_agent_comment(grant, "Done"))
    await hold.wait_reached()

    # When another session tries to take each of the rows the write may hold.
    try:
        seen = {
            "organization": await holds(s.db, "tenant", s.acme),
            "agent": await holds_agent(s.db, agent),
            "board": await holds(s.db, "board", s.roadmap),
            "mentioner": await holds(s.db, "user", tickets.id("oa")),
        }
    finally:
        hold.release.set()
    await request

    # Then it holds all three, and no person's row.
    assert seen == {"organization": True, "agent": True, "board": True, "mentioner": False}


async def test_a_mention_taken_back_while_the_write_waits_for_the_board_row_refuses_the_write(tickets: Tickets):
    # Given a granted agent, and another writer that holds the board row and takes the mention back before it commits.
    s = tickets.s
    agent, ticket = await handed(tickets)
    grant = await granted(agent, ticket)
    version = await tickets.version()
    async with second_session(tickets) as other:
        _ = await other.execute("SELECT 1 FROM boards WHERE id = %s FOR UPDATE", (s.roadmap,))
        request = asyncio.create_task(create_agent_comment(grant, "Done"))
        await wait_for_a_waiter(tickets)
        _ = await other.execute("DELETE FROM board_mentions WHERE ticket_id = %s", (ticket,))
        await other.commit()

    # When the agent's write gets the board row it was queued for.
    with pytest.raises(AgentRefusedError) as refused:
        await request

    # Then the grant read under that row refused it, and nothing was written, not even the board version.
    assert refused.value.reason is AgentRefusal.NO_MENTION
    assert await tickets.count("board_comments") == 0
    assert await tickets.version() == version


async def test_an_agents_comment_shows_the_agent_and_its_ticket_edits_and_moves_the_tickets_author(tickets: Tickets):
    # Given an agent handed a ticket of a person who has an avatar.
    agent, ticket = await handed(tickets)
    await tickets.s.db.execute("UPDATE users SET avatar_url = '/api/avatars/' || display_name")
    await tickets.s.db.execute("UPDATE agents SET avatar_url = '/api/avatars/agent'")
    await tickets.s.db.execute("UPDATE board_tickets SET author_id = %s", (tickets.id("ba"),))
    grant = await granted(agent, ticket)

    # When the agent comments on the ticket, edits it and moves it.
    comment = await create_agent_comment(grant, "Done")
    edited = await patch_ticket_as_agent(grant, title="Shipped", description=None)
    moved = await move_ticket_as_agent(grant, tickets.done, None)

    # Then the comment shows the agent and the ticket still shows the person.
    assert comment.author_avatar_url == "/api/avatars/agent"
    assert (edited.author_avatar_url, moved.ticket.author_avatar_url) == ("/api/avatars/ba", "/api/avatars/ba")
