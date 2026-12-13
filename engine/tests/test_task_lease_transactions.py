import asyncio
from importlib import import_module
from typing import override
from unittest.mock import AsyncMock
from uuid import uuid4

import anyio
import pytest

from app.dao.task_dao import TaskDAO
from app.db import session
from app.records.task import RecoveredTask, TaskClaim
from app.services import task_goal_supervisor as supervisor, task_lease
from progress_fakes import FakeClock
from test_db_session import _FakeCursor, _FakePool, _FakeRawConnection
from worker_progress_fixtures import WorkerHTTP, worker_http

__all__ = ["worker_http"]


async def test_settling_owns_a_committed_transaction_even_inside_caller_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    caller, settle = _FakeRawConnection(), _FakeRawConnection()
    module = import_module("app.dao.task_dao")
    monkeypatch.setattr(session, "get_pool", lambda: _FakePool(caller))
    monkeypatch.setattr(module, "get_pool", lambda: _FakePool(settle))

    async def caller_scope() -> None:
        async with session.connection_ctx():
            await TaskDAO().release(TaskClaim(uuid4(), uuid4()), log="failed")
            assert settle.commits == 1
            assert caller.commits == 0
            raise RuntimeError("caller rolls back")

    with pytest.raises(RuntimeError, match="caller rolls back"):
        await caller_scope()
    assert caller.rollbacks == 1
    assert settle.rollbacks == 0


class _WedgedCursor(_FakeCursor):
    """A cursor whose statement never returns, as a settle caught by a shutdown."""

    @override
    async def execute(self, query: object, params: object = None) -> None:
        await super().execute(query, params)
        await asyncio.Event().wait()


class _WedgedConnection(_FakeRawConnection):
    @override
    def cursor(self) -> _FakeCursor:
        return _WedgedCursor(self)


async def test_a_settle_cut_short_by_shutdown_is_rolled_back_and_never_committed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settle = _WedgedConnection()
    monkeypatch.setattr(import_module("app.dao.task_dao"), "get_pool", lambda: _FakePool(settle))

    with anyio.move_on_after(0.1):
        _ = await TaskDAO().release(TaskClaim(uuid4(), uuid4()), log="failed")

    assert settle.executed
    assert (settle.commits, settle.rollbacks) == (0, 1)


async def test_a_cycle_runs_slices_back_to_back_while_the_walk_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    clock, walk = FakeClock(), [True, True, False]

    async def slice_() -> bool:
        clock.now += 1
        return walk.pop(0)

    slices = AsyncMock(side_effect=slice_)
    monkeypatch.setattr(task_lease, "monotonic", clock)
    monkeypatch.setattr(supervisor, "supervise_task_goals", slices)

    await task_lease.supervise_goals()

    assert slices.await_count == 3


async def test_a_cycle_starts_no_slice_after_its_budget_however_much_of_the_walk_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()

    async def slow_slice() -> bool:
        clock.now += task_lease.SUPERVISION_SLICE_SECONDS
        return True

    slices = AsyncMock(side_effect=slow_slice)
    monkeypatch.setattr(task_lease, "monotonic", clock)
    monkeypatch.setattr(supervisor, "supervise_task_goals", slices)

    await task_lease.supervise_goals()

    slices.assert_awaited_once()


async def test_lapsed_leases_are_recovered_after_every_cycle_however_slow_supervision_is(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    clock, calls = FakeClock(), []

    async def slow_slice() -> bool:
        calls.append("supervise")
        clock.now += task_lease.SUPERVISION_SLICE_SECONDS
        return True

    async def recover(**_kwargs: object) -> list[RecoveredTask]:
        calls.append("recover")
        return []

    monkeypatch.setattr(task_lease, "monotonic", clock)
    monkeypatch.setattr(supervisor, "supervise_task_goals", slow_slice)
    monkeypatch.setattr(task_lease.task_dao, "recover_expired", recover)
    monkeypatch.setattr(task_lease.anyio, "sleep", worker_http.pacing.wait)
    _ = worker_http.start_loop(
        "task_lease_recovery", task_lease.task_lease_recovery_loop(), budget_seconds=task_lease.PROGRESS_BUDGET_SECONDS
    )
    await worker_http.pacing.paused()

    for _ in range(3):
        await worker_http.pacing.step()

    assert calls == ["supervise", "recover"] * 4
