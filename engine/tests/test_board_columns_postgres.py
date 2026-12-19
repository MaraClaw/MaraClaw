"""Board columns on real PostgreSQL: deleting a column moves its tickets in one transaction or not at all, names are unique
per board in any case, concurrent writers end with distinct keys and the last slot goes to one of them, and a key past 32
characters renumbers the board."""

import asyncio
from uuid import UUID, uuid4

import pytest

from app.core.json_types import int_from_row, str_from_row, uuid_from_row
from app.dao.board_dao import board_column_dao
from board_members_pg_fixtures import PeopleScenario, people_scenario
from board_page_fixtures import add_column, add_ticket

__all__ = ["people_scenario"]


async def tickets(s: PeopleScenario) -> list[tuple[UUID, UUID, str, int]]:
    """Every ticket as (id, column, position, version), in key order."""
    rows = await s.db.fetchall("SELECT id, column_id, position, version FROM board_tickets ORDER BY position, id")
    return [
        (
            uuid_from_row(row["id"]),
            uuid_from_row(row["column_id"]),
            str_from_row(row["position"]),
            int_from_row(row["version"]),
        )
        for row in rows
    ]


async def three_columns(s: PeopleScenario) -> tuple[UUID, UUID, UUID]:
    todo = await add_column(s.db, s.roadmap, "Todo", "a0")
    doing = await add_column(s.db, s.roadmap, "Doing", "a1")
    done = await add_column(s.db, s.roadmap, "Done", "a2")
    return todo, doing, done


async def test_deleting_a_column_appends_its_tickets_in_order_to_the_target_in_one_transaction(
    people_scenario: PeopleScenario,
):
    # Given Todo holding three tickets made out of key order, Done holding one, and Doing holding one.
    s = people_scenario
    todo, doing, done = await three_columns(s)
    resident = await add_ticket(s.db, done, "a0")
    made = [await add_ticket(s.db, todo, key) for key in ("a1", "a0V", "a0")]
    stays = await add_ticket(s.db, doing, "a0")
    version = await s.version()

    # When a board admin deletes Todo with Done as the target.
    response = await s.call("ba", "DELETE", f"/boards/{s.roadmap}/columns/{todo}?move_to={done}")

    # Then the tickets follow Done's own in their key order, each one version up, and the column is gone.
    assert (response.status_code, response.content) == (204, b"")
    held = await tickets(s)
    in_done = [found for found in held if found[1] == done]
    assert [found[0] for found in in_done] == [resident, made[2], made[1], made[0]]
    assert [found[2] for found in in_done] == ["a0", "a1", "a2", "a3"]
    assert [found[3] for found in in_done] == [1, 2, 2, 2]
    assert [found for found in held if found[1] == doing] == [(stays, doing, "a0", 1)]
    assert [name for name, _ in await s.columns()] == ["Doing", "Done"]
    assert await s.version() == version + 1


async def test_a_failure_after_the_tickets_moved_leaves_nothing_moved(
    people_scenario: PeopleScenario, monkeypatch: pytest.MonkeyPatch
):
    # Given Todo holding two tickets and Done one, and a delete that fails once the tickets have moved.
    s = people_scenario
    todo, _, done = await three_columns(s)
    _ = await add_ticket(s.db, done, "a0")
    _ = [await add_ticket(s.db, todo, key) for key in ("a0", "a1")]
    before = (await tickets(s), await s.columns(), await s.version())
    real_delete = board_column_dao.delete

    async def failing(*, record_id: UUID) -> None:
        raise RuntimeError("injected after the tickets moved")

    monkeypatch.setattr(board_column_dao, "delete", failing)
    path = f"/boards/{s.roadmap}/columns/{todo}?move_to={done}"

    # When the board admin deletes Todo with Done as the target.
    with pytest.raises(RuntimeError, match="injected"):
        _ = await s.call("oa", "DELETE", path)

    # Then the tickets, the columns and the version are exactly as they were.
    assert (await tickets(s), await s.columns(), await s.version()) == before

    # And the same request works once the failure is gone.
    monkeypatch.setattr(board_column_dao, "delete", real_delete)
    assert (await s.call("oa", "DELETE", path)).status_code == 204
    assert [name for name, _ in await s.columns()] == ["Doing", "Done"]


async def test_a_column_with_tickets_is_refused_without_a_target_or_with_a_wrong_one_and_nothing_moves(
    people_scenario: PeopleScenario,
):
    # Given Todo holding a ticket, and a column of Ops.
    s = people_scenario
    todo, _, _ = await three_columns(s)
    _ = await add_ticket(s.db, todo, "a0")
    foreign = await add_column(s.db, s.ops, "Foreign", "a0")
    before = (await tickets(s), await s.columns(), await s.version())

    # When Todo is deleted with no target, with itself, with a column of another board, and with an unknown id.
    paths = [f"/boards/{s.roadmap}/columns/{todo}" + tail for tail in ("", f"?move_to={todo}", f"?move_to={foreign}")]
    paths.append(f"/boards/{s.roadmap}/columns/{todo}?move_to={uuid4()}")
    responses = [await s.call("oa", "DELETE", path) for path in paths]

    # Then it is the typed 409 for no target and the typed 422 for the others, and nothing moved.
    assert [(r.status_code, r.json()["detail"]["code"]) for r in responses] == [
        (409, "column_not_empty"),
        (422, "invalid_move_target"),
        (422, "invalid_move_target"),
        (422, "invalid_move_target"),
    ]
    assert (await tickets(s), await s.columns(), await s.version()) == before


async def test_a_column_name_another_column_holds_is_a_409_in_any_case_and_poisons_nothing(
    people_scenario: PeopleScenario,
):
    # Given Todo and Doing.
    s = people_scenario
    todo, _, _ = await three_columns(s)
    before = (await s.columns(), await s.version())

    # When a column is created, and another renamed, under a name Doing holds in other case, on the real unique index.
    created = await s.call("oa", "POST", f"/boards/{s.roadmap}/columns", {"name": "DOING"})
    renamed = await s.call("oa", "PATCH", f"/boards/{s.roadmap}/columns/{todo}", {"name": "doing"})

    # Then both are the typed 409, and the version bump that came first was rolled back with them.
    assert [(r.status_code, r.json()["detail"]["code"]) for r in (created, renamed)] == [(409, "column_name_taken")] * 2
    assert (await s.columns(), await s.version()) == before

    # And requests after them work: a column renamed to its own name in other case, a same name on another board.
    own = await s.call("oa", "PATCH", f"/boards/{s.roadmap}/columns/{todo}", {"name": "TODO"})
    elsewhere = await s.call("oa", "POST", f"/boards/{s.ops}/columns", {"name": "Doing"})
    assert (own.status_code, own.json()["name"], elsewhere.status_code) == (200, "TODO", 201)


async def test_concurrent_creates_end_with_distinct_keys_and_no_5xx(people_scenario: PeopleScenario):
    # Given a board with no columns, at some version.
    s = people_scenario
    version = await s.version()

    # When six org admins create a column each at the same moment.
    responses = await asyncio.gather(
        *(
            s.call(
                "oa" if number % 2 == 0 else "oa2", "POST", f"/boards/{s.roadmap}/columns", {"name": f"Column {number}"}
            )
            for number in range(6)
        )
    )

    # Then every create is a 201, the keys are all distinct, and each write moved the version once.
    assert {response.status_code for response in responses} == {201}
    held = await s.columns()
    assert len({position for _, position in held}) == 6
    assert await s.version() == version + 6


async def test_two_creates_racing_for_the_last_column_slot_give_one_201_and_one_409(people_scenario: PeopleScenario):
    # Given a board holding 19 columns.
    s = people_scenario
    for number in range(19):
        _ = await add_column(s.db, s.roadmap, f"Column {number}", f"b{number:02d}")

    # When two org admins create the 20th and the 21st at the same moment.
    responses = await asyncio.gather(
        s.call("oa", "POST", f"/boards/{s.roadmap}/columns", {"name": "Racer A"}),
        s.call("oa2", "POST", f"/boards/{s.roadmap}/columns", {"name": "Racer B"}),
    )

    # Then exactly one was made, the other was told the limit, and the board holds 20.
    assert sorted(response.status_code for response in responses) == [201, 409]
    detail = next(response for response in responses if response.status_code == 409).json()["detail"]
    assert (detail["code"], detail["limit"]) == ("column_limit_reached", 20)
    assert len(await s.columns()) == 20


async def test_a_key_past_32_characters_renumbers_the_board_in_the_same_order_and_leaves_the_tickets_where_they_are(
    people_scenario: PeopleScenario,
):
    # Given two columns of Roadmap whose keys leave only a 33 character key between them, each holding a ticket.
    s = people_scenario
    left = await add_column(s.db, s.roadmap, "Left", "a0" + "z" * 30)
    right = await add_column(s.db, s.roadmap, "Right", "a1")
    in_left, in_right = await add_ticket(s.db, left, "a0"), await add_ticket(s.db, right, "a0")

    # When a column is created between them.
    created = await s.call("oa", "POST", f"/boards/{s.roadmap}/columns", {"name": "Middle", "after_id": str(left)})

    # Then every column got a fresh short key in the same order, and the tickets did not move.
    assert created.status_code == 201
    assert await s.columns() == [("Left", "a0"), ("Middle", "a1"), ("Right", "a2")]
    assert {(found[0], found[1]) for found in await tickets(s)} == {(in_left, left), (in_right, right)}

    # And a move into a place that needs such a key renumbers Ops the same way.
    p = await add_column(s.db, s.ops, "P", "a0")
    q = await add_column(s.db, s.ops, "Q", "a0" + "z" * 30)
    _ = await add_column(s.db, s.ops, "R", "a1")
    last = await add_column(s.db, s.ops, "S", "a2")
    moved = await s.call("oa", "PATCH", f"/boards/{s.ops}/columns/{last}", {"after_id": str(q)})
    assert (p, moved.status_code) == (p, 200)
    assert await s.columns(s.ops) == [("P", "a0"), ("Q", "a1"), ("S", "a2"), ("R", "a3")]


async def test_every_column_write_bumps_the_version_and_the_last_column_of_a_board_may_be_deleted(
    people_scenario: PeopleScenario,
):
    # Given an empty board at some version.
    s = people_scenario
    start = await s.version()

    # When two columns are created, one renamed, one moved to the first place, and both deleted.
    first = (await s.call("oa", "POST", f"/boards/{s.roadmap}/columns", {"name": "A"})).json()["id"]
    second = (await s.call("ba", "POST", f"/boards/{s.roadmap}/columns", {"name": "B"})).json()["id"]
    writes = [
        await s.call("oa", "PATCH", f"/boards/{s.roadmap}/columns/{first}", {"name": "A2"}),
        await s.call("ba", "PATCH", f"/boards/{s.roadmap}/columns/{second}", {"after_id": None}),
        await s.call("oa", "DELETE", f"/boards/{s.roadmap}/columns/{first}"),
        await s.call("ba", "DELETE", f"/boards/{s.roadmap}/columns/{second}"),
    ]

    # Then every write succeeded and moved the version one step, and the empty board is valid.
    assert [response.status_code for response in writes] == [200, 200, 204, 204]
    assert await s.version() == start + 6
    assert await s.columns() == []
    assert (await s.call("bm", "GET", f"/boards/{s.roadmap}/columns")).json() == {"items": []}
