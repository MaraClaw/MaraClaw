"""A started task never queues a goal on a busy agent, and a refused trigger says why."""

import importlib
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.api import background_tasks, tasks
from app.core.domain.agents import PermissionAccessLevel
from app.core.domain.tasks import TaskStatus
from app.core.security import get_current_user
from app.records.agent import AgentRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.task import TaskRecord
from app.records.user import UserRecord
from app.services import task_executor, task_lease

ALREADY_RUNNING = "This task is already running. Wait for it to finish before retrying."


def _task(user: UserRecord, agent: AgentRecord) -> TaskRecord:
    now = datetime.now(UTC)
    return TaskRecord(id=uuid4(), agent_id=agent.id, title="Report", created_by=user.id, created_at=now, updated_at=now)


def _app(monkeypatch: pytest.MonkeyPatch, user: UserRecord, agent: AgentRecord) -> FastAPI:
    monkeypatch.setattr(tasks, "check_agent_access", AsyncMock(return_value=(agent, PermissionAccessLevel.MANAGE)))
    monkeypatch.setattr(tasks.user_dao, "get_with_identity", AsyncMock(return_value=None))
    app = FastAPI()
    app.include_router(tasks.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: user
    return app


def _no_schedule(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    scheduled: list[str] = []

    def schedule(work: Coroutine[object, object, None], name: str) -> None:
        scheduled.append(name)
        work.close()

    monkeypatch.setattr(background_tasks, "schedule_background_task", schedule)
    return scheduled


async def test_create_on_a_busy_agent_leaves_the_task_pending_with_a_log_row_and_schedules_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = UserRecord(id=uuid4())
    agent = AgentRecord(id=uuid4(), name="Alex", creator_id=user.id)
    task = _task(user, agent)
    claim, execute, log = AsyncMock(return_value=None), AsyncMock(), AsyncMock()
    scheduled = _no_schedule(monkeypatch)
    monkeypatch.setattr(tasks.task_dao, "create", AsyncMock(return_value=task))
    monkeypatch.setattr(tasks.task_log_dao, "create", log)
    monkeypatch.setattr(task_lease, "claim_task", claim)
    monkeypatch.setattr(task_executor, "execute_task", execute)
    app = _app(monkeypatch, user, agent)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/agents/{agent.id}/tasks/", json={"title": "Report"})

    assert response.status_code == 201
    assert response.json()["status"] == TaskStatus.PENDING
    claim.assert_awaited_once_with(task.id, agent.id)
    log.assert_awaited_once_with(obj_in={"task_id": task.id, "content": task_lease.BUSY_AGENT_LOG})
    execute.assert_not_called()
    assert scheduled == []


async def test_a_started_create_writes_no_waiting_row(monkeypatch: pytest.MonkeyPatch) -> None:
    user = UserRecord(id=uuid4())
    agent = AgentRecord(id=uuid4(), name="Alex", creator_id=user.id)
    task = _task(user, agent)
    log = AsyncMock()
    scheduled = _no_schedule(monkeypatch)
    monkeypatch.setattr(tasks.task_dao, "create", AsyncMock(return_value=task))
    monkeypatch.setattr(tasks.task_log_dao, "create", log)
    monkeypatch.setattr(task_lease, "claim_task", AsyncMock(return_value=task_lease.TaskClaim(task.id, uuid4())))
    monkeypatch.setattr(task_executor, "execute_task", AsyncMock())
    app = _app(monkeypatch, user, agent)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/agents/{agent.id}/tasks/", json={"title": "Report"})

    assert response.status_code == 201
    log.assert_not_awaited()
    assert scheduled == ["execute task"]


async def test_tool_create_on_a_busy_agent_logs_why_and_schedules_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tasks_tool = importlib.import_module("app.services.agent_tool_exec.tasks_tool")
    agent_id, user_id, task_id = uuid4(), uuid4(), uuid4()
    log, execute = AsyncMock(), AsyncMock()
    scheduled: list[str] = []

    class Transaction:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_exc: object) -> None:
            return None

    def schedule(work: Coroutine[object, object, None], name: str) -> None:
        scheduled.append(name)
        work.close()

    created = AsyncMock(return_value=TaskRecord(id=task_id, agent_id=agent_id, title="Ship", created_by=user_id))
    monkeypatch.setattr(tasks_tool.task_dao, "create", created)
    monkeypatch.setattr(tasks_tool.task_log_dao, "create", log)
    monkeypatch.setattr(tasks_tool, "connection_ctx", Transaction)
    monkeypatch.setattr(tasks_tool, "_sync_tasks_to_file", AsyncMock())
    monkeypatch.setattr(tasks_tool, "schedule_background_task", schedule)
    monkeypatch.setattr(task_lease, "claim_task", AsyncMock(return_value=None))
    monkeypatch.setattr(task_executor, "execute_task", execute)

    result = await tasks_tool._manage_tasks(agent_id, user_id, tmp_path, {"action": "create", "title": "Ship"})

    assert result.startswith("✅ Task created: Ship")
    assert "auto-execution started" not in result
    log.assert_awaited_once_with(obj_in={"task_id": task_id, "content": task_lease.BUSY_AGENT_LOG})
    execute.assert_not_called()
    assert scheduled == []


async def test_trigger_of_a_running_task_keeps_its_409_body(monkeypatch: pytest.MonkeyPatch) -> None:
    user = UserRecord(id=uuid4())
    agent = AgentRecord(id=uuid4(), name="Alex", creator_id=user.id)
    task = _task(user, agent)
    running = _task(user, agent)
    running.id = task.id
    running.status, running.claim_token = TaskStatus.DOING, uuid4()
    running.lease_expires_at = datetime.now(UTC) + timedelta(minutes=30)
    scheduled = _no_schedule(monkeypatch)
    monkeypatch.setattr(tasks.task_dao, "get_for_agent", AsyncMock(side_effect=[task, running]))
    monkeypatch.setattr(task_lease, "claim_task", AsyncMock(return_value=None))
    app = _app(monkeypatch, user, agent)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/agents/{agent.id}/tasks/{task.id}/trigger")

    assert response.status_code == 409
    assert response.json()["detail"] == ALREADY_RUNNING
    assert scheduled == []


@pytest.mark.parametrize(
    ("tier", "limit"),
    [
        pytest.param(None, 1, id="no-organization"),
        pytest.param(OrganizationPlanId.PRO, 1, id="pro"),
        pytest.param(OrganizationPlanId.ULTRA, 3, id="ultra"),
    ],
)
@pytest.mark.parametrize("current", ["pending", "lapsed-lease"])
async def test_trigger_on_a_busy_agent_returns_a_409_naming_the_task_goal_limit(
    monkeypatch: pytest.MonkeyPatch, tier: OrganizationPlanId | None, limit: int, current: str
) -> None:
    user = UserRecord(id=uuid4())
    agent = AgentRecord(id=uuid4(), name="Alex", creator_id=user.id, tenant_id=None if tier is None else uuid4())
    task = _task(user, agent)
    reread = _task(user, agent)
    reread.id = task.id
    if current == "lapsed-lease":
        reread.status, reread.claim_token = TaskStatus.DOING, uuid4()
        reread.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    scheduled = _no_schedule(monkeypatch)
    execute = AsyncMock()
    monkeypatch.setattr(tasks.task_dao, "get_for_agent", AsyncMock(side_effect=[task, reread]))
    monkeypatch.setattr(task_lease, "claim_task", AsyncMock(return_value=None))
    monkeypatch.setattr(task_lease, "tier_for_tenant", AsyncMock(return_value=tier))
    monkeypatch.setattr(task_executor, "execute_task", execute)
    app = _app(monkeypatch, user, agent)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/agents/{agent.id}/tasks/{task.id}/trigger")

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail != ALREADY_RUNNING
    assert f"({limit})" in detail
    execute.assert_not_called()
    assert scheduled == []


async def test_trigger_of_a_task_deleted_while_it_was_refused_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    user = UserRecord(id=uuid4())
    agent = AgentRecord(id=uuid4(), name="Alex", creator_id=user.id)
    task = _task(user, agent)
    monkeypatch.setattr(tasks.task_dao, "get_for_agent", AsyncMock(side_effect=[task, None]))
    monkeypatch.setattr(task_lease, "claim_task", AsyncMock(return_value=None))
    app = _app(monkeypatch, user, agent)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/agents/{agent.id}/tasks/{task.id}/trigger")

    assert response.status_code == 404
