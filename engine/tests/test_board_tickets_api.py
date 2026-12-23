"""Board tickets over HTTP on real PostgreSQL: who may do what, create, read, edit and delete, the version poll and the
column pages. Every refusal leaves the board version where it was."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Final
from unittest.mock import ANY
from uuid import UUID, uuid4

import pytest
from httpx import Response

from app.core.domain.boards import MAX_TICKETS_PER_BOARD
from app.core.json_types import str_from_row_opt
from board_page_fixtures import add_agent, add_comment, add_member, add_mention, add_ticket
from board_tickets_pg_fixtures import CALLERS, REACH, Tickets, add_caller_on_board, detail, people_scenario, tickets

__all__ = ["people_scenario", "tickets"]

Cell = Callable[[Tickets, str], Awaitable[Response]]

WRITE: Final = {who: (201 if status == 200 else status) for who, status in REACH.items()}
DELETES: Final = {who: (204 if status == 200 else status) for who, status in REACH.items()} | {"bm": 403}
"""A member's delete of another person's ticket is the one cell that reaches the board and is still refused."""


async def get_version(t: Tickets, who: str) -> Response:
    return await t.call(who, "GET", f"/boards/{t.roadmap}/version")


async def get_page(t: Tickets, who: str) -> Response:
    return await t.call(who, "GET", f"/boards/{t.roadmap}/columns/{t.todo}/tickets")


async def post_ticket(t: Tickets, who: str) -> Response:
    return await t.create(who)


async def get_ticket(t: Tickets, who: str) -> Response:
    return await t.call(who, "GET", f"/boards/{t.roadmap}/tickets/{await t.seed(author=t.id('oa'))}")


async def patch_ticket(t: Tickets, who: str) -> Response:
    ticket = await t.seed(author=t.id("oa"))
    return await t.call(who, "PATCH", f"/boards/{t.roadmap}/tickets/{ticket}", {"expected_version": 1, "title": "New"})


async def move_ticket(t: Tickets, who: str) -> Response:
    ticket = await t.seed(author=t.id("oa"))
    body = {"to_column_id": str(t.doing), "after_id": None, "expected_version": 1}
    return await t.call(who, "POST", f"/boards/{t.roadmap}/tickets/{ticket}/move", body)


async def delete_ticket(t: Tickets, who: str) -> Response:
    return await t.call(who, "DELETE", f"/boards/{t.roadmap}/tickets/{await t.seed(author=t.id('oa'))}")


ROUTES: Final[dict[str, tuple[Cell, dict[str, int]]]] = {
    "version": (get_version, REACH),
    "page": (get_page, REACH),
    "create": (post_ticket, WRITE),
    "get": (get_ticket, REACH),
    "patch": (patch_ticket, REACH),
    "move": (move_ticket, REACH),
    "delete": (delete_ticket, DELETES),
}


async def test_every_permission_cell_of_every_ticket_route(tickets: Tickets):
    # When each kind of caller tries each route on Roadmap, each time with a ticket of its own to act on.
    seen: dict[str, dict[str, int]] = {}
    before = await tickets.version()
    for route, (cell, _) in ROUTES.items():
        seen[route] = {who: (await cell(tickets, who)).status_code for who in CALLERS}

    # Then a person who reaches the board may read, create, edit and move; the other organization and the people who
    # do not reach it are 404, platform admins are 403 by role and by identity, and a member deletes only their own.
    assert seen == {route: expected for route, (_, expected) in ROUTES.items()}

    # And only the cells that wrote moved the board version, once each.
    wrote = sum(
        status in {200, 201, 204} for route in ("create", "patch", "move", "delete") for status in seen[route].values()
    )
    assert await tickets.version() == before + wrote


async def test_a_platform_admin_gets_the_typed_403_and_a_person_without_an_organization_the_404(tickets: Tickets):
    for who in ("pa", "pa_identity"):
        response = await get_page(tickets, who)
        assert (response.status_code, detail(response)["code"]) == (403, "platform_admin_no_content"), who
    assert (await get_page(tickets, "loner")).status_code == 404


async def test_boards_turned_off_closes_every_ticket_route_with_the_typed_403(tickets: Tickets):
    # Given a ticket and an organization whose boards a platform admin turned off.
    ticket = await tickets.seed(author=tickets.id("oa"))
    await tickets.s.db.execute("UPDATE tenants SET boards_enabled = false WHERE id = %(id)s", {"id": tickets.s.acme})
    before = await tickets.version()
    created = {"id": str(uuid4()), "column_id": str(tickets.todo), "title": "T"}
    moved = {"to_column_id": str(tickets.doing), "after_id": None, "expected_version": 1}
    path = f"/boards/{tickets.roadmap}"
    calls = [
        ("GET", f"{path}/version", None),
        ("GET", f"{path}/columns/{tickets.todo}/tickets", None),
        ("POST", f"{path}/tickets", created),
        ("GET", f"{path}/tickets/{ticket}", None),
        ("PATCH", f"{path}/tickets/{ticket}", {"expected_version": 1, "title": "N"}),
        ("POST", f"{path}/tickets/{ticket}/move", moved),
        ("DELETE", f"{path}/tickets/{ticket}", None),
    ]

    # When an organization admin and a member try them all.
    for who in ("oa", "bm"):
        for method, route, body in calls:
            response = await tickets.call(who, method, route, body)

            # Then each is the typed refusal.
            assert (response.status_code, detail(response)["code"]) == (403, "boards_disabled"), (who, method, route)
    assert await tickets.version() == before


async def test_a_created_ticket_comes_back_whole_at_the_bottom_with_the_board_version(tickets: Tickets):
    # Given a board holding one ticket.
    first = await tickets.seed(position="a0")
    await tickets.s.db.execute("UPDATE users SET avatar_url = '/api/avatars/' || display_name")
    before = await tickets.version()
    ticket_id = uuid4()

    # When a board member creates a ticket assigned to the board admin.
    response = await tickets.create(
        "bm", id=ticket_id, title="  Ship it  ", description="Plain <b>text</b>", assignee_id=tickets.id("ba")
    )

    # Then it is the 201 ticket with its author, assignee and version, at the bottom of its column.
    body = response.json()
    assert response.status_code == 201, body
    assert body == {
        "id": str(ticket_id),
        "board_id": str(tickets.roadmap),
        "column_id": str(tickets.todo),
        "number": 2,
        "type": "task",
        "priority": "medium",
        "title": "Ship it",
        "description": "Plain <b>text</b>",
        "assignee": {"id": str(tickets.id("ba")), "display_name": "ba", "avatar_url": "/api/avatars/ba"},
        "author_id": str(tickets.id("bm")),
        "author_name": "bm",
        "author_avatar_url": "/api/avatars/bm",
        "mentions": [],
        "version": 1,
        "created_at": ANY,
        "updated_at": ANY,
        "board_version": before + 1,
    }
    assert await tickets.order() == [first, ticket_id]
    assert await tickets.version() == before + 1


async def test_tickets_are_numbered_per_board_and_a_deleted_tickets_number_is_not_used_again(tickets: Tickets):
    # Given a ticket on another board, and three created on Roadmap.
    _ = await add_ticket(tickets.s.db, tickets.ops_column, "a0")
    created = [(await tickets.create("oa")).json() for _ in range(3)]

    # When the last one is deleted and two more are created at the same moment.
    gone = await tickets.call("oa", "DELETE", f"/boards/{tickets.roadmap}/tickets/{created[-1]['id']}")
    racing = await asyncio.gather(tickets.create("bm"), tickets.create("oa"))

    # Then Roadmap counted from 1 on its own and goes on after the number that was deleted.
    assert gone.status_code == 204
    assert [ticket["number"] for ticket in created] == [1, 2, 3]
    assert sorted(response.json()["number"] for response in racing) == [4, 5]


async def test_a_refused_create_uses_no_number(tickets: Tickets):
    # Given a create that is refused after the board was locked.
    refused = await tickets.create("oa", assignee_id=tickets.id("plain"))
    assert refused.status_code == 422

    # When the next ticket is created, Then it is the board's first.
    assert (await tickets.create("oa")).json()["number"] == 1


async def test_a_type_and_a_priority_are_set_when_a_ticket_is_created_and_changed_by_an_edit(tickets: Tickets):
    # Given a ticket created as an urgent bug.
    created = (await tickets.create("bm", type="bug", priority="highest")).json()
    assert (created["type"], created["priority"]) == ("bug", "highest")
    before = await tickets.version()

    # When its type is changed alone, then its priority, and then both are sent as they are.
    story = (await patch(tickets, "oa", created["id"], expected_version=1, type="story")).json()
    low = (await patch(tickets, "ba", created["id"], expected_version=2, priority="low")).json()
    same = (await patch(tickets, "ba", created["id"], expected_version=1, type="story", priority="low")).json()

    # Then each edit changed what it named and moved the versions, and the last wrote nothing.
    assert [(body["type"], body["priority"], body["version"]) for body in (story, low, same)] == [
        ("story", "highest", 2),
        ("story", "low", 3),
        ("story", "low", 3),
    ]
    assert await tickets.version() == before + 2
    # And a column shows them on the card.
    [card] = (await read_page(tickets, "bm", tickets.todo)).json()["items"]
    assert (card["number"], card["type"], card["priority"]) == (created["number"], "story", "low")


async def test_every_answer_holding_a_ticket_shows_its_authors_avatar_whoever_asks(tickets: Tickets):
    # Given a ticket written by a person with an avatar.
    await tickets.s.db.execute("UPDATE users SET avatar_url = '/api/avatars/' || display_name")
    ticket = await tickets.seed(author=tickets.id("plain"))
    path = f"/boards/{tickets.roadmap}/tickets/{ticket}"

    # When someone else reads it, edits it, moves it, repeats that move, and writes against versions it no longer has.
    read = await tickets.call("bm", "GET", path)
    edited = await tickets.call("bm", "PATCH", path, {"expected_version": 1, "title": "New"})
    moved = await tickets.move("bm", ticket, tickets.doing, version=2)
    repeated = await tickets.move("bm", ticket, tickets.doing, version=2)
    stale_edit = await tickets.call("bm", "PATCH", path, {"expected_version": 1, "title": "Newer"})
    stale_move = await tickets.move("bm", ticket, tickets.done, version=1)

    # Then each answer shows the avatar of the author, not of the writer.
    assert (edited.status_code, moved.status_code, repeated.status_code) == (200, 200, 200)
    assert (stale_edit.status_code, stale_move.status_code) == (409, 409)
    shown = [read.json(), edited.json(), moved.json()["ticket"], repeated.json()["ticket"]]
    shown += [stale_edit.json()["detail"]["ticket"], stale_move.json()["detail"]["ticket"]]
    assert [body["author_avatar_url"] for body in shown] == ["/api/avatars/plain"] * 6

    # And once the author works at another company, the ticket keeps their name without the avatar they show there.
    await tickets.s.db.execute("UPDATE users SET tenant_id = %s WHERE id = %s", (tickets.s.other, tickets.id("plain")))
    left = (await tickets.call("bm", "GET", path)).json()
    assert (left["author_name"], left["author_avatar_url"]) == (read.json()["author_name"], None)


async def test_after_id_puts_a_new_ticket_at_the_top_or_right_after_a_ticket_of_its_column(tickets: Tickets):
    # Given a column of two tickets and one in another column.
    first, second = await tickets.seed(position="a0"), await tickets.seed(position="a1")
    other = await tickets.seed(tickets.doing, "a0")
    top, middle, bottom = uuid4(), uuid4(), uuid4()

    # When tickets are created at the top (null), right after the first one (id) and with no after_id at all.
    assert (await tickets.create("bm", id=top, after_id=None)).status_code == 201
    assert (await tickets.create("bm", id=middle, after_id=first)).status_code == 201
    assert (await tickets.create("bm", id=bottom)).status_code == 201

    # Then each sits where it was asked and the other column is untouched.
    assert await tickets.order() == [top, first, middle, second, bottom]
    assert await tickets.order(tickets.doing) == [other]


async def bad_place(t: Tickets, case: str) -> tuple[UUID | None, UUID | None]:
    """The column and the anchor of a create that Roadmap must refuse; None leaves the default (To do, no anchor)."""
    match case:
        case "anchor_in_another_column":
            return None, await t.seed(t.doing, "a0")
        case "anchor_on_another_board":
            return None, await add_ticket(t.s.db, t.ops_column, "a0")
        case "anchor_of_another_company":
            return None, await add_ticket(t.s.db, t.foreign_column, "a0")
        case "unknown_anchor":
            return None, uuid4()
        case "column_of_another_board":
            return t.ops_column, None
        case "column_of_another_company":
            return t.foreign_column, None
        case "unknown_column":
            return uuid4(), None
        case _:
            raise ValueError(case)


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("anchor_in_another_column", "invalid_after_ticket"),
        ("anchor_on_another_board", "invalid_after_ticket"),
        ("anchor_of_another_company", "invalid_after_ticket"),
        ("unknown_anchor", "invalid_after_ticket"),
        ("column_of_another_board", "invalid_column"),
        ("column_of_another_company", "invalid_column"),
        ("unknown_column", "invalid_column"),
    ],
)
async def test_a_new_ticket_with_a_bad_column_or_anchor_is_a_typed_422_and_changes_nothing(
    tickets: Tickets, case: str, code: str
):
    # Given a place Roadmap does not hold.
    column, anchor = await bad_place(tickets, case)
    before, count = await tickets.version(), await tickets.count("board_tickets")

    # When a ticket is created there.
    response = await tickets.create("bm", column, **({} if anchor is None else {"after_id": anchor}))

    # Then it is the typed 422 and nothing was written.
    assert (response.status_code, detail(response)["code"]) == (422, code)
    assert (await tickets.version(), await tickets.count("board_tickets")) == (before, count)


async def test_a_repeated_create_is_200_for_the_same_payload_and_409_for_any_other(tickets: Tickets):
    # Given a ticket created with an assignee and a mention of the board admin.
    ticket_id = uuid4()
    ba = tickets.id("ba")
    fields: dict[str, object] = {
        "id": ticket_id,
        "title": "Ship it",
        "description": "d",
        "assignee_id": ba,
        "mentions": [{"kind": "user", "id": str(ba)}],
    }
    created = await tickets.create("oa", **fields)
    assert created.status_code == 201, created.json()
    before, count, told = (
        await tickets.version(),
        await tickets.count("board_tickets"),
        len(await tickets.notified("ba")),
    )

    # When the same payload is sent again.
    repeat = await tickets.create("oa", **fields)

    # Then it is a 200 with the same ticket, and nothing was bumped, written or sent.
    assert (repeat.status_code, repeat.json()) == (200, created.json())
    assert (await tickets.version(), await tickets.count("board_tickets")) == (before, count)
    assert len(await tickets.notified("ba")) == told == 1

    # And any other payload under that id, or an id that any other board or company holds, is the same 409.
    ops_ticket = await add_ticket(tickets.s.db, tickets.ops_column, "a0")
    foreign_ticket = await add_ticket(tickets.s.db, tickets.foreign_column, "a0")
    others: list[dict[str, object]] = [
        {**fields, "title": "Other"},
        {**fields, "description": "other"},
        {**fields, "assignee_id": None},
        {**fields, "type": "bug"},
        {**fields, "priority": "high"},
        {**fields, "mentions": []},
        {**fields, "column_id": tickets.doing},
        {**fields, "id": ops_ticket},
        {**fields, "id": foreign_ticket},
    ]
    for body in others:
        column = body.pop("column_id", None)
        assert column is None or isinstance(column, UUID)
        response = await tickets.create("oa", column, **body)
        assert (response.status_code, detail(response)["code"]) == (409, "ticket_id_taken"), body
    assert (await tickets.version(), await tickets.count("board_tickets")) == (before, count + 2)


async def test_identical_creates_racing_under_one_id_make_one_ticket_and_move_the_board_once(tickets: Tickets):
    # Given one payload that is sent six times at once under the same id.
    fields: dict[str, object] = {"id": uuid4(), "title": "Once"}
    before = await tickets.version()

    # When all six reach the board together.
    responses = await asyncio.gather(*(tickets.create("bm", **fields) for _ in range(6)))

    # Then one of them created the ticket, the others found it, and the board moved a single version.
    assert sorted(response.status_code for response in responses) == [200] * 5 + [201]
    assert {response.json()["id"] for response in responses} == {str(fields["id"])}
    assert (await tickets.count("board_tickets"), await tickets.version()) == (1, before + 1)

    # And the five that found it used no number.
    assert {response.json()["number"] for response in responses} == {1}
    assert (await tickets.create("bm")).json()["number"] == 2


async def test_the_ticket_limit_is_counted_under_the_board_lock_and_refused_with_the_typed_409(tickets: Tickets):
    # Given a board one ticket short of its limit.
    await tickets.fill(MAX_TICKETS_PER_BOARD - 1)

    # When two tickets are created.
    last = await tickets.create("bm")
    before = await tickets.version()
    refused = await tickets.create("bm")

    # Then the first takes the last slot and the second is the typed 409, which leaves the board where it was.
    assert last.status_code == 201
    assert (refused.status_code, detail(refused)) == (
        409,
        {"code": "ticket_limit_reached", "message": ANY, "limit": MAX_TICKETS_PER_BOARD},
    )
    assert (await tickets.version(), await tickets.count("board_tickets")) == (before, MAX_TICKETS_PER_BOARD)


async def test_an_assignee_must_be_someone_the_board_may_mention(tickets: Tickets):
    # Given people who are, and are not, in the board's access set.
    s = tickets.s
    gone = await s.add_person("Gone", email="gone@acme.test", active=False)
    flagged = await s.add_person("Flagged", email="flag@acme.test", platform_admin=True)
    rolled = await s.add_person("Rolled", email="rolled@acme.test", role="platform_admin")
    for user in (gone, flagged, rolled):
        await add_member(s.db, s.roadmap, user)
    refused = {
        "plain": tickets.id("plain"),
        "other company": tickets.id("foreign_oa"),
        "inactive": gone,
        "platform admin by identity": flagged,
        "platform admin by role": rolled,
        "unknown": uuid4(),
    }
    before, count = await tickets.version(), await tickets.count("board_tickets")

    # Then each is refused with the typed 422 that changes nothing.
    for who, assignee in refused.items():
        response = await tickets.create("oa", assignee_id=assignee)
        assert (response.status_code, detail(response)["code"]) == (422, "invalid_assignee"), who
    assert (await tickets.version(), await tickets.count("board_tickets")) == (before, count)

    # And the organization admin, a board admin and a board member are accepted.
    for who in ("oa", "ba", "bm"):
        assert (await tickets.create("oa", assignee_id=tickets.id(who))).status_code == 201, who


@pytest.mark.parametrize(
    "body",
    [
        {"title": ""},
        {"title": "   "},
        {"title": "x" * 201},
        {"title": "A\x00B"},
        {"description": "x" * 10_001},
        {"description": "A\x00B"},
        {"mentions": [{"kind": "user", "id": str(uuid4())}] * 101},
        {"unknown": 1},
        {"id": "not-a-uuid"},
        {"assignee_id": "not-a-uuid"},
        {"type": "epic"},
        {"type": None},
        {"priority": "urgent"},
        {"priority": None},
        {"number": 7},
    ],
)
async def test_a_ticket_body_that_breaks_the_schema_is_a_422_that_changes_nothing(
    tickets: Tickets, body: dict[str, object]
):
    before, count = await tickets.version(), await tickets.count("board_tickets")

    response = await tickets.call(
        "oa",
        "POST",
        f"/boards/{tickets.roadmap}/tickets",
        {"id": str(uuid4()), "column_id": str(tickets.todo), "title": "T"} | body,
    )

    assert response.status_code == 422
    assert (await tickets.version(), await tickets.count("board_tickets")) == (before, count)


async def test_the_longest_title_and_description_and_a_padded_title_are_accepted(tickets: Tickets):
    response = await tickets.create("oa", title=" \t" + "x" * 200 + " \n", description="y" * 10_000)

    body = response.json()
    assert response.status_code == 201, body
    assert (len(body["title"]), len(body["description"])) == (200, 10_000)


async def test_more_than_twenty_distinct_mentions_are_the_typed_422_not_the_schema_one(tickets: Tickets):
    refs = [{"kind": "user", "id": str(uuid4())} for _ in range(21)]

    response = await tickets.create("oa", mentions=refs)

    assert (response.status_code, detail(response)["code"]) == (422, "too_many_mentions")


async def test_a_ticket_of_another_board_or_company_is_a_404_through_this_board_on_every_route(tickets: Tickets):
    # Given tickets of Ops and of the other company, on top of a missing one.
    ops_ticket = await add_ticket(tickets.s.db, tickets.ops_column, "a0", author=tickets.id("oa"))
    foreign_ticket = await add_ticket(tickets.s.db, tickets.foreign_column, "a0")
    before, count = await tickets.version(), await tickets.count("board_tickets")
    moved = {"to_column_id": str(tickets.doing), "after_id": None, "expected_version": 1}
    path = f"/boards/{tickets.roadmap}/tickets"

    # When the organization admin, who reaches Roadmap and Ops, asks for each through Roadmap.
    for ticket in (ops_ticket, foreign_ticket, uuid4()):
        calls = [
            ("GET", f"{path}/{ticket}", None),
            ("PATCH", f"{path}/{ticket}", {"expected_version": 1, "title": "X"}),
            ("POST", f"{path}/{ticket}/move", moved),
            ("DELETE", f"{path}/{ticket}", None),
        ]
        for method, route, body in calls:
            response = await tickets.call("oa", method, route, body)

            # Then every route is a 404, and nothing was written.
            assert response.status_code == 404, (ticket, method)
    assert (await tickets.version(), await tickets.count("board_tickets")) == (before, count)
    # And the ticket is found through its own board.
    assert (await tickets.call("oa", "GET", f"/boards/{tickets.s.ops}/tickets/{ops_ticket}")).status_code == 200


async def test_a_read_ticket_is_the_created_one_with_its_mention_labels(tickets: Tickets):
    # Given a ticket that mentions a person and an agent.
    agent = await add_agent(tickets.s.db, tickets.s.acme, tickets.id("oa"))
    refs = [{"kind": "user", "id": str(tickets.id("ba"))}, {"kind": "agent", "id": str(agent)}]
    created = await tickets.create("bm", description="Over to @ba@acme", mentions=refs)
    assert created.status_code == 201, created.json()
    ticket = created.json()["id"]

    # When it is read back.
    read = await tickets.call("oa", "GET", f"/boards/{tickets.roadmap}/tickets/{ticket}")

    # Then it is the created ticket without the board version, its mentions labelled people first, then agents.
    expected = {key: value for key, value in created.json().items() if key != "board_version"}
    assert (read.status_code, read.json()) == (200, expected)
    assert [(item["kind"], item["label"]) for item in read.json()["mentions"]] == [
        ("user", ANY),
        ("agent", "A"),
    ]


async def patch(t: Tickets, who: str, ticket: UUID | str, **fields: object) -> Response:
    return await t.call(who, "PATCH", f"/boards/{t.roadmap}/tickets/{ticket}", fields)


async def test_a_patch_changes_what_it_names_moves_both_versions_and_null_clears_the_assignee(tickets: Tickets):
    # Given a ticket assigned to the board admin.
    created = await tickets.create("bm", description="before", assignee_id=tickets.id("ba"))
    ticket = created.json()["id"]
    before = await tickets.version()

    # When another person edits its title, description and assignee.
    response = await patch(
        tickets,
        "oa",
        ticket,
        expected_version=1,
        title=" Better ",
        description="after",
        assignee_id=str(tickets.id("bm")),
    )

    # Then it is the edited ticket one version on, with the board one version on too, and the author unchanged.
    body = response.json()
    assert response.status_code == 200, body
    assert (body["title"], body["description"], body["version"], body["board_version"]) == (
        "Better",
        "after",
        2,
        before + 1,
    )
    bm = tickets.s.people["bm"]
    assert body["assignee"] == {"id": str(bm.id), "display_name": "bm", "avatar_url": bm.avatar_url}
    assert (body["author_id"], body["author_name"]) == (str(tickets.id("bm")), "bm")
    assert await tickets.version() == before + 1

    # And null clears the assignee while the rest stays.
    cleared = await patch(tickets, "ba", ticket, expected_version=2, assignee_id=None)
    assert cleared.status_code == 200
    assert (cleared.json()["assignee"], cleared.json()["title"], cleared.json()["version"]) == (None, "Better", 3)


async def test_a_stale_patch_is_a_409_with_the_current_ticket_and_the_board_version(tickets: Tickets):
    # Given a ticket edited once since a client read it.
    ticket = (await tickets.create("bm")).json()["id"]
    _ = await patch(tickets, "oa", ticket, expected_version=1, title="Taken")
    before = await tickets.version()

    # When the client saves its own edit against the version it read.
    response = await patch(tickets, "bm", ticket, expected_version=1, title="Mine")

    # Then it is the typed 409 holding what the ticket is now and the board's version, and nothing was bumped.
    refusal = detail(response)
    assert (response.status_code, refusal["code"]) == (409, "ticket_version_conflict")
    current = refusal["ticket"]
    assert isinstance(current, dict)
    assert (current["id"], current["title"], current["version"]) == (ticket, "Taken", 2)
    assert refusal["board_version"] == before == await tickets.version()


async def test_a_patch_that_changes_nothing_writes_nothing_even_when_its_version_is_old(tickets: Tickets):
    # Given a ticket edited once.
    ticket = (await tickets.create("bm", title="Same", description="d")).json()["id"]
    _ = await patch(tickets, "oa", ticket, expected_version=1, description="e")
    before = await tickets.version()

    # When the same title is sent against the current and against the old version.
    current = await patch(tickets, "oa", ticket, expected_version=2, title="Same")
    stale = await patch(tickets, "oa", ticket, expected_version=1, title="Same", description="e")

    # Then both answer the ticket as it is, and no version moved.
    assert (current.status_code, stale.status_code) == (200, 200)
    assert current.json()["version"] == stale.json()["version"] == 2
    assert await tickets.version() == before


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"expected_version": 0, "title": "T"},
        {"title": "T"},
        {"expected_version": 1},
        {"expected_version": 1, "title": None},
        {"expected_version": 1, "description": None},
        {"expected_version": 1, "title": ""},
        {"expected_version": 1, "title": "x" * 201},
        {"expected_version": 1, "description": "x" * 10_001},
        {"expected_version": 1, "mentions": []},
        {"expected_version": 1, "title": "T", "unknown": 1},
        {"expected_version": 1, "assignee_id": "not-a-uuid"},
        {"expected_version": 1, "type": "epic"},
        {"expected_version": 1, "type": None},
        {"expected_version": 1, "priority": "urgent"},
        {"expected_version": 1, "priority": None},
        {"expected_version": 1, "title": "T", "number": 7},
    ],
)
async def test_a_patch_body_that_breaks_the_schema_is_a_422_that_changes_nothing(
    tickets: Tickets, body: dict[str, object]
):
    ticket = await tickets.seed(author=tickets.id("oa"))
    before = await tickets.version()

    response = await tickets.call("oa", "PATCH", f"/boards/{tickets.roadmap}/tickets/{ticket}", body)

    assert response.status_code == 422
    assert await tickets.version() == before


async def test_a_patch_names_the_assignee_under_the_same_rule_as_a_create(tickets: Tickets):
    ticket = await tickets.seed(author=tickets.id("oa"))
    before = await tickets.version()

    response = await patch(tickets, "oa", ticket, expected_version=1, assignee_id=str(tickets.id("plain")))

    assert (response.status_code, detail(response)["code"]) == (422, "invalid_assignee")
    assert await tickets.version() == before
    assert (await tickets.row(ticket))["assignee_id"] is None


async def test_the_refs_of_a_description_follow_its_edits_new_refs_notify_and_old_ones_stay_quiet(tickets: Tickets):
    # Given a ticket whose description mentions the board admin and an agent.
    agent = await add_agent(tickets.s.db, tickets.s.acme, tickets.id("oa"))
    ba, bm = {"kind": "user", "id": str(tickets.id("ba"))}, {"kind": "user", "id": str(tickets.id("bm"))}
    robot = {"kind": "agent", "id": str(agent)}
    ticket = (await tickets.create("oa", description="@ba @A", mentions=[ba, robot])).json()["id"]
    assert (len(await tickets.notified("ba")), len(await tickets.notified("bm"))) == (1, 0)

    # When the description is saved again with the same refs and one new one.
    response = await patch(
        tickets, "oa", ticket, expected_version=1, description="@ba @A @bm", mentions=[ba, robot, bm]
    )

    # Then only the new person is told.
    assert response.status_code == 200, response.json()
    assert (len(await tickets.notified("ba")), len(await tickets.notified("bm"))) == (1, 1)
    assert [item["kind"] for item in response.json()["mentions"]] == ["user", "user", "agent"]

    # And an edit that leaves the agent out deletes its ledger row, while a description with no refs sent clears them all.
    fewer = await patch(tickets, "oa", ticket, expected_version=2, description="@ba", mentions=[ba])
    assert [item["id"] for item in fewer.json()["mentions"]] == [ba["id"]]
    assert await tickets.count("board_mentions") == 1
    cleared = await patch(tickets, "oa", ticket, expected_version=3, description="nobody")
    assert (cleared.json()["mentions"], await tickets.count("board_mentions")) == ([], 0)
    assert len(await tickets.notified("ba")) == 1


async def test_a_ref_that_may_not_be_mentioned_refuses_the_whole_patch(tickets: Tickets):
    ticket = await tickets.seed(author=tickets.id("oa"))
    before = await tickets.version()
    stranger = {"kind": "user", "id": str(tickets.id("foreign_oa"))}

    response = await patch(
        tickets, "oa", ticket, expected_version=1, title="New", description="@x", mentions=[stranger]
    )

    assert (response.status_code, detail(response)["code"]) == (422, "invalid_mention")
    assert (await tickets.version(), (await tickets.row(ticket))["title"]) == (before, "Ticket")
    assert await tickets.count("board_mentions") == 0


async def test_a_member_deletes_only_their_own_tickets_and_admins_delete_any_with_their_comments(tickets: Tickets):
    # Given tickets written by a member and by the organization admin, one with a comment and a mention.
    mine = (await tickets.create("bm")).json()["id"]
    theirs = (await tickets.create("oa")).json()["id"]
    _ = await add_comment(tickets.s.db, UUID(theirs))
    _ = await add_mention(tickets.s.db, UUID(theirs), "user", tickets.id("ba"))
    before = await tickets.version()
    path = f"/boards/{tickets.roadmap}/tickets"

    # When the member tries both, a board admin and the organization admin delete the other's.
    refused = await tickets.call("bm", "DELETE", f"{path}/{theirs}")
    assert (refused.status_code, await tickets.version()) == (403, before)
    own = await tickets.call("bm", "DELETE", f"{path}/{mine}")
    assert (own.status_code, own.content) == (204, b"")
    assert (await tickets.call("ba", "DELETE", f"{path}/{theirs}")).status_code == 204

    # Then both are gone with what hung from them, and each delete moved the board version once.
    assert await tickets.count("board_tickets") == 0
    assert (await tickets.count("board_comments"), await tickets.count("board_mentions")) == (0, 0)
    assert await tickets.version() == before + 2
    # And a ticket that is gone is a 404 that moves nothing.
    assert (await tickets.call("oa", "DELETE", f"{path}/{theirs}")).status_code == 404
    assert await tickets.version() == before + 2


async def test_a_ticket_whose_author_left_keeps_the_name_they_wrote_it_under(tickets: Tickets):
    # Given a ticket written by a person who is then deleted.
    s = tickets.s
    leaver = await add_caller_on_board(tickets, "Leaver")
    ticket = (
        await tickets.call(
            "Leaver",
            "POST",
            f"/boards/{tickets.roadmap}/tickets",
            {"id": str(uuid4()), "column_id": str(tickets.todo), "title": "Mine"},
        )
    ).json()["id"]
    await s.db.execute("DELETE FROM users WHERE id = %(id)s", {"id": leaver})

    # When the ticket is read.
    read = await tickets.call("oa", "GET", f"/boards/{tickets.roadmap}/tickets/{ticket}")

    # Then the author is gone and the name stays.
    assert (read.status_code, read.json()["author_id"], read.json()["author_name"]) == (200, None, "Leaver")


async def test_the_version_poll_is_the_boards_version_and_follows_every_write(tickets: Tickets):
    # When the version is read, a ticket is created and it is read again.
    first = await tickets.call("bm", "GET", f"/boards/{tickets.roadmap}/version")
    _ = await tickets.create("bm")
    second = await tickets.call("bm", "GET", f"/boards/{tickets.roadmap}/version")

    # Then it is exactly the version, one on after the write.
    assert first.json() == {"version": await tickets.version() - 1}
    assert second.json() == {"version": await tickets.version()}


CARD_KEYS: Final = {
    "id",
    "column_id",
    "number",
    "type",
    "priority",
    "title",
    "assignee",
    "author_name",
    "version",
    "created_at",
    "updated_at",
}


async def read_page(t: Tickets, who: str, column: UUID, query: str = "") -> Response:
    return await t.call(who, "GET", f"/boards/{t.roadmap}/columns/{column}/tickets{query}")


async def walk(t: Tickets, who: str, column: UUID, limit: int) -> list[UUID]:
    """Every ticket id of a column read ``limit`` at a time, following the cursors to the last page."""
    ids: list[UUID] = []
    cursor: str | None = None
    for _ in range(80):
        query = f"?limit={limit}" + ("" if cursor is None else f"&cursor={cursor}")
        body = (await read_page(t, who, column, query)).json()
        ids += [UUID(card["id"]) for card in body["items"]]
        cursor = str_from_row_opt(body["next_cursor"])
        if cursor is None:
            return ids
    raise AssertionError("A column walk must end")


async def test_a_column_page_holds_cards_without_the_text_and_the_board_version_it_was_read_at(tickets: Tickets):
    # Given a column of three tickets, the first assigned to the board admin, with a description and a mention.
    first = await tickets.seed(position="a0", assignee=tickets.id("ba"), author=tickets.id("bm"))
    await tickets.s.db.execute("UPDATE board_tickets SET description = 'long text' WHERE id = %(id)s", {"id": first})
    _ = await add_mention(tickets.s.db, first, "user", tickets.id("ba"))
    second, third = await tickets.seed(position="a1"), await tickets.seed(position="a2")

    # When the first two are read.
    response = await read_page(tickets, "bm", tickets.todo, "?limit=2")

    # Then the cards hold exactly the card fields, the assignee as a card shows it, and the board version.
    body = response.json()
    assert response.status_code == 200, body
    assert [card["id"] for card in body["items"]] == [str(first), str(second)]
    assert all(set(card) == CARD_KEYS for card in body["items"])
    ba = tickets.s.people["ba"]
    assert body["items"][0]["assignee"] == {"id": str(ba.id), "display_name": "ba", "avatar_url": ba.avatar_url}
    assert body["items"][1]["assignee"] is None
    assert (body["board_version"], isinstance(body["next_cursor"], str)) == (await tickets.version(), True)

    # And the next page is the rest, with no cursor after it.
    rest = (await read_page(tickets, "bm", tickets.todo, f"?limit=2&cursor={body['next_cursor']}")).json()
    assert ([card["id"] for card in rest["items"]], rest["next_cursor"]) == ([str(third)], None)


async def test_a_page_defaults_to_fifty_and_refuses_a_size_outside_one_to_a_hundred(tickets: Tickets):
    await tickets.fill(101)

    default = (await read_page(tickets, "bm", tickets.todo)).json()
    biggest = (await read_page(tickets, "bm", tickets.todo, "?limit=100")).json()

    assert (len(default["items"]), default["next_cursor"] is not None) == (50, True)
    assert (len(biggest["items"]), biggest["next_cursor"] is not None) == (100, True)
    for bad in ("?limit=0", "?limit=101", "?limit=x"):
        assert (await read_page(tickets, "bm", tickets.todo, bad)).status_code == 422, bad


@pytest.mark.parametrize("size", [1, 2])
async def test_the_pages_walk_every_ticket_once_in_byte_order_across_equal_keys_of_other_columns(
    tickets: Tickets, size: int
):
    # Given two columns that share keys, mixing upper and lower case.
    keys = ["B", "Zz", "a0", "a05", "a0V", "a1", "b"]
    todo = [await tickets.seed(tickets.todo, key) for key in keys]
    doing = [await tickets.seed(tickets.doing, key) for key in keys[:3]]

    # When each column is walked.
    walked = {column: await walk(tickets, "bm", column, size) for column in (tickets.todo, tickets.doing)}

    # Then each holds its own tickets once, in key order, with no repeat and no gap.
    assert walked == {tickets.todo: todo, tickets.doing: doing}


async def test_a_cursor_is_read_only_after_the_caller_is_let_in_and_belongs_to_its_own_column_and_board(
    tickets: Tickets,
):
    # Given a page that has a next page.
    for position in ("a0", "a1", "a2"):
        _ = await tickets.seed(position=position)
        _ = await tickets.seed(tickets.doing, position)
    cursor = (await read_page(tickets, "bm", tickets.todo, "?limit=1")).json()["next_cursor"]
    assert isinstance(cursor, str)

    # Then nonsense and a cursor of another column are a 400 for someone who reaches the board.
    for bad in ("garbage", cursor + "x", ""):
        response = await read_page(tickets, "bm", tickets.todo, f"?cursor={bad}")
        assert (response.status_code, response.json()["detail"]) == (400, "Invalid page cursor"), bad
    assert (await read_page(tickets, "bm", tickets.doing, f"?cursor={cursor}")).status_code == 400
    # And someone who does not reach the board is told 404 first, whatever the cursor is.
    for who in ("plain", "foreign_oa", "loner"):
        assert (await read_page(tickets, who, tickets.todo, "?cursor=garbage")).status_code == 404, who
    # And a column of another board or company is a 404 even for an organization admin.
    for column in (tickets.ops_column, tickets.foreign_column, uuid4()):
        assert (await read_page(tickets, "oa", column)).status_code == 404, column
