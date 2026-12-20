"""What an agent may do on a ticket, on real PostgreSQL: the one grant rule with a case for each way it refuses, and the
write seam that settles the grant again under the board row before an agent writes.

An agent works a ticket only while a person who still reaches the board has mentioned it there; the answer is read fresh
every time, so a mention taken back or a person who left ends the agent's authority at once.
"""

from uuid import UUID, uuid4

import pytest

from app.services.board_agent_access import AgentRefusal, Granted, Refused, agent_grant
from board_agent_pg_fixtures import Change, handed, take_off_the_board
from board_page_fixtures import add_agent, add_comment, add_mention
from board_tickets_pg_fixtures import Tickets, people_scenario, tickets

__all__ = ["people_scenario", "tickets"]


async def refusal(agent: UUID, ticket: UUID) -> AgentRefusal:
    verdict = await agent_grant(agent, ticket)
    assert isinstance(verdict, Refused), verdict
    return verdict.reason


async def nothing(t: Tickets, agent: UUID, ticket: UUID) -> None:
    return None


async def deactivate(t: Tickets, agent: UUID, ticket: UUID) -> None:
    await t.s.db.execute("UPDATE users SET is_active = FALSE WHERE id = %s", (t.id("bm"),))


async def demote(t: Tickets, agent: UUID, ticket: UUID) -> None:
    await t.s.db.execute("UPDATE users SET role = 'member' WHERE id = %s", (t.id("oa"),))


async def move_company(t: Tickets, agent: UUID, ticket: UUID) -> None:
    await t.s.db.execute("UPDATE users SET tenant_id = %s WHERE id = %s", (t.s.other, t.id("bm")))


@pytest.mark.parametrize(
    ("by", "on_comment"),
    [("oa", False), ("ba", False), ("bm", False), ("bm", True)],
    ids=["org-admin", "board-admin", "board-member", "board-member-in-a-comment"],
)
async def test_an_agent_mentioned_by_someone_who_reaches_the_board_is_granted_the_ticket(
    tickets: Tickets, by: str, on_comment: bool
):
    # Given an agent of the company mentioned on a ticket, or on a comment of it, by a person with access to the board.
    agent, ticket = await handed(tickets, by=by, on_comment=on_comment)

    # When the grant is asked for.
    verdict = await agent_grant(agent, ticket)

    # Then the agent holds the ticket, on the board it sits on.
    assert isinstance(verdict, Granted), verdict
    assert (verdict.agent.id, verdict.board.id, verdict.ticket.id) == (agent, tickets.roadmap, ticket)


async def test_the_grant_holds_while_any_one_of_the_people_who_mentioned_the_agent_still_reaches_the_board(
    tickets: Tickets,
):
    # Given two people who mentioned the agent: one who never reached the board and one who does.
    agent, ticket = await handed(tickets, by="plain")
    comment = await add_comment(tickets.s.db, ticket, user=tickets.id("bm"))
    _ = await add_mention(tickets.s.db, ticket, "agent", agent, comment=comment, by=tickets.id("bm"))

    # When the grant is asked for.
    verdict = await agent_grant(agent, ticket)

    # Then it holds, on the one who reaches the board.
    assert isinstance(verdict, Granted), verdict


@pytest.mark.parametrize(
    ("by", "change"),
    [
        pytest.param("plain", nothing, id="was-never-on-the-board"),
        pytest.param("bm", take_off_the_board, id="was-taken-off-the-board"),
        pytest.param("bm", deactivate, id="was-deactivated"),
        pytest.param("oa", demote, id="is-no-organization-admin-any-more"),
        pytest.param("bm", move_company, id="moved-to-another-company"),
    ],
)
async def test_the_grant_is_refused_once_the_person_who_mentioned_the_agent_lost_access_to_the_board(
    tickets: Tickets, by: str, change: Change
):
    # Given an agent mentioned on a ticket by a person who then loses, or never had, access to the board.
    agent, ticket = await handed(tickets, by=by)
    await change(tickets, agent, ticket)

    # When the grant is asked for.
    reason = await refusal(agent, ticket)

    # Then it is refused for that reason.
    assert reason is AgentRefusal.MENTIONER_LOST_ACCESS


async def test_the_grant_is_refused_when_the_person_who_mentioned_the_agent_is_gone(tickets: Tickets):
    # Given an agent mentioned by a person whose account was then deleted, which leaves the mention without an author.
    gone = await tickets.s.add_person("Gone")
    agent = await add_agent(tickets.s.db, tickets.s.acme, tickets.id("oa"))
    ticket = await tickets.seed()
    _ = await add_mention(tickets.s.db, ticket, "agent", agent, by=gone)
    await tickets.s.db.execute("DELETE FROM users WHERE id = %s", (gone,))

    # When the grant is asked for.
    reason = await refusal(agent, ticket)

    # Then it is refused because nobody stands behind the mention.
    assert reason is AgentRefusal.MENTIONER_GONE


async def test_a_mention_whose_author_lost_access_outweighs_one_whose_author_is_gone(tickets: Tickets):
    # Given two mentions: one whose author is gone and one whose author no longer reaches the board.
    gone = await tickets.s.add_person("Gone")
    agent, ticket = await handed(tickets, by="plain")
    comment = await add_comment(tickets.s.db, ticket, user=gone)
    _ = await add_mention(tickets.s.db, ticket, "agent", agent, comment=comment, by=gone)
    await tickets.s.db.execute("DELETE FROM users WHERE id = %s", (gone,))

    # When the grant is asked for.
    reason = await refusal(agent, ticket)

    # Then the refusal names the person who is still there.
    assert reason is AgentRefusal.MENTIONER_LOST_ACCESS


async def test_the_grant_is_refused_when_nobody_mentioned_the_agent_on_the_ticket(tickets: Tickets):
    # Given an agent that was never mentioned on the ticket, though another agent was and it was mentioned elsewhere.
    agent = await add_agent(tickets.s.db, tickets.s.acme, tickets.id("oa"))
    other_agent = await add_agent(tickets.s.db, tickets.s.acme, tickets.id("oa"))
    ticket, elsewhere = await tickets.seed(), await tickets.seed()
    _ = await add_mention(tickets.s.db, ticket, "agent", other_agent, by=tickets.id("oa"))
    _ = await add_mention(tickets.s.db, elsewhere, "agent", agent, by=tickets.id("oa"))

    # When the grant is asked for.
    reason = await refusal(agent, ticket)

    # Then it is refused.
    assert reason is AgentRefusal.NO_MENTION


@pytest.mark.parametrize("on_comment", [False, True], ids=["description", "comment"])
async def test_the_grant_is_refused_once_the_mention_is_taken_back(tickets: Tickets, on_comment: bool):
    # Given a granted agent whose mention is then removed with the text that carried it.
    agent, ticket = await handed(tickets, on_comment=on_comment)
    assert isinstance(await agent_grant(agent, ticket), Granted)
    if on_comment:
        await tickets.s.db.execute("DELETE FROM board_comments WHERE ticket_id = %s", (ticket,))
    else:
        await tickets.s.db.execute("DELETE FROM board_mentions WHERE ticket_id = %s", (ticket,))

    # When the grant is asked for again.
    reason = await refusal(agent, ticket)

    # Then the agent has nothing to stand on.
    assert reason is AgentRefusal.NO_MENTION


async def test_the_grant_is_refused_for_an_agent_or_a_ticket_that_does_not_exist(tickets: Tickets):
    # Given a ticket handed to an agent, and ids that name nothing.
    agent, ticket = await handed(tickets)

    # When the grant is asked for with each unknown id.
    reasons = (await refusal(uuid4(), ticket), await refusal(agent, uuid4()))

    # Then each is refused for what is missing.
    assert reasons == (AgentRefusal.AGENT_MISSING, AgentRefusal.TICKET_MISSING)


async def test_the_grant_is_refused_for_a_system_agent(tickets: Tickets):
    # Given a system agent mentioned by an organization admin.
    agent, ticket = await handed(tickets)
    await tickets.s.db.execute("UPDATE agents SET is_system = TRUE WHERE id = %s", (agent,))

    # When the grant is asked for.
    reason = await refusal(agent, ticket)

    # Then it is refused.
    assert reason is AgentRefusal.SYSTEM_AGENT


async def test_the_grant_is_refused_to_an_agent_of_another_company(tickets: Tickets):
    # Given an agent of Other mentioned, by an Acme administrator, on a ticket of Acme's board.
    foreign = await add_agent(tickets.s.db, tickets.s.other, tickets.id("foreign_oa"))
    ticket = await tickets.seed()
    _ = await add_mention(tickets.s.db, ticket, "agent", foreign, by=tickets.id("oa"))

    # When the grant is asked for.
    reason = await refusal(foreign, ticket)

    # Then the mention does not carry across companies.
    assert reason is AgentRefusal.OTHER_COMPANY


async def test_the_grant_is_refused_for_a_ticket_on_the_board_of_another_company(tickets: Tickets):
    # Given an agent of Acme mentioned, by Other's administrator, on a ticket of a board of Other.
    agent = await add_agent(tickets.s.db, tickets.s.acme, tickets.id("oa"))
    ticket = await tickets.seed(tickets.foreign_column)
    _ = await add_mention(tickets.s.db, ticket, "agent", agent, by=tickets.id("foreign_oa"))

    # When the grant is asked for.
    reason = await refusal(agent, ticket)

    # Then it is refused, the same as for an agent of another company.
    assert reason is AgentRefusal.OTHER_COMPANY


async def test_the_grant_is_refused_to_an_agent_that_belongs_to_no_company(tickets: Tickets):
    # Given a granted agent that is then left with no company.
    agent, ticket = await handed(tickets)
    await tickets.s.db.execute("UPDATE agents SET tenant_id = NULL WHERE id = %s", (agent,))

    # When the grant is asked for.
    reason = await refusal(agent, ticket)

    # Then it is refused.
    assert reason is AgentRefusal.OTHER_COMPANY


async def test_the_grant_is_refused_once_boards_are_turned_off_for_the_company(tickets: Tickets):
    # Given a granted agent whose company then has boards turned off, written behind the cached tenant row.
    agent, ticket = await handed(tickets)
    assert isinstance(await agent_grant(agent, ticket), Granted)
    await tickets.s.db.execute("UPDATE tenants SET boards_enabled = FALSE WHERE id = %s", (tickets.s.acme,))

    # When the grant is asked for again.
    reason = await refusal(agent, ticket)

    # Then the tenant is read fresh and the grant is refused.
    assert reason is AgentRefusal.FEATURE_OFF
