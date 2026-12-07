"""The subscription renewal loop: when it beats, how it backs off, how often it passes (no database)."""

import asyncio
from collections.abc import Callable

import pytest
from psycopg import OperationalError
from redis.exceptions import RedisError

from app.config import get_settings
from app.db.errors import DbError
from app.services import subscription_renewal_worker as worker
from app.services.subscription_renewal import RenewalMemory, RenewalPass
from worker_progress_fixtures import WorkerHTTP, worker_http

__all__ = ["worker_http"]


class Passes:
    """Scripted ``run_renewal_pass`` outcomes: an exception is raised, a result is returned."""

    def __init__(self, *outcomes: RenewalPass | Exception, takes: Callable[[], None] | None = None) -> None:
        self.outcomes: list[RenewalPass | Exception] = list(outcomes)
        self.memories: list[RenewalMemory] = []
        self.takes: Callable[[], None] | None = takes

    async def __call__(self, memory: RenewalMemory) -> RenewalPass:
        self.memories.append(memory)
        if self.takes is not None:
            self.takes()
        outcome = self.outcomes.pop(0) if self.outcomes else RenewalPass()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    @property
    def calls(self) -> int:
        return len(self.memories)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP) -> list[float]:
    recorded: list[float] = []

    async def paced(seconds: float) -> None:
        recorded.append(seconds)
        await worker_http.pacing.wait(seconds)

    monkeypatch.setattr(worker, "sleep", paced)
    return recorded


def start(monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, passes: Passes) -> asyncio.Task[object]:
    monkeypatch.setattr(worker, "run_renewal_pass", passes)
    return worker_http.start_loop(
        "subscription_renewal",
        worker.start_subscription_renewal_worker(),
        budget_seconds=worker.progress_budget_seconds(),
    )


def test_the_interval_defaults_to_five_minutes_and_the_budget_adds_one_renewal_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert get_settings().SUBSCRIPTION_RENEWAL_INTERVAL_SECONDS == 300.0
    monkeypatch.setattr(get_settings(), "SUBSCRIPTION_RENEWAL_INTERVAL_SECONDS", 120.0)

    assert worker.progress_budget_seconds() == 120.0 + worker.RENEWAL_CALL_ALLOWANCE_SECONDS


async def test_a_finished_pass_beats_and_the_loop_sleeps_the_interval(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
) -> None:
    # Given a loop whose first pass renewed a login and took almost the whole budget.
    budget = worker.progress_budget_seconds()

    def long_pass() -> None:
        worker_http.pacing.now += budget - 10

    passes = Passes(RenewalPass(renewed=1, reconciled=1), takes=long_pass)
    task = start(monkeypatch, worker_http, passes)

    # When the pass finishes.
    await worker_http.pacing.paused()

    # Then it sleeps the configured interval and the finish counted as a beat: a minute later the loop is still live
    # although the whole budget has passed since it started.
    assert passes.calls == 1
    assert sleeps == [get_settings().SUBSCRIPTION_RENEWAL_INTERVAL_SECONDS]
    worker_http.pacing.now += 100
    await worker_http.ready(expected=True)
    await worker_http.pacing.step()
    assert passes.calls == 2
    assert not task.done()


async def test_the_configured_interval_is_the_sleep_between_passes(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
) -> None:
    # Given a shorter interval.
    monkeypatch.setattr(get_settings(), "SUBSCRIPTION_RENEWAL_INTERVAL_SECONDS", 45.0)
    _ = start(monkeypatch, worker_http, Passes())

    # When the pass finishes.
    await worker_http.pacing.paused()

    # Then the loop waits that long.
    assert sleeps == [45.0]


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(DbError("down"), id="database"),
        pytest.param(OperationalError("down"), id="psycopg"),
        pytest.param(RedisError("down"), id="redis"),
        pytest.param(OSError("down"), id="os"),
    ],
)
async def test_an_infrastructure_error_backs_off_without_beating_then_recovers(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float], failure: Exception
) -> None:
    # Given two failing passes and then a good one.
    passes = Passes(failure, failure)
    task = start(monkeypatch, worker_http, passes)

    # When the budget runs out while the pass keeps failing.
    await worker_http.pacing.paused()
    worker_http.pacing.now += worker.progress_budget_seconds() + 1
    await worker_http.ready(expected=False)
    await worker_http.pacing.step()
    await worker_http.ready(expected=False)
    assert not task.done()
    await worker_http.pacing.step()

    # Then the retries back off in place without a beat, and the finished pass beats again.
    await worker_http.ready(expected=True)
    assert sleeps == [
        worker.DB_RETRY_BASE_SECONDS,
        worker.DB_RETRY_BASE_SECONDS * 2,
        get_settings().SUBSCRIPTION_RENEWAL_INTERVAL_SECONDS,
    ]
    assert passes.calls == 3


async def test_one_memory_lives_across_passes_and_retries(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
) -> None:
    # Given a failed pass followed by two good ones.
    passes = Passes(DbError("down"))
    _ = start(monkeypatch, worker_http, passes)
    await worker_http.pacing.paused()
    await worker_http.pacing.step()
    await worker_http.pacing.step()

    # Then every pass got the same memory, so what one reconciled the next does not repeat.
    assert passes.calls == 3
    assert len({id(memory) for memory in passes.memories}) == 1
