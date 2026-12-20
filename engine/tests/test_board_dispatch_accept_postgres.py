"""A save that newly mentions an agent queues its dispatch in the same transaction as the mention: through the four human
write paths over HTTP on real PostgreSQL. What an agent writes, a repeat of a save and a refused save queue nothing."""

from uuid import UUID, uuid4

from app.core.domain.boards import BoardToolName
from board_agent_pg_fixtures import handed, run_tool
from board_dispatch_fixtures import agents_of_acme, count, robot
from board_tickets_pg_fixtures import Tickets, detail, people_scenario, tickets

__all__ = ["people_scenario", "tickets"]


def comments(t: Tickets, ticket: UUID | str) -> str:
    return f"/boards/{t.roadmap}/tickets/{ticket}/comments"


async def queued(t: Tickets) -> set[tuple[object, ...]]:
    """Every dispatch as (source, ticket, agent, mentioner, state)."""
    rows = await t.s.db.fetchall("SELECT source_id, ticket_id, agent_id, created_by, state FROM board_agent_dispatches")
    return {(row["source_id"], row["ticket_id"], row["agent_id"], row["created_by"], row["state"]) for row in rows}


async def edit_description(t: Tickets, who: str, ticket: str, version: int, text: str, agents: list[UUID]) -> None:
    body = {"expected_version": version, "description": text, "mentions": [robot(agent) for agent in agents]}
    response = await t.call(who, "PATCH", f"/boards/{t.roadmap}/tickets/{ticket}", body)
    assert response.status_code == 200, response.json()


async def test_creating_a_ticket_that_mentions_an_agent_queues_its_dispatch_for_the_author(tickets: Tickets):
    # Given an agent of the organization and a board admin.
    (agent,) = await agents_of_acme(tickets, 1)

    # When the board admin creates a ticket whose description mentions the agent.
    created = await tickets.create("ba", description="@A please look", mentions=[robot(agent)])

    # Then one pending dispatch stands for that agent on the ticket's description, for the person who wrote it.
    assert created.status_code == 201, created.json()
    ticket = UUID(created.json()["id"])
    assert await queued(tickets) == {(ticket, ticket, agent, tickets.id("ba"), "pending")}


async def test_a_repeated_create_and_a_mention_of_a_person_queue_nothing_more(tickets: Tickets):
    # Given a ticket created with an agent mention.
    (agent,) = await agents_of_acme(tickets, 1)
    body = {
        "id": str(uuid4()),
        "column_id": str(tickets.todo),
        "title": "Once",
        "description": "@A",
        "mentions": [robot(agent)],
    }
    path = f"/boards/{tickets.roadmap}/tickets"
    assert (await tickets.call("oa", "POST", path, body)).status_code == 201

    # When the same create is sent again, and another ticket mentions only a person.
    again = await tickets.call("oa", "POST", path, body)
    person = await tickets.create("oa", description="@bm", mentions=[{"kind": "user", "id": str(tickets.id("bm"))}])

    # Then the repeat answered with the ticket and queued nothing, and the person's mention queued nothing either.
    assert (again.status_code, person.status_code) == (200, 201)
    assert await count(tickets) == 1


async def test_editing_a_description_queues_only_the_agents_it_newly_mentions(tickets: Tickets):
    # Given a ticket whose description mentions one agent, so one dispatch.
    first, second = await agents_of_acme(tickets, 2)
    created = await tickets.create("oa", description="@A", mentions=[robot(first)])
    ticket = created.json()["id"]
    assert await count(tickets) == 1

    # When the description is saved again with that agent and a second one, then once more with the same two.
    await edit_description(tickets, "ba", ticket, 1, "@A @B", [first, second])
    await edit_description(tickets, "ba", ticket, 2, "@A @B again", [first, second])

    # Then only the second agent was queued, for the person who made that edit.
    assert await queued(tickets) == {
        (UUID(ticket), UUID(ticket), first, tickets.id("oa"), "pending"),
        (UUID(ticket), UUID(ticket), second, tickets.id("ba"), "pending"),
    }


async def test_a_comment_that_mentions_an_agent_queues_a_dispatch_on_the_comment(tickets: Tickets):
    # Given a ticket and an agent.
    (agent,) = await agents_of_acme(tickets, 1)
    ticket = await tickets.seed()
    comment = uuid4()

    # When a member comments and mentions the agent.
    body = {"id": str(comment), "body": "@A look", "mentions": [robot(agent)]}
    response = await tickets.call("bm", "POST", comments(tickets, ticket), body)

    # Then the dispatch's source is the comment, on that ticket, for the commenter.
    assert response.status_code == 201, response.json()
    assert await queued(tickets) == {(comment, ticket, agent, tickets.id("bm"), "pending")}


async def test_editing_a_comment_queues_only_the_agents_it_newly_mentions(tickets: Tickets):
    # Given a comment that mentions one agent.
    first, second = await agents_of_acme(tickets, 2)
    ticket = await tickets.seed()
    comment = uuid4()
    created = await tickets.call(
        "oa", "POST", comments(tickets, ticket), {"id": str(comment), "body": "@A", "mentions": [robot(first)]}
    )
    assert created.status_code == 201, created.json()

    # When its author edits it to mention both agents, and edits it again with the same two.
    path = f"{comments(tickets, ticket)}/{comment}"
    both = [robot(first), robot(second)]
    assert (await tickets.call("oa", "PATCH", path, {"body": "@A @B", "mentions": both})).status_code == 200
    assert (await tickets.call("oa", "PATCH", path, {"body": "@A @B?", "mentions": both})).status_code == 200

    # Then each agent has one dispatch on the comment.
    assert await queued(tickets) == {
        (comment, ticket, first, tickets.id("oa"), "pending"),
        (comment, ticket, second, tickets.id("oa"), "pending"),
    }


async def test_a_refused_save_and_what_an_agent_writes_queue_nothing(tickets: Tickets):
    # Given a ticket handed to an agent.
    agent, ticket = await handed(tickets)

    # When a save names a person who is not in the organization, and the agent comments and edits the ticket.
    stranger = {"kind": "user", "id": str(tickets.id("foreign_oa"))}
    refused = await tickets.create("oa", description="@x", mentions=[stranger, robot(agent)])
    commented = await run_tool(
        agent, tickets.id("oa"), BoardToolName.ADD_COMMENT, {"ticket_id": str(ticket), "body": "On it"}
    )
    edited = await run_tool(
        agent, tickets.id("oa"), BoardToolName.UPDATE_TICKET, {"ticket_id": str(ticket), "title": "New"}
    )

    # Then the refusal queued nothing, and neither did the agent's own comment or edit.
    assert (refused.status_code, detail(refused)["code"]) == (422, "invalid_mention")
    assert commented.startswith("Comment added"), commented
    assert edited.startswith("Updated ticket"), edited
    assert await count(tickets) == 0
