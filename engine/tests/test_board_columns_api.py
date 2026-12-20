"""The column routes of a board over in-memory rows: the permission matrix, create, rename, move and delete with a target,
the limit, the keys and the version bumps.

The DAOs are the fakes of ``board_members_fixtures``, so these tests prove the routes and services; the SQL, the
transaction and the races are proved on PostgreSQL in ``test_board_columns_postgres.py``. Columns are never audited.
"""

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Final
from uuid import UUID, uuid4

import pytest

from app.core.domain.boards import MAX_COLUMNS_PER_BOARD, BoardRole
from app.dao.board_dao import board_member_dao
from app.records.board import BoardMemberRecord
from app.records.identity import IdentityRecord
from board_api_fixtures import world
from board_members_fixtures import CELLS, ROUTE_NAMES, BoardWorld, board_world

__all__ = ["board_world", "world"]

COLUMN_ROUTES: Final = ROUTE_NAMES[5:]
COLUMN_CELLS: Final = [cell for cell in CELLS if cell[1] in COLUMN_ROUTES]


def at(bw: BoardWorld, tail: str, board: UUID | None = None) -> str:
    return f"/api/boards/{board or bw.roadmap}/{tail}"


def positions(bw: BoardWorld, board: UUID | None = None) -> list[str]:
    held = (column for column in bw.store.columns.values() if column.board_id == (board or bw.roadmap))
    return [column.position for column in sorted(held, key=lambda column: column.position)]


def tickets_in(bw: BoardWorld, column: UUID) -> list[UUID]:
    held = (ticket for ticket in bw.store.tickets.values() if ticket.column_id == column)
    return [ticket.id for ticket in sorted(held, key=lambda ticket: ticket.position)]


@pytest.mark.parametrize(
    ("who", "name", "expected"), COLUMN_CELLS, ids=[f"{who}-{name}" for who, name, _ in COLUMN_CELLS]
)
async def test_each_matrix_cell_answers_what_the_permission_matrix_says(
    board_world: BoardWorld, who: str, name: str, expected: int
):
    # Given a person of one kind and Roadmap, with boards on.
    board_world.act_as(who)

    # When they ask the route.
    response = await board_world.send(board_world.route(name))

    # Then the answer is the one the matrix gives them.
    assert response.status_code == expected


@pytest.mark.parametrize("who", ["pa", "pa_identity"])
@pytest.mark.parametrize("name", COLUMN_ROUTES)
async def test_a_platform_admin_gets_the_typed_403_on_every_column_route_and_nothing_is_written(
    board_world: BoardWorld, who: str, name: str
):
    # Given a platform admin, by role or by identity alone.
    board_world.act_as(who)
    before = board_world.snapshot()

    # When they ask any column route.
    response = await board_world.send(board_world.route(name))

    # Then the refusal is typed and nothing moved.
    assert (response.status_code, response.json()["detail"]["code"]) == (403, "platform_admin_no_content")
    assert board_world.snapshot() == before


async def test_a_person_without_an_organization_gets_404_on_every_column_route(board_world: BoardWorld):
    # Given a member who belongs to no organization.
    board_world.act_as("loner")

    # Then every column route says the organization is not found.
    for name in COLUMN_ROUTES:
        response = await board_world.send(board_world.route(name))
        assert (response.status_code, response.json()["detail"]) == (404, "Organization not found")


@pytest.mark.parametrize("name", COLUMN_ROUTES)
async def test_every_column_route_says_boards_are_off_while_the_switch_is_off(board_world: BoardWorld, name: str):
    # Given an organization whose switch is off.
    board_world.world.set_boards(False)
    before = board_world.snapshot()

    # When its org admin asks any column route.
    response = await board_world.send(board_world.route(name))

    # Then the refusal says why and nothing moved.
    assert (response.status_code, response.json()["detail"]["code"]) == (403, "boards_disabled")
    assert board_world.snapshot() == before


@pytest.mark.parametrize("name", COLUMN_ROUTES)
@pytest.mark.parametrize(("who", "board"), [("ba", "ops"), ("oa", "elsewhere")])
async def test_a_board_the_caller_does_not_reach_is_a_404_whatever_the_column_route(
    board_world: BoardWorld, name: str, who: str, board: str
):
    # Given a board the caller does not reach: another board of their company, or another company's.
    board_world.act_as(who)
    route = board_world.route(name)
    path = route.path.replace(str(board_world.roadmap), str(getattr(board_world.world, board)))
    before = board_world.snapshot()

    # When they ask the route on it.
    response = await board_world.call(route.method, path, route.body)

    # Then it is a 404 and nothing moved.
    assert response.status_code == 404
    assert board_world.snapshot() == before


async def test_the_column_list_answers_the_columns_left_to_right_with_their_id_and_name_only(board_world: BoardWorld):
    # Given a plain board member.
    board_world.act_as("bm")

    # When they list the columns.
    response = await board_world.call("GET", at(board_world, "columns"))

    # Then the columns come left to right, each with its id and name and nothing else.
    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {"id": str(board_world.todo), "name": "Todo"},
            {"id": str(board_world.doing), "name": "Doing"},
            {"id": str(board_world.done), "name": "Done"},
        ]
    }


async def test_a_board_without_columns_lists_none(board_world: BoardWorld):
    # When the org admin lists the columns of Ops, which has none.
    response = await board_world.call("GET", at(board_world, "columns", board_world.world.ops))

    # Then the list is empty.
    assert (response.status_code, response.json()) == (200, {"items": []})


async def test_a_column_is_appended_at_the_end_under_the_trimmed_name_and_bumps_the_version(board_world: BoardWorld):
    # Given Roadmap at some version.
    version = board_world.version()

    # When a column is created with spaces round its name.
    response = await board_world.call("POST", at(board_world, "columns"), {"name": "  Review  "})

    # Then it is the last column, under the trimmed name, the version moved once and nothing was audited.
    body = response.json()
    assert response.status_code == 201
    assert (set(body), body["name"]) == ({"id", "name"}, "Review")
    assert board_world.column_names() == ["Todo", "Doing", "Done", "Review"]
    assert board_world.version() == version + 1
    board_world.world.audit.assert_not_awaited()


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        ("todo", ["Todo", "New", "Doing", "Done"]),
        ("doing", ["Todo", "Doing", "New", "Done"]),
        ("done", ["Todo", "Doing", "Done", "New"]),
    ],
)
async def test_a_column_is_inserted_after_the_one_named(board_world: BoardWorld, after: str, expected: list[str]):
    # When a column is created after one of the columns.
    anchor = getattr(board_world, after)
    response = await board_world.call("POST", at(board_world, "columns"), {"name": "New", "after_id": str(anchor)})

    # Then it sits right after it, between that column and the next.
    assert response.status_code == 201
    assert board_world.column_names() == expected
    assert len(set(positions(board_world))) == 4


@pytest.mark.parametrize("target", ["elsewhere", "unknown"])
async def test_an_after_id_that_is_not_a_column_of_this_board_is_a_typed_422(board_world: BoardWorld, target: str):
    # Given a column of another board and an id that is no column.
    elsewhere = board_world.add_column("Elsewhere", "a0", board_world.world.ops)
    after = elsewhere if target == "elsewhere" else uuid4()
    before = board_world.snapshot()

    # When a column is created or moved after it.
    created = await board_world.call("POST", at(board_world, "columns"), {"name": "New", "after_id": str(after)})
    moved = await board_world.call("PATCH", at(board_world, f"columns/{board_world.doing}"), {"after_id": str(after)})

    # Then both are the typed 422 and nothing moved.
    assert [(r.status_code, r.json()["detail"]["code"]) for r in (created, moved)] == [
        (422, "invalid_after_column")
    ] * 2
    assert board_world.snapshot() == before


async def test_a_column_cannot_be_moved_after_itself(board_world: BoardWorld):
    # Given the board as it is.
    before = board_world.snapshot()

    # When a column is moved after itself.
    response = await board_world.call(
        "PATCH", at(board_world, f"columns/{board_world.doing}"), {"after_id": str(board_world.doing)}
    )

    # Then it is the typed 422 and nothing moved.
    assert (response.status_code, response.json()["detail"]["code"]) == (422, "invalid_after_column")
    assert board_world.snapshot() == before


@pytest.mark.parametrize("name", ["Doing", "doing", "DOING"])
async def test_a_name_the_board_holds_is_a_409_in_any_case_whether_created_or_renamed(
    board_world: BoardWorld, name: str
):
    # When a column is created, and another renamed, under a name Doing already holds.
    created = await board_world.call("POST", at(board_world, "columns"), {"name": name})
    renamed = await board_world.call("PATCH", at(board_world, f"columns/{board_world.todo}"), {"name": name})

    # Then both are the typed 409 and the columns are as they were.
    assert [(r.status_code, r.json()["detail"]["code"]) for r in (created, renamed)] == [(409, "column_name_taken")] * 2
    assert board_world.column_names() == ["Todo", "Doing", "Done"]


async def test_another_board_may_hold_the_same_column_name(board_world: BoardWorld):
    # When Ops gets a column named like one of Roadmap's.
    response = await board_world.call("POST", at(board_world, "columns", board_world.world.ops), {"name": "Doing"})

    # Then it is made.
    assert response.status_code == 201


BAD_NAMES: Final = {
    "blank": {"name": ""},
    "only spaces": {"name": "   \t "},
    "too long": {"name": "x" * 101},
    "missing": {},
    "not text": {"name": 7},
    "another field": {"name": "Ok", "color": "red"},
    "bad after": {"name": "Ok", "after_id": "not-a-uuid"},
}


@pytest.mark.parametrize("body", BAD_NAMES.values(), ids=BAD_NAMES.keys())
async def test_a_create_the_schema_refuses_is_a_422_that_stores_nothing(
    board_world: BoardWorld, body: Mapping[str, object]
):
    # Given the board as it is.
    before = board_world.snapshot()

    # When a column is created with a body the schema refuses.
    response = await board_world.call("POST", at(board_world, "columns"), body)

    # Then it is a 422 and nothing moved.
    assert response.status_code == 422
    assert board_world.snapshot() == before


async def test_a_column_name_of_exactly_one_hundred_characters_is_accepted(board_world: BoardWorld):
    # When a column is created under a name of the longest length.
    response = await board_world.call("POST", at(board_world, "columns"), {"name": "x" * 100})

    # Then it is stored whole.
    assert (response.status_code, response.json()["name"]) == (201, "x" * 100)


async def test_the_21st_column_is_a_409_with_the_limit_and_deleting_one_makes_room(board_world: BoardWorld):
    # Given a board holding all 20 columns it may.
    for number in range(MAX_COLUMNS_PER_BOARD - 3):
        _ = board_world.add_column(f"Extra {number}", f"b{number:02d}")
    assert len(board_world.column_names()) == MAX_COLUMNS_PER_BOARD
    before = board_world.snapshot()

    # When one more is created.
    refused = await board_world.call("POST", at(board_world, "columns"), {"name": "One more"})

    # Then it is the typed 409 naming the limit and nothing moved.
    detail = refused.json()["detail"]
    assert (refused.status_code, detail["code"], detail["limit"]) == (409, "column_limit_reached", 20)
    assert board_world.snapshot() == before

    # And after one is deleted the board takes one more.
    assert (await board_world.call("DELETE", at(board_world, f"columns/{board_world.doing}"))).status_code == 204
    assert (await board_world.call("POST", at(board_world, "columns"), {"name": "One more"})).status_code == 201


async def test_a_rename_changes_only_the_name_and_bumps_the_version(board_world: BoardWorld):
    # Given Roadmap at some version.
    version = board_world.version()
    keys = positions(board_world)

    # When a column is renamed with spaces round the new name.
    response = await board_world.call(
        "PATCH", at(board_world, f"columns/{board_world.doing}"), {"name": "  In progress "}
    )

    # Then the answer is the column, the order is as it was and the version moved once.
    assert response.status_code == 200
    assert response.json() == {"id": str(board_world.doing), "name": "In progress"}
    assert board_world.column_names() == ["Todo", "In progress", "Done"]
    assert positions(board_world) == keys
    assert board_world.version() == version + 1


async def test_a_column_may_be_renamed_to_its_own_name_in_another_case(board_world: BoardWorld):
    # When Doing is renamed to doing.
    response = await board_world.call("PATCH", at(board_world, f"columns/{board_world.doing}"), {"name": "doing"})

    # Then the column keeps its place under the new case.
    assert (response.status_code, response.json()["name"]) == (200, "doing")
    assert board_world.column_names() == ["Todo", "doing", "Done"]


@pytest.mark.parametrize(
    ("column", "after", "expected"),
    [
        ("done", None, ["Done", "Todo", "Doing"]),
        ("todo", "doing", ["Doing", "Todo", "Done"]),
        ("todo", "done", ["Doing", "Done", "Todo"]),
        ("done", "todo", ["Todo", "Done", "Doing"]),
    ],
)
async def test_a_column_moves_to_the_first_place_or_after_a_named_column(
    board_world: BoardWorld, column: str, after: str | None, expected: list[str]
):
    # Given Roadmap at some version.
    version = board_world.version()

    # When a column is moved to the first place (a null after_id) or after another.
    body = {"after_id": None if after is None else str(getattr(board_world, after))}
    response = await board_world.call("PATCH", at(board_world, f"columns/{getattr(board_world, column)}"), body)

    # Then the order is the one asked for, with distinct keys, and the version moved once.
    assert response.status_code == 200
    assert board_world.column_names() == expected
    assert len(set(positions(board_world))) == 3
    assert board_world.version() == version + 1


async def test_a_rename_and_a_move_in_one_patch_are_one_write(board_world: BoardWorld):
    # Given Roadmap at some version.
    version = board_world.version()

    # When a column is renamed and moved to the first place together.
    response = await board_world.call(
        "PATCH", at(board_world, f"columns/{board_world.done}"), {"name": "Blocked", "after_id": None}
    )

    # Then both happened and the version moved once.
    assert (response.status_code, response.json()["name"]) == (200, "Blocked")
    assert board_world.column_names() == ["Blocked", "Todo", "Doing"]
    assert board_world.version() == version + 1


@pytest.mark.parametrize(
    "body_of",
    [
        lambda bw: {"name": "Doing"},
        lambda bw: {"after_id": str(bw.todo)},
        lambda bw: {"name": "Doing", "after_id": str(bw.todo)},
    ],
    ids=["same-name", "same-place", "both"],
)
async def test_a_patch_that_changes_nothing_answers_200_and_bumps_nothing(
    board_world: BoardWorld, body_of: Callable[[BoardWorld], dict[str, object]]
):
    # Given the board as it is.
    before = board_world.snapshot()

    # When Doing is given its own name, its own place, or both.
    response = await board_world.call("PATCH", at(board_world, f"columns/{board_world.doing}"), body_of(board_world))

    # Then it answers the column and nothing was written.
    assert (response.status_code, response.json()["name"]) == (200, "Doing")
    assert board_world.snapshot() == before


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"name": None},
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 101},
        {"name": 7},
        {"after_id": "nope"},
        {"name": "Ok", "color": "red"},
    ],
    ids=["empty", "null-name", "blank", "spaces", "too-long", "not-text", "bad-after", "other-field"],
)
async def test_a_patch_the_schema_refuses_is_a_422_that_stores_nothing(
    board_world: BoardWorld, body: Mapping[str, object]
):
    # Given the board as it is.
    before = board_world.snapshot()

    # When a column is patched with a body the schema refuses.
    response = await board_world.call("PATCH", at(board_world, f"columns/{board_world.doing}"), body)

    # Then it is a 422 and nothing moved.
    assert response.status_code == 422
    assert board_world.snapshot() == before


async def test_a_key_past_32_characters_renumbers_the_whole_board_in_the_same_order(board_world: BoardWorld):
    # Given two columns of Ops whose keys leave only a 33 character key between them.
    ops = board_world.world.ops
    left = board_world.add_column("Left", "a0" + "z" * 30, ops)
    _ = board_world.add_column("Right", "a1", ops)

    # When a column is created between them.
    response = await board_world.call(
        "POST", at(board_world, "columns", ops), {"name": "Middle", "after_id": str(left)}
    )

    # Then the order is right and every column got a fresh short key.
    assert response.status_code == 201
    assert board_world.column_names(ops) == ["Left", "Middle", "Right"]
    assert positions(board_world, ops) == ["a0", "a1", "a2"]


async def test_a_move_that_needs_a_key_past_32_characters_renumbers_the_board_too(board_world: BoardWorld):
    # Given four columns of Ops, two of them with only a 33 character key between them.
    ops = board_world.world.ops
    _ = board_world.add_column("P", "a0", ops)
    q = board_world.add_column("Q", "a0" + "z" * 30, ops)
    _ = board_world.add_column("R", "a1", ops)
    s = board_world.add_column("S", "a2", ops)

    # When the last column is moved between them.
    response = await board_world.call("PATCH", at(board_world, f"columns/{s}", ops), {"after_id": str(q)})

    # Then the order is right and every column got a fresh short key.
    assert response.status_code == 200
    assert board_world.column_names(ops) == ["P", "Q", "S", "R"]
    assert positions(board_world, ops) == ["a0", "a1", "a2", "a3"]


async def test_deleting_a_column_with_tickets_needs_a_target_and_changes_nothing_without_one(board_world: BoardWorld):
    # Given Todo holding two tickets.
    before = board_world.contents()

    # When it is deleted with no target.
    response = await board_world.call("DELETE", at(board_world, f"columns/{board_world.todo}"))

    # Then it is the typed 409 and nothing moved.
    assert (response.status_code, response.json()["detail"]["code"]) == (409, "column_not_empty")
    assert board_world.contents() == before


async def test_deleting_a_column_moves_its_tickets_in_order_to_the_end_of_the_target_and_bumps_each_version(
    board_world: BoardWorld,
):
    # Given Todo holding first and second, Done holding finished, and Roadmap at some version.
    held = board_world.tickets
    version = board_world.version()

    # When Todo is deleted with Done as the target.
    response = await board_world.call(
        "DELETE", at(board_world, f"columns/{board_world.todo}?move_to={board_world.done}")
    )

    # Then the tickets follow Done's own in their order, each one version up, and the column is gone.
    assert (response.status_code, response.content) == (204, b"")
    assert board_world.column_names() == ["Doing", "Done"]
    assert tickets_in(board_world, board_world.done) == [held["finished"], held["first"], held["second"]]
    versions = [board_world.store.tickets[held[name]].version for name in ("finished", "first", "second")]
    assert versions == [1, 2, 2]
    assert board_world.version() == version + 1
    board_world.world.audit.assert_not_awaited()


async def test_the_tickets_keep_their_order_whatever_their_keys_and_the_order_they_were_made_in(
    board_world: BoardWorld,
):
    # Given Doing holding three tickets made out of order, with a fraction between two of the keys.
    made = [board_world.add_ticket(board_world.doing, key) for key in ("a1", "a0V", "a0")]

    # When Doing is deleted with Done as the target.
    response = await board_world.call(
        "DELETE", at(board_world, f"columns/{board_world.doing}?move_to={board_world.done}")
    )

    # Then they follow Done's ticket in key order.
    assert response.status_code == 204
    assert tickets_in(board_world, board_world.done) == [board_world.tickets["finished"], made[2], made[1], made[0]]


async def test_an_empty_column_is_deleted_without_a_target_and_the_last_column_of_a_board_may_go(
    board_world: BoardWorld,
):
    # When Doing, which holds no tickets, is deleted with no target.
    response = await board_world.call("DELETE", at(board_world, f"columns/{board_world.doing}"))

    # Then it is gone.
    assert response.status_code == 204
    assert board_world.column_names() == ["Todo", "Done"]

    # And the only column of Ops may be deleted, which leaves an empty board.
    ops = board_world.world.ops
    only = board_world.add_column("Only", "a0", ops)
    assert (await board_world.call("DELETE", at(board_world, f"columns/{only}", ops))).status_code == 204
    assert (await board_world.call("GET", at(board_world, "columns", ops))).json() == {"items": []}


@pytest.mark.parametrize("target", ["self", "elsewhere", "unknown"])
async def test_a_move_target_that_is_not_another_column_of_the_board_is_a_typed_422(
    board_world: BoardWorld, target: str
):
    # Given a column of another board, and the board as it is.
    elsewhere = board_world.add_column("Elsewhere", "a0", board_world.world.ops)
    before = board_world.snapshot()

    # When a column with tickets and an empty one are deleted with a target that is not another column of the board.
    for column in (board_world.todo, board_world.doing):
        move_to = {"self": column, "elsewhere": elsewhere, "unknown": uuid4()}[target]
        response = await board_world.call("DELETE", at(board_world, f"columns/{column}?move_to={move_to}"))

        # Then it is the typed 422 and nothing moved.
        assert (response.status_code, response.json()["detail"]["code"]) == (422, "invalid_move_target")
    assert board_world.snapshot() == before


async def test_a_column_of_another_board_or_an_unknown_one_is_a_404_on_patch_and_delete(board_world: BoardWorld):
    # Given a column of Ops.
    foreign = board_world.add_column("Foreign", "a0", board_world.world.ops)
    before = board_world.snapshot()

    # When Roadmap's routes are asked about it, and about an id that is no column.
    responses = [
        await board_world.call(method, at(board_world, f"columns/{column}"), body)
        for column in (foreign, uuid4())
        for method, body in (("PATCH", {"name": "Hijacked"}), ("DELETE", None))
    ]

    # Then every answer is a 404 and nothing moved.
    assert [(r.status_code, r.json()["detail"]) for r in responses] == [(404, "Column not found")] * 4
    assert board_world.snapshot() == before


async def test_every_column_write_bumps_the_version_once(board_world: BoardWorld):
    # Given Roadmap at some version.
    version = board_world.version()

    # When a column is created, renamed, moved and deleted.
    created = (await board_world.call("POST", at(board_world, "columns"), {"name": "New"})).json()["id"]
    renamed = await board_world.call("PATCH", at(board_world, f"columns/{created}"), {"name": "Newer"})
    moved = await board_world.call("PATCH", at(board_world, f"columns/{created}"), {"after_id": None})
    deleted = await board_world.call("DELETE", at(board_world, f"columns/{created}"))

    # Then each write moved the version one step.
    assert [renamed.status_code, moved.status_code, deleted.status_code] == [200, 200, 204]
    assert board_world.version() == version + 4


# What a board admin gets once the database says otherwise: a 403 while they still reach the board, else a 404.
SETTLED_AGAIN: Final = {"demoted": 403, "removed": 404, "deactivated": 404, "password": 403}


@pytest.mark.parametrize("name", ["add_column", "rename_column", "delete_column"])
@pytest.mark.parametrize(("how", "expected"), SETTLED_AGAIN.items(), ids=SETTLED_AGAIN.keys())
async def test_a_board_admins_column_write_is_settled_again_under_the_lock(
    board_world: BoardWorld, monkeypatch: pytest.MonkeyPatch, name: str, how: str, expected: int
):
    # Given a board admin whom the database stops letting write between the first check and the lock.
    ba = board_world.world.people["ba"]
    records = board_world.world.records
    real_get = records.member_get
    asked: list[None] = []

    async def get(board_id: UUID, user_id: UUID) -> BoardMemberRecord | None:
        row = await real_get(board_id, user_id)
        if user_id != ba.id or row is None:
            return row
        asked.append(None)
        if len(asked) == 1 or how in {"deactivated", "password"}:
            return row
        return None if how == "removed" else replace(row, role=BoardRole.MEMBER)

    monkeypatch.setattr(board_member_dao, "get", get)
    if how == "deactivated":
        records.fresh[ba.id] = replace(ba, is_active=False)
    if how == "password":
        records.fresh[ba.id] = replace(ba, identity=IdentityRecord(id=uuid4(), must_change_password=True))
    board_world.act_as("ba")
    before = board_world.snapshot()

    # When they write.
    response = await board_world.send(board_world.route(name))

    # Then the write is refused as what they are now says (typed when a password change is due), and nothing was stored.
    assert response.status_code == expected
    if how == "password":
        assert response.json()["detail"]["must_change_password"] is True
    assert board_world.snapshot() == before


async def test_a_column_write_locks_the_organization_and_the_writer_and_nobody_else(board_world: BoardWorld):
    # Given the org admin creating a column.
    oa, acme = board_world.id("oa"), board_world.world.acme_id

    # When they create it.
    response = await board_world.call("POST", at(board_world, "columns"), {"name": "New"})

    # Then the organization and the writer were locked exclusively, and no person was share-locked.
    assert response.status_code == 201
    assert [call.args[1:] for call in board_world.tenant_lock.await_args_list] == [((acme,),)]
    assert [(call.args[1:], call.kwargs) for call in board_world.actor_lock.await_args_list] == [((oa, acme), {})]
    board_world.attach_lock.assert_not_awaited()
