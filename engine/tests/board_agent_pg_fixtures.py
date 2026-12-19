"""A ticket handed to an agent on the board tickets scenario, what takes its grant away, and the calls an agent makes."""

from collections.abc import Awaitable, Callable
from uuid import UUID

from app.core.domain.boards import BoardToolName
from app.services import agent_tools
from app.services.agent_tool_exec.registry import ToolArguments
from board_page_fixtures import add_agent, add_comment, add_mention
from board_tickets_pg_fixtures import Tickets

type Change = Callable[[Tickets, UUID, UUID], Awaitable[None]]
"""What happens to the world once the mention is made: given the scenario, the agent and the ticket."""


async def handed(t: Tickets, *, by: str = "oa", on_comment: bool = False) -> tuple[UUID, UUID]:
    """An agent of Acme and a ticket of Roadmap that ``by`` mentioned it on, in the description or in a comment."""
    agent = await add_agent(t.s.db, t.s.acme, t.id("oa"))
    ticket = await t.seed()
    comment = await add_comment(t.s.db, ticket, user=t.id(by)) if on_comment else None
    _ = await add_mention(t.s.db, ticket, "agent", agent, comment=comment, by=t.id(by))
    return agent, ticket


async def take_the_mention_back(t: Tickets, agent: UUID, ticket: UUID) -> None:
    await t.s.db.execute("DELETE FROM board_mentions WHERE ticket_id = %s", (ticket,))


async def take_off_the_board(t: Tickets, agent: UUID, ticket: UUID) -> None:
    """Take ``bm`` off Roadmap: the person who mentioned the agent when ``handed`` is asked for ``by="bm"``."""
    await t.s.db.execute("DELETE FROM board_members WHERE user_id = %s", (t.id("bm"),))


async def turn_boards_off(t: Tickets, agent: UUID, ticket: UUID) -> None:
    await t.s.db.execute("UPDATE tenants SET boards_enabled = FALSE WHERE id = %s", (t.s.acme,))


async def run_tool(agent: UUID, creator: UUID, tool: BoardToolName, arguments: ToolArguments) -> str:
    """Call a board tool the way an engine-run loop does: through ``execute_tool``, with the agent's creator as the user."""
    return await agent_tools.execute_tool(tool.value, arguments, agent, creator)


async def snapshot(t: Tickets) -> tuple[object, ...]:
    """What a refused tool call must leave as it found it: the board version, tickets, comments, mentions and dispatches."""
    db = t.s.db
    return (
        await t.version(),
        await db.fetchall("SELECT id, column_id, position, title, description, version FROM board_tickets ORDER BY id"),
        await db.fetchall("SELECT id, ticket_id, author_kind, body FROM board_comments ORDER BY id"),
        await db.fetchall("SELECT id, ticket_id, target_id FROM board_mentions ORDER BY id"),
        await db.fetchall("SELECT id FROM board_agent_dispatches ORDER BY id"),
    )
