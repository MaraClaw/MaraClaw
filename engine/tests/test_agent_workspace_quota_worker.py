import asyncio
import gc
import weakref
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from psycopg import OperationalError

from app.config import get_settings
from app.db.errors import DbError
from app.records.agent import AgentRecord
from app.services import agent_workspace_quota_worker as worker
from app.services.agent_workspace_quota import LAYER_INSPECT_TIMEOUT_SECONDS, WALK_DEADLINE_SECONDS, LayerReads
from worker_progress_fixtures import Pacing, WorkerHTTP, worker_http

__all__ = ["worker_http"]


def _agents(count: int) -> list[AgentRecord]:
    return sorted(
        (
            AgentRecord(id=uuid4(), name=f"Agent {number}", creator_id=uuid4(), tenant_id=uuid4())
            for number in range(count)
        ),
        key=lambda agent: agent.id,
    )


class Directory:
    """Scripted keyset pages of agents: each call yields the next ``limit`` agents after the cursor, or raises."""

    def __init__(
        self,
        agents: list[AgentRecord],
        failures: list[Exception] | None = None,
        healthy: int = 0,
        *,
        priority: list[AgentRecord] | None = None,
        priority_failures: list[Exception] | None = None,
    ) -> None:
        self.agents: list[AgentRecord] = agents
        self.failures: list[Exception] = failures or []
        self.healthy: int = healthy
        self.cursors: list[UUID | None] = []
        self.priority: list[AgentRecord] = priority or []
        self.priority_failures: list[Exception] = priority_failures or []
        self.priority_cursors: list[UUID | None] = []
        self.pass_starts: list[datetime] = []

    async def list_workspace_quota_priority_page(
        self, after_id: UUID | None, limit: int, pass_started: datetime
    ) -> list[AgentRecord]:
        self.priority_cursors.append(after_id)
        self.pass_starts.append(pass_started)
        if self.priority_failures:
            raise self.priority_failures.pop(0)
        return [agent for agent in self.priority if after_id is None or agent.id > after_id][:limit]

    async def list_workspace_quota_due_page(
        self, after_id: UUID | None, limit: int, pass_started: datetime
    ) -> list[AgentRecord]:
        self.cursors.append(after_id)
        self.pass_starts.append(pass_started)
        if self.failures and len(self.cursors) > self.healthy:
            raise self.failures.pop(0)
        asked = {agent.id for agent in self.priority}
        others = [agent for agent in self.agents if agent.id not in asked]
        return [agent for agent in others if after_id is None or agent.id > after_id][:limit]


T0 = datetime(2026, 12, 1, tzinfo=UTC)


class Instants:
    """Stands in for ``datetime`` in the worker module: the application clock is the paced clock counted from ``T0``."""

    def __init__(self, pacing: Pacing) -> None:
        self.pacing: Pacing = pacing

    def now(self, _tz: tzinfo | None = None) -> datetime:
        return T0 + timedelta(seconds=self.pacing.now)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP) -> Instants:
    instants = Instants(worker_http.pacing)
    monkeypatch.setattr(worker, "datetime", instants)
    return instants


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, clock: Instants) -> list[float]:
    recorded: list[float] = []

    async def paced(seconds: float) -> None:
        recorded.append(seconds)
        await worker_http.pacing.wait(seconds)

    monkeypatch.setattr(worker, "sleep", paced)
    monkeypatch.setattr(worker, "PAGE_SIZE", 2)
    monkeypatch.setattr(get_settings(), "AGENT_WORKSPACE_QUOTA_CONCURRENCY", 1)
    return recorded


def start(
    monkeypatch: pytest.MonkeyPatch,
    worker_http: WorkerHTTP,
    directory: Directory,
    measured: list[UUID],
    *,
    fail_on: UUID | None = None,
    layer_reads: list[LayerReads] | None = None,
    spend: Callable[[int], float] | None = None,
    park_on: int | None = None,
) -> asyncio.Task[object]:
    """Start the worker; ``spend`` maps a measurement number (across passes) to the paced-clock seconds it takes."""

    async def measure(agent: AgentRecord, layers: LayerReads) -> None:
        measured.append(agent.id)
        number = len(measured)
        if layer_reads is not None:
            layer_reads.append(layers)
        if spend is not None:
            worker_http.pacing.now += spend(number)
        if park_on == number:
            await worker_http.pacing.wait(0.0)
        if agent.id == fail_on:
            raise OSError("walk failed")

    monkeypatch.setattr(worker, "agent_dao", directory)
    monkeypatch.setattr(worker, "measure_agent", measure)
    return worker_http.start_loop(
        "agent_workspace_quota",
        worker.start_agent_workspace_quota_worker(),
        budget_seconds=worker.progress_budget_seconds(),
    )


@pytest.mark.parametrize(
    ("concurrency", "agents_per_lane"),
    [(1, 50), (4, 13), (7, 8), (32, 2)],
    ids=["serial", "default", "uneven", "widest"],
)
def test_budget_is_one_interval_plus_one_page_of_agents_each_lane_taking_its_share_at_their_bound(
    monkeypatch: pytest.MonkeyPatch, concurrency: int, agents_per_lane: int
):
    monkeypatch.setattr(get_settings(), "AGENT_WORKSPACE_QUOTA_INTERVAL_SECONDS", 1800.0)
    monkeypatch.setattr(get_settings(), "AGENT_WORKSPACE_QUOTA_CONCURRENCY", concurrency)

    assert (
        worker.progress_budget_seconds() == 1800.0 + worker.PAGE_READ_SECONDS + agents_per_lane * worker.AGENT_SECONDS
    )
    assert worker.AGENT_SECONDS >= WALK_DEADLINE_SECONDS + LAYER_INSPECT_TIMEOUT_SECONDS


async def test_a_pass_pages_every_agent_in_id_order_then_beats_and_sleeps_the_interval(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
):
    # Given five agents and a page size of two.
    agents = _agents(5)
    directory, measured = Directory(agents), []
    task = start(monkeypatch, worker_http, directory, measured)
    # When the first pass completes and the loop sleeps.
    await worker_http.pacing.paused()
    # Then every agent was measured once in id order, each page resumed after the last id, and the pass slept the interval.
    assert measured == [agent.id for agent in agents]
    assert directory.cursors == [None, agents[1].id, agents[3].id]
    assert sleeps == [get_settings().AGENT_WORKSPACE_QUOTA_INTERVAL_SECONDS]
    worker_http.pacing.now += worker.progress_budget_seconds() - 1
    await worker_http.ready(expected=True)
    # And the next pass starts again from the beginning.
    await worker_http.pacing.step()
    assert directory.cursors[3:] == [None, agents[1].id, agents[3].id]
    assert not task.done()


async def test_every_agent_of_a_pass_shares_one_layer_read_state_and_the_next_pass_starts_fresh(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
):
    agents = _agents(5)
    directory, measured, seen = Directory(agents), [], []
    _ = start(monkeypatch, worker_http, directory, measured, layer_reads=seen)
    await worker_http.pacing.paused()

    assert len(seen) == 5
    assert all(layers is seen[0] for layers in seen)

    await worker_http.pacing.step()

    assert len(seen) == 10
    assert all(layers is seen[5] for layers in seen[5:])
    assert seen[5] is not seen[0]
    assert not seen[5].unavailable


async def test_a_page_with_a_failed_agent_still_beats_and_a_page_held_past_the_budget_turns_the_loop_stale(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
):
    # Given a first page whose last agent takes a long time and fails, and a second page that never finishes.
    agents = _agents(4)
    measured: list[UUID] = []
    task = start(
        monkeypatch,
        worker_http,
        Directory(agents),
        measured,
        fail_on=agents[1].id,
        spend=lambda number: 1000.0 if number == 2 else 0.0,
        park_on=3,
    )
    await worker_http.pacing.paused()
    # Then the first page's beat is what the second page is measured from.
    assert measured == [agent.id for agent in agents[:3]]
    worker_http.pacing.now += worker.progress_budget_seconds() - 1
    await worker_http.ready(expected=True)
    # And once the held page passes the budget the loop turns stale without being cancelled.
    worker_http.pacing.now += 2
    await worker_http.ready(expected=False)
    assert not task.done()


async def test_a_database_retry_after_a_completed_page_never_beats(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
):
    # Given a first page that beat, then two failing page reads before a healthy one.
    directory = Directory(_agents(3), [DbError("down"), OperationalError("down")], healthy=1)
    _ = start(monkeypatch, worker_http, directory, [], spend=lambda number: 1000.0 if number == 1 else 0.0)
    await worker_http.pacing.paused()
    # When the retries run past the budget of the first page's beat.
    worker_http.pacing.now += worker.progress_budget_seconds() - 1
    await worker_http.ready(expected=True)
    await worker_http.pacing.step(2.0)
    # Then the retries did not beat, and the next completed page does.
    await worker_http.ready(expected=False)
    await worker_http.pacing.step(0.0)
    await worker_http.ready(expected=True)
    assert sleeps == [
        worker.DB_RETRY_BASE_SECONDS,
        worker.DB_RETRY_BASE_SECONDS * 2,
        get_settings().AGENT_WORKSPACE_QUOTA_INTERVAL_SECONDS,
    ]


async def test_one_agents_failure_is_logged_and_the_pass_still_completes(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
):
    # Given the middle agent's measurement fails.
    agents = _agents(3)
    directory, measured = Directory(agents), []
    task = start(monkeypatch, worker_http, directory, measured, fail_on=agents[1].id)
    # When the pass runs.
    await worker_http.pacing.paused()
    # Then the remaining agents were still measured and the completed pass beat.
    assert measured == [agent.id for agent in agents]
    assert not task.done()
    worker_http.pacing.now += worker.progress_budget_seconds() - 1
    await worker_http.ready(expected=True)


async def test_database_errors_back_off_without_beating_and_resume_from_the_same_cursor(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
):
    # Given two failing page reads before a healthy one.
    agents = _agents(1)
    directory, measured = Directory(agents, [DbError("down"), OperationalError("down")]), []
    task = start(monkeypatch, worker_http, directory, measured)
    await worker_http.pacing.paused()
    # When the progress budget lapses during the first backoff.
    worker_http.pacing.now += worker.progress_budget_seconds() + 1
    await worker_http.ready(expected=False)
    await worker_http.pacing.step()
    # Then the failures backed off with doubling delays and never beat; the completed pass restores readiness.
    await worker_http.ready(expected=False)
    assert not task.done()
    await worker_http.pacing.step()
    await worker_http.ready(expected=True)
    assert sleeps == [
        worker.DB_RETRY_BASE_SECONDS,
        worker.DB_RETRY_BASE_SECONDS * 2,
        get_settings().AGENT_WORKSPACE_QUOTA_INTERVAL_SECONDS,
    ]
    assert directory.cursors == [None, None, None]
    assert len(set(directory.pass_starts)) == 1
    assert measured == [agents[0].id]
    assert worker.DB_RETRY_CAP_SECONDS < worker.PAGE_READ_SECONDS


async def test_an_empty_directory_still_completes_a_pass(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
):
    directory, measured = Directory([]), []
    task = start(monkeypatch, worker_http, directory, measured)

    await worker_http.pacing.paused()

    assert (measured, directory.cursors) == ([], [None])
    assert sleeps == [get_settings().AGENT_WORKSPACE_QUOTA_INTERVAL_SECONDS]
    assert not task.done()


@dataclass
class Gated:
    """Measurements that each wait for the test to let them finish, counting how many are in flight at once."""

    gates: dict[UUID, asyncio.Event]
    started: asyncio.Queue[UUID] = field(default_factory=asyncio.Queue)
    running: int = 0
    peak: int = 0
    failing: UUID | None = None

    async def measure(self, agent: AgentRecord, layers: LayerReads) -> None:
        self.running += 1
        self.peak = max(self.peak, self.running)
        self.started.put_nowait(agent.id)
        try:
            await self.gates[agent.id].wait()
        finally:
            self.running -= 1
        if agent.id == self.failing:
            raise OSError("walk failed")

    async def next_started(self) -> UUID:
        return await asyncio.wait_for(self.started.get(), 2)


def start_gated(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, agents: list[AgentRecord], concurrency: int
) -> tuple[Gated, asyncio.Task[object]]:
    monkeypatch.setattr(worker, "PAGE_SIZE", len(agents))
    monkeypatch.setattr(get_settings(), "AGENT_WORKSPACE_QUOTA_CONCURRENCY", concurrency)
    gated = Gated({agent.id: asyncio.Event() for agent in agents})
    monkeypatch.setattr(worker, "agent_dao", Directory(agents))
    monkeypatch.setattr(worker, "measure_agent", gated.measure)
    task = worker_http.start_loop(
        "agent_workspace_quota",
        worker.start_agent_workspace_quota_worker(),
        budget_seconds=worker.progress_budget_seconds(),
    )
    return gated, task


async def test_up_to_the_configured_number_of_agents_are_measured_at_once_and_a_free_lane_takes_the_next(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
):
    # Given five agents in one page and two lanes.
    agents = _agents(5)
    gated, task = start_gated(monkeypatch, worker_http, agents, concurrency=2)
    # When the first two measurements are in flight and the one that started second finishes.
    assert [await gated.next_started(), await gated.next_started()] == [agents[0].id, agents[1].id]
    gated.gates[agents[1].id].set()
    # Then its lane takes the next agent in id order while the other measurement is still running.
    assert await gated.next_started() == agents[2].id
    assert gated.running == 2
    for agent in agents:
        gated.gates[agent.id].set()
    await worker_http.pacing.paused()
    assert [await gated.next_started(), await gated.next_started()] == [agents[3].id, agents[4].id]
    assert (gated.peak, gated.running) == (2, 0)
    assert not task.done()


async def test_one_failing_agent_does_not_stop_the_other_lanes_and_the_page_still_beats(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
):
    agents = _agents(4)
    gated, task = start_gated(monkeypatch, worker_http, agents, concurrency=3)
    gated.failing = agents[0].id
    for agent in agents:
        gated.gates[agent.id].set()

    await worker_http.pacing.paused()

    assert [await gated.next_started() for _ in agents] == [agent.id for agent in agents]
    assert not task.done()
    worker_http.pacing.now += worker.progress_budget_seconds() - 1
    await worker_http.ready(expected=True)


async def test_the_loop_beats_after_a_page_while_agents_of_the_next_are_still_being_measured(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
):
    # Given two pages of two agents with both lanes of the second page held.
    agents = _agents(4)
    monkeypatch.setattr(worker, "PAGE_SIZE", 2)
    monkeypatch.setattr(get_settings(), "AGENT_WORKSPACE_QUOTA_CONCURRENCY", 2)
    gated = Gated({agent.id: asyncio.Event() for agent in agents})
    gated.gates[agents[0].id].set()
    gated.gates[agents[1].id].set()
    monkeypatch.setattr(worker, "agent_dao", Directory(agents))
    monkeypatch.setattr(worker, "measure_agent", gated.measure)
    _ = worker_http.start_loop(
        "agent_workspace_quota",
        worker.start_agent_workspace_quota_worker(),
        budget_seconds=worker.progress_budget_seconds(),
    )
    # When the second page's agents have started.
    for _ in range(4):
        _ = await gated.next_started()
    # Then the first page's beat is what readiness is measured from, within and past the budget.
    worker_http.pacing.now += worker.progress_budget_seconds() - 1
    await worker_http.ready(expected=True)
    worker_http.pacing.now += 2
    await worker_http.ready(expected=False)
    for agent in agents:
        gated.gates[agent.id].set()
    await worker_http.pacing.paused()
    await worker_http.ready(expected=True)


async def test_agents_asked_for_first_are_measured_before_the_rest_once_each_and_share_the_passes_layer_reads(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
):
    # Given five agents of which the second and fourth failed their walk or were handed over by a request.
    agents = _agents(5)
    directory = Directory(agents, priority=[agents[1], agents[3]])
    measured: list[UUID] = []
    seen: list[LayerReads] = []
    _ = start(monkeypatch, worker_http, directory, measured, layer_reads=seen)
    # When the first pass completes.
    await worker_http.pacing.paused()
    # Then they were measured first, the rest followed in id order without repeating them, and every page beat.
    assert measured == [agents[1].id, agents[3].id, agents[0].id, agents[2].id, agents[4].id]
    assert directory.priority_cursors == [None, agents[3].id]
    assert directory.cursors == [None, agents[2].id]
    assert all(layers is seen[0] for layers in seen)
    worker_http.pacing.now += worker.progress_budget_seconds() - 1
    await worker_http.ready(expected=True)
    # And the next pass asks for them again before anyone else, with fresh layer reads.
    directory.priority = []
    await worker_http.pacing.step()
    assert directory.priority_cursors[2:] == [None]
    assert measured[5:] == [agent.id for agent in agents]
    assert seen[5] is not seen[0]


async def test_a_database_error_reading_the_priority_page_is_retried_in_place_before_the_pass_goes_on(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float]
):
    agents = _agents(2)
    directory = Directory(agents, priority=[agents[1]], priority_failures=[DbError("down")])
    measured: list[UUID] = []
    _ = start(monkeypatch, worker_http, directory, measured)

    await worker_http.pacing.paused()
    assert measured == []
    await worker_http.pacing.step(0.0)

    assert measured == [agents[1].id, agents[0].id]
    assert sleeps == [worker.DB_RETRY_BASE_SECONDS, get_settings().AGENT_WORKSPACE_QUOTA_INTERVAL_SECONDS]
    assert directory.priority_cursors == [None, None]
    assert len(set(directory.pass_starts)) == 1


@dataclass(frozen=True, slots=True)
class Row:
    """What one agent's usage row holds that the two page reads decide by."""

    measured_at: datetime | None = None
    walk_failed_at: datetime | None = None
    walk_failures: int = 0
    walk_retry_at: datetime | None = None
    remeasure_requested_at: datetime | None = None


def _asked(row: Row | None, since: datetime) -> bool:
    if row is None:
        return False
    fresh = row.remeasure_requested_at is not None and (
        row.walk_failed_at is None or row.remeasure_requested_at > row.walk_failed_at
    )
    return fresh or (row.walk_retry_at is not None and row.walk_retry_at <= since)


def _ordinary(row: Row | None, since: datetime) -> bool:
    if row is None:
        return True
    return (
        row.walk_failed_at is None
        and row.remeasure_requested_at is None
        and (row.measured_at is None or row.measured_at < since)
    )


class Fleet:
    """Agents with usage rows in memory behind the worker's two page reads and its measurement.

    It applies the rules of the SQL pages and of the DAO's failed-walk and measurement writes, which
    test_agent_workspace_usage_postgres.py proves against PostgreSQL, so the worker is driven by stored state alone.
    """

    def __init__(self, count: int, clock: Instants) -> None:
        self.clock: Instants = clock
        self.agents: list[AgentRecord] = _agents(count)
        self.position: dict[int, int] = {agent.id.int: number for number, agent in enumerate(self.agents)}
        self.rows: dict[int, Row] = {}
        self.failing: set[int] = set()
        self.spend: float = 0.0
        self.walks: list[tuple[int, float]] = []
        self.reads: list[tuple[str, datetime]] = []
        self.events: list[str] = []
        self.seen: weakref.WeakSet[UUID] = weakref.WeakSet()
        self.peak: int = 0

    def _page(
        self,
        kind: str,
        after_id: UUID | None,
        limit: int,
        since: datetime,
        listed: Callable[[Row | None, datetime], bool],
    ) -> list[AgentRecord]:
        self.reads.append((kind, since))
        self.events.append(kind)
        found = [
            agent
            for agent in self.agents
            if (after_id is None or agent.id > after_id) and listed(self.rows.get(agent.id.int), since)
        ]
        page = [
            AgentRecord(
                id=UUID(int=agent.id.int), name=agent.name, creator_id=agent.creator_id, tenant_id=agent.tenant_id
            )
            for agent in found[:limit]
        ]
        self.seen.update(agent.id for agent in page)
        return page

    async def list_workspace_quota_priority_page(
        self, after_id: UUID | None, limit: int, pass_started: datetime
    ) -> list[AgentRecord]:
        return self._page("priority", after_id, limit, pass_started, _asked)

    async def list_workspace_quota_due_page(
        self, after_id: UUID | None, limit: int, pass_started: datetime
    ) -> list[AgentRecord]:
        return self._page("due", after_id, limit, pass_started, _ordinary)

    async def measure(self, agent: AgentRecord, _layers: LayerReads) -> None:
        started = self.clock.now()
        number = self.position[agent.id.int]
        self.walks.append((number, (started - T0).total_seconds()))
        self.events.append(f"walk {number}")
        alive = len(self.seen)
        if self.peak <= worker.PAGE_SIZE + 1 < alive:
            # Count only what survives a collection, and stop collecting once the bound is broken for real.
            _ = gc.collect()
            alive = len(self.seen)
        self.peak = max(self.peak, alive)
        row = self.rows.get(agent.id.int, Row())
        if number in self.failing:
            wait = min(21600.0, 600.0 * 2**row.walk_failures)
            row = replace(
                row,
                walk_failed_at=started,
                walk_failures=row.walk_failures + 1,
                walk_retry_at=started + timedelta(seconds=wait),
            )
        else:
            answered = row.remeasure_requested_at is not None and row.remeasure_requested_at <= started
            row = replace(
                row,
                measured_at=started,
                walk_failed_at=None,
                walk_failures=0,
                walk_retry_at=None,
                remeasure_requested_at=None if answered else row.remeasure_requested_at,
            )
        self.rows[agent.id.int] = row
        self.clock.pacing.now += self.spend

    def ask(self, number: int) -> None:
        """A request path hands agent ``number`` over now; it has a row, having been measured or failed before."""
        key = self.agents[number].id.int
        self.rows[key] = replace(self.rows[key], remeasure_requested_at=self.clock.now())


@asynccontextmanager
async def running(monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, fleet: Fleet) -> AsyncGenerator[None]:
    """One incarnation of the worker over ``fleet``: its first pass is done and it is parked at its interval sleep."""
    monkeypatch.setattr(worker, "agent_dao", fleet)
    monkeypatch.setattr(worker, "measure_agent", fleet.measure)
    task = asyncio.create_task(worker.start_agent_workspace_quota_worker())
    try:
        await worker_http.pacing.paused()
        yield
    finally:
        _ = task.cancel()
        _ = await asyncio.gather(task, return_exceptions=True)


async def test_a_failing_agent_is_walked_on_its_stored_schedule_through_the_cap_and_a_restart_holding_no_ids(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float], clock: Instants
):
    # Given six agents in three full pages, the first and the fourth of which can never finish a walk in time.
    fleet = Fleet(6, clock)
    fleet.failing = {0, 3}
    # They are due again 10 minutes after the first walk, then after 20, 40, 80 and 160 minutes, then after the
    # 6-hour cap every time. The worker passes just before and just at each of those instants, and a second
    # incarnation replaces the first at 3000 s, between two of them.
    due = (0, 600, 1800, 4200, 9000, 18600, 37800, 59400, 81000, 102600)
    first_run = [0, 599, 600, 1799, 1800]
    second_run = [3000, *(at for retry in due[3:] for at in (retry - 1, retry))]
    # When the worker runs through all of them.
    for run in (first_run, second_run):
        worker_http.pacing.now = float(run[0])
        async with running(monkeypatch, worker_http, fleet):
            for at in run[1:]:
                await worker_http.pacing.step(at - worker_http.pacing.now)
    # Then the failing agents were walked exactly when their stored wait was over, the restart did not walk them early,
    # every healthy agent was walked once per pass, and no pass kept the ids of more than a page.
    passes = [float(at) for at in (*first_run, *second_run)]
    for number in (0, 3):
        assert [at for position, at in fleet.walks if position == number] == [float(at) for at in due]
    for number in (1, 2, 4, 5):
        assert [at for position, at in fleet.walks if position == number] == passes
    assert fleet.peak <= worker.PAGE_SIZE + 1


async def test_every_completed_page_beats_the_empty_final_one_included_and_the_priority_pages_come_first(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float], clock: Instants
):
    # Given four agents, which fill two pages exactly, and a loop that records its beats among the page reads.
    fleet = Fleet(4, clock)
    monkeypatch.setattr(worker, "loop_progress", lambda: SimpleNamespace(beat=lambda: fleet.events.append("beat")))
    # When the first pass completes.
    async with running(monkeypatch, worker_http, fleet):
        # Then the empty priority page beat, each full page beat after its agents, and so did the empty last page.
        assert fleet.events == [
            "priority",
            "beat",
            "due",
            "walk 0",
            "walk 1",
            "beat",
            "due",
            "walk 2",
            "walk 3",
            "beat",
            "due",
            "beat",
        ]


async def test_every_page_read_of_a_pass_gets_the_instant_the_pass_began_however_long_the_walks_take(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float], clock: Instants
):
    fleet = Fleet(4, clock)
    fleet.spend = 7.0
    async with running(monkeypatch, worker_http, fleet):
        first = len(fleet.reads)
        await worker_http.pacing.step(600.0)

    starts = [{since for _, since in fleet.reads[:first]}, {since for _, since in fleet.reads[first:]}]
    assert starts == [{T0}, {T0 + timedelta(seconds=4 * 7 + 600)}]


async def test_a_fresh_request_makes_a_waiting_agent_due_once_and_a_failed_attempt_waits_out_the_schedule(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, sleeps: list[float], clock: Instants
):
    # Given three agents, the second of which fails its first walk at 0 s and then waits until 600 s.
    fleet = Fleet(3, clock)
    fleet.failing = {1}
    async with running(monkeypatch, worker_http, fleet):
        await worker_http.pacing.step(100.0)
        # When a request path hands it over at 100 s, the next pass walks it, and that walk fails again.
        fleet.ask(1)
        for at in (200, 300, 400, 1399, 1400):
            await worker_http.pacing.step(at - worker_http.pacing.now)
    # Then the same request does not walk it again each pass: only the second wait, 20 minutes from that walk, does.
    assert [at for position, at in fleet.walks if position == 1] == [0.0, 200.0, 1400.0]
    assert [at for position, at in fleet.walks if position == 0] == [0.0, 100.0, 200.0, 300.0, 400.0, 1399.0, 1400.0]
