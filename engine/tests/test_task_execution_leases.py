"""The start of a task goal gives the claim back, token-fenced and with its reason, and never settles the task.

Settling belongs to the task goal supervisor; the worker-role loop only returns lapsed leases to pending.
"""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.domain.tasks import TaskType
from app.db.errors import DbError
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.openclaw_dispatch import PreparedOpenClawMessage
from app.records.task import RecoveredTask, TaskClaim, TaskRecord
from app.services import llm, task_executor, task_lease
from app.services.llm import caller
from worker_progress_fixtures import WorkerHTTP, worker_http

__all__ = ["worker_http"]


@pytest.fixture
def execution(monkeypatch: pytest.MonkeyPatch):
    task = TaskRecord(id=uuid4(), agent_id=uuid4(), created_by=uuid4(), title="Ship")
    claim = TaskClaim(task.id, uuid4())
    task.claim_token = claim.token
    agent = AgentRecord(task.agent_id, "Agent", task.created_by)
    claim_task = AsyncMock(return_value=claim)
    monkeypatch.setattr(task_executor, "claim_task", claim_task)
    monkeypatch.setattr(task_executor.task_dao, "get_for_agent", AsyncMock(return_value=task))
    monkeypatch.setattr(task_executor.task_dao, "get", AsyncMock(return_value=task))
    monkeypatch.setattr(task_executor.agent_dao, "get", AsyncMock(return_value=agent))
    prepared = PreparedOpenClawMessage(agent, "Ship", None, "grok/model", "primary")
    monkeypatch.setattr(task_executor, "prepare_openclaw_message", AsyncMock(return_value=prepared))
    monkeypatch.setattr(
        task_executor,
        "enqueue_prepared_openclaw_message",
        AsyncMock(return_value=GatewayMessageRecord(uuid4(), agent.id, "Ship")),
    )
    monkeypatch.setattr(task_executor.task_dao, "lock_goal_start", AsyncMock(return_value=True))
    monkeypatch.setattr(task_executor.task_log_dao, "create", AsyncMock())
    monkeypatch.setattr(task_executor, "connection_ctx", _no_transaction)
    model = AsyncMock(side_effect=AssertionError("starting a task goal must not call a model in the engine"))
    monkeypatch.setattr(llm, "call_agent_llm_with_tools", model)
    monkeypatch.setattr(caller, "call_agent_llm_with_tools", model)
    released = AsyncMock(return_value=True)
    completed = AsyncMock(return_value=True)
    monkeypatch.setattr(task_executor.task_dao, "release", released)
    monkeypatch.setattr(task_executor.task_dao, "complete", completed)
    return task, claim, claim_task, released, completed


@asynccontextmanager
async def _no_transaction():
    yield


@pytest.mark.parametrize("task_type", list(TaskType))
async def test_a_started_goal_is_neither_released_nor_completed(execution, task_type):
    task, _claim, _claim_task, released, completed = execution
    task.type = task_type

    await task_executor.execute_task(task.id, task.agent_id)

    released.assert_not_awaited()
    completed.assert_not_awaited()


@pytest.mark.parametrize("task_type", list(TaskType))
@pytest.mark.parametrize("failure", ["agent", "prepare", "enqueue"])
async def test_failed_start_releases_both_task_types_once_with_reason(monkeypatch, execution, task_type, failure):
    task, claim, _claim_task, released, completed = execution
    task.type = task_type
    match failure:
        case "agent":
            monkeypatch.setattr(task_executor.agent_dao, "get", AsyncMock(return_value=None))
            reason = "Digital employee not found"
        case "prepare":
            monkeypatch.setattr(
                task_executor, "prepare_openclaw_message", AsyncMock(side_effect=RuntimeError("model bad"))
            )
            reason = "Could not start the goal: model bad"
        case "enqueue":
            monkeypatch.setattr(
                task_executor, "enqueue_prepared_openclaw_message", AsyncMock(side_effect=RuntimeError("queue bad"))
            )
            reason = "Could not start the goal: queue bad"
        case _:
            pytest.fail("unknown test scenario")

    await task_executor.execute_task(task.id, task.agent_id)

    released.assert_awaited_once_with(claim, log=f"❌ {reason}")
    completed.assert_not_awaited()


@pytest.mark.parametrize("task_type", list(TaskType))
async def test_cancellation_releases_claim_and_propagates(monkeypatch, execution, task_type):
    task, claim, _claim_task, released, completed = execution
    task.type = task_type
    started = asyncio.Event()

    async def prepare(**_kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(task_executor, "prepare_openclaw_message", prepare)
    run = asyncio.create_task(task_executor.execute_task(task.id, task.agent_id))
    await asyncio.wait_for(started.wait(), timeout=2)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    released.assert_awaited_once_with(claim, log="❌ The goal start was cancelled before it was queued")
    completed.assert_not_awaited()


async def test_losing_entry_claim_never_starts_agent_or_goal(monkeypatch, execution):
    task, _claim, claim_task, released, completed = execution
    claim_task.return_value = None
    agent = AsyncMock()
    prepare = AsyncMock()
    monkeypatch.setattr(task_executor.agent_dao, "get", agent)
    monkeypatch.setattr(task_executor, "prepare_openclaw_message", prepare)

    await task_executor.execute_task(task.id, task.agent_id)

    claim_task.assert_awaited_once_with(task.id, task.agent_id)
    agent.assert_not_awaited()
    prepare.assert_not_awaited()
    released.assert_not_awaited()
    completed.assert_not_awaited()


async def test_a_preclaimed_start_does_not_claim_again(execution):
    task, claim, claim_task, released, _completed = execution

    await task_executor.execute_task(task.id, task.agent_id, claim)

    claim_task.assert_not_awaited()
    released.assert_not_awaited()


async def test_a_claim_lost_before_the_start_never_prepares_a_goal_or_releases(monkeypatch, execution):
    task, _claim, _claim_task, released, completed = execution
    prepare = AsyncMock()
    monkeypatch.setattr(task_executor, "prepare_openclaw_message", prepare)

    await task_executor.execute_task(task.id, task.agent_id, TaskClaim(task.id, uuid4()))

    prepare.assert_not_awaited()
    released.assert_not_awaited()
    completed.assert_not_awaited()


async def test_a_release_the_database_refuses_is_left_to_lease_recovery(monkeypatch, execution):
    task, claim, _claim_task, released, _completed = execution
    monkeypatch.setattr(task_executor.agent_dao, "get", AsyncMock(return_value=None))
    released.side_effect = DbError("database unavailable")

    await task_executor.execute_task(task.id, task.agent_id)

    released.assert_awaited_once_with(claim, log="❌ Digital employee not found")


async def test_recovery_drains_batches_without_executing_tasks(monkeypatch):
    recovered = AsyncMock(
        side_effect=[
            [RecoveredTask(uuid4(), None, uuid4()), RecoveredTask(uuid4(), None, uuid4())],
            [RecoveredTask(uuid4(), None, uuid4())],
        ]
    )
    execute = AsyncMock(side_effect=AssertionError("recovery must not rerun"))
    monkeypatch.setattr(task_lease, "RECOVERY_BATCH", 2)
    monkeypatch.setattr(task_lease.task_dao, "recover_expired", recovered)
    monkeypatch.setattr(task_executor, "execute_task", execute)

    assert await task_lease.recover_expired_leases() == 3
    execute.assert_not_awaited()


async def test_idle_recovery_passes_beat_so_readiness_outlives_the_budget(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    # Given the recovery loop as a budgeted worker loop with nothing to recover.
    monkeypatch.setattr(task_lease.task_dao, "recover_expired", AsyncMock(return_value=[]))
    monkeypatch.setattr(task_lease.anyio, "sleep", worker_http.pacing.wait)
    task = worker_http.start_loop(
        "task_lease_recovery", task_lease.task_lease_recovery_loop(), budget_seconds=task_lease.PROGRESS_BUDGET_SECONDS
    )
    await worker_http.pacing.paused()
    # When four idle passes carry the clock past the budget.
    for _ in range(4):
        await worker_http.pacing.step()
        # Then each finished pass has beaten.
        await worker_http.ready(expected=True)
    assert not task.done()


async def test_failed_recovery_pass_does_not_beat_so_readiness_goes_stale_then_recovers(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    # Given a healthy first pass, then a database that rejects the recovery write.
    recover = AsyncMock(return_value=[])
    monkeypatch.setattr(task_lease.task_dao, "recover_expired", recover)
    monkeypatch.setattr(task_lease.anyio, "sleep", worker_http.pacing.wait)
    task = worker_http.start_loop(
        "task_lease_recovery", task_lease.task_lease_recovery_loop(), budget_seconds=task_lease.PROGRESS_BUDGET_SECONDS
    )
    await worker_http.pacing.paused()
    recover.side_effect = DbError("recovery write failed")
    # When failing passes alone carry the clock past the budget.
    for _ in range(4):
        await worker_http.pacing.step()
    # Then readiness fails while health holds and the loop keeps running.
    await worker_http.ready(expected=False)
    assert not task.done()
    # And the next successful pass beats.
    recover.side_effect = None
    await worker_http.pacing.step()
    await worker_http.ready(expected=True)
