"""Board audit rows: what each write records, who is named as the actor, and that a refused write records nothing."""

from collections.abc import Mapping
from dataclasses import replace
from typing import Final
from uuid import UUID, uuid4

import pytest

from app.records.identity import IdentityRecord
from app.records.organization_plan import OrganizationPlanId
from board_api_fixtures import CREATE, DELETE, RENAME, STATUS, VIEW, Route, World, create_as, toggle_path, world

__all__ = ["world"]


async def test_creating_a_board_records_the_fresh_actor_the_trimmed_name_and_the_new_board(world: World):
    # Given the org admin the request knows, whom the database now knows under another email.
    oa = world.people["oa"]
    world.records.fresh[oa.id] = replace(oa, identity=IdentityRecord(id=uuid4(), email="fresh@example.test"))

    # When they create a board with spaces round its name.
    response = await world.send(create_as("  Launch  "))

    # Then exactly one event names the fresh actor and the new board, with the trimmed name as the only change.
    assert response.status_code == 201
    assert world.audited() == [
        {
            "actor_id": oa.id,
            "actor_role": "org_admin",
            "actor_email": "fresh@example.test",
            "action": "board.create",
            "target_type": "board",
            "target_id": UUID(response.json()["id"]),
            "tenant_id": world.acme_id,
            "changes": {"name": {"before": None, "after": "Launch"}},
            "details": {},
            "ip_address": None,
        }
    ]


@pytest.mark.parametrize(
    ("route", "action", "changes"),
    [
        (RENAME, "board.rename", {"name": {"before": "Roadmap", "after": "Renamed"}}),
        (DELETE, "board.delete", {"name": {"before": "Roadmap", "after": None}}),
    ],
    ids=["rename", "delete"],
)
async def test_renaming_and_deleting_a_board_record_the_name_it_had(
    world: World, route: Route, action: str, changes: Mapping[str, object]
):
    # When the org admin renames, then deletes, Roadmap.
    response = await world.send(route)

    # Then one event names the board and its organization, with the name before and after.
    assert response.status_code in {200, 204}
    [row] = world.audited()
    assert (row["action"], row["target_type"], row["target_id"], row["tenant_id"]) == (
        action,
        "board",
        world.roadmap,
        world.acme_id,
    )
    assert row["changes"] == changes


REFUSED: Final = {
    "a board admin renaming": ("ba", RENAME, 403),
    "a board member deleting": ("bm", DELETE, 403),
    "a member creating": ("plain", CREATE, 403),
    "a member renaming a board they cannot see": ("plain", RENAME, 404),
    "an org admin of another organization": ("foreign_oa", DELETE, 404),
    "a platform admin": ("pa", CREATE, 403),
    "a name another board holds": ("oa", create_as("roadmap"), 409),
    "a body the schema refuses": ("oa", create_as(""), 422),
}


@pytest.mark.parametrize(("who", "route", "status"), REFUSED.values(), ids=REFUSED.keys())
async def test_a_refused_write_records_nothing(world: World, who: str, route: Route, status: int):
    # Given a person whose write the routes refuse.
    world.act_as(who)

    # When they write.
    response = await world.send(route)

    # Then it is refused as expected and the audit trail got no row.
    assert response.status_code == status
    assert world.audited() == []


async def test_a_create_refused_at_the_limit_or_while_boards_are_off_records_nothing(world: World):
    # Given Acme on Pro with both slots taken.
    world.set_tier(OrganizationPlanId.PRO)

    # When its org admin creates a board, then boards are turned off and they try again.
    full = await world.send(CREATE)
    world.set_boards(False)
    off = await world.send(CREATE)

    # Then both are refused and the audit trail got no row.
    assert (full.status_code, off.status_code) == (409, 403)
    assert world.audited() == []


async def test_reading_boards_records_nothing(world: World):
    # When the org admin reads the status and one board.
    responses = [await world.send(STATUS), await world.send(VIEW)]

    # Then both answer and the audit trail got no row.
    assert [response.status_code for response in responses] == [200, 200]
    assert world.audited() == []


@pytest.mark.parametrize("enabled", [False, True], ids=["turned off", "set to what it already is"])
async def test_the_toggle_records_the_switch_before_and_after_for_the_company(world: World, enabled: bool):
    # Given a platform admin and Acme, which has boards on.
    world.act_as("pa")
    pa = world.actor

    # When they set the switch.
    response = await world.call("PUT", toggle_path(world.acme_id), {"enabled": enabled})

    # Then one event names them, the company as target and tenant, and the switch before and after.
    assert response.status_code == 200
    assert world.audited() == [
        {
            "actor_id": pa.id,
            "actor_role": "platform_admin",
            "actor_email": pa.email,
            "action": "tenant.boards_toggle",
            "target_type": "tenant",
            "target_id": world.acme_id,
            "tenant_id": world.acme_id,
            "changes": {"boards_enabled": {"before": True, "after": enabled}},
            "details": {},
            "ip_address": "127.0.0.1",
        }
    ]


@pytest.mark.parametrize(
    ("who", "company", "body", "status"),
    [
        ("oa", "acme", {"enabled": False}, 403),
        ("pa", "unknown", {"enabled": False}, 404),
        ("pa", "acme", {"enabled": "maybe"}, 422),
    ],
    ids=["not a platform admin", "unknown company", "not a boolean"],
)
async def test_a_refused_toggle_records_nothing(
    world: World, who: str, company: str, body: Mapping[str, object], status: int
):
    # When a toggle is asked that the route refuses.
    world.act_as(who)
    target = world.acme_id if company == "acme" else uuid4()
    response = await world.call("PUT", toggle_path(target), body)

    # Then it is refused as expected and the audit trail got no row.
    assert response.status_code == status
    assert world.audited() == []
