"""Cancelling a running task pauses its goal first: PATCH, the ``update_status`` and ``delete`` tool actions.

The pause is best effort: a refused or hung one never blocks the write and leaves one task log row.
"""

import asyncio
import importlib
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.api import tasks
from app.core.domain.agents import PermissionAccessLevel
from app.core.domain.gateway import GatewayMessageStatus
from app.core.domain.tasks import TaskStatus
from app.core.security import get_current_user
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.task import TaskRecord
from app.records.user import UserRecord
from app.services import task_goal_supervisor as supervisor
from app.services.openclaw_gateway_rpc import GoalPauseOutcome, GoalPauseResult
from app.services.openclaw_turns import task_goal_conversation_id
from loop_clock_fixtures import freeze_loop_clock


def running(status: TaskStatus = TaskStatus.DOING) -> TaskRecord:
    now = datetime.now(UTC)
    task = TaskRecord(
        id=uuid4(),
        agent_id=uuid4(),
        title="Report",
        created_by=uuid4(),
        status=status,
        created_at=now,
        updated_at=now,
    )
    if status == TaskStatus.DOING:
        task.claim_token, task.lease_expires_at = uuid4(), now
    return task


def app_for(monkeypatch: pytest.MonkeyPatch, user: UserRecord, agent: AgentRecord) -> FastAPI:
    monkeypatch.setattr(tasks, "check_agent_access", AsyncMock(return_value=(agent, PermissionAccessLevel.MANAGE)))
    monkeypatch.setattr(tasks.user_dao, "get_with_identity", AsyncMock(return_value=None))
    app = FastAPI()
    app.include_router(tasks.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: user
    return app


class Writes:
    """Records the order of the pause and of the write it must precede."""

    def __init__(self) -> None:
        self.order: list[str] = []

    def stop(self) -> AsyncMock:
        async def stop(*_args: object, **_kwargs: object) -> None:
            self.order.append("stop")

        return AsyncMock(side_effect=stop)

    def write(self, name: str, result: object = None) -> AsyncMock:
        async def write(*_args: object, **_kwargs: object) -> object:
            self.order.append(name)
            return result

        return AsyncMock(side_effect=write)


async def patch_task(
    monkeypatch: pytest.MonkeyPatch, task: TaskRecord, body: dict[str, str], update: AsyncMock
) -> httpx.Response:
    user = UserRecord(id=uuid4())
    agent = AgentRecord(id=task.agent_id, name="Alex", creator_id=user.id)
    monkeypatch.setattr(tasks.task_dao, "get_for_agent", AsyncMock(return_value=task))
    monkeypatch.setattr(tasks.task_dao, "update", update)
    app = app_for(monkeypatch, user, agent)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.patch(f"/api/agents/{agent.id}/tasks/{task.id}", json=body)


async def test_patch_of_a_new_status_pauses_the_goal_before_the_write(monkeypatch: pytest.MonkeyPatch) -> None:
    task, writes = running(), Writes()
    stop = writes.stop()
    monkeypatch.setattr(supervisor, "stop_task_goal", stop)

    response = await patch_task(monkeypatch, task, {"status": "pending"}, writes.write("update", task))

    assert response.status_code == 200
    assert writes.order == ["stop", "update"]
    stop.assert_awaited_once_with(task, supervisor.CHANGED_PAUSE_NOTE)


@pytest.mark.parametrize("body", [{"title": "Renamed"}, {"status": "doing"}, {"title": "Renamed", "status": "doing"}])
async def test_patch_that_does_not_change_the_status_never_stops_a_goal(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, str]
) -> None:
    task, writes = running(), Writes()
    stop = writes.stop()
    monkeypatch.setattr(supervisor, "stop_task_goal", stop)

    response = await patch_task(monkeypatch, task, body, writes.write("update", task))

    assert response.status_code == 200
    assert writes.order == ["update"]
    stop.assert_not_awaited()


@pytest.fixture
def messages(monkeypatch: pytest.MonkeyPatch) -> tuple[AsyncMock, AsyncMock]:
    """The lookup of the attempt's start message (none by default) and the cancel of a still queued one."""
    latest, cancel = AsyncMock(return_value=None), AsyncMock(return_value=True)
    monkeypatch.setattr(supervisor.gateway_message_dao, "latest_for_conversation", latest)
    monkeypatch.setattr(supervisor.gateway_message_dao, "cancel_pending", cancel)
    return latest, cancel


def start_message(task: TaskRecord, status: GatewayMessageStatus) -> GatewayMessageRecord:
    assert task.claim_token is not None
    conversation = task_goal_conversation_id(task.id, task.claim_token)
    return GatewayMessageRecord(uuid4(), task.agent_id, "objective", status, conversation_id=conversation)


async def test_a_pause_that_failed_still_lets_the_patch_succeed_and_is_logged(
    monkeypatch: pytest.MonkeyPatch, messages: tuple[AsyncMock, AsyncMock]
) -> None:
    task, writes = running(), Writes()
    log = AsyncMock()
    monkeypatch.setattr(supervisor.agent_dao, "get", AsyncMock(return_value=AgentRecord(task.agent_id, "A", uuid4())))
    monkeypatch.setattr(
        supervisor,
        "pause_task_goal",
        AsyncMock(return_value=GoalPauseOutcome(GoalPauseResult.FAILED, None, "guest_unavailable")),
    )
    monkeypatch.setattr(supervisor.task_log_dao, "create", log)
    update = writes.write("update", task)

    response = await patch_task(monkeypatch, task, {"status": "done"}, update)

    assert response.status_code == 200
    update.assert_awaited_once()
    log.assert_awaited_once()
    row = log.await_args
    assert row is not None
    assert row.kwargs["obj_in"]["task_id"] == task.id
    assert "guest_unavailable" in row.kwargs["obj_in"]["content"]


@pytest.fixture
def tasks_tool():
    return importlib.import_module("app.services.agent_tool_exec.tasks_tool")


async def test_update_status_pauses_the_goal_before_the_write(monkeypatch, tasks_tool, tmp_path: Path) -> None:
    task, writes = running(), Writes()
    stop = writes.stop()
    monkeypatch.setattr(supervisor, "stop_task_goal", stop)
    monkeypatch.setattr(tasks_tool.task_dao, "find_first_by_title_ilike", AsyncMock(return_value=task))
    monkeypatch.setattr(tasks_tool.task_dao, "update", writes.write("update", task))
    monkeypatch.setattr(tasks_tool, "_sync_tasks_to_file", AsyncMock())

    result = await tasks_tool._manage_tasks(
        task.agent_id, uuid4(), tmp_path, {"action": "update_status", "title": "Report", "status": "pending"}
    )

    assert result.startswith("✅ Updated")
    assert writes.order == ["stop", "update"]
    stop.assert_awaited_once_with(task, supervisor.CHANGED_PAUSE_NOTE)


async def test_update_status_to_the_same_status_never_stops_a_goal(monkeypatch, tasks_tool, tmp_path: Path) -> None:
    task, writes = running(), Writes()
    stop = writes.stop()
    monkeypatch.setattr(supervisor, "stop_task_goal", stop)
    monkeypatch.setattr(tasks_tool.task_dao, "find_first_by_title_ilike", AsyncMock(return_value=task))
    monkeypatch.setattr(tasks_tool.task_dao, "update", writes.write("update", task))
    monkeypatch.setattr(tasks_tool, "_sync_tasks_to_file", AsyncMock())

    _ = await tasks_tool._manage_tasks(
        task.agent_id, uuid4(), tmp_path, {"action": "update_status", "title": "Report", "status": "doing"}
    )

    assert writes.order == ["update"]
    stop.assert_not_awaited()


async def test_delete_pauses_the_goal_without_a_log_row_before_the_row_is_deleted(
    monkeypatch, tasks_tool, tmp_path: Path
) -> None:
    task, writes = running(), Writes()
    stop = writes.stop()
    monkeypatch.setattr(supervisor, "stop_task_goal", stop)
    monkeypatch.setattr(tasks_tool.task_dao, "find_first_by_title_ilike", AsyncMock(return_value=task))
    monkeypatch.setattr(tasks_tool.task_dao, "delete_with_logs", writes.write("delete", task))
    monkeypatch.setattr(tasks_tool, "_sync_tasks_to_file", AsyncMock())

    result = await tasks_tool._manage_tasks(task.agent_id, uuid4(), tmp_path, {"action": "delete", "title": "Report"})

    assert result == "✅ Task deleted: Report"
    assert writes.order == ["stop", "delete"]
    stop.assert_awaited_once_with(task, supervisor.DELETED_PAUSE_NOTE, log_failure=False)


@pytest.fixture
def pause(monkeypatch: pytest.MonkeyPatch, messages: tuple[AsyncMock, AsyncMock]) -> tuple[AsyncMock, AsyncMock]:
    """The pause the supervisor makes and the log row it writes when it cannot, with no start message queued."""
    paused, log = AsyncMock(return_value=GoalPauseOutcome(GoalPauseResult.PAUSED, "paused", None)), AsyncMock()
    monkeypatch.setattr(
        supervisor.agent_dao, "get", AsyncMock(side_effect=lambda agent_id: AgentRecord(agent_id, "A", uuid4()))
    )
    monkeypatch.setattr(supervisor, "pause_task_goal", paused)
    monkeypatch.setattr(supervisor.task_log_dao, "create", log)
    return paused, log


async def test_stopping_a_running_task_pauses_the_goal_of_its_claim_and_logs_nothing(pause) -> None:
    paused, log = pause
    task = running()

    await supervisor.stop_task_goal(task, "note")

    paused.assert_awaited_once()
    call = paused.await_args
    assert call is not None
    assert call.args[1:] == (task.id, task.claim_token, "note")
    log.assert_not_awaited()


@pytest.mark.parametrize("status", [TaskStatus.PENDING, TaskStatus.DONE])
async def test_a_task_that_is_not_running_has_no_goal_to_stop(pause, status: TaskStatus) -> None:
    paused, log = pause

    await supervisor.stop_task_goal(running(status=status), "note")

    paused.assert_not_awaited()
    log.assert_not_awaited()


async def test_a_doing_task_without_a_claim_has_no_goal_to_stop(pause) -> None:
    paused, _log = pause
    task = running()
    task.claim_token = None

    await supervisor.stop_task_goal(task, "note")

    paused.assert_not_awaited()


@pytest.mark.parametrize("keep_log", [True, False])
async def test_a_refused_pause_logs_one_row_unless_the_task_is_being_deleted(pause, keep_log: bool) -> None:
    paused, log = pause
    paused.return_value = GoalPauseOutcome(GoalPauseResult.FAILED, None, "guest_busy")

    await supervisor.stop_task_goal(running(), "note", log_failure=keep_log)

    assert log.await_count == (1 if keep_log else 0)


async def test_a_pause_that_raises_is_logged_and_never_propagates(pause) -> None:
    paused, log = pause
    paused.side_effect = RuntimeError("docker unreachable")

    await supervisor.stop_task_goal(running(), "note")

    log.assert_awaited_once()


async def test_a_lookup_that_fails_is_a_failed_pause_and_never_propagates(monkeypatch, pause) -> None:
    _paused, log = pause
    monkeypatch.setattr(supervisor.agent_dao, "get", AsyncMock(side_effect=RuntimeError("pool gone")))

    await supervisor.stop_task_goal(running(), "note")

    log.assert_awaited_once()


async def test_a_log_row_that_cannot_be_written_never_fails_the_caller(pause) -> None:
    paused, log = pause
    paused.return_value = GoalPauseOutcome(GoalPauseResult.FAILED, None, "guest_busy")
    log.side_effect = RuntimeError("database gone")

    await supervisor.stop_task_goal(running(), "note")

    log.assert_awaited_once()


async def test_a_pause_that_outlasts_the_deadline_is_given_up_with_a_log_row(
    monkeypatch: pytest.MonkeyPatch, pause
) -> None:
    paused, log = pause
    entered = asyncio.Event()

    async def hang(*_args: object) -> GoalPauseOutcome:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    paused.side_effect = hang
    monkeypatch.setattr(supervisor, "STOP_DEADLINE_SECONDS", 0.05)

    await asyncio.wait_for(supervisor.stop_task_goal(running(), "note"), timeout=5)

    assert entered.is_set()
    log.assert_awaited_once()


async def test_a_start_still_queued_is_cancelled_so_no_pause_is_attempted_and_nothing_is_logged(
    pause, messages: tuple[AsyncMock, AsyncMock]
) -> None:
    paused, log = pause
    latest, cancel = messages
    task = running()
    queued = start_message(task, GatewayMessageStatus.PENDING)
    latest.return_value = queued

    await supervisor.stop_task_goal(task, "note")

    assert task.claim_token is not None
    latest.assert_awaited_once_with(task.agent_id, task_goal_conversation_id(task.id, task.claim_token))
    cancel.assert_awaited_once_with(queued.id, task.agent_id, result=supervisor.START_CANCELLED_RESULT)
    paused.assert_not_awaited()
    log.assert_not_awaited()


async def test_a_start_the_dispatcher_claimed_meanwhile_falls_through_to_a_pause(
    pause, messages: tuple[AsyncMock, AsyncMock]
) -> None:
    paused, log = pause
    latest, cancel = messages
    task = running()
    latest.return_value = start_message(task, GatewayMessageStatus.PENDING)
    cancel.return_value = False

    await supervisor.stop_task_goal(task, "note")

    cancel.assert_awaited_once()
    paused.assert_awaited_once()
    log.assert_not_awaited()


async def test_no_goal_while_the_start_is_delivered_asks_again_until_the_goal_shows(
    monkeypatch: pytest.MonkeyPatch, pause, messages: tuple[AsyncMock, AsyncMock]
) -> None:
    paused, log = pause
    latest, cancel = messages
    task = running()
    latest.return_value = start_message(task, GatewayMessageStatus.DELIVERED)
    nothing = GoalPauseOutcome(GoalPauseResult.NO_GOAL, None, None)
    paused.side_effect = [nothing, nothing, GoalPauseOutcome(GoalPauseResult.PAUSED, "paused", None)]
    naps: list[float] = []

    async def nap(seconds: float) -> None:
        naps.append(seconds)

    monkeypatch.setattr(supervisor.anyio, "sleep", nap)

    await supervisor.stop_task_goal(task, "note")

    assert paused.await_count == 3
    assert naps == [supervisor.START_RETRY_SECONDS] * 2
    cancel.assert_not_awaited()
    log.assert_not_awaited()


async def test_no_goal_retries_if_dispatch_reclaims_the_start_before_cancellation(
    monkeypatch: pytest.MonkeyPatch, pause: tuple[AsyncMock, AsyncMock], messages: tuple[AsyncMock, AsyncMock]
) -> None:
    paused, log = pause
    latest, cancel = messages
    task = running()
    queued = start_message(task, GatewayMessageStatus.PENDING)
    latest.side_effect = [RuntimeError("lookup unavailable"), queued]
    cancel.return_value = False
    stopped = GoalPauseOutcome(GoalPauseResult.PAUSED, "paused", None)
    paused.side_effect = [GoalPauseOutcome(GoalPauseResult.NO_GOAL, None, None), stopped]
    nap = AsyncMock()
    monkeypatch.setattr(supervisor.anyio, "sleep", nap)

    assert await supervisor.stop_task_goal(task, "note") == stopped
    cancel.assert_awaited_once_with(queued.id, task.agent_id, result=supervisor.START_CANCELLED_RESULT)
    nap.assert_awaited_once_with(supervisor.START_RETRY_SECONDS)
    log.assert_not_awaited()


@pytest.mark.parametrize("finished", [GatewayMessageStatus.COMPLETED, None])
async def test_no_goal_with_no_start_in_flight_returns_quietly(
    monkeypatch: pytest.MonkeyPatch, pause, messages: tuple[AsyncMock, AsyncMock], finished: GatewayMessageStatus | None
) -> None:
    paused, log = pause
    latest, _cancel = messages
    task = running()
    latest.return_value = None if finished is None else start_message(task, finished)
    paused.return_value = GoalPauseOutcome(GoalPauseResult.NO_GOAL, None, None)
    nap = AsyncMock()
    monkeypatch.setattr(supervisor.anyio, "sleep", nap)

    await supervisor.stop_task_goal(task, "note")

    paused.assert_awaited_once()
    nap.assert_not_awaited()
    log.assert_not_awaited()


@pytest.mark.parametrize("keep_log", [True, False])
async def test_a_deadline_while_the_start_is_in_flight_logs_that_row_only_when_asked_to(
    monkeypatch: pytest.MonkeyPatch, pause, messages: tuple[AsyncMock, AsyncMock], keep_log: bool
) -> None:
    paused, log = pause
    latest, _cancel = messages
    task = running()
    latest.return_value = start_message(task, GatewayMessageStatus.DELIVERED)
    paused.return_value = GoalPauseOutcome(GoalPauseResult.NO_GOAL, None, None)
    clock = freeze_loop_clock(monkeypatch)
    naps: list[float] = []

    async def nap(seconds: float) -> None:
        naps.append(seconds)
        assert len(naps) < 100, "the stop deadline never fired"
        await clock.advance(seconds)

    monkeypatch.setattr(supervisor.anyio, "sleep", nap)

    await supervisor.stop_task_goal(task, "note", log_failure=keep_log)

    assert sum(naps) >= supervisor.STOP_DEADLINE_SECONDS
    if keep_log:
        log.assert_awaited_once_with(obj_in={"task_id": task.id, "content": supervisor.STOP_IN_FLIGHT_LOG})
    else:
        log.assert_not_awaited()


async def test_a_queued_start_lookup_that_fails_still_pauses_the_goal_and_logs_nothing(
    pause, messages: tuple[AsyncMock, AsyncMock]
) -> None:
    paused, log = pause
    latest, cancel = messages
    latest.side_effect = RuntimeError("pool gone")

    await supervisor.stop_task_goal(running(), "note")

    paused.assert_awaited_once()
    cancel.assert_not_awaited()
    log.assert_not_awaited()


async def test_a_queued_start_lookup_that_fails_still_logs_the_row_of_a_pause_that_failed(
    pause, messages: tuple[AsyncMock, AsyncMock]
) -> None:
    paused, log = pause
    latest, _cancel = messages
    latest.side_effect = RuntimeError("pool gone")
    paused.return_value = GoalPauseOutcome(GoalPauseResult.FAILED, None, "guest_busy")

    await supervisor.stop_task_goal(running(), "note")

    paused.assert_awaited_once()
    log.assert_awaited_once()
    row = log.await_args
    assert row is not None
    assert "guest_busy" in row.kwargs["obj_in"]["content"]


async def test_a_start_lookup_that_fails_after_no_goal_is_a_failed_stop_that_never_propagates(
    pause, messages: tuple[AsyncMock, AsyncMock]
) -> None:
    paused, log = pause
    latest, _cancel = messages
    latest.side_effect = [None, RuntimeError("pool gone")]
    paused.return_value = GoalPauseOutcome(GoalPauseResult.NO_GOAL, None, None)

    await supervisor.stop_task_goal(running(), "note")

    paused.assert_awaited_once()
    log.assert_awaited_once()
    row = log.await_args
    assert row is not None
    assert "start_lookup_failed" in row.kwargs["obj_in"]["content"]
