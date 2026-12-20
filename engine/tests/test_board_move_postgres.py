"""Moving a ticket over HTTP on real PostgreSQL: where it lands, what is refused, the retry that repeats a move, a column
whose keys outgrow their limit, a full column and many movers at once. A refusal leaves the board version where it was,
and a move that changes nothing writes nothing."""

import asyncio
from typing import Final
from uuid import UUID, uuid4

import pytest

from app.core.domain.boards import MAX_TICKETS_PER_BOARD, POSITION_REBALANCE_LENGTH
from board_page_fixtures import add_ticket
from board_tickets_pg_fixtures import Tickets, detail, people_scenario, sleeps, tickets

__all__ = ["people_scenario", "sleeps", "tickets"]

LONG_KEY: Final = "a0" + "z" * 30
"""A key that leaves no room beside ``a1``: the key between the two would be 33 characters, one too many."""

BAD_MOVES: Final = (
    ("column_of_another_board", "invalid_move_target"),
    ("column_of_another_company", "invalid_move_target"),
    ("unknown_column", "invalid_move_target"),
    ("anchor_in_another_column", "invalid_after_ticket"),
    ("anchor_on_another_board", "invalid_after_ticket"),
    ("anchor_of_another_company", "invalid_after_ticket"),
    ("unknown_anchor", "invalid_after_ticket"),
    ("anchor_is_the_ticket_itself", "invalid_after_ticket"),
)


async def bad_target(t: Tickets, case: str, ticket: UUID) -> tuple[UUID, UUID | None]:
    """The column and the anchor of a move that Roadmap must refuse, for a ticket that sits in To do."""
    match case:
        case "column_of_another_board":
            return t.ops_column, None
        case "column_of_another_company":
            return t.foreign_column, None
        case "unknown_column":
            return uuid4(), None
        case "anchor_in_another_column":
            return t.doing, await t.seed(t.done)
        case "anchor_on_another_board":
            return t.doing, await add_ticket(t.s.db, t.ops_column, "a0")
        case "anchor_of_another_company":
            return t.doing, await add_ticket(t.s.db, t.foreign_column, "a0")
        case "unknown_anchor":
            return t.doing, uuid4()
        case "anchor_is_the_ticket_itself":
            return t.todo, ticket
        case _:
            raise ValueError(case)


async def test_a_move_lands_at_the_top_right_after_a_ticket_or_in_an_empty_column(tickets: Tickets):
    # Given To do holds three tickets, Doing two and Done none.
    a, b, c = [await tickets.seed(tickets.todo) for _ in range(3)]
    d, e = [await tickets.seed(tickets.doing) for _ in range(2)]
    before = await tickets.version()

    # When a goes to the top of Doing, b right after d and c to the empty Done.
    to_top = await tickets.move("bm", a, tickets.doing)
    after_d = await tickets.move("bm", b, tickets.doing, d)
    to_empty = await tickets.move("bm", c, tickets.done)

    # Then each sits where it was put and To do is empty.
    assert await tickets.order(tickets.doing) == [a, d, b, e]
    assert await tickets.order(tickets.done) == [c]
    assert await tickets.order(tickets.todo) == []
    # And each answer is the whole ticket, one version on in its new column, with the board version that move reached.
    answers = [(to_top, tickets.doing), (after_d, tickets.doing), (to_empty, tickets.done)]
    for step, (response, column) in enumerate(answers, start=1):
        body = response.json()
        assert response.status_code == 200, body
        assert set(body) == {"ticket", "board_version"}
        ticket = body["ticket"]
        assert {"description", "mentions", "board_id"} <= set(ticket)
        assert "position" not in ticket
        assert (ticket["column_id"], ticket["version"], body["board_version"]) == (str(column), 2, before + step)
    assert await tickets.version() == before + 3


async def test_a_move_inside_a_column_reorders_it_and_keeps_the_ticket_as_it_was(tickets: Tickets):
    # Given a column of three tickets, the last one assigned and with a description.
    a, b, c = [await tickets.seed(tickets.todo) for _ in range(3)]
    await tickets.s.db.execute(
        "UPDATE board_tickets SET description = 'Notes', assignee_id = %(u)s WHERE id = %(id)s",
        {"u": tickets.id("ba"), "id": c},
    )

    # When c goes to the top and then a right after b.
    first = await tickets.move("bm", c, tickets.todo)
    second = await tickets.move("bm", a, tickets.todo, b)

    # Then the column reads c, b, a, and the moved ticket kept its text and its assignee.
    assert (first.status_code, second.status_code) == (200, 200)
    assert await tickets.order(tickets.todo) == [c, b, a]
    moved = first.json()["ticket"]
    assert (moved["description"], moved["assignee"]["id"]) == ("Notes", str(tickets.id("ba")))


@pytest.mark.parametrize(("case", "code"), BAD_MOVES)
async def test_a_move_to_a_bad_column_or_after_a_bad_ticket_is_a_typed_422_and_changes_nothing(
    tickets: Tickets, case: str, code: str
):
    # Given a ticket and a place Roadmap does not hold.
    ticket = await tickets.seed(tickets.todo)
    column, anchor = await bad_target(tickets, case, ticket)
    before, row = await tickets.version(), await tickets.row(ticket)

    # When it is moved there.
    response = await tickets.move("bm", ticket, column, anchor)

    # Then it is the typed 422, and neither the board nor the ticket changed.
    assert (response.status_code, detail(response)["code"]) == (422, code)
    assert (await tickets.version(), await tickets.row(ticket)) == (before, row)


async def test_a_stale_move_is_a_409_holding_the_ticket_as_it_is_and_moves_nothing(tickets: Tickets):
    # Given a ticket that another person edited after the client read it.
    ticket = await tickets.seed(tickets.todo, author=tickets.id("oa"))
    edit = await tickets.call(
        "oa", "PATCH", f"/boards/{tickets.roadmap}/tickets/{ticket}", {"expected_version": 1, "title": "Taken"}
    )
    assert edit.status_code == 200
    before, row = await tickets.version(), await tickets.row(ticket)

    # When the client moves it against the version it read.
    response = await tickets.move("bm", ticket, tickets.doing, version=1)

    # Then it is the typed 409 with the ticket as it is and the board's version, and nothing was written.
    refusal = detail(response)
    assert (response.status_code, refusal["code"]) == (409, "ticket_version_conflict")
    current = refusal["ticket"]
    assert isinstance(current, dict)
    assert (current["title"], current["version"], current["column_id"]) == ("Taken", 2, str(tickets.todo))
    assert refusal["board_version"] == before
    assert (await tickets.version(), await tickets.row(ticket)) == (before, row)


async def test_a_retried_move_answers_the_same_placement_and_writes_nothing(tickets: Tickets):
    # Given a move that was made and whose answer the client lost.
    first, ticket = await tickets.seed(tickets.doing), await tickets.seed(tickets.todo)
    moved = await tickets.move("bm", ticket, tickets.doing, first)
    assert moved.status_code == 200
    before, row = await tickets.version(), await tickets.row(ticket)

    # When the client sends it again with the version it still holds.
    retry = await tickets.move("bm", ticket, tickets.doing, first, version=1)

    # Then it is a 200 with the ticket as that move left it, at the board version it already had.
    assert (retry.status_code, retry.json()["ticket"]) == (200, moved.json()["ticket"])
    assert retry.json()["board_version"] == before
    assert (await tickets.version(), await tickets.row(ticket)) == (before, row)


async def test_a_stale_retry_after_someone_moved_the_ticket_on_is_a_409(tickets: Tickets):
    # Given a move that was made and then followed by someone else's move of the same ticket.
    first, ticket = await tickets.seed(tickets.doing), await tickets.seed(tickets.todo)
    assert (await tickets.move("bm", ticket, tickets.doing, first)).status_code == 200
    assert (await tickets.move("oa", ticket, tickets.done, version=2)).status_code == 200
    before = await tickets.version()

    # When the first client sends its move again.
    retry = await tickets.move("bm", ticket, tickets.doing, first, version=1)

    # Then the ticket no longer sits there: it is the 409, and nothing moved.
    assert (retry.status_code, detail(retry)["code"]) == (409, "ticket_version_conflict")
    assert (await tickets.version(), await tickets.order(tickets.done)) == (before, [ticket])


async def test_a_move_to_the_place_the_ticket_already_holds_writes_nothing(tickets: Tickets):
    # Given two tickets in To do, a above b.
    a, b = await tickets.seed(tickets.todo), await tickets.seed(tickets.todo)
    before, row = await tickets.version(), await tickets.row(b)

    # When b is moved right after a, and a to the top, with the versions they hold.
    below = await tickets.move("bm", b, tickets.todo, a)
    top = await tickets.move("bm", a, tickets.todo)

    # Then both are 200 answers of the tickets as they were, and neither the board nor a ticket moved a version.
    assert (below.status_code, top.status_code) == (200, 200)
    assert (below.json()["board_version"], top.json()["board_version"]) == (before, before)
    assert (below.json()["ticket"]["version"], top.json()["ticket"]["version"]) == (1, 1)
    assert (await tickets.version(), await tickets.row(b)) == (before, row)


async def test_identical_moves_racing_for_one_ticket_all_answer_200_and_move_the_board_once(tickets: Tickets):
    # Given a ticket to move and the ticket it is to follow.
    first, ticket = await tickets.seed(tickets.doing), await tickets.seed(tickets.todo)
    before = await tickets.version()

    # When six identical moves reach the board at once.
    responses = await asyncio.gather(*(tickets.move("bm", ticket, tickets.doing, first) for _ in range(6)))

    # Then the first one moved the ticket and the others found it there: all 200, one version each, one bump.
    assert [response.status_code for response in responses] == [200] * 6
    assert {response.json()["ticket"]["version"] for response in responses} == {2}
    assert await tickets.order(tickets.doing) == [first, ticket]
    assert await tickets.version() == before + 1


async def test_a_key_that_would_pass_32_characters_renumbers_the_column_and_keeps_its_order(tickets: Tickets):
    # Given a column whose first two keys leave no room between them, and a ticket in another column.
    first, last = await tickets.seed(tickets.todo, LONG_KEY), await tickets.seed(tickets.todo, "a1")
    mover = await tickets.seed(tickets.doing)
    assert len(LONG_KEY) == POSITION_REBALANCE_LENGTH

    # When the ticket is moved right between them.
    response = await tickets.move("bm", mover, tickets.todo, first)

    # Then the column reads first, mover, last under fresh short keys; only the mover moved a version.
    assert response.status_code == 200, response.json()
    assert await tickets.order(tickets.todo) == [first, mover, last]
    assert await tickets.positions(tickets.todo) == ["a0", "a1", "a2"]
    versions = [(await tickets.row(ticket))["version"] for ticket in (first, mover, last)]
    assert versions == [1, 2, 1]


async def test_a_create_whose_key_would_pass_32_characters_renumbers_the_column_too(tickets: Tickets):
    first, last = await tickets.seed(tickets.todo, LONG_KEY), await tickets.seed(tickets.todo, "a1")

    response = await tickets.create("bm", after_id=first)

    assert response.status_code == 201, response.json()
    assert await tickets.order(tickets.todo) == [first, UUID(response.json()["id"]), last]
    assert await tickets.positions(tickets.todo) == ["a0", "a1", "a2"]


async def test_sixty_inserts_into_one_gap_keep_their_order_and_every_key_short(tickets: Tickets):
    # Given two tickets with a gap between them.
    first, last = await tickets.seed(tickets.todo), await tickets.seed(tickets.todo)

    # When sixty tickets are each created right after the first.
    created: list[UUID] = []
    for _ in range(60):
        response = await tickets.create("bm", after_id=first)
        assert response.status_code == 201, response.json()
        created.append(UUID(response.json()["id"]))

    # Then the newest sits next to the first, and no key passed the limit.
    assert await tickets.order(tickets.todo) == [first, *reversed(created), last]
    assert max(len(key) for key in await tickets.positions(tickets.todo)) <= POSITION_REBALANCE_LENGTH


async def test_a_move_to_the_top_of_an_empty_column_and_the_bottom_of_a_full_one(tickets: Tickets):
    # Given a Doing column that holds all the board's tickets but one, and a ticket in To do.
    await tickets.fill(MAX_TICKETS_PER_BOARD - 2, tickets.doing)
    last = await tickets.seed(tickets.doing)
    mover = await tickets.seed(tickets.todo)

    # When it goes to the bottom of Doing and then to the top of the empty Done.
    bottom = await tickets.move("bm", mover, tickets.doing, last)
    top = await tickets.move("bm", mover, tickets.done, version=2)

    # Then both are 200s: the ticket went to the bottom of the full column and then on to the top of Done.
    assert (bottom.status_code, top.status_code) == (200, 200)
    assert (await tickets.order(tickets.doing))[-1] == last
    assert await tickets.order(tickets.done) == [mover]
    assert await tickets.positions(tickets.done) == ["a0"]
    assert await tickets.count("board_tickets") == MAX_TICKETS_PER_BOARD


async def test_twenty_movers_on_one_column_end_with_one_key_per_place_and_no_server_error(
    tickets: Tickets, sleeps: list[float]
):
    # Given a column of twenty tickets and a hot ticket at its bottom that every mover wants to land right after.
    movable = [await tickets.seed(tickets.todo) for _ in range(20)]
    hot = await tickets.seed(tickets.todo)
    before = await tickets.version()

    # When twenty people each move another ticket into that same gap at once.
    responses = await asyncio.gather(*(tickets.move("bm", ticket, tickets.todo, hot) for ticket in movable))

    # Then none failed, each move moved the board once, and the column holds every ticket once under its own key.
    failures = [response.text for response in responses if response.status_code != 200]
    assert failures == []
    assert await tickets.version() == before + 20
    assert await tickets.duplicate_places() == 0
    # And none of them found its key taken: the board row kept them in line, so the guard never had to wait.
    assert sleeps == []
    order = await tickets.order(tickets.todo)
    assert (order[0], set(order[1:])) == (hot, set(movable))
