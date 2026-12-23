"""Board routes over in-memory rows: the permission matrix, the switch, the per-tier limit and the platform admin's toggle."""

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Final
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.api import boards as board_routes
from app.core.domain.users import UserRole
from app.dao.tenant_dao import tenant_dao
from app.records.identity import IdentityRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.user import UserRecord
from board_api_fixtures import (
    CELLS,
    CREATE,
    DELETE,
    RENAME,
    ROUTES,
    STATUS,
    VIEW,
    WRITES,
    Route,
    World,
    create_as,
    toggle_path,
    world,
)

__all__ = ["world"]


@pytest.mark.parametrize(("who", "route", "expected"), CELLS, ids=[f"{who}-{route.name}" for who, route, _ in CELLS])
async def test_each_matrix_cell_answers_what_the_permission_matrix_says(
    world: World, who: str, route: Route, expected: int
):
    # Given a person of one kind and Acme's Roadmap, with every board route open.
    world.act_as(who)

    # When they ask the route.
    response = await world.send(route)

    # Then the answer is the one the matrix gives them.
    assert response.status_code == expected


@pytest.mark.parametrize("who", ["pa", "pa_identity"])
@pytest.mark.parametrize("route", ROUTES, ids=[route.name for route in ROUTES])
async def test_a_platform_admin_is_refused_with_the_typed_403_on_every_board_route_and_nothing_is_written(
    world: World, who: str, route: Route
):
    # Given a platform admin, by role or by identity alone.
    world.act_as(who)
    before = world.snapshot()

    # When they ask any board route.
    response = await world.send(route)

    # Then the refusal is typed, and no board, switch or audit row moved.
    assert (response.status_code, response.json()["detail"]["code"]) == (403, "platform_admin_no_content")
    assert world.snapshot() == before
    world.audit.assert_not_awaited()
    world.toggle.assert_not_awaited()


async def test_a_person_without_an_organization_gets_404_on_every_board_route(world: World):
    # Given a member who belongs to no organization.
    world.act_as("loner")

    # Then every board route says the organization is not found, the status read included.
    for route in ROUTES:
        response = await world.send(route)
        assert (response.status_code, response.json()["detail"]) == (404, "Organization not found")


async def test_the_status_read_lists_the_boards_each_person_reaches_with_the_role_they_hold(world: World):
    # Given the people of Acme, whose boards are Roadmap and Ops.
    expected = {
        "oa": [("Ops", "org_admin"), ("Roadmap", "org_admin")],
        "ba": [("Roadmap", "board_admin")],
        "bm": [("Roadmap", "board_member")],
        "plain": [],
    }

    for who, items in expected.items():
        # When each asks for the status read.
        world.act_as(who)
        body = (await world.send(STATUS)).json()

        # Then they see the boards they reach, their role on each, and the organization's numbers.
        assert [(item["name"], item["role"]) for item in body["items"]] == items
        assert (body["enabled"], body["limit"], body["used"]) == (True, 5, 2)
        assert all(set(item) == {"id", "name", "key", "version", "created_at", "role"} for item in body["items"])


async def test_an_org_admin_creates_a_board_in_their_organization_under_the_trimmed_name(world: World):
    # When the org admin creates a board with spaces round its name.
    response = await world.send(create_as("  Launch  "))

    # Then the board is stored under the trimmed name for Acme, made by them, and the status read counts it.
    body = response.json()
    stored = world.records.boards[UUID(body["id"])]
    assert response.status_code == 201
    assert (body["name"], body["version"], body["role"]) == ("Launch", 1, "org_admin")
    assert (stored.tenant_id, stored.created_by, stored.name) == (world.acme_id, world.actor.id, "Launch")
    assert (await world.send(STATUS)).json()["used"] == 3


async def test_a_board_gets_a_key_from_its_name_and_keeps_it_through_a_rename(world: World):
    # Given Acme, whose Roadmap has the key ROAD, and Other, which has no board named like it.
    assert {board.key for board in world.records.boards.values()} == {"ROAD", "OPS", "ELSE"}

    # When Acme gets a board whose name starts alike and renames it, and Other gets one called Road trip too.
    created = (await world.send(create_as("Road trip"))).json()
    renamed = (await world.send(RENAME._replace(body={"name": "Launch"}), UUID(created["id"]))).json()
    world.act_as("foreign_oa")
    elsewhere = (await world.send(create_as("Road trip"))).json()

    # Then the key is free of the one Acme uses, stays with the board, and is Other's own to give.
    assert (created["key"], renamed["name"], renamed["key"], elsewhere["key"]) == ("ROAD2", "Launch", "ROAD2", "ROAD")


async def test_a_name_of_exactly_one_hundred_characters_is_accepted(world: World):
    # When a board is created under a name of the longest length.
    response = await world.send(create_as("x" * 100))

    # Then it is stored whole.
    assert response.status_code == 201
    assert response.json()["name"] == "x" * 100


BAD_BODIES: Final = {
    "blank": {"name": ""},
    "only spaces": {"name": "   \t "},
    "too long": {"name": "x" * 101},
    "missing": {},
    "not text": {"name": 7},
    "another field": {"name": "Launch", "color": "red"},
}


@pytest.mark.parametrize("body", BAD_BODIES.values(), ids=BAD_BODIES.keys())
@pytest.mark.parametrize("route", [CREATE, RENAME], ids=[CREATE.name, RENAME.name])
async def test_a_name_that_is_blank_too_long_or_sent_with_other_fields_is_a_422_that_stores_nothing(
    world: World, route: Route, body: Mapping[str, object]
):
    # Given an org admin and the boards as they are.
    before = world.snapshot()

    # When they send a body the schema refuses.
    response = await world.send(route._replace(body=body))

    # Then it is a 422 and nothing was written.
    assert response.status_code == 422
    assert world.snapshot() == before
    world.audit.assert_not_awaited()


async def test_a_name_another_board_of_the_organization_holds_is_a_409_whatever_its_case(world: World):
    # When the org admin creates a board named like Roadmap in other case, then renames Roadmap to Ops in capitals.
    created = await world.send(create_as("rOADMAP"))
    renamed = await world.send(RENAME._replace(body={"name": "OPS"}))

    # Then both are refused with the typed 409 and no board changed.
    assert [(r.status_code, r.json()["detail"]["code"]) for r in (created, renamed)] == [(409, "board_name_taken")] * 2
    assert {name for _, name, _ in world.snapshot().values()} == {"Roadmap", "Ops", "Elsewhere"}

    # But a board may change the case of its own name, and another organization may use the same name.
    own = await world.send(RENAME._replace(body={"name": "ROADMAP"}))
    world.act_as("foreign_oa")
    elsewhere = await world.send(create_as("roadmap"))
    assert (own.status_code, own.json()["name"], elsewhere.status_code) == (200, "ROADMAP", 201)


async def test_a_rename_gives_the_board_its_new_name_and_moves_its_version_one_step(world: World):
    # When the org admin renames Roadmap.
    response = await world.send(RENAME)

    # Then the answer and the stored board carry the new name at the next version.
    body = response.json()
    assert (response.status_code, body["id"], body["name"], body["version"], body["role"]) == (
        200,
        str(world.roadmap),
        "Renamed",
        2,
        "org_admin",
    )
    assert world.records.boards[world.roadmap].name == "Renamed"


async def test_deleting_a_board_removes_it_with_its_member_rows_and_frees_its_slot(world: World):
    # When the org admin deletes Roadmap.
    response = await world.send(DELETE)

    # Then the answer is an empty 204, the board and its rows are gone, and it no longer counts.
    assert (response.status_code, response.content) == (204, b"")
    assert world.roadmap not in world.records.boards
    assert not [key for key in world.records.members if key[0] == world.roadmap]
    assert (await world.send(VIEW)).status_code == 404
    assert world.used() == 1


@pytest.mark.parametrize("route", [VIEW, RENAME, DELETE], ids=[VIEW.name, RENAME.name, DELETE.name])
async def test_a_board_of_another_organization_is_a_404_even_for_an_org_admin(world: World, route: Route):
    # Given the org admin of Acme and Elsewhere, a board of Other.
    before = world.snapshot()

    # When they ask for it by id.
    response = await world.send(route, board=world.elsewhere)

    # Then it is a 404 and the board is untouched.
    assert response.status_code == 404
    assert world.snapshot() == before


@pytest.mark.parametrize("who", ["oa", "ba", "plain"])
@pytest.mark.parametrize("route", [CREATE, VIEW, RENAME, DELETE], ids=[r.name for r in (CREATE, VIEW, RENAME, DELETE)])
async def test_every_route_but_the_status_read_answers_boards_disabled_while_the_switch_is_off(
    world: World, who: str, route: Route
):
    # Given an organization whose switch is off, and a person of any kind in it.
    world.set_boards(False)
    world.act_as(who)
    before = world.snapshot()

    # When they ask a board route.
    response = await world.send(route)

    # Then the refusal is the typed 403 before any board is looked up, and nothing was written.
    assert (response.status_code, response.json()["detail"]["code"]) == (403, "boards_disabled")
    assert world.snapshot() == before
    world.audit.assert_not_awaited()


async def test_the_platform_admin_and_organization_checks_come_before_the_switch(world: World):
    # Given an organization whose switch is off.
    world.set_boards(False)

    for who, expected in (("pa", "platform_admin_no_content"), ("loner", "Organization not found")):
        # When a platform admin, then a person without an organization, ask any board route.
        world.act_as(who)
        responses = [await world.send(route) for route in ROUTES]

        # Then the answer is theirs, not the switch's.
        refusals = [response.json()["detail"] for response in responses]
        assert [r["code"] if isinstance(r, dict) else r for r in refusals] == [expected] * len(ROUTES)


async def test_the_status_read_works_while_the_switch_is_off_and_still_counts_the_boards(world: World):
    # Given an organization whose switch is off, with its two boards.
    world.set_boards(False)

    # When its org admin asks for the status read.
    response = await world.send(STATUS)

    # Then it says the switch is off and still counts the boards that are kept.
    body = response.json()
    assert response.status_code == 200
    assert (body["enabled"], body["limit"], body["used"], len(body["items"])) == (False, 5, 2, 2)


@pytest.mark.parametrize("how", ["demoted", "deactivated", "removed"])
@pytest.mark.parametrize("route", WRITES, ids=[route.name for route in WRITES])
async def test_a_write_is_settled_again_on_a_fresh_read_of_the_org_admin(world: World, how: str, route: Route):
    # Given an org admin the request still knows as one, whom the database no longer lets write.
    oa = world.people["oa"]
    refusals: dict[str, Callable[[UserRecord], UserRecord | None]] = {
        "demoted": lambda user: replace(user, role=UserRole.MEMBER),
        "deactivated": lambda user: replace(user, is_active=False),
        "removed": lambda _user: None,
    }
    world.records.fresh[oa.id] = refusals[how](oa)
    before = world.snapshot()

    # When they write.
    response = await world.send(route)

    # Then the write is a 403 and nothing was stored or audited.
    assert response.status_code == 403
    assert world.snapshot() == before
    world.audit.assert_not_awaited()


@pytest.mark.parametrize("route", WRITES, ids=[route.name for route in WRITES])
async def test_a_write_by_an_org_admin_who_must_change_their_password_is_refused_with_the_typed_403(
    world: World, route: Route
):
    # Given an org admin whom the database says still has to change their password.
    oa = world.people["oa"]
    world.records.fresh[oa.id] = replace(oa, identity=IdentityRecord(id=uuid4(), must_change_password=True))
    before = world.snapshot()

    # When they write.
    response = await world.send(route)

    # Then the refusal says a password change is required and nothing was stored.
    assert response.status_code == 403
    assert response.json()["detail"]["must_change_password"] is True
    assert world.snapshot() == before


@pytest.mark.parametrize("later", ["switched off", "gone"])
@pytest.mark.parametrize("route", WRITES, ids=[route.name for route in WRITES])
async def test_a_write_is_refused_when_the_organization_changes_between_the_first_check_and_the_lock(
    world: World, monkeypatch: pytest.MonkeyPatch, later: str, route: Route
):
    # Given an organization that is on when the route first reads it and off, or gone, when the write reads it again.
    acme = world.acme
    after = replace(acme, boards_enabled=False) if later == "switched off" else None
    monkeypatch.setattr(tenant_dao, "get", AsyncMock(side_effect=[acme, after]))
    before = world.snapshot()

    # When the org admin writes.
    response = await world.send(route)

    # Then the second read refuses it and nothing was stored.
    expected = (403, "boards_disabled") if later == "switched off" else (404, "Organization not found")
    detail = response.json()["detail"]
    assert (response.status_code, detail["code"] if isinstance(detail, dict) else detail) == expected
    assert world.snapshot() == before


@pytest.mark.parametrize(
    ("tier", "limit"),
    [(OrganizationPlanId.PRO, 2), (OrganizationPlanId.MAX, 3), (OrganizationPlanId.ULTRA, 5)],
    ids=["pro", "max", "ultra"],
)
async def test_the_board_after_a_tiers_limit_is_a_409_naming_the_limit_and_the_boards_used(
    world: World, tier: OrganizationPlanId, limit: int
):
    # Given Acme on the tier, holding the two boards it starts with.
    world.set_tier(tier)

    # When its org admin creates boards up to the limit, then one more.
    created = [await world.send(create_as(f"Board {number}")) for number in range(world.used(), limit)]
    refused = await world.send(create_as("One too many"))

    # Then every board up to the limit was made, and the next is a 409 with the limit and the number held.
    detail = refused.json()["detail"]
    assert {response.status_code for response in created} <= {201}
    assert (refused.status_code, detail["code"], detail["limit"], detail["used"]) == (
        409,
        "board_limit_reached",
        limit,
        limit,
    )
    assert world.used() == limit


async def test_a_system_organization_gets_the_literal_limit_of_its_tier(world: World):
    # Given a system organization on Pro, holding two boards.
    world.set_tier(OrganizationPlanId.PRO, system=True)

    # When its org admin creates a third.
    response = await world.send(CREATE)

    # Then it is refused like any other organization on Pro.
    detail = response.json()["detail"]
    assert (response.status_code, detail["limit"], detail["used"]) == (409, 2, 2)


async def test_deleting_a_board_at_the_limit_frees_exactly_one_slot(world: World):
    # Given Acme on Pro with both slots taken.
    world.set_tier(OrganizationPlanId.PRO)
    assert (await world.send(CREATE)).status_code == 409

    # When one board is deleted, a new one fits, and the next does not.
    deleted = await world.send(DELETE, board=world.ops)
    fits = await world.send(CREATE)
    full = await world.send(create_as("Another"))

    # Then the slot came back once.
    assert (deleted.status_code, fits.status_code, full.status_code) == (204, 201, 409)


async def test_a_downgrade_keeps_every_board_usable_and_only_refuses_new_ones(world: World):
    # Given Acme on Ultra with four boards, then downgraded to Pro.
    third, fourth = await world.send(create_as("Third")), await world.send(create_as("Fourth"))
    world.set_tier(OrganizationPlanId.PRO)
    ids = [UUID(response.json()["id"]) for response in (third, fourth)] + [world.roadmap, world.ops]

    # When its org admin reads the status, uses every board, and asks for a new one.
    status = (await world.send(STATUS)).json()
    opened = [await world.send(VIEW, board=board) for board in ids]
    renamed = [
        await world.send(RENAME._replace(body={"name": f"Kept {n}"}), board=board) for n, board in enumerate(ids)
    ]
    refused = await world.send(CREATE)

    # Then all four count against the limit of two and work, and only the new one is refused.
    assert (status["limit"], status["used"], len(status["items"])) == (2, 4, 4)
    assert {response.status_code for response in opened + renamed} == {200}
    assert (refused.status_code, refused.json()["detail"]["limit"], refused.json()["detail"]["used"]) == (409, 2, 4)

    # And deleting down to one board makes room again.
    for board in ids[:3]:
        assert (await world.send(DELETE, board=board)).status_code == 204
    assert (await world.send(CREATE)).status_code == 201


async def test_boards_count_toward_the_limit_while_the_feature_is_off(world: World):
    # Given Acme on Pro with its two boards and the switch off.
    world.set_tier(OrganizationPlanId.PRO)
    world.set_boards(False)

    # When the status is read, then the switch is turned back on and a board is created.
    status = (await world.send(STATUS)).json()
    world.set_boards(True)
    refused = await world.send(CREATE)

    # Then the boards that were kept were counted, and fill the limit.
    assert (status["enabled"], status["limit"], status["used"]) == (False, 2, 2)
    assert refused.status_code == 409


@pytest.mark.parametrize("who", ["pa", "pa_identity"])
async def test_the_toggle_reads_and_flips_the_switch_of_any_company(world: World, who: str):
    # Given a platform admin, and Other, which has boards on.
    world.act_as(who)
    path = toggle_path(world.other_id)

    # When they read the switch, turn it off, read it again and turn it back on.
    answers = [
        await world.call("GET", path),
        await world.call("PUT", path, {"enabled": False}),
        await world.call("GET", path),
        await world.call("PUT", path, {"enabled": True}),
    ]

    # Then each answer is the switch as it stood, only Other was written, twice, and Acme kept its own.
    assert [(answer.status_code, answer.json()) for answer in answers] == [
        (200, {"enabled": True}),
        (200, {"enabled": False}),
        (200, {"enabled": False}),
        (200, {"enabled": True}),
    ]
    assert [(call.args[0].id, call.args[1]) for call in world.toggle.await_args_list] == [
        (world.other_id, False),
        (world.other_id, True),
    ]
    assert world.acme.boards_enabled is True


@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_the_toggle_of_a_company_that_does_not_exist_is_a_404(world: World, method: str):
    # When a platform admin reads or sets the switch of an unknown company.
    world.act_as("pa")
    response = await world.call(method, toggle_path(uuid4()), {"enabled": True} if method == "PUT" else None)

    # Then it is a 404 and nothing was written.
    assert (response.status_code, response.json()["detail"]) == (404, "Company not found")
    world.toggle.assert_not_awaited()
    world.audit.assert_not_awaited()


@pytest.mark.parametrize("method", ["GET", "PUT"])
@pytest.mark.parametrize("who", ["oa", "ba", "bm", "plain", "foreign_oa"])
async def test_the_toggle_is_for_platform_admins_only(world: World, who: str, method: str):
    # Given someone who is not a platform admin, even the org admin of the company.
    world.act_as(who)

    # When they read or set the switch of Acme.
    response = await world.call(method, toggle_path(world.acme_id), {"enabled": False} if method == "PUT" else None)

    # Then it is a 403 and the switch stayed as it was.
    assert response.status_code == 403
    assert world.acme.boards_enabled is True
    world.toggle.assert_not_awaited()
    world.audit.assert_not_awaited()


@pytest.mark.parametrize(
    "body",
    [{}, {"enabled": None}, {"enabled": "maybe"}, {"enabled": True, "name": "Acme"}],
    ids=["missing", "null", "not a boolean", "another field"],
)
async def test_the_toggle_refuses_a_body_that_is_not_just_a_boolean(world: World, body: Mapping[str, object]):
    # When a platform admin sends a body that is not {"enabled": <boolean>}.
    world.act_as("pa")
    response = await world.call("PUT", toggle_path(world.acme_id), body)

    # Then it is a 422 and nothing was written.
    assert response.status_code == 422
    world.toggle.assert_not_awaited()


async def test_toggling_boards_off_keeps_every_board_and_refuses_every_route_but_the_status_read(world: World):
    # Given Acme with its boards, and a platform admin who turns boards off for it.
    before = world.snapshot()
    world.act_as("pa")
    off = await world.call("PUT", toggle_path(world.acme_id), {"enabled": False})

    # When its org admin uses the routes.
    world.act_as("oa")
    status = (await world.send(STATUS)).json()
    refused = [await world.send(route) for route in (CREATE, VIEW, RENAME, DELETE)]

    # Then no board was removed or touched, the status read still counts them, and the rest say boards are off.
    assert off.status_code == 200
    assert world.snapshot() == before
    assert (status["enabled"], status["used"]) == (False, 2)
    assert [(r.status_code, r.json()["detail"]["code"]) for r in refused] == [(403, "boards_disabled")] * 4

    # And turning it back on returns the very same boards.
    world.act_as("pa")
    assert (await world.call("PUT", toggle_path(world.acme_id), {"enabled": True})).status_code == 200
    world.act_as("oa")
    view = await world.send(VIEW)
    assert (view.status_code, view.json()["version"]) == (200, 1)
    assert world.snapshot() == before


@pytest.mark.parametrize("route", WRITES, ids=[route.name for route in WRITES])
async def test_a_write_commits_the_request_before_it_answers_and_a_refused_write_does_not(
    world: World, monkeypatch: pytest.MonkeyPatch, route: Route
):
    # Given a spy on the commit a request makes so that a client can open what it just wrote.
    commit = AsyncMock()
    monkeypatch.setattr(board_routes, "flush_request_transaction", commit)

    # When the org admin writes, then a board member makes the same write.
    done = await world.send(route)
    committed = commit.await_count
    world.act_as("bm")
    refused = await world.send(route)

    # Then the write committed once before it answered, and the refused one committed nothing.
    assert (done.status_code in {200, 201, 204}, committed) == (True, 1)
    assert (refused.status_code in {403, 404}, commit.await_count) == (True, 1)
