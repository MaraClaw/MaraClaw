"""Comments on tickets over HTTP on real PostgreSQL: who may do what, the rule for a repeated id, mentions, edits and
deletes, and the pages. Every refusal leaves the board version where it was."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Final
from unittest.mock import ANY
from uuid import UUID, uuid4

import pytest
from httpx import Response

from app.core.domain.boards import MAX_COMMENT_LENGTH, MAX_MENTIONS_PER_TEXT
from app.core.json_types import str_from_row_opt
from board_page_fixtures import add_agent, add_comment, add_ticket
from board_tickets_pg_fixtures import CALLERS, REACH, Tickets, add_caller_on_board, detail, people_scenario, tickets

__all__ = ["people_scenario", "tickets"]

Cell = Callable[[Tickets, str], Awaitable[Response]]

CREATED: Final = {who: (201 if status == 200 else status) for who, status in REACH.items()}
REMOVED: Final = {who: (204 if status == 200 else status) for who, status in REACH.items()}


def path(t: Tickets, ticket: UUID | str, comment: UUID | str | None = None) -> str:
    base = f"/boards/{t.roadmap}/tickets/{ticket}/comments"
    return base if comment is None else f"{base}/{comment}"


async def read(t: Tickets, who: str, ticket: UUID | str, query: str = "") -> Response:
    return await t.call(who, "GET", path(t, ticket) + query)


async def write(t: Tickets, who: str, ticket: UUID, **fields: object) -> Response:
    """POST a comment under a new id (``id`` in ``fields`` overrides it)."""
    body: dict[str, object] = {"id": str(uuid4()), "body": "Looks good"}
    body.update({key: str(value) if isinstance(value, UUID) else value for key, value in fields.items()})
    return await t.call(who, "POST", path(t, ticket), body)


async def edit(t: Tickets, who: str, ticket: UUID, comment: UUID | str, **fields: object) -> Response:
    return await t.call(who, "PATCH", path(t, ticket, comment), {"body": "Better", **fields})


async def remove(t: Tickets, who: str, ticket: UUID, comment: UUID | str) -> Response:
    return await t.call(who, "DELETE", path(t, ticket, comment))


async def read_cell(t: Tickets, who: str) -> Response:
    return await read(t, who, await t.seed())


async def write_cell(t: Tickets, who: str) -> Response:
    return await write(t, who, await t.seed())


async def edit_cell(t: Tickets, who: str) -> Response:
    ticket = await t.seed()
    return await edit(t, who, ticket, await add_comment(t.s.db, ticket, user=t.id(who)))


async def remove_cell(t: Tickets, who: str) -> Response:
    ticket = await t.seed()
    return await remove(t, who, ticket, await add_comment(t.s.db, ticket, user=t.id(who)))


ROUTES: Final[dict[str, tuple[Cell, dict[str, int]]]] = {
    "read": (read_cell, REACH),
    "write": (write_cell, CREATED),
    "edit": (edit_cell, REACH),
    "remove": (remove_cell, REMOVED),
}


async def test_every_permission_cell_of_every_comment_route(tickets: Tickets):
    # When each kind of caller tries each route on Roadmap, each time with a ticket (and, to edit or remove, a comment
    # they wrote) of their own to act on.
    seen: dict[str, dict[str, int]] = {}
    before = await tickets.version()
    for route, (cell, _) in ROUTES.items():
        seen[route] = {who: (await cell(tickets, who)).status_code for who in CALLERS}

    # Then whoever reaches the board reads, writes, edits their own and removes their own; the other organization and
    # the people who do not reach it are 404, and platform admins are 403 by role and by identity.
    assert seen == {route: expected for route, (_, expected) in ROUTES.items()}

    # And only the cells that wrote moved the board version, once each.
    wrote = sum(status in {200, 201, 204} for route in ("write", "edit", "remove") for status in seen[route].values())
    assert await tickets.version() == before + wrote


async def test_boards_turned_off_closes_every_comment_route_with_the_typed_403(tickets: Tickets):
    # Given a comment and an organization whose boards a platform admin turned off.
    ticket = await tickets.seed(author=tickets.id("oa"))
    comment = await add_comment(tickets.s.db, ticket, user=tickets.id("bm"))
    await tickets.s.db.execute("UPDATE tenants SET boards_enabled = false WHERE id = %(id)s", {"id": tickets.s.acme})
    before = await tickets.version()
    calls = [
        ("GET", path(tickets, ticket), None),
        ("POST", path(tickets, ticket), {"id": str(uuid4()), "body": "Hi"}),
        ("PATCH", path(tickets, ticket, comment), {"body": "Changed"}),
        ("DELETE", path(tickets, ticket, comment), None),
    ]

    # When an organization admin and a member try them all.
    for who in ("oa", "bm"):
        for method, route, body in calls:
            response = await tickets.call(who, method, route, body)

            # Then each is the typed refusal.
            assert (response.status_code, detail(response)["code"]) == (403, "boards_disabled"), (who, method)
    assert await tickets.version() == before


async def test_a_created_comment_comes_back_whole_with_its_author_and_the_board_version(tickets: Tickets):
    # Given a ticket and the id a board member picked for their comment.
    ticket = await tickets.seed(author=tickets.id("oa"))
    await tickets.s.db.execute("UPDATE users SET avatar_url = '/api/avatars/' || display_name")
    comment = uuid4()
    before = await tickets.version()

    # When the member writes it with spaces around the text.
    response = await write(tickets, "bm", ticket, id=comment, body="  Looks good  ")

    # Then it is the 201 comment, trimmed, by that person as a user, unedited, with the board version it reached.
    body = response.json()
    assert response.status_code == 201, body
    assert body == {
        "id": str(comment),
        "ticket_id": str(ticket),
        "body": "Looks good",
        "author_kind": "user",
        "author_user_id": str(tickets.id("bm")),
        "author_agent_id": None,
        "author_name": "bm",
        "author_avatar_url": "/api/avatars/bm",
        "mentions": [],
        "created_at": ANY,
        "updated_at": body["created_at"],
        "edited": False,
        "board_version": before + 1,
    }
    assert await tickets.version() == before + 1


async def test_a_repeated_comment_create_is_200_for_the_same_payload_and_409_for_any_other(tickets: Tickets):
    # Given a comment written with a mention of the board admin.
    ticket = await tickets.seed(author=tickets.id("oa"))
    ba = tickets.id("ba")
    fields: dict[str, object] = {"id": uuid4(), "body": "Over to you", "mentions": [{"kind": "user", "id": str(ba)}]}
    created = await write(tickets, "bm", ticket, **fields)
    assert created.status_code == 201, created.json()
    other_ticket = await tickets.seed(author=tickets.id("oa"))
    ops_ticket = await add_ticket(tickets.s.db, tickets.ops_column, "a0")
    foreign_ticket = await add_ticket(tickets.s.db, tickets.foreign_column, "a0")
    ops_comment = await add_comment(tickets.s.db, ops_ticket)
    foreign_comment = await add_comment(tickets.s.db, foreign_ticket)
    before, count, told = (
        await tickets.version(),
        await tickets.count("board_comments"),
        len(await tickets.notified("ba")),
    )

    # When the same payload is sent again.
    repeat = await write(tickets, "bm", ticket, **fields)

    # Then it is a 200 with the same comment, and nothing was bumped, written or sent.
    assert (repeat.status_code, repeat.json()) == (200, created.json())
    assert (await tickets.version(), await tickets.count("board_comments")) == (before, count)
    assert len(await tickets.notified("ba")) == told == 1

    # And any other payload under that id, the id under another ticket, or an id that any other board or company
    # holds, is the same 409.
    others: list[tuple[UUID, dict[str, object]]] = [
        (ticket, {**fields, "body": "Other"}),
        (ticket, {**fields, "mentions": []}),
        (other_ticket, fields),
        (ticket, {**fields, "id": ops_comment}),
        (ticket, {**fields, "id": foreign_comment}),
    ]
    for target, body in others:
        response = await write(tickets, "bm", target, **body)
        assert (response.status_code, detail(response)["code"]) == (409, "comment_id_taken"), body
    assert (await tickets.version(), await tickets.count("board_comments")) == (before, count)


async def test_identical_comment_creates_racing_under_one_id_make_one_comment_and_move_the_board_once(tickets: Tickets):
    # Given one payload that is sent six times at once under the same id.
    ticket = await tickets.seed()
    fields: dict[str, object] = {"id": uuid4(), "body": "Once"}
    before = await tickets.version()

    # When all six reach the board together.
    responses = await asyncio.gather(*(write(tickets, "bm", ticket, **fields) for _ in range(6)))

    # Then one of them wrote the comment, the others found it, and the board moved a single version.
    assert sorted(response.status_code for response in responses) == [200] * 5 + [201]
    assert (await tickets.count("board_comments"), await tickets.version()) == (1, before + 1)


@pytest.mark.parametrize(
    "body",
    [
        {"body": ""},
        {"body": "   "},
        {"body": "\n\t "},
        {"body": "x" * (MAX_COMMENT_LENGTH + 1)},
        {"body": "A\x00B"},
        {"mentions": [{"kind": "user", "id": str(uuid4())}] * 101},
        {"unknown": 1},
        {"id": "not-a-uuid"},
    ],
)
async def test_a_comment_body_that_breaks_the_schema_is_a_422_that_changes_nothing(
    tickets: Tickets, body: dict[str, object]
):
    ticket = await tickets.seed()
    before, count = await tickets.version(), await tickets.count("board_comments")

    response = await tickets.call("oa", "POST", path(tickets, ticket), {"id": str(uuid4()), "body": "Hi"} | body)

    assert response.status_code == 422
    assert (await tickets.version(), await tickets.count("board_comments")) == (before, count)


async def test_the_longest_body_and_a_padded_body_are_accepted_and_more_distinct_mentions_than_allowed_are_refused(
    tickets: Tickets,
):
    ticket = await tickets.seed()

    longest = await write(tickets, "oa", ticket, body="\n " + "x" * MAX_COMMENT_LENGTH + " \t")
    refs = [{"kind": "user", "id": str(uuid4())} for _ in range(MAX_MENTIONS_PER_TEXT + 1)]
    before = await tickets.version()
    refused = await write(tickets, "oa", ticket, mentions=refs)

    assert (longest.status_code, len(longest.json()["body"])) == (201, MAX_COMMENT_LENGTH)
    assert (refused.status_code, detail(refused)["code"]) == (422, "too_many_mentions")
    assert await tickets.version() == before


async def test_a_ticket_or_comment_of_another_board_or_company_is_a_404_on_every_comment_route(tickets: Tickets):
    # Given tickets and comments of Ops and of the other company, a ticket of Roadmap and a comment of its sibling.
    db, oa = tickets.s.db, tickets.id("oa")
    ops_ticket = await add_ticket(db, tickets.ops_column, "a0", author=oa)
    foreign_ticket = await add_ticket(db, tickets.foreign_column, "a0")
    ops_comment = await add_comment(db, ops_ticket, user=oa)
    foreign_comment = await add_comment(db, foreign_ticket)
    mine = await tickets.seed(author=oa)
    sibling_comment = await add_comment(db, await tickets.seed(), user=oa)
    before, count = await tickets.version(), await tickets.count("board_comments")

    # When the organization admin, who reaches Roadmap and Ops, asks for each through Roadmap.
    for ticket in (ops_ticket, foreign_ticket, uuid4()):
        assert (await read(tickets, "oa", ticket)).status_code == 404, ticket
        assert (await write(tickets, "oa", ticket)).status_code == 404, ticket
        for comment in (ops_comment, foreign_comment, sibling_comment, uuid4()):
            # Then every route is a 404, and nothing was written.
            assert (await edit(tickets, "oa", ticket, comment)).status_code == 404, (ticket, comment)
            assert (await remove(tickets, "oa", ticket, comment)).status_code == 404, (ticket, comment)
    for comment in (ops_comment, foreign_comment, sibling_comment, uuid4()):
        assert (await edit(tickets, "oa", mine, comment)).status_code == 404, comment
        assert (await remove(tickets, "oa", mine, comment)).status_code == 404, comment
    assert (await tickets.version(), await tickets.count("board_comments")) == (before, count)

    # And the comment is found through its own board and ticket.
    own = await tickets.call("oa", "GET", f"/boards/{tickets.s.ops}/tickets/{ops_ticket}/comments")
    assert [item["id"] for item in own.json()["items"]] == [str(ops_comment)]


async def test_the_mentions_of_a_comment_follow_the_ledger_on_create_and_edit(tickets: Tickets):
    # Given a comment that mentions the board admin and an agent.
    agent = await add_agent(tickets.s.db, tickets.s.acme, tickets.id("oa"))
    ba, bm = {"kind": "user", "id": str(tickets.id("ba"))}, {"kind": "user", "id": str(tickets.id("bm"))}
    robot = {"kind": "agent", "id": str(agent)}
    ticket = await tickets.seed(author=tickets.id("oa"))
    created = await write(tickets, "oa", ticket, body="@ba @A", mentions=[ba, robot])
    comment = created.json()["id"]
    assert created.status_code == 201, created.json()
    assert (len(await tickets.notified("ba")), len(await tickets.notified("bm"))) == (1, 0)
    assert [(item["kind"], item["id"]) for item in created.json()["mentions"]] == [
        ("user", ba["id"]),
        ("agent", robot["id"]),
    ]

    # When it is saved again with the same refs and one new one.
    response = await edit(tickets, "oa", ticket, comment, body="@ba @A @bm", mentions=[ba, robot, bm])

    # Then only the new person is told, and the mentions are the three.
    assert response.status_code == 200, response.json()
    assert (len(await tickets.notified("ba")), len(await tickets.notified("bm"))) == (1, 1)
    assert [item["kind"] for item in response.json()["mentions"]] == ["user", "user", "agent"]

    # And an edit that leaves the agent and one person out deletes their ledger rows, and a body with no refs clears all.
    fewer = await edit(tickets, "oa", ticket, comment, body="@ba", mentions=[ba])
    assert [item["id"] for item in fewer.json()["mentions"]] == [ba["id"]]
    assert await tickets.count("board_mentions") == 1
    cleared = await edit(tickets, "oa", ticket, comment, body="nobody")
    assert (cleared.json()["mentions"], await tickets.count("board_mentions")) == ([], 0)
    assert len(await tickets.notified("ba")) == 1


async def test_a_ref_that_may_not_be_mentioned_refuses_the_whole_comment_write(tickets: Tickets):
    ticket = await tickets.seed(author=tickets.id("oa"))
    stranger = {"kind": "user", "id": str(tickets.id("foreign_oa"))}
    own = (await write(tickets, "oa", ticket)).json()["id"]
    before, count = await tickets.version(), await tickets.count("board_comments")

    created = await write(tickets, "oa", ticket, mentions=[stranger])
    edited = await edit(tickets, "oa", ticket, own, body="Changed", mentions=[stranger])

    assert [(r.status_code, detail(r)["code"]) for r in (created, edited)] == [(422, "invalid_mention")] * 2
    assert (await tickets.version(), await tickets.count("board_comments"), await tickets.count("board_mentions")) == (
        before,
        count,
        0,
    )


async def test_only_the_author_edits_a_comment_and_the_edit_is_marked_and_moves_the_board_once(tickets: Tickets):
    # Given a comment written by a board member.
    ticket = await tickets.seed(author=tickets.id("oa"))
    created = (await write(tickets, "bm", ticket, body="First")).json()
    before = await tickets.version()

    # When the organization admin and the board admin try to edit it.
    for who in ("oa", "ba"):
        refused = await edit(tickets, who, ticket, created["id"])

        # Then it is the 403 of someone who reaches the board but did not write the comment.
        assert refused.status_code == 403, who
    assert await tickets.version() == before

    # And its author edits it: the edit is marked, stamped later than the comment, and moves the board once.
    response = await edit(tickets, "bm", ticket, created["id"], body=" Better ")
    body = response.json()
    assert response.status_code == 200, body
    assert (body["body"], body["edited"], body["board_version"]) == ("Better", True, before + 1)
    assert body["created_at"] == created["created_at"]
    assert datetime.fromisoformat(body["updated_at"]) > datetime.fromisoformat(body["created_at"])
    assert await tickets.version() == before + 1


async def test_an_edit_that_changes_nothing_writes_nothing(tickets: Tickets):
    ticket = await tickets.seed(author=tickets.id("oa"))
    comment = (await write(tickets, "bm", ticket, body="Same")).json()["id"]
    before = await tickets.version()

    same = await edit(tickets, "bm", ticket, comment, body=" Same ")

    assert (same.status_code, same.json()["edited"], same.json()["board_version"]) == (200, False, before)
    assert await tickets.version() == before


async def test_comments_of_agents_and_of_departed_authors_are_not_edited_by_people(tickets: Tickets):
    # Given a comment an agent wrote and one whose author is gone.
    agent = await add_agent(tickets.s.db, tickets.s.acme, tickets.id("oa"))
    ticket = await tickets.seed(author=tickets.id("oa"))
    by_agent = await add_comment(tickets.s.db, ticket, agent=agent)
    by_nobody = await add_comment(tickets.s.db, ticket)
    before = await tickets.version()

    # When everyone who reaches the board tries to edit them.
    for who in ("oa", "ba", "bm"):
        for comment in (by_agent, by_nobody):
            # Then it is a 403 each time.
            assert (await edit(tickets, who, ticket, comment)).status_code == 403, (who, comment)
    assert await tickets.version() == before


async def test_a_comment_is_removed_by_its_author_and_by_admins_only(tickets: Tickets):
    # Given a comment by a member, one by the organization admin and one by an agent.
    agent = await add_agent(tickets.s.db, tickets.s.acme, tickets.id("oa"))
    ticket = await tickets.seed(author=tickets.id("oa"))
    mine = (await write(tickets, "bm", ticket)).json()["id"]
    theirs = (await write(tickets, "oa", ticket)).json()["id"]
    by_agent = await add_comment(tickets.s.db, ticket, agent=agent)
    _ = await add_comment(tickets.s.db, ticket, agent=agent, body="Kept")
    before = await tickets.version()

    # When the member tries the others' comments.
    assert (await remove(tickets, "bm", ticket, theirs)).status_code == 403
    assert (await remove(tickets, "bm", ticket, by_agent)).status_code == 403
    assert await tickets.version() == before

    # Then they may remove their own, and a board admin and the organization admin remove any other.
    own = await remove(tickets, "bm", ticket, mine)
    assert (own.status_code, own.content) == (204, b"")
    assert (await remove(tickets, "ba", ticket, theirs)).status_code == 204
    assert (await remove(tickets, "oa", ticket, by_agent)).status_code == 204
    assert await tickets.count("board_comments") == 1
    assert await tickets.version() == before + 3

    # And a comment that is gone is a 404 that moves nothing.
    assert (await remove(tickets, "oa", ticket, theirs)).status_code == 404
    assert await tickets.version() == before + 3


async def test_a_comment_whose_author_left_keeps_the_name_they_wrote_it_under(tickets: Tickets):
    # Given a comment written by a person who is then deleted.
    ticket = await tickets.seed(author=tickets.id("oa"))
    leaver = await add_caller_on_board(tickets, "Leaver")
    comment = (await write(tickets, "Leaver", ticket, body="Mine")).json()["id"]
    await tickets.s.db.execute("DELETE FROM users WHERE id = %(id)s", {"id": leaver})

    # When the comments are read.
    items = (await read(tickets, "oa", ticket)).json()["items"]

    # Then the author is gone and the name stays.
    assert [(item["id"], item["author_user_id"], item["author_name"], item["author_kind"]) for item in items] == [
        (comment, None, "Leaver", "user")
    ]


async def test_comments_show_the_current_avatar_of_the_person_or_agent_who_wrote_them(tickets: Tickets):
    # Given comments of a member, of an agent and of a person who has moved to the other company.
    ticket = await tickets.seed(author=tickets.id("oa"))
    agent = await add_agent(tickets.s.db, tickets.s.acme, tickets.id("oa"))
    await tickets.s.db.execute("UPDATE users SET avatar_url = '/api/avatars/' || display_name")
    await tickets.s.db.execute("UPDATE agents SET avatar_url = '/api/avatars/agent'")
    comments = {
        await add_comment(tickets.s.db, ticket, user=tickets.id("bm")): "/api/avatars/bm",
        await add_comment(tickets.s.db, ticket, agent=agent): "/api/avatars/agent",
        await add_comment(tickets.s.db, ticket, user=tickets.id("foreign_member")): None,
    }

    # When another person reads them, and the member edits theirs.
    items = (await read(tickets, "oa", ticket)).json()["items"]
    edited = await edit(tickets, "bm", ticket, next(iter(comments)))

    # Then each shows its own author, and the moved one no avatar.
    assert {UUID(item["id"]): item["author_avatar_url"] for item in items} == comments
    assert (edited.status_code, edited.json()["author_avatar_url"]) == (200, "/api/avatars/bm")


async def walk(t: Tickets, who: str, ticket: UUID, limit: int) -> list[UUID]:
    """Every comment id of a ticket read ``limit`` at a time, following the cursors to the last page."""
    ids: list[UUID] = []
    cursor: str | None = None
    for _ in range(40):
        query = f"?limit={limit}" + ("" if cursor is None else f"&cursor={cursor}")
        body = (await read(t, who, ticket, query)).json()
        ids += [UUID(item["id"]) for item in body["items"]]
        cursor = str_from_row_opt(body["next_cursor"])
        if cursor is None:
            return ids
    raise AssertionError("A comment walk must end")


@pytest.mark.parametrize("size", [1, 2])
async def test_comments_are_paged_oldest_first_across_equal_timestamps_without_repeats_or_gaps(
    tickets: Tickets, size: int
):
    # Given seven comments, five of them written at the same instant, and a comment on another ticket.
    ticket, other = await tickets.seed(), await tickets.seed()
    comments = [await add_comment(tickets.s.db, ticket, user=tickets.id("bm")) for _ in range(7)]
    _ = await add_comment(tickets.s.db, other)
    same = datetime(2026, 12, 1, 12, 0, 0, 123456, tzinfo=UTC)
    for index, comment in enumerate(comments):
        stamp = same if 1 <= index <= 5 else datetime(2026, 11 + index // 6, 1, tzinfo=UTC)
        await tickets.s.db.execute("UPDATE board_comments SET created_at = %s WHERE id = %s", (stamp, comment))
    rows = await tickets.s.db.fetchall(
        "SELECT id FROM board_comments WHERE ticket_id = %(t)s ORDER BY created_at, id", {"t": ticket}
    )
    expected = [UUID(str(row["id"])) for row in rows]

    # When the comments are read size at a time.
    walked = await walk(tickets, "bm", ticket, size)

    # Then they come oldest first, ties by id, once each.
    assert walked == expected


async def test_a_comment_cursor_is_read_only_after_the_caller_is_let_in_and_belongs_to_its_own_ticket(tickets: Tickets):
    # Given two tickets with comments and a page of the first that has a next page.
    ticket, other = await tickets.seed(), await tickets.seed()
    for _ in range(3):
        _ = await add_comment(tickets.s.db, ticket)
        _ = await add_comment(tickets.s.db, other)
    cursor = (await read(tickets, "bm", ticket, "?limit=1")).json()["next_cursor"]
    assert isinstance(cursor, str)

    # Then nonsense and a cursor of another ticket are a 400 for someone who reaches the board.
    for bad in ("garbage", cursor + "x", ""):
        response = await read(tickets, "bm", ticket, f"?cursor={bad}")
        assert (response.status_code, response.json()["detail"]) == (400, "Invalid page cursor"), bad
    assert (await read(tickets, "bm", other, f"?cursor={cursor}")).status_code == 400
    # And someone who does not reach the board is told 404 first, whatever the cursor is.
    for who in ("plain", "foreign_oa", "loner"):
        assert (await read(tickets, who, ticket, "?cursor=garbage")).status_code == 404, who
    # And a ticket of another board or company is a 404 even for an organization admin.
    ops_ticket = await add_ticket(tickets.s.db, tickets.ops_column, "a0")
    foreign_ticket = await add_ticket(tickets.s.db, tickets.foreign_column, "a0")
    for missing in (ops_ticket, foreign_ticket, uuid4()):
        assert (await read(tickets, "oa", missing)).status_code == 404, missing


async def test_a_comment_page_defaults_to_fifty_and_refuses_a_size_outside_one_to_a_hundred(tickets: Tickets):
    ticket = await tickets.seed()
    await tickets.s.db.execute(
        "INSERT INTO board_comments (id, tenant_id, board_id, ticket_id, author_kind, author_name, body) "
        "SELECT gen_random_uuid(), tenant_id, board_id, id, 'user', 'Ana', 'c' || n "
        "FROM board_tickets, generate_series(1, 101) n WHERE id = %(ticket)s",
        {"ticket": ticket},
    )

    default = (await read(tickets, "bm", ticket)).json()
    biggest = (await read(tickets, "bm", ticket, "?limit=100")).json()

    assert (len(default["items"]), default["next_cursor"] is not None) == (50, True)
    assert (len(biggest["items"]), biggest["next_cursor"] is not None) == (100, True)
    for bad in ("?limit=0", "?limit=101", "?limit=x"):
        assert (await read(tickets, "bm", ticket, bad)).status_code == 422, bad
