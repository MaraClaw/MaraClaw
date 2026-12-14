"""``execute_task`` starts a claimed task as an OpenClaw goal: one queued gateway message, no model call."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.domain.tasks import TaskStatus, TaskType
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.openclaw_dispatch import PreparedOpenClawMessage
from app.records.task import RecoveredTask, TaskClaim, TaskRecord
from app.services import llm, task_executor, task_lease
from app.services.llm import caller
from app.services.openclaw_model_selection import NoCompanyModelError
from app.services.openclaw_turns import is_task_goal_message, task_goal_conversation_id
from app.services.openclaw_update_gate import OpenClawUpdateGateError


@dataclass
class Start:
    task: TaskRecord
    agent: AgentRecord
    logs: list[str]
    events: list[str]
    prepared: PreparedOpenClawMessage
    queued: GatewayMessageRecord
    prepare: AsyncMock
    enqueue: AsyncMock
    model: AsyncMock


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Start:
    task = TaskRecord(id=uuid4(), agent_id=uuid4(), title="Report", created_by=uuid4())
    agent = AgentRecord(task.agent_id, "Alex", task.created_by)
    logs: list[str] = []
    events: list[str] = []
    prepared = PreparedOpenClawMessage(agent, "objective", None, "grok/model", "primary")
    queued = GatewayMessageRecord(uuid4(), agent.id, "objective", conversation_id="queued")
    prepare = AsyncMock(return_value=prepared)
    model = AsyncMock(side_effect=AssertionError("starting a task goal must not call a model in the engine"))

    async def enqueue(*_args: object, **_kwargs: object) -> GatewayMessageRecord:
        events.append("enqueue")
        return queued

    enqueue_mock = AsyncMock(side_effect=enqueue)

    async def claim(*_args: object, **_kwargs: object) -> TaskClaim | None:
        if task.claim_token is not None:
            return None
        task.claim_token = uuid4()
        task.status = TaskStatus.DOING
        return TaskClaim(task.id, task.claim_token)

    async def release(owner: TaskClaim, *, log: str) -> bool:
        if owner.token != task.claim_token:
            return False
        task.claim_token = None
        task.status = TaskStatus.PENDING
        logs.append(log)
        return True

    async def add_log(*, obj_in: dict[str, object]) -> None:
        events.append("log")
        logs.append(str(obj_in["content"]))

    async def lock_goal_start(owner: TaskClaim) -> bool:
        events.append("fence")
        return task.status is TaskStatus.DOING and owner.token == task.claim_token

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[None]:
        events.append("begin")
        yield
        events.append("commit")

    monkeypatch.setattr(task_executor, "claim_task", claim)
    monkeypatch.setattr(task_executor.task_dao, "release", release)
    monkeypatch.setattr(task_executor.task_dao, "get_for_agent", AsyncMock(return_value=task))
    monkeypatch.setattr(task_executor.task_dao, "get", AsyncMock(return_value=task))
    monkeypatch.setattr(task_executor.task_dao, "lock_goal_start", lock_goal_start)
    monkeypatch.setattr(task_executor.task_log_dao, "create", add_log)
    monkeypatch.setattr(task_executor.agent_dao, "get", AsyncMock(return_value=agent))
    monkeypatch.setattr(task_executor, "connection_ctx", transaction)
    monkeypatch.setattr(task_executor, "prepare_openclaw_message", prepare)
    monkeypatch.setattr(task_executor, "enqueue_prepared_openclaw_message", enqueue_mock)
    monkeypatch.setattr(llm, "call_agent_llm_with_tools", model)
    monkeypatch.setattr(caller, "call_agent_llm_with_tools", model)
    return Start(task, agent, logs, events, prepared, queued, prepare, enqueue_mock, model)


@pytest.mark.parametrize("task_type", [TaskType.TODO, TaskType.SUPERVISION])
async def test_start_queues_exactly_one_goal_message_and_leaves_the_task_doing(run: Start, task_type: TaskType) -> None:
    run.task.type = task_type
    await task_executor.execute_task(run.task.id, run.agent.id)

    token = run.task.claim_token
    assert token is not None
    run.prepare.assert_awaited_once_with(agent=run.agent, content="Report")
    run.enqueue.assert_awaited_once_with(
        run.prepared, conversation_id=task_goal_conversation_id(run.task.id, token), deduplicate=False
    )
    assert (run.task.status, run.task.completed_at) == (TaskStatus.DOING, None)
    assert run.logs == [f"🎯 Goal queued in the agent's guest (message {run.queued.id})"]
    run.model.assert_not_awaited()


async def test_the_queued_message_is_recognised_as_a_task_goal_start(run: Start) -> None:
    await task_executor.execute_task(run.task.id, run.agent.id)

    assert run.enqueue.await_args is not None
    kwargs = run.enqueue.await_args.kwargs
    message = GatewayMessageRecord(
        uuid4(),
        run.agent.id,
        "objective",
        conversation_id=kwargs["conversation_id"],
        sender_user_id=kwargs.get("sender_user_id"),
        sender_agent_id=kwargs.get("sender_agent_id"),
    )
    assert is_task_goal_message(message)


async def test_the_message_and_its_log_rows_commit_in_one_transaction(run: Start) -> None:
    run.task.description = "x" * task_executor.OBJECTIVE_MAX_CHARS

    await task_executor.execute_task(run.task.id, run.agent.id)

    assert run.events == ["begin", "enqueue", "fence", "log", "log", "commit"]


@pytest.mark.parametrize(
    ("description", "target", "objective"),
    [
        pytest.param(None, None, "Report", id="title-only"),
        pytest.param("Write the quarterly report", None, "Report\n\nWrite the quarterly report", id="description"),
        pytest.param(
            "Write the quarterly report",
            "Alice",
            "Report\n\nWrite the quarterly report\n\nSupervision target: Alice",
            id="supervision-target",
        ),
        pytest.param(None, "Alice", "Report\n\nSupervision target: Alice", id="target-only"),
    ],
)
async def test_objective_is_the_title_description_and_supervision_target(
    run: Start, description: str | None, target: str | None, objective: str
) -> None:
    run.task.description = description
    run.task.supervision_target_name = target

    await task_executor.execute_task(run.task.id, run.agent.id)

    run.prepare.assert_awaited_once_with(agent=run.agent, content=objective)


async def test_an_objective_over_the_limit_is_cut_with_a_marker_and_one_log_row_says_so(run: Start) -> None:
    run.task.description = "x" * 20_000

    await task_executor.execute_task(run.task.id, run.agent.id)

    assert run.prepare.await_args is not None
    content = run.prepare.await_args.kwargs["content"]
    assert len(content) == task_executor.OBJECTIVE_MAX_CHARS == 16_000
    assert content.startswith("Report\n\nxxx")
    assert content.endswith(task_executor.OBJECTIVE_TRUNCATION_MARKER)
    assert len(run.logs) == 2
    assert str(task_executor.OBJECTIVE_MAX_CHARS) in run.logs[0]
    assert all("xxx" not in log for log in run.logs)


async def test_an_objective_of_exactly_the_limit_is_sent_whole(run: Start) -> None:
    prefix = "Report\n\n"
    run.task.description = "x" * (task_executor.OBJECTIVE_MAX_CHARS - len(prefix))

    await task_executor.execute_task(run.task.id, run.agent.id)

    assert run.prepare.await_args is not None
    assert run.prepare.await_args.kwargs["content"] == prefix + run.task.description
    assert len(run.logs) == 1


@pytest.mark.parametrize("task_type", [TaskType.TODO, TaskType.SUPERVISION])
@pytest.mark.parametrize("failure", ["task", "agent", "model", "gate", "enqueue"])
async def test_a_start_failure_releases_the_claim_and_logs_the_reason(
    run: Start, monkeypatch: pytest.MonkeyPatch, task_type: TaskType, failure: str
) -> None:
    run.task.type = task_type
    reasons = {
        "task": "Task not found",
        "agent": "Digital employee not found",
        "model": "Could not start the goal: This company has no model assigned",
        "gate": "Could not start the goal: openclaw_update_required",
        "enqueue": "Could not start the goal: queue broke",
    }
    match failure:
        case "task":
            monkeypatch.setattr(task_executor.task_dao, "get_for_agent", AsyncMock(return_value=None))
        case "agent":
            monkeypatch.setattr(task_executor.agent_dao, "get", AsyncMock(return_value=None))
        case "model":
            run.prepare.side_effect = NoCompanyModelError("This company has no model assigned")
        case "gate":
            run.prepare.side_effect = OpenClawUpdateGateError("openclaw_update_required", 423)
        case "enqueue":
            run.enqueue.side_effect = RuntimeError("queue broke")
        case _:
            pytest.fail("unknown test scenario")

    await task_executor.execute_task(run.task.id, run.agent.id)

    assert (run.task.status, run.task.claim_token, run.task.completed_at) == (TaskStatus.PENDING, None, None)
    assert run.logs == [f"❌ {reasons[failure]}"]
    run.model.assert_not_awaited()


@pytest.mark.parametrize("task_type", [TaskType.TODO, TaskType.SUPERVISION])
async def test_cancellation_releases_the_claim_and_propagates(run: Start, task_type: TaskType) -> None:
    run.task.type = task_type
    started = asyncio.Event()

    async def prepare(**_kwargs: object) -> PreparedOpenClawMessage:
        started.set()
        await asyncio.Event().wait()
        return run.prepared

    run.prepare.side_effect = prepare
    execution = asyncio.create_task(task_executor.execute_task(run.task.id, run.agent.id))
    await asyncio.wait_for(started.wait(), timeout=2)
    execution.cancel()
    with pytest.raises(asyncio.CancelledError):
        await execution

    assert (run.task.status, run.task.claim_token) == (TaskStatus.PENDING, None)
    assert run.logs == ["❌ The goal start was cancelled before it was queued"]
    run.enqueue.assert_not_awaited()


async def test_a_claim_loser_starts_nothing(run: Start) -> None:
    run.task.claim_token = uuid4()
    run.task.status = TaskStatus.DOING

    await task_executor.execute_task(run.task.id, run.agent.id)

    run.prepare.assert_not_awaited()
    run.enqueue.assert_not_awaited()
    assert run.logs == []
    assert run.task.status == TaskStatus.DOING


async def test_a_preclaimed_callback_with_a_stale_token_queues_nothing_and_changes_nothing(run: Start) -> None:
    run.task.claim_token = uuid4()
    run.task.status = TaskStatus.DOING

    await task_executor.execute_task(run.task.id, run.agent.id, TaskClaim(run.task.id, uuid4()))

    run.prepare.assert_not_awaited()
    run.enqueue.assert_not_awaited()
    assert run.logs == []
    assert run.task.status == TaskStatus.DOING


async def test_recovery_does_not_execute_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    recover = AsyncMock(
        side_effect=[
            [RecoveredTask(uuid4(), None, uuid4())] * task_lease.RECOVERY_BATCH,
            [RecoveredTask(uuid4(), None, uuid4())],
        ]
    )
    execute = AsyncMock()
    monkeypatch.setattr(task_lease.task_dao, "recover_expired", recover)
    monkeypatch.setattr(task_executor, "execute_task", execute)
    assert await task_lease.recover_expired_leases() == task_lease.RECOVERY_BATCH + 1
    execute.assert_not_awaited()
