"""The people routes of a board over in-memory rows: the permission matrix, who may be added, the limits, the pages, and
the locks, version bumps and audit rows of every write.

The DAOs are the fakes of ``board_members_fixtures``, so these tests prove the routes and services; the SQL itself is
proved on PostgreSQL in ``test_board_members_postgres.py``.
"""

from dataclasses import replace
from typing import Final
from urllib.parse import urlencode
from uuid import UUID, uuid4

import pytest

from app.core.domain.boards import MAX_MEMBERS_PER_BOARD, BoardRole
from app.core.domain.users import UserRole
from app.dao.board_dao import board_member_dao
from app.records.board import BoardMemberRecord
from app.records.identity import IdentityRecord
from board_api_fixtures import NOW, world
from board_members_fixtures import CELLS, ROUTE_NAMES, BoardWorld, board_world

__all__ = ["board_world", "world"]

MEMBER_ROUTES: Final = ROUTE_NAMES[:5]
MEMBER_CELLS: Final = [cell for cell in CELLS if cell[1] in MEMBER_ROUTES]
PERSON_KEYS: Final = {"user_id", "email", "display_name", "avatar_url", "role", "is_active"}
CANDIDATE_KEYS: Final = {"user_id", "email", "display_name", "avatar_url", "board_role"}
INELIGIBLE: Final = ("inactive", "locked", "pa", "pa_identity", "oa2", "other_member", "unknown")


def at(bw: BoardWorld, tail: str, board: UUID | None = None) -> str:
    return f"/api/boards/{board or bw.roadmap}/{tail}"


def put_on_board(bw: BoardWorld, who: str, role: BoardRole) -> None:
    user = bw.id(who)
    row = BoardMemberRecord(board_id=bw.roadmap, user_id=user, tenant_id=bw.world.acme_id, role=role, created_at=NOW)
    bw.world.records.members[(bw.roadmap, user)] = row


def target_of(bw: BoardWorld, who: str) -> UUID:
    return uuid4() if who == "unknown" else bw.id(who)


@pytest.mark.parametrize(
    ("who", "name", "expected"), MEMBER_CELLS, ids=[f"{who}-{name}" for who, name, _ in MEMBER_CELLS]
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
@pytest.mark.parametrize("name", MEMBER_ROUTES)
async def test_a_platform_admin_gets_the_typed_403_on_every_people_route_and_nothing_is_written(
    board_world: BoardWorld, who: str, name: str
):
    # Given a platform admin, by role or by identity alone.
    board_world.act_as(who)
    before = board_world.snapshot()

    # When they ask any people route.
    response = await board_world.send(board_world.route(name))

    # Then the refusal is typed and nothing moved.
    assert (response.status_code, response.json()["detail"]["code"]) == (403, "platform_admin_no_content")
    assert board_world.snapshot() == before
    board_world.world.audit.assert_not_awaited()


async def test_a_person_without_an_organization_gets_404_on_every_people_route(board_world: BoardWorld):
    # Given a member who belongs to no organization.
    board_world.act_as("loner")

    # Then every people route says the organization is not found.
    for name in MEMBER_ROUTES:
        response = await board_world.send(board_world.route(name))
        assert (response.status_code, response.json()["detail"]) == (404, "Organization not found")


@pytest.mark.parametrize("name", MEMBER_ROUTES)
async def test_every_people_route_says_boards_are_off_while_the_switch_is_off(board_world: BoardWorld, name: str):
    # Given an organization whose switch is off.
    board_world.world.set_boards(False)
    before = board_world.snapshot()

    # When its org admin asks any people route.
    response = await board_world.send(board_world.route(name))

    # Then the refusal says why and nothing moved.
    assert (response.status_code, response.json()["detail"]["code"]) == (403, "boards_disabled")
    assert board_world.snapshot() == before
    board_world.world.audit.assert_not_awaited()


@pytest.mark.parametrize("name", MEMBER_ROUTES)
@pytest.mark.parametrize(("who", "board"), [("ba", "ops"), ("oa", "elsewhere")])
async def test_a_board_the_caller_does_not_reach_is_a_404_whatever_the_route(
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


async def test_the_member_list_names_everyone_with_their_role_and_whether_they_are_active_inactive_ones_included(
    board_world: BoardWorld,
):
    # Given an inactive member beside Roadmap's board admin and member.
    put_on_board(board_world, "inactive", BoardRole.MEMBER)
    board_world.act_as("bm")

    # When a plain board member lists the people.
    response = await board_world.call("GET", at(board_world, "members"))

    # Then everyone is listed by name with the exact fields, the inactive person included.
    body = response.json()
    assert response.status_code == 200
    assert [(item["display_name"], item["role"], item["is_active"]) for item in body["items"]] == [
        ("Bea Board", "admin", True),
        ("Cy Member", "member", True),
        ("Fay Away", "member", False),
    ]
    assert all(set(item) == PERSON_KEYS for item in body["items"])
    cy = body["items"][1]
    assert (cy["user_id"], cy["email"], cy["avatar_url"]) == (
        str(board_world.id("bm")),
        "bm@example.test",
        "https://cdn.example.test/cy.png",
    )
    assert body["next_cursor"] is None


async def test_pages_walk_every_person_once_in_name_order_and_the_last_page_has_no_cursor(board_world: BoardWorld):
    # Given 120 people on Roadmap beside its board admin and member.
    board_world.crowd(120)

    # When the list is walked from the top at the default page size.
    sizes: list[int] = []
    seen: list[tuple[str, str]] = []
    cursor: object = None
    while True:
        query = "" if cursor is None else f"?cursor={cursor}"
        body = (await board_world.call("GET", at(board_world, "members") + query)).json()
        sizes.append(len(body["items"]))
        seen += [(item["display_name"], item["user_id"]) for item in body["items"]]
        cursor = body["next_cursor"]
        if cursor is None:
            break

    # Then the pages hold 50, 50 and 22 people, each once, in name order.
    assert sizes == [50, 50, 22]
    assert len(set(seen)) == 122
    assert seen == sorted(seen)


async def test_a_page_may_hold_a_hundred_people(board_world: BoardWorld):
    # Given 120 people on Roadmap.
    board_world.crowd(120)

    # When a page of a hundred is asked for.
    body = (await board_world.call("GET", at(board_world, "members?limit=100"))).json()

    # Then it holds a hundred and says another follows.
    assert (len(body["items"]), body["next_cursor"] is not None) == (100, True)


@pytest.mark.parametrize("tail", ["members", "member-candidates"])
@pytest.mark.parametrize("limit", [0, 101])
async def test_a_page_size_outside_one_to_a_hundred_is_a_422(board_world: BoardWorld, tail: str, limit: int):
    # When a page size outside the bounds is asked for.
    response = await board_world.call("GET", at(board_world, f"{tail}?limit={limit}"))

    # Then the query is refused.
    assert response.status_code == 422


async def test_a_cursor_continues_only_the_view_that_made_it(board_world: BoardWorld):
    # Given five people on Roadmap and five who could join, and a cursor from each view.
    board_world.crowd(5)
    for number in range(5):
        _ = board_world.stranger(f"Cand {number}")
    members = (await board_world.call("GET", at(board_world, "members?limit=2"))).json()["next_cursor"]
    candidates = (await board_world.call("GET", at(board_world, "member-candidates?q=cand&limit=2"))).json()[
        "next_cursor"
    ]
    assert members is not None
    assert candidates is not None
    ops = board_world.world.ops

    # When each is replayed somewhere else: on another board, on another route, under another search or switch.
    replays = [
        at(board_world, f"members?cursor={members}", ops),
        at(board_world, f"member-candidates?cursor={members}"),
        at(board_world, f"members?cursor={candidates}"),
        at(board_world, f"member-candidates?q=cand&cursor={candidates}", ops),
        at(board_world, f"member-candidates?q=can&cursor={candidates}"),
        at(board_world, f"member-candidates?q=cand&include_members=true&cursor={candidates}"),
        at(board_world, "members?cursor=not-a-cursor"),
    ]
    refused = [await board_world.call("GET", path) for path in replays]

    # Then every replay is a 400, and each cursor still continues its own view.
    assert [(r.status_code, r.json()["detail"]) for r in refused] == [(400, "Invalid page cursor")] * len(replays)
    own = [
        await board_world.call("GET", at(board_world, f"members?limit=2&cursor={members}")),
        await board_world.call("GET", at(board_world, f"member-candidates?q=cand&limit=2&cursor={candidates}")),
    ]
    assert [response.status_code for response in own] == [200, 200]


@pytest.mark.parametrize(
    ("who", "tail", "expected"),
    [
        ("plain", "members", 404),
        ("foreign_oa", "members", 404),
        ("plain", "member-candidates", 404),
        ("bm", "member-candidates", 403),
        ("pa", "members", 403),
    ],
)
async def test_the_board_is_authorized_before_a_cursor_is_read(
    board_world: BoardWorld, who: str, tail: str, expected: int
):
    # Given someone who may not use the view.
    board_world.act_as(who)

    # When they send a cursor that does not decode.
    response = await board_world.call("GET", at(board_world, f"{tail}?cursor=not-a-cursor"))

    # Then they get the refusal of the view, not the cursor's 400.
    assert response.status_code == expected


async def test_candidates_are_the_eligible_people_who_are_not_yet_on_the_board(board_world: BoardWorld):
    # Given a board admin asking who could join Roadmap.
    board_world.act_as("ba")

    # When they list the candidates.
    response = await board_world.call("GET", at(board_world, "member-candidates"))

    # Then only active ordinary people of Acme who are not on the board are listed, with the exact fields.
    body = response.json()
    assert response.status_code == 200
    assert [(item["display_name"], item["board_role"]) for item in body["items"]] == [
        ("Dee Plain", None),
        ("Hal Agent", None),
    ]
    assert all(set(item) == CANDIDATE_KEYS for item in body["items"])
    assert body["next_cursor"] is None


async def test_include_members_lists_the_people_already_on_the_board_with_their_board_role(board_world: BoardWorld):
    # When the org admin asks for the candidates with the members included.
    body = (await board_world.call("GET", at(board_world, "member-candidates?include_members=true"))).json()

    # Then the people on the board are listed beside the rest, each with the role they hold there.
    assert [(item["display_name"], item["board_role"]) for item in body["items"]] == [
        ("Bea Board", "admin"),
        ("Cy Member", "member"),
        ("Dee Plain", None),
        ("Hal Agent", None),
    ]


@pytest.mark.parametrize(
    ("q", "names"),
    [
        ("hal", ["Hal Agent"]),
        ("  HAL  ", ["Hal Agent"]),
        ("plain@example", ["Dee Plain"]),
        ("", ["Dee Plain", "Hal Agent"]),
        ("nobody", []),
    ],
)
async def test_the_search_matches_a_name_or_an_email_ignoring_case_and_surrounding_spaces(
    board_world: BoardWorld, q: str, names: list[str]
):
    # When the candidates are searched.
    response = await board_world.call("GET", at(board_world, "member-candidates?" + urlencode({"q": q})))

    # Then the people whose name or email contains the text are listed.
    assert [item["display_name"] for item in response.json()["items"]] == names


async def test_adding_a_person_makes_them_a_member_bumps_the_version_audits_it_and_answers_201_with_the_item(
    board_world: BoardWorld,
):
    # Given a person of Acme who is on no board.
    plain = board_world.id("plain")
    version = board_world.version()

    # When the org admin adds them.
    response = await board_world.call("POST", at(board_world, "members"), {"user_id": str(plain)})

    # Then they are a member, the item says so, the version moved once and one event names who added whom.
    body = response.json()
    assert response.status_code == 201
    assert set(body) == PERSON_KEYS
    assert (body["user_id"], body["role"], body["is_active"]) == (str(plain), "member", True)
    assert board_world.roles()[plain] is BoardRole.MEMBER
    assert board_world.version() == version + 1
    [row] = board_world.audited()
    assert (row["action"], row["target_type"], row["target_id"], row["tenant_id"], row["actor_id"]) == (
        "board.member_add",
        "board",
        board_world.roadmap,
        board_world.world.acme_id,
        board_world.id("oa"),
    )
    assert row["changes"] == {
        "user_id": {"before": None, "after": str(plain)},
        "role": {"before": None, "after": "member"},
    }


async def test_a_board_admin_adds_a_person_as_a_plain_member_and_never_as_an_admin(board_world: BoardWorld):
    # Given a board admin.
    board_world.act_as("ba")
    plain = board_world.id("plain")
    before = board_world.snapshot()

    # When they try to add a person as an admin.
    refused = await board_world.call("POST", at(board_world, "members"), {"user_id": str(plain), "role": "admin"})

    # Then the body is refused and nothing moved.
    assert refused.status_code == 422
    assert board_world.snapshot() == before

    # And a plain add makes the person a member.
    added = await board_world.call("POST", at(board_world, "members"), {"user_id": str(plain)})
    assert (added.status_code, added.json()["role"]) == (201, "member")
    assert board_world.roles()[plain] is BoardRole.MEMBER


async def test_adding_a_person_who_is_already_on_the_board_answers_200_and_changes_nothing(board_world: BoardWorld):
    # Given a person added once, and the board as it then stands.
    plain = board_world.id("plain")
    first = await board_world.call("POST", at(board_world, "members"), {"user_id": str(plain)})
    before = (board_world.snapshot(), len(board_world.audited()))

    # When the same person, then a board admin, are added again.
    again = await board_world.call("POST", at(board_world, "members"), {"user_id": str(plain)})
    admin = await board_world.call("POST", at(board_world, "members"), {"user_id": str(board_world.id("ba"))})

    # Then both answer 200 with the role they hold, and nothing was written, bumped or audited.
    assert first.status_code == 201
    assert [(r.status_code, r.json()["role"]) for r in (again, admin)] == [(200, "member"), (200, "admin")]
    assert (board_world.snapshot(), len(board_world.audited())) == before


@pytest.mark.parametrize("who", INELIGIBLE)
async def test_a_person_the_organization_cannot_take_is_a_typed_422_when_added_and_nothing_is_written(
    board_world: BoardWorld, who: str
):
    # Given a person who is inactive, a platform admin, an org admin, of another organization, or unknown.
    target = target_of(board_world, who)
    before = board_world.snapshot()

    # When the org admin adds them.
    response = await board_world.call("POST", at(board_world, "members"), {"user_id": str(target)})

    # Then the refusal names the person and nothing moved.
    detail = response.json()["detail"]
    assert (response.status_code, detail["code"], detail["user_id"]) == (422, "invalid_board_user", str(target))
    assert board_world.snapshot() == before
    board_world.world.audit.assert_not_awaited()


@pytest.mark.parametrize("who", INELIGIBLE)
async def test_a_person_the_organization_cannot_take_refuses_the_whole_admin_set(board_world: BoardWorld, who: str):
    # Given an eligible person listed beside someone ineligible.
    target = target_of(board_world, who)
    before = board_world.snapshot()
    body = {"user_ids": [str(board_world.id("plain")), str(target)]}

    # When the org admin sets the admins.
    response = await board_world.call("PUT", at(board_world, "admins"), body)

    # Then the whole request is refused: the eligible person was not made an admin either.
    detail = response.json()["detail"]
    assert (response.status_code, detail["code"], detail["user_id"]) == (422, "invalid_board_user", str(target))
    assert board_world.snapshot() == before
    board_world.world.audit.assert_not_awaited()


async def test_the_201st_person_is_a_409_with_the_limit_and_a_person_already_on_the_board_still_answers_200(
    board_world: BoardWorld,
):
    # Given 200 people on Roadmap, admins and members together.
    board_world.crowd(MAX_MEMBERS_PER_BOARD - 2)
    assert len(board_world.roles()) == MAX_MEMBERS_PER_BOARD
    before = board_world.snapshot()

    # When a new person is added, and then one who is already on it.
    refused = await board_world.call("POST", at(board_world, "members"), {"user_id": str(board_world.id("plain"))})
    repeated = await board_world.call("POST", at(board_world, "members"), {"user_id": str(board_world.id("bm"))})

    # Then the new one is a 409 naming the limit, the repeat is a 200, and nothing moved.
    detail = refused.json()["detail"]
    assert (refused.status_code, detail["code"], detail["limit"]) == (409, "board_member_limit_reached", 200)
    assert repeated.status_code == 200
    assert board_world.snapshot() == before


async def test_an_admin_set_that_would_put_a_201st_person_on_the_board_is_a_409_but_one_of_members_is_not(
    board_world: BoardWorld,
):
    # Given 200 people on Roadmap.
    board_world.crowd(MAX_MEMBERS_PER_BOARD - 2)
    before = board_world.snapshot()

    # When the admin set lists a person who is not on it, and then one who is.
    refused = await board_world.call("PUT", at(board_world, "admins"), {"user_ids": [str(board_world.id("plain"))]})
    allowed = await board_world.call("PUT", at(board_world, "admins"), {"user_ids": [str(board_world.id("bm"))]})

    # Then the first is the typed 409 and changed nothing, and the second is made.
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "board_member_limit_reached")
    assert allowed.status_code == 200
    assert board_world.snapshot() != before
    assert board_world.roles()[board_world.id("bm")] is BoardRole.ADMIN
    assert board_world.id("plain") not in board_world.roles()


async def test_the_admin_set_replaces_the_admins_adds_new_people_first_and_keeps_a_demoted_admin_on_the_board(
    board_world: BoardWorld,
):
    # Given Roadmap with ba as its admin and bm as a member, and plain on no board.
    ba, bm, plain = (board_world.id(who) for who in ("ba", "bm", "plain"))
    version = board_world.version()

    # When the org admin sets the admins to bm and plain, with bm listed twice.
    response = await board_world.call("PUT", at(board_world, "admins"), {"user_ids": [str(bm), str(plain), str(bm)]})

    # Then the answer lists the new admins, ba is a member still on the board, and plain was added.
    body = response.json()
    assert response.status_code == 200
    assert [(item["display_name"], item["role"]) for item in body["items"]] == [
        ("Cy Member", "admin"),
        ("Dee Plain", "admin"),
    ]
    assert all(set(item) == PERSON_KEYS for item in body["items"])
    assert board_world.roles() == {ba: BoardRole.MEMBER, bm: BoardRole.ADMIN, plain: BoardRole.ADMIN}

    # And the version moved once and one event names the admins before and after.
    assert board_world.version() == version + 1
    [row] = board_world.audited()
    assert (row["action"], row["target_type"], row["target_id"], row["tenant_id"]) == (
        "board.admin_set",
        "board",
        board_world.roadmap,
        board_world.world.acme_id,
    )
    assert row["changes"] == {"admins": {"before": [str(ba)], "after": sorted([str(bm), str(plain)])}}


async def test_an_empty_admin_set_demotes_every_admin_and_keeps_them_on_the_board(board_world: BoardWorld):
    # When the org admin sets no admins.
    response = await board_world.call("PUT", at(board_world, "admins"), {"user_ids": []})

    # Then nobody administers the board, and the person who did is still a member of it.
    assert (response.status_code, response.json()) == (200, {"items": []})
    assert board_world.roles()[board_world.id("ba")] is BoardRole.MEMBER


async def test_setting_the_admins_that_already_stand_changes_nothing(board_world: BoardWorld):
    # Given the admin set as it stands.
    before = board_world.snapshot()

    # When the org admin sets the same admins.
    response = await board_world.call("PUT", at(board_world, "admins"), {"user_ids": [str(board_world.id("ba"))]})

    # Then the answer lists them, and nothing was written, bumped or audited.
    assert [(item["display_name"], item["role"]) for item in response.json()["items"]] == [("Bea Board", "admin")]
    assert board_world.snapshot() == before
    board_world.world.audit.assert_not_awaited()


@pytest.mark.parametrize("listed", [[], ["bm"], ["ba"], ["plain"]], ids=["none", "member", "admin", "stranger"])
async def test_a_board_admin_cannot_set_the_admins_not_even_to_the_set_that_stands(
    board_world: BoardWorld, listed: list[str]
):
    # Given a board admin.
    board_world.act_as("ba")
    before = board_world.snapshot()

    # When they set the admins.
    body = {"user_ids": [str(board_world.id(who)) for who in listed]}
    response = await board_world.call("PUT", at(board_world, "admins"), body)

    # Then it is a 403 and nothing moved, so a board admin can neither demote nor promote anyone.
    assert (response.status_code, response.json()["detail"]) == (403, "Organization administrator required")
    assert board_world.snapshot() == before
    board_world.world.audit.assert_not_awaited()


async def test_a_board_admin_cannot_remove_an_admin_row_not_even_their_own_but_an_org_admin_can(
    board_world: BoardWorld,
):
    # Given a second board admin beside ba.
    put_on_board(board_world, "plain", BoardRole.ADMIN)
    plain, ba = board_world.id("plain"), board_world.id("ba")
    board_world.act_as("ba")
    before = board_world.snapshot()

    # When ba removes the other admin and then themself.
    refused = [await board_world.call("DELETE", at(board_world, f"members/{who}")) for who in (plain, ba)]

    # Then both are the typed 403 and nothing moved.
    assert [(r.status_code, r.json()["detail"]["code"]) for r in refused] == [(403, "board_admin_protected")] * 2
    assert board_world.snapshot() == before

    # And an org admin removes either.
    board_world.act_as("oa")
    removed = [await board_world.call("DELETE", at(board_world, f"members/{who}")) for who in (plain, ba)]
    assert [response.status_code for response in removed] == [204, 204]
    assert plain not in board_world.roles()
    assert ba not in board_world.roles()


async def test_removing_a_member_clears_their_assignments_on_this_board_only_bumps_the_version_and_is_audited(
    board_world: BoardWorld,
):
    # Given bm assigned to a ticket of Roadmap and to one of Ops.
    bm, ba = board_world.id("bm"), board_world.id("ba")
    ops = board_world.world.ops
    elsewhere = board_world.add_ticket(board_world.add_column("Ops column", "a0", ops), "a0", assignee=bm)
    version, ops_version = board_world.version(), board_world.version(ops)
    tickets = board_world.store.tickets

    # When bm is removed from Roadmap.
    response = await board_world.call("DELETE", at(board_world, f"members/{bm}"))

    # Then the Roadmap ticket is unassigned, the other assignments stay, and the version moved once.
    assert (response.status_code, response.content) == (204, b"")
    assert bm not in board_world.roles()
    assert tickets[board_world.tickets["first"]].assignee_id is None
    assert tickets[board_world.tickets["second"]].assignee_id == ba
    assert tickets[elsewhere].assignee_id == bm
    assert (board_world.version(), board_world.version(ops)) == (version + 1, ops_version)

    # And one event names who was removed and the role they held.
    [row] = board_world.audited()
    assert (row["action"], row["target_id"], row["actor_id"]) == (
        "board.member_remove",
        board_world.roadmap,
        board_world.id("oa"),
    )
    assert row["changes"] == {
        "user_id": {"before": str(bm), "after": None},
        "role": {"before": "member", "after": None},
    }


async def test_removing_someone_who_is_not_on_the_board_is_a_404_and_changes_nothing(board_world: BoardWorld):
    # When the org admin removes a person on no board, and a person who does not exist.
    before = board_world.snapshot()
    responses = [
        await board_world.call("DELETE", at(board_world, f"members/{who}"))
        for who in (board_world.id("plain"), uuid4())
    ]

    # Then both are a 404 and nothing moved.
    assert [(r.status_code, r.json()["detail"]) for r in responses] == [(404, "Board member not found")] * 2
    assert board_world.snapshot() == before
    board_world.world.audit.assert_not_awaited()


# What a board admin gets once the database says otherwise: a 403 while they still reach the board, else a 404.
SETTLED_AGAIN: Final = {"demoted": 403, "removed": 404, "deactivated": 404, "password": 403}


@pytest.mark.parametrize("name", ["add_member", "remove_member"])
@pytest.mark.parametrize(("how", "expected"), SETTLED_AGAIN.items(), ids=SETTLED_AGAIN.keys())
async def test_a_board_admins_write_is_settled_again_under_the_lock(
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
    board_world.world.audit.assert_not_awaited()


@pytest.mark.parametrize("how", ["demoted", "deactivated", "removed", "password"])
async def test_the_admin_set_is_settled_again_on_a_fresh_read_of_the_org_admin(board_world: BoardWorld, how: str):
    # Given an org admin the request knows, whom the database no longer lets write.
    oa = board_world.world.people["oa"]
    fresh = {
        "demoted": replace(oa, role=UserRole.MEMBER),
        "deactivated": replace(oa, is_active=False),
        "removed": None,
        "password": replace(oa, identity=IdentityRecord(id=uuid4(), must_change_password=True)),
    }
    board_world.world.records.fresh[oa.id] = fresh[how]
    before = board_world.snapshot()

    # When they set the admins.
    response = await board_world.call("PUT", at(board_world, "admins"), {"user_ids": []})

    # Then it is a 403 and nothing was stored or audited.
    assert response.status_code == 403
    assert board_world.snapshot() == before
    board_world.world.audit.assert_not_awaited()


async def test_adding_a_person_locks_the_organization_and_the_writer_and_then_share_locks_the_person(
    board_world: BoardWorld,
):
    # Given the org admin adding a person.
    plain, oa, acme = board_world.id("plain"), board_world.id("oa"), board_world.world.acme_id

    # When they add them.
    response = await board_world.call("POST", at(board_world, "members"), {"user_id": str(plain)})

    # Then the organization and the writer were locked exclusively, and the person with a shared lock.
    assert response.status_code == 201
    assert [call.args[1:] for call in board_world.tenant_lock.await_args_list] == [((acme,),)]
    assert [(call.args[1:], call.kwargs) for call in board_world.actor_lock.await_args_list] == [((oa, acme), {})]
    assert [(call.args[1:], call.kwargs) for call in board_world.attach_lock.await_args_list] == [
        ((plain, acme), {"shared": True})
    ]


async def test_the_admin_set_share_locks_every_listed_person_in_ascending_id_order(board_world: BoardWorld):
    # Given three people to make admins, listed in no particular order.
    listed = [board_world.id(who) for who in ("plain", "bm", "agent_admin")]

    # When the org admin sets them as the admins.
    response = await board_world.call("PUT", at(board_world, "admins"), {"user_ids": [str(user) for user in listed]})

    # Then each was share-locked once, in ascending id order.
    assert response.status_code == 200
    calls = board_world.attach_lock.await_args_list
    assert [call.args[1] for call in calls] == sorted(listed)
    assert all(call.kwargs == {"shared": True} for call in calls)


async def test_a_caller_who_is_refused_before_the_lock_takes_no_lock(board_world: BoardWorld):
    # Given a plain board member, who may not add anyone.
    board_world.act_as("bm")

    # When they try.
    response = await board_world.send(board_world.route("add_member"))

    # Then it is a 403 and neither the organization, the writer nor the person was locked.
    assert response.status_code == 403
    for lock in (board_world.tenant_lock, board_world.actor_lock, board_world.attach_lock):
        lock.assert_not_awaited()


@pytest.mark.parametrize(
    ("method", "tail", "body"),
    [
        ("PUT", "admins", {}),
        ("PUT", "admins", {"user_ids": "plain"}),
        ("PUT", "admins", {"user_ids": ["not-a-uuid"]}),
        ("PUT", "admins", {"user_ids": [], "role": "admin"}),
        ("POST", "members", {}),
        ("POST", "members", {"user_id": "not-a-uuid"}),
        ("POST", "members", {"user_id": str(uuid4()), "role": "admin"}),
        ("DELETE", "members/not-a-uuid", None),
    ],
    ids=["no-list", "text-list", "bad-id", "extra-admins", "no-user", "bad-user", "extra-add", "bad-path"],
)
async def test_a_request_the_schema_refuses_is_a_422_that_stores_nothing(
    board_world: BoardWorld, method: str, tail: str, body: dict[str, object] | None
):
    # Given the board as it is.
    before = board_world.snapshot()

    # When the org admin sends a request the schema refuses.
    response = await board_world.call(method, at(board_world, tail), body)

    # Then it is a 422 and nothing moved.
    assert response.status_code == 422
    assert board_world.snapshot() == before


async def test_an_admin_set_of_more_people_than_a_board_may_hold_is_a_422(board_world: BoardWorld):
    # When the admin set lists one person more than a board may hold.
    body = {"user_ids": [str(uuid4()) for _ in range(MAX_MEMBERS_PER_BOARD + 1)]}
    response = await board_world.call("PUT", at(board_world, "admins"), body)

    # Then the body is refused before anyone is looked up.
    assert response.status_code == 422
