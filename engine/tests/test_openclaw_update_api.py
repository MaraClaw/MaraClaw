"""HTTP contract of the OpenClaw upgrade endpoints (frozen shapes, RBAC, replay, accessible-agent filtering)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import TypedDict, Unpack
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from tests.chat_authorization_fixtures import pin_agent_projection

from app.api.openclaw_updates import router
from app.core import access_cache
from app.core.domain.agents import AgentAccessDecision, AgentAccessReason, AgentStatus, PermissionAccessLevel
from app.core.domain.users import UserRole
from app.core.security import get_current_user
from app.records.agent import AgentRecord
from app.records.openclaw_update import OpenClawUpdateNoticeRecord, OpenClawUpdateRunRecord, RunState
from app.records.user import UserRecord
from app.schemas.agent_directory import AgentDirectoryPosition
from app.services import openclaw_update_service as service

CREATED = datetime(2026, 10, 22, 3, 0, tzinfo=UTC)
TENANT = uuid.uuid4()


def notice(*, mandatory: bool = False, recipients: int = 3) -> OpenClawUpdateNoticeRecord:
    return OpenClawUpdateNoticeRecord(
        id=uuid.uuid4(),
        request_id=uuid.uuid4(),
        title="OpenClaw 2026.10.5",
        body="Faster gateway",
        mandatory=mandatory,
        recipients=recipients,
        created_at=CREATED,
    )


def run(
    state: RunState = "pending", *, notice_id: uuid.UUID | None = None, agent_id: uuid.UUID | None = None, code=None
):
    return OpenClawUpdateRunRecord(
        id=uuid.uuid4(),
        notice_id=notice_id or uuid.uuid4(),
        agent_id=agent_id or uuid.uuid4(),
        state=state,
        failure_code=code,
    )


class AgentFields(TypedDict, total=False):
    name: str
    avatar_url: str | None
    tenant_id: uuid.UUID | None
    status: str
    container_id: str | None
    setup_pending: bool
    access_mode: str
    company_access_level: str


def agent(**fields: Unpack[AgentFields]) -> AgentRecord:
    base = AgentRecord(
        id=uuid.uuid4(),
        name="Ada",
        creator_id=uuid.uuid4(),
        tenant_id=TENANT,
        status=AgentStatus.RUNNING,
        container_id="c1",
    )
    return replace(base, **fields)


@pytest.fixture
def actor() -> dict[str, UserRecord]:
    return {"user": UserRecord(id=uuid.uuid4(), tenant_id=TENANT, role=UserRole.MEMBER, display_name="Mo")}


@pytest.fixture
async def client(actor: dict[str, UserRecord]) -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    application.include_router(router, prefix="/api")
    application.dependency_overrides[get_current_user] = lambda: actor["user"]
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as session:
        yield session


def publish_body(**overrides: object) -> dict[str, object]:
    return {"title": "Upgrade", "body": "Please", "mandatory": True, "request_id": str(uuid.uuid4()), **overrides}


@pytest.mark.parametrize("role", ["member", "agent_admin", "org_admin"])
async def test_only_platform_admins_publish(client, actor, monkeypatch, role):
    actor["user"] = UserRecord(id=uuid.uuid4(), tenant_id=TENANT, role=role)
    publish = AsyncMock()
    monkeypatch.setattr(service.openclaw_update_notice_dao, "publish", publish)
    response = await client.post("/api/admin/openclaw-updates", json=publish_body())
    assert response.status_code == 403
    publish.assert_not_awaited()


async def test_publish_returns_201_then_200_replay_with_the_frozen_shape(client, actor, monkeypatch):
    actor["user"] = UserRecord(id=uuid.uuid4(), tenant_id=TENANT, role=UserRole.PLATFORM_ADMIN, display_name="Root")
    stored = notice(mandatory=True, recipients=7)
    publish = AsyncMock(side_effect=[(stored, True), (stored, False)])
    monkeypatch.setattr(service.openclaw_update_notice_dao, "publish", publish)
    body = publish_body()
    first = await client.post("/api/admin/openclaw-updates", json=body)
    replay = await client.post("/api/admin/openclaw-updates", json=body)
    assert (first.status_code, replay.status_code) == (201, 200)
    expected = {
        "notice": {
            "id": str(stored.id),
            "title": "OpenClaw 2026.10.5",
            "body": "Faster gateway",
            "mandatory": True,
            "created_at": "2026-10-22T03:00:00Z",
        },
        "recipients": 7,
    }
    assert first.json() == replay.json() == expected
    sent = publish.await_args_list[0].kwargs
    assert str(sent["request_id"]) == body["request_id"]
    assert sent["sender_name"] == "Root"


@pytest.mark.parametrize(
    "bad",
    [{"title": "x" * 201}, {"body": "x" * 1001}, {"title": ""}, {"request_id": "not-a-uuid"}, {"mandatory": "maybe"}],
)
async def test_publish_validates_the_frozen_limits(client, actor, bad):
    actor["user"] = UserRecord(id=uuid.uuid4(), tenant_id=TENANT, role=UserRole.PLATFORM_ADMIN)
    response = await client.post("/api/admin/openclaw-updates", json=publish_body(**bad))
    assert response.status_code == 422


@pytest.mark.parametrize(("level", "can_upgrade"), [("use", False), ("manage", True)])
async def test_agent_update_is_readable_with_use_access_and_manage_decides_can_upgrade(
    client, monkeypatch, level, can_upgrade
):
    target = agent()
    mandatory = notice(mandatory=True)
    failed = run("failed", notice_id=mandatory.id, agent_id=target.id, code="not_ready")
    monkeypatch.setattr("app.api.openclaw_updates.check_agent_access", AsyncMock(return_value=(target, level)))
    monkeypatch.setattr(service.openclaw_update_notice_dao, "selected_for_agent", AsyncMock(return_value=mandatory))
    monkeypatch.setattr(service.openclaw_update_run_dao, "active_for_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(service.openclaw_update_run_dao, "latest_for_notice", AsyncMock(return_value=failed))
    response = await client.get(f"/api/agents/{target.id}/openclaw-update")
    assert response.status_code == 200
    assert response.json() == {
        "notice": {
            "id": str(mandatory.id),
            "title": mandatory.title,
            "body": mandatory.body,
            "mandatory": True,
            "created_at": "2026-10-22T03:00:00Z",
        },
        "run": {"id": str(failed.id), "state": "failed", "failure_code": "not_ready"},
        "required": True,
        "can_upgrade": can_upgrade,
    }


async def test_agent_update_without_notice_or_run_is_all_empty(client, monkeypatch):
    target = agent()
    monkeypatch.setattr("app.api.openclaw_updates.check_agent_access", AsyncMock(return_value=(target, "use")))
    monkeypatch.setattr(service.openclaw_update_notice_dao, "selected_for_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(service.openclaw_update_run_dao, "active_for_agent", AsyncMock(return_value=None))
    response = await client.get(f"/api/agents/{target.id}/openclaw-update")
    assert response.json() == {"notice": None, "run": None, "required": False, "can_upgrade": False}


async def test_an_active_run_is_reported_even_for_a_different_notice(client, monkeypatch):
    target = agent()
    shown = notice(mandatory=True)
    active = run("cutover", agent_id=target.id)
    monkeypatch.setattr("app.api.openclaw_updates.check_agent_access", AsyncMock(return_value=(target, "manage")))
    monkeypatch.setattr(service.openclaw_update_notice_dao, "selected_for_agent", AsyncMock(return_value=shown))
    monkeypatch.setattr(service.openclaw_update_run_dao, "active_for_agent", AsyncMock(return_value=active))
    latest = AsyncMock()
    monkeypatch.setattr(service.openclaw_update_run_dao, "latest_for_notice", latest)
    body = (await client.get(f"/api/agents/{target.id}/openclaw-update")).json()
    assert body["run"] == {"id": str(active.id), "state": "cutover", "failure_code": None}
    latest.assert_not_awaited()


class UpgradeFixture:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, level: str = "manage", **fields: Unpack[AgentFields]) -> None:
        self.agent = agent(**fields)
        self.notice = notice()
        self.create = AsyncMock()
        self.succeeded = AsyncMock(return_value=None)
        self.active = AsyncMock(return_value=None)
        monkeypatch.setattr("app.api.openclaw_updates.check_agent_access", AsyncMock(return_value=(self.agent, level)))
        monkeypatch.setattr(service.openclaw_update_notice_dao, "get", AsyncMock(return_value=self.notice))
        monkeypatch.setattr(service.openclaw_update_run_dao, "succeeded_for", self.succeeded)
        monkeypatch.setattr(service.openclaw_update_run_dao, "active_for_agent", self.active)
        monkeypatch.setattr(service.openclaw_update_run_dao, "create_pending", self.create)

    async def post(self, client: httpx.AsyncClient, notice_id: uuid.UUID | None = None) -> httpx.Response:
        return await client.post(
            f"/api/agents/{self.agent.id}/openclaw-update", json={"notice_id": str(notice_id or self.notice.id)}
        )


@pytest.mark.parametrize("initial_status", ["running", "stopped"])
async def test_manager_starts_an_upgrade_and_gets_202(client, monkeypatch, initial_status):
    fx = UpgradeFixture(monkeypatch, status=initial_status)
    created = run("pending", notice_id=fx.notice.id, agent_id=fx.agent.id)
    fx.create.return_value = created
    response = await fx.post(client)
    assert response.status_code == 202
    assert response.json() == {"id": str(created.id), "state": "pending", "failure_code": None}


async def test_use_only_access_cannot_upgrade(client, monkeypatch):
    fx = UpgradeFixture(monkeypatch, level="use")
    response = await fx.post(client)
    assert response.status_code == 403
    fx.create.assert_not_awaited()


async def test_existing_active_or_succeeded_run_replays_with_200(client, monkeypatch):
    fx = UpgradeFixture(monkeypatch)
    done = run("succeeded", notice_id=fx.notice.id, agent_id=fx.agent.id)
    fx.succeeded.return_value = done
    replay_done = await fx.post(client)
    fx.succeeded.return_value = None
    busy = run("cutover", agent_id=fx.agent.id)
    fx.active.return_value = busy
    replay_busy = await fx.post(client)
    assert (replay_done.status_code, replay_done.json()["id"]) == (200, str(done.id))
    assert (replay_busy.status_code, replay_busy.json()["id"]) == (200, str(busy.id))
    fx.create.assert_not_awaited()


@pytest.mark.parametrize("fields", [{"status": "error"}, {"container_id": None}, {"setup_pending": True}])
async def test_ineligible_agents_get_409_not_running(client, monkeypatch, fields):
    fx = UpgradeFixture(monkeypatch, **fields)
    response = await fx.post(client)
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "openclaw_update_not_running"}}
    fx.create.assert_not_awaited()


async def test_unknown_notice_is_404_and_a_lost_insert_race_replays_the_winner(client, monkeypatch):
    fx = UpgradeFixture(monkeypatch)
    monkeypatch.setattr(service.openclaw_update_notice_dao, "get", AsyncMock(return_value=None))
    assert (await fx.post(client)).status_code == 404
    monkeypatch.setattr(service.openclaw_update_notice_dao, "get", AsyncMock(return_value=fx.notice))
    winner = run("pending", agent_id=fx.agent.id)
    fx.create.return_value = None
    fx.active.side_effect = [None, winner]
    response = await fx.post(client)
    assert (response.status_code, response.json()["id"]) == (200, str(winner.id))


async def test_notice_page_lists_only_accessible_agents_with_their_own_state(client, actor, monkeypatch):
    shown = notice(mandatory=True)
    managed, shared = agent(name="Mine", avatar_url="/api/avatars/mine"), agent(name="Shared")
    hidden = agent(name="Foreign", tenant_id=uuid.uuid4())
    levels = {managed.id: "manage", shared.id: "use", hidden.id: None}
    monkeypatch.setattr(service.openclaw_update_notice_dao, "get", AsyncMock(return_value=shown))
    monkeypatch.setattr(service, "list_visible_agents", AsyncMock(return_value=[managed, shared, hidden]))
    monkeypatch.setattr(service, "compute_agent_access_level", AsyncMock(side_effect=lambda _u, a: levels[a.id]))
    monkeypatch.setattr(service.openclaw_update_notice_dao, "selected_for_agent", AsyncMock(return_value=shown))
    monkeypatch.setattr(service.openclaw_update_run_dao, "active_for_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(service.openclaw_update_run_dao, "latest_for_notice", AsyncMock(return_value=None))
    response = await client.get(f"/api/openclaw-updates/{shown.id}")
    body = response.json()
    assert body["notice"]["id"] == str(shown.id)
    assert [
        (a["agent_id"], a["name"], a["status"], a["update"]["can_upgrade"], a["update"]["required"])
        for a in body["agents"]
    ] == [
        (str(managed.id), "Mine", "running", True, True),
        (str(shared.id), "Shared", "running", False, True),
    ]
    assert [a["avatar_url"] for a in body["agents"]] == ["/api/avatars/mine", None]
    assert str(hidden.id) not in response.text


async def test_unknown_notice_page_is_404(client, monkeypatch):
    monkeypatch.setattr(service.openclaw_update_notice_dao, "get", AsyncMock(return_value=None))
    assert (await client.get(f"/api/openclaw-updates/{uuid.uuid4()}")).status_code == 404


async def test_cross_tenant_agent_is_not_readable_or_upgradable_through_real_access_checks(client, actor, monkeypatch):
    # Given the real access decision with a caller from another tenant.
    from app.core import permissions

    foreign = agent(tenant_id=uuid.uuid4(), access_mode="company", company_access_level="manage")
    caller = actor["user"]
    monkeypatch.setattr(permissions.user_dao, "get", AsyncMock(return_value=caller))
    pin_agent_projection(monkeypatch, foreign)
    monkeypatch.setattr(access_cache, "read_acl_version", AsyncMock(return_value=0))
    monkeypatch.setattr(access_cache, "get_cached_level", AsyncMock(return_value=None))
    monkeypatch.setattr(access_cache, "set_cached_level", AsyncMock())
    monkeypatch.setattr(access_cache, "memo_get", lambda *_args: None)
    selected = AsyncMock()
    create = AsyncMock()
    monkeypatch.setattr(service.openclaw_update_notice_dao, "selected_for_agent", selected)
    monkeypatch.setattr(service.openclaw_update_run_dao, "create_pending", create)
    read = await client.get(f"/api/agents/{foreign.id}/openclaw-update")
    write = await client.post(f"/api/agents/{foreign.id}/openclaw-update", json={"notice_id": str(uuid.uuid4())})
    assert (read.status_code, write.status_code) == (403, 403)
    selected.assert_not_awaited()
    create.assert_not_awaited()


class NoticeFleet:
    """A visible directory ordered like the real query, behind the real paging loop and batched projection."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, shown: OpenClawUpdateNoticeRecord, levels: Sequence[str | None]
    ) -> None:
        self.shown = shown
        self.agents = [agent(name=f"Agent {index}") for index in range(len(levels))]
        self.levels = {found.id: level for found, level in zip(self.agents, levels, strict=True)}
        self.visible = AsyncMock(side_effect=self._visible)
        self.updates = AsyncMock(side_effect=lambda ids: dict.fromkeys(ids, (shown, None)))
        self.per_agent = [AsyncMock(), AsyncMock(), AsyncMock()]
        monkeypatch.setattr(service.openclaw_update_notice_dao, "get", AsyncMock(return_value=shown))
        monkeypatch.setattr(service, "list_visible_agents", self.visible)
        monkeypatch.setattr(service, "compute_agent_access_decisions", AsyncMock(side_effect=self._decisions))
        monkeypatch.setattr(service.openclaw_update_notice_dao, "updates_for_agents", self.updates)
        monkeypatch.setattr(service.openclaw_update_notice_dao, "selected_for_agent", self.per_agent[0])
        monkeypatch.setattr(service.openclaw_update_run_dao, "active_for_agent", self.per_agent[1])
        monkeypatch.setattr(service.openclaw_update_run_dao, "latest_for_notice", self.per_agent[2])

    async def _visible(
        self, _user: UserRecord, *, limit: int, after: AgentDirectoryPosition | None = None
    ) -> list[AgentRecord]:
        start = 0 if after is None else next(i for i, found in enumerate(self.agents) if found.id == after.id) + 1
        return self.agents[start : start + limit]

    async def _decisions(
        self, _user: UserRecord, candidates: Sequence[AgentRecord]
    ) -> dict[uuid.UUID, AgentAccessDecision | None]:
        decisions: dict[uuid.UUID, AgentAccessDecision | None] = {}
        for found in candidates:
            level = self.levels[found.id]
            decisions[found.id] = (
                None if level is None else AgentAccessDecision(PermissionAccessLevel(level), AgentAccessReason.COMPANY)
            )
        return decisions

    async def page(self, client: httpx.AsyncClient, **params: str | int) -> httpx.Response:
        return await client.get(f"/api/openclaw-updates/{self.shown.id}/page", params=params)


def names(response: httpx.Response) -> list[str]:
    return [row["name"] for row in response.json()["agents"]]


async def test_notice_page_walks_the_directory_in_bounded_steps(client, monkeypatch):
    fleet = NoticeFleet(monkeypatch, notice(mandatory=True), ["manage", "use", "use", "manage", "use"])
    first = await fleet.page(client, limit=2)
    second = await fleet.page(client, limit=2, cursor=first.json()["next_cursor"])
    last = await fleet.page(client, limit=2, cursor=second.json()["next_cursor"])
    assert [r.status_code for r in (first, second, last)] == [200, 200, 200]
    assert [names(r) for r in (first, second, last)] == [["Agent 0", "Agent 1"], ["Agent 2", "Agent 3"], ["Agent 4"]]
    assert first.json()["notice"]["id"] == second.json()["notice"]["id"] == str(fleet.shown.id)
    assert isinstance(first.json()["next_cursor"], str)
    assert first.json()["next_cursor"] != second.json()["next_cursor"]
    assert "next_cursor" in last.json()
    assert last.json()["next_cursor"] is None
    assert [call.kwargs["limit"] for call in fleet.visible.await_args_list] == [3] * 3


async def test_notice_page_defaults_to_fifty_and_accepts_one_hundred(client, monkeypatch):
    fleet = NoticeFleet(monkeypatch, notice(), ["use"])
    assert (await fleet.page(client)).status_code == 200
    assert (await fleet.page(client, limit=100)).status_code == 200
    assert [call.kwargs["limit"] for call in fleet.visible.await_args_list] == [51, 101]


@pytest.mark.parametrize("limit", [0, -1, 101, "many"])
async def test_notice_page_rejects_a_limit_outside_one_to_one_hundred(client, monkeypatch, limit):
    fleet = NoticeFleet(monkeypatch, notice(), ["use"])
    assert (await fleet.page(client, limit=limit)).status_code == 422
    fleet.visible.assert_not_awaited()


async def test_notice_page_advances_past_excluded_candidates_without_losing_rows(client, monkeypatch):
    levels = [None, "use", None, None, "manage", None, "use"]
    fleet = NoticeFleet(monkeypatch, notice(), levels)
    first = await fleet.page(client, limit=2)
    second = await fleet.page(client, limit=2, cursor=first.json()["next_cursor"])
    assert (names(first), names(second)) == (["Agent 1", "Agent 4"], ["Agent 6"])
    assert second.json()["next_cursor"] is None
    assert all(call.kwargs["limit"] == 3 for call in fleet.visible.await_args_list)


async def test_notice_scan_keeps_only_one_eligible_lookahead_across_chunks(actor, monkeypatch):
    fleet = NoticeFleet(monkeypatch, notice(), ["use", None, "manage", "use", "use", "use"])
    window = await service._accessible_after(actor["user"], 2, None)
    assert [item.id for item, _ in window] == [fleet.agents[i].id for i in (0, 2, 3)]


async def test_notice_page_does_not_hand_out_a_cursor_that_only_leads_to_excluded_agents(client, monkeypatch):
    fleet = NoticeFleet(monkeypatch, notice(), ["use", "manage", None, None])
    page = await fleet.page(client, limit=2)
    assert (names(page), page.json()["next_cursor"]) == (["Agent 0", "Agent 1"], None)


async def test_notice_page_with_no_accessible_agent_is_an_empty_page(client, monkeypatch):
    fleet = NoticeFleet(monkeypatch, notice(), [None, None])
    page = await fleet.page(client)
    assert page.status_code == 200
    assert (page.json()["agents"], page.json()["next_cursor"]) == ([], None)
    fleet.updates.assert_not_awaited()


async def test_notice_page_projects_update_state_for_only_the_page_agents_in_one_batch(client, monkeypatch):
    shown = notice(mandatory=True)
    fleet = NoticeFleet(monkeypatch, shown, ["manage", "use", "use", "manage", "use"])
    busy, failed = fleet.agents[0], fleet.agents[1]
    elsewhere = run("cutover", agent_id=busy.id)
    history = run("failed", notice_id=shown.id, agent_id=failed.id, code="not_ready")
    fleet.updates.side_effect = None
    fleet.updates.return_value = {busy.id: (shown, elsewhere), failed.id: (shown, history)}
    page = await fleet.page(client, limit=2)
    fleet.updates.assert_awaited_once_with([busy.id, failed.id])
    for per_agent in fleet.per_agent:
        per_agent.assert_not_awaited()
    assert [
        (a["update"]["run"], a["update"]["can_upgrade"], a["update"]["required"]) for a in page.json()["agents"]
    ] == [
        ({"id": str(elsewhere.id), "state": "cutover", "failure_code": None}, True, True),
        ({"id": str(history.id), "state": "failed", "failure_code": "not_ready"}, False, True),
    ]


async def test_notice_page_cursor_belongs_to_one_notice_and_one_caller(client, actor, monkeypatch):
    fleet = NoticeFleet(monkeypatch, notice(), ["use", "use", "use"])
    cursor = (await fleet.page(client, limit=1)).json()["next_cursor"]
    elsewhere = notice()
    monkeypatch.setattr(service.openclaw_update_notice_dao, "get", AsyncMock(return_value=elsewhere))
    foreign = await client.get(f"/api/openclaw-updates/{elsewhere.id}/page", params={"limit": 1, "cursor": cursor})
    assert foreign.status_code == 400
    monkeypatch.setattr(service.openclaw_update_notice_dao, "get", AsyncMock(return_value=fleet.shown))
    assert (await fleet.page(client, limit=1, cursor=cursor)).status_code == 200
    mine = actor["user"]
    for caller in (replace(mine, id=uuid.uuid4()), replace(mine, tenant_id=uuid.uuid4())):
        actor["user"] = caller
        assert (await fleet.page(client, limit=1, cursor=cursor)).status_code == 400
    actor["user"] = mine
    for bad in ("", cursor[:-2], cursor + "A", "not-a-cursor"):
        assert (await fleet.page(client, limit=1, cursor=bad)).status_code == 400


async def test_notice_page_for_an_unknown_notice_is_404_before_its_cursor_is_read(client, monkeypatch):
    monkeypatch.setattr(service.openclaw_update_notice_dao, "get", AsyncMock(return_value=None))
    response = await client.get(f"/api/openclaw-updates/{uuid.uuid4()}/page", params={"cursor": "garbage"})
    assert response.status_code == 404
