"""Board routes on real PostgreSQL: the per-tier limit and its race, scoping, retention and the audit trail over the real HTTP stack."""

import asyncio
import os
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient, Response
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row
from starlette.types import ExceptionHandler

from app import main
from app.api import admin, boards
from app.core import row_memo
from app.core.domain.boards import BoardRole
from app.core.json_types import int_from_row
from app.core.security import create_access_token, hash_password_async
from app.dao.board_dao import board_member_dao
from app.dao.identity_dao import identity_dao
from app.dao.tenant_dao import tenant_dao
from app.dao.user_dao import user_dao
from app.db.connection import DbConnection, Row
from app.db.pool import close_pool, init_pool
from app.db.session import bind_crud_connection
from app.records.organization_plan import OrganizationPlanId
from app.records.user import UserRecord
from app.services.boards import BoardLimitReachedError
from tier_limit_fixtures import set_tenant_tier

BASELINE = Path(__file__).resolve().parents[1] / "scripts" / "schema_baseline.sql"

_PEOPLE = (
    ("oa", "org_admin", True),
    ("oa2", "org_admin", False),
    ("member", "member", False),
    ("plain", "member", False),
    ("psa", "platform_admin", False),
)


@dataclass
class BoardScenario:
    """Acme (Pro, boards on) and Other (Pro, boards on) behind the real routes, pool, locks and tables."""

    db: DbConnection
    client: AsyncClient
    acme: UUID
    other: UUID
    people: dict[str, UserRecord]
    tokens: dict[UUID, str]

    async def call(self, who: str, method: str, path: str, body: Mapping[str, object] | None = None) -> Response:
        headers = {"Authorization": f"Bearer {self.tokens[self.people[who].id]}"}
        return await self.client.request(method, f"/api{path}", headers=headers, json=body)

    async def create(self, who: str, name: str) -> Response:
        return await self.call(who, "POST", "/boards", {"name": name})

    async def board(self, who: str, name: str) -> UUID:
        created = await self.create(who, name)
        assert created.status_code == 201, created.text
        return UUID(created.json()["id"])

    async def count(self, tenant: UUID | None = None) -> int:
        value = await self.db.fetchval(
            "SELECT count(*) FROM boards WHERE tenant_id = %(tenant)s", {"tenant": tenant or self.acme}
        )
        return int_from_row(value)

    async def set_tier(self, tier: OrganizationPlanId) -> None:
        await set_tenant_tier(self.db, self.acme, tier)

    async def audited(self, *, action: str | None = None, target: str | None = None) -> list[Row]:
        return await self.db.fetchall(
            "SELECT action, actor_id, target_type, target_id, tenant_id, changes FROM admin_audit_logs "
            "WHERE (%(action)s::text IS NULL OR action = %(action)s) "
            "AND (%(target)s::text IS NULL OR target_type = %(target)s) ORDER BY created_at",
            {"action": action, "target": target},
        )


@pytest.fixture
async def board_scenario(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[BoardScenario]:
    dsn = os.environ.get("MARACLAW_TEST_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("MARACLAW_TEST_POSTGRES_DSN required for isolated PostgreSQL board tests")
    schema = f"board_routes_{uuid4().hex}"
    monkeypatch.setenv("USER_SESSION_CACHE_TTL_SECONDS", "0")
    monkeypatch.setenv("TENANT_CACHE_TTL_SECONDS", "0")
    async with await AsyncConnection[DictRow].connect(dsn, autocommit=True, row_factory=dict_row) as raw:
        db = DbConnection(raw)
        await db.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await db.execute(f'SET search_path TO "{schema}"')
            await db.execute(BASELINE.read_text())
            await init_pool(conninfo=make_conninfo(dsn, options=f"-csearch_path={schema}"), min_size=1, max_size=8)
            acme = await tenant_dao.create(obj_in={"name": "Acme", "slug": "acme", "tier": OrganizationPlanId.PRO})
            other = await tenant_dao.create(obj_in={"name": "Other", "slug": "other", "tier": OrganizationPlanId.PRO})
            for tenant in (acme, other):
                _ = await tenant_dao.set_boards_enabled(tenant, True)
            password_hash = await hash_password_async("qa-password")

            async def member(name: str, tenant_id: UUID, role: str, genesis: bool) -> UserRecord:
                identity = await identity_dao.create(
                    obj_in={
                        "email": f"{name}@{tenant_id.hex[:6]}.test",
                        "email_verified": True,
                        "password_hash": password_hash,
                        "is_platform_admin": False,
                    }
                )
                user = await user_dao.create(
                    obj_in={
                        "identity_id": identity.id,
                        "tenant_id": tenant_id,
                        "display_name": name,
                        "role": role,
                        "is_genesis": genesis,
                        "quota_max_agents": 2,
                    }
                )
                user.identity = identity
                return user

            people = {name: await member(name, acme.id, role, genesis) for name, role, genesis in _PEOPLE}
            people["foreign_oa"] = await member("foreign_oa", other.id, "org_admin", True)
            tokens = {user.id: await create_access_token(str(user.id), user.role) for user in people.values()}
            app = FastAPI()
            for router in (boards.router, admin.router):
                app.include_router(router, prefix="/api", dependencies=[Depends(bind_crud_connection)])
            app.add_exception_handler(BoardLimitReachedError, cast("ExceptionHandler", main.board_limit))
            row_memo.clear_row_memo()
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://boards.test") as client:
                yield BoardScenario(db, client, acme.id, other.id, people, tokens)
        finally:
            await close_pool()
            await db.execute(f'DROP SCHEMA "{schema}" CASCADE')


async def test_two_concurrent_creates_with_one_slot_left_on_pro_give_exactly_one_201_and_one_409(
    board_scenario: BoardScenario,
):
    # Given Acme on Pro with one of its two boards used.
    scenario = board_scenario
    _ = await scenario.board("oa", "First")

    # When two org admins create a board at the same moment.
    responses = await asyncio.gather(scenario.create("oa", "Racer A"), scenario.create("oa2", "Racer B"))

    # Then exactly one took the last slot, the other was told the numbers, and the table holds two boards.
    assert sorted(response.status_code for response in responses) == [201, 409]
    detail = next(response for response in responses if response.status_code == 409).json()["detail"]
    assert (detail["code"], detail["limit"], detail["used"]) == ("board_limit_reached", 2, 2)
    assert await scenario.count() == 2


async def test_two_boards_created_at_once_under_names_that_start_alike_get_keys_of_their_own(
    board_scenario: BoardScenario,
):
    # Given Acme with room for both.
    scenario = board_scenario

    # When two org admins create boards at the same moment whose names give one key.
    responses = await asyncio.gather(scenario.create("oa", "Racer A"), scenario.create("oa2", "Racer B"))

    # Then both boards exist, the second under the next key.
    assert [response.status_code for response in responses] == [201, 201]
    assert {response.json()["key"] for response in responses} == {"RACE", "RACE2"}


@pytest.mark.parametrize(
    ("tier", "limit"),
    [(OrganizationPlanId.PRO, 2), (OrganizationPlanId.MAX, 3), (OrganizationPlanId.ULTRA, 5)],
    ids=["pro", "max", "ultra"],
)
async def test_the_board_after_a_tiers_limit_is_refused_with_the_limit_and_the_boards_used(
    board_scenario: BoardScenario, tier: OrganizationPlanId, limit: int
):
    # Given Acme on the tier.
    scenario = board_scenario
    await scenario.set_tier(tier)

    # When its org admin creates boards up to the limit, then one more.
    created = [await scenario.create("oa", f"Board {number}") for number in range(limit)]
    refused = await scenario.create("oa", "One too many")

    # Then every board up to the limit was made, and the next is a 409 with the limit and the number held.
    detail = refused.json()["detail"]
    assert {response.status_code for response in created} == {201}
    assert (refused.status_code, detail["code"], detail["limit"], detail["used"]) == (
        409,
        "board_limit_reached",
        limit,
        limit,
    )
    assert await scenario.count() == limit


async def test_a_system_organization_gets_the_literal_limit_of_its_tier(board_scenario: BoardScenario):
    # Given Acme is a system organization on Pro.
    scenario = board_scenario
    await scenario.db.execute("UPDATE tenants SET is_system = true WHERE id = %(id)s", {"id": scenario.acme})

    # When its org admin creates three boards.
    responses = [await scenario.create("oa", f"Board {number}") for number in range(3)]

    # Then the third is refused like any organization on Pro.
    detail = responses[2].json()["detail"]
    assert [response.status_code for response in responses] == [201, 201, 409]
    assert (detail["limit"], detail["used"]) == (2, 2)


async def test_deleting_a_board_at_the_limit_frees_exactly_one_slot(board_scenario: BoardScenario):
    # Given Acme on Pro with both slots taken.
    scenario = board_scenario
    first = await scenario.board("oa", "First")
    _ = await scenario.board("oa", "Second")
    assert (await scenario.create("oa", "Third")).status_code == 409

    # When one board is deleted, a new one fits, and the next does not.
    deleted = await scenario.call("oa", "DELETE", f"/boards/{first}")
    fits = await scenario.create("oa", "Third")
    full = await scenario.create("oa", "Fourth")

    # Then the slot came back once.
    assert (deleted.status_code, fits.status_code, full.status_code) == (204, 201, 409)
    assert await scenario.count() == 2


async def test_a_downgrade_leaves_every_board_usable_and_refuses_only_new_ones(board_scenario: BoardScenario):
    # Given Acme on Ultra with four boards, then downgraded to Pro.
    scenario = board_scenario
    await scenario.set_tier(OrganizationPlanId.ULTRA)
    ids = [await scenario.board("oa", f"Board {number}") for number in range(4)]
    await scenario.set_tier(OrganizationPlanId.PRO)

    # When its org admin reads the status, opens and renames every board, and asks for a new one.
    status = (await scenario.call("oa", "GET", "/boards")).json()
    opened = [await scenario.call("oa", "GET", f"/boards/{board}") for board in ids]
    renamed = [await scenario.call("oa", "PATCH", f"/boards/{board}", {"name": f"Kept {board}"}) for board in ids]
    refused = await scenario.create("oa", "New")

    # Then all four count against the limit of two and work, and only the new one is refused.
    assert (status["limit"], status["used"], len(status["items"])) == (2, 4, 4)
    assert {response.status_code for response in opened + renamed} == {200}
    detail = refused.json()["detail"]
    assert (refused.status_code, detail["limit"], detail["used"]) == (409, 2, 4)

    # And deleting down to one board makes room again.
    for board in ids[:3]:
        assert (await scenario.call("oa", "DELETE", f"/boards/{board}")).status_code == 204
    assert (await scenario.create("oa", "New")).status_code == 201


async def test_a_board_of_another_organization_is_a_404_whoever_asks_and_stays_as_it_was(board_scenario: BoardScenario):
    # Given a board of each organization.
    scenario = board_scenario
    acme_board = await scenario.board("oa", "Roadmap")
    other_board = await scenario.board("foreign_oa", "Secret")

    # When each org admin asks for the other's board by id.
    asked = [
        await scenario.call(who, method, f"/boards/{board}", {"name": "Hijacked"} if method == "PATCH" else None)
        for who, board in (("oa", other_board), ("foreign_oa", acme_board))
        for method in ("GET", "PATCH", "DELETE")
    ]

    # Then every answer is a 404 and both boards are as they were.
    assert {response.status_code for response in asked} == {404}
    rows = await scenario.db.fetchall("SELECT name, version FROM boards ORDER BY name")
    assert [(row["name"], row["version"]) for row in rows] == [("Roadmap", 1), ("Secret", 1)]


async def test_each_person_reaches_only_the_boards_their_role_and_rows_allow(board_scenario: BoardScenario):
    # Given Roadmap and Ops, a member who administers Roadmap, and a member with no board row.
    scenario = board_scenario
    roadmap = await scenario.board("oa", "Roadmap")
    ops = await scenario.board("oa", "Ops")
    assert await board_member_dao.add(roadmap, scenario.acme, scenario.people["member"].id, BoardRole.ADMIN)

    # When each of them reads the status, and the board admin and the plain member try more.
    seen = {
        who: [(item["name"], item["role"]) for item in (await scenario.call(who, "GET", "/boards")).json()["items"]]
        for who in ("oa", "member", "plain")
    }
    answers = [
        (await scenario.call("member", "GET", f"/boards/{roadmap}")).status_code,
        (await scenario.call("member", "GET", f"/boards/{ops}")).status_code,
        (await scenario.call("member", "PATCH", f"/boards/{roadmap}", {"name": "Renamed"})).status_code,
        (await scenario.call("member", "DELETE", f"/boards/{roadmap}")).status_code,
        (await scenario.create("member", "Mine")).status_code,
        (await scenario.call("plain", "GET", f"/boards/{roadmap}")).status_code,
        (await scenario.call("plain", "DELETE", f"/boards/{roadmap}")).status_code,
    ]

    # Then each reaches what their rows allow, only an org admin writes, and a platform admin is turned away.
    assert seen == {
        "oa": [("Ops", "org_admin"), ("Roadmap", "org_admin")],
        "member": [("Roadmap", "board_admin")],
        "plain": [],
    }
    assert answers == [200, 404, 403, 403, 403, 404, 404]
    platform = await scenario.call("psa", "GET", "/boards")
    assert (platform.status_code, platform.json()["detail"]["code"]) == (403, "platform_admin_no_content")


async def test_a_name_another_board_holds_is_a_409_whatever_its_case_and_poisons_nothing(board_scenario: BoardScenario):
    # Given Roadmap and Ops in Acme, which is on Max so that the limit does not refuse a third board first.
    scenario = board_scenario
    await scenario.set_tier(OrganizationPlanId.MAX)
    roadmap = await scenario.board("oa", "Roadmap")
    ops = await scenario.board("oa", "Ops")

    # When a board is created and another renamed to the name of Roadmap in other case, on the real unique index.
    created = await scenario.call("oa", "POST", "/boards", {"name": "ROADMAP"})
    renamed = await scenario.call("oa", "PATCH", f"/boards/{ops}", {"name": "roadmap"})

    # Then both are the typed 409, and requests after them work.
    assert [(r.status_code, r.json()["detail"]["code"]) for r in (created, renamed)] == [(409, "board_name_taken")] * 2
    own = await scenario.call("oa", "PATCH", f"/boards/{roadmap}", {"name": "ROADMAP"})
    elsewhere = await scenario.create("foreign_oa", "roadmap")
    assert (own.status_code, own.json()["name"], elsewhere.status_code) == (200, "ROADMAP", 201)
    assert await scenario.count() == 2


async def test_toggling_boards_off_keeps_the_rows_refuses_the_routes_and_writes_the_audit_rows(
    board_scenario: BoardScenario,
):
    # Given Acme with two boards, and a platform admin who turns boards off for it.
    scenario = board_scenario
    roadmap = await scenario.board("oa", "Roadmap")
    _ = await scenario.board("oa", "Ops")
    path = f"/admin/companies/{scenario.acme}/boards"
    off = await scenario.call("psa", "PUT", path, {"enabled": False})

    # When its org admin uses the routes.
    status = (await scenario.call("oa", "GET", "/boards")).json()
    refused = [
        await scenario.create("oa", "Third"),
        await scenario.call("oa", "GET", f"/boards/{roadmap}"),
        await scenario.call("oa", "PATCH", f"/boards/{roadmap}", {"name": "Renamed"}),
        await scenario.call("oa", "DELETE", f"/boards/{roadmap}"),
    ]

    # Then the switch is off in the tenants table, both boards are kept and counted, and every other route says why.
    flag = await scenario.db.fetchval("SELECT boards_enabled FROM tenants WHERE id = %(id)s", {"id": scenario.acme})
    assert (off.status_code, flag) == (200, False)
    assert (status["enabled"], status["used"]) == (False, 2)
    assert [(r.status_code, r.json()["detail"]["code"]) for r in refused] == [(403, "boards_disabled")] * 4
    assert await scenario.count() == 2

    # And turning it back on returns the same board, with one audit row per toggle.
    assert (await scenario.call("psa", "PUT", path, {"enabled": True})).status_code == 200
    view = await scenario.call("oa", "GET", f"/boards/{roadmap}")
    assert (view.status_code, view.json()["version"]) == (200, 1)
    rows = await scenario.audited(action="tenant.boards_toggle")
    assert [(row["target_type"], row["target_id"], row["tenant_id"], row["actor_id"]) for row in rows] == [
        ("tenant", scenario.acme, scenario.acme, scenario.people["psa"].id)
    ] * 2
    assert [row["changes"] for row in rows] == [
        {"boards_enabled": {"before": True, "after": False}},
        {"boards_enabled": {"before": False, "after": True}},
    ]


async def test_the_audit_trail_names_each_board_create_rename_and_delete(board_scenario: BoardScenario):
    # Given an org admin who creates, renames and deletes a board.
    scenario = board_scenario
    board = await scenario.board("oa", "Roadmap")
    assert (await scenario.call("oa", "PATCH", f"/boards/{board}", {"name": "Launch"})).status_code == 200
    assert (await scenario.call("oa", "DELETE", f"/boards/{board}")).status_code == 204

    # When the audit trail is read for boards.
    rows = await scenario.audited(target="board")

    # Then each write left one row naming the board, its organization and the actor, with the name before and after.
    assert [(row["action"], row["target_id"], row["tenant_id"], row["actor_id"]) for row in rows] == [
        (action, board, scenario.acme, scenario.people["oa"].id)
        for action in ("board.create", "board.rename", "board.delete")
    ]
    assert [row["changes"] for row in rows] == [
        {"name": {"before": None, "after": "Roadmap"}},
        {"name": {"before": "Roadmap", "after": "Launch"}},
        {"name": {"before": "Launch", "after": None}},
    ]
