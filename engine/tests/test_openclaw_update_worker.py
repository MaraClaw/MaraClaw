"""OpenClaw worker scheduling with controlled clock and blocked artifact reconciliation."""

import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import anyio
import pytest

from app.core.domain.agents import AgentStatus
from app.core.thread_slots import SlotsBusyError
from app.records.agent import AgentRecord
from app.records.openclaw_update import OpenClawUpdateRunRecord, RunJournal
from app.runtime.tasks import LoopProgress, OwnedTasks
from app.services import openclaw_update_executor as executor_module, openclaw_update_worker as worker
from app.services.agent_manager import guest_container_name
from app.services.agent_setup_lock import setup_workspace_lock
from app.services.docker_capacity import DockerBusyError, DockerPriority
from app.services.openclaw_update_executor import UpgradeExecutor
from docker_lane_fakes import BusyLane
from openclaw_update_fakes import (
    NEW_IMAGE,
    OLD_IMAGE,
    FakeContainer,
    FakeDocker,
    FakeManager,
    FakeStore,
    use_probe_clock,
    use_target_image,
)
from progress_fakes import FakeClock, Pacer
from thread_lane_fixtures import forbid_shared_threads


@pytest.fixture(autouse=True)
def woken(monkeypatch: pytest.MonkeyPatch) -> list[AgentRecord]:
    """The agents a pass wakes; the real wake would start the native dispatcher."""
    agents: list[AgentRecord] = []
    monkeypatch.setattr(worker, "wake_agent_lanes", agents.append)
    return agents


async def test_busy_run_does_not_block_the_next_run_in_the_same_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    busy = OpenClawUpdateRunRecord(
        id=uuid4(),
        notice_id=uuid4(),
        agent_id=uuid4(),
        state="pending",
        journal=RunJournal(old_container_id="busy-old"),
    )
    agent = AgentRecord(
        id=uuid4(), name="Ready", creator_id=uuid4(), status=AgentStatus.RUNNING, container_id="ready-old"
    )
    ready = OpenClawUpdateRunRecord(id=uuid4(), notice_id=uuid4(), agent_id=agent.id, state="pending")
    store = FakeStore({agent.id: agent}, {busy.id: busy, ready.id: ready})
    canonical = guest_container_name(agent.id)
    docker = FakeDocker(
        containers={"ready-old": FakeContainer("ready-old", canonical, OLD_IMAGE, agent_id=str(agent.id))}
    )
    manager = FakeManager(docker, tmp_path)
    (manager._agent_dir(agent.id) / "workspace").mkdir(parents=True)
    use_probe_clock(monkeypatch, docker)
    use_target_image(monkeypatch)
    monkeypatch.setattr(executor_module, "LIFECYCLE_LOCK_TIMEOUT_SECONDS", 0)
    skips: list[tuple[UUID, UUID]] = []
    crashes: list[tuple[UUID, UUID]] = []
    monkeypatch.setattr(
        executor_module.logger, "info", lambda _message, run_id, agent_id: skips.append((run_id, agent_id))
    )
    monkeypatch.setattr(
        worker.logger, "exception", lambda _message, run_id, agent_id: crashes.append((run_id, agent_id))
    )
    executor = UpgradeExecutor(store, docker, manager, ready_interval=0)
    held, release, finished = anyio.Event(), anyio.Event(), anyio.Event()

    async def hold_lock() -> None:
        async with setup_workspace_lock(manager._agent_dir(busy.agent_id)):
            held.set()
            await release.wait()

    async def drive_pass() -> None:
        progress = LoopProgress(worker.PROGRESS_BUDGET_SECONDS, anyio.current_time)
        assert await worker.drive_active_runs(store, executor, progress) == 2
        finished.set()

    async with anyio.create_task_group() as group:
        group.start_soon(hold_lock)
        try:
            with anyio.fail_after(5):
                await held.wait()
                group.start_soon(drive_pass)
                await finished.wait()
            assert store.runs[busy.id] == busy
            assert store.runs[ready.id].state == "succeeded"
            assert set(store.writes) == {ready.id}
            assert len(docker.pulled) == 1
            assert "busy-old" not in docker.inspected
            assert all("busy-old" not in target for _, target in docker.calls)
            assert manager.starts == [(NEW_IMAGE, False)]
            assert skips == [(busy.id, busy.agent_id)]
            assert crashes == []
        finally:
            release.set()


async def test_startup_sweep_does_not_block_active_run_polling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given reconciliation remains blocked while active runs are available.
    run = OpenClawUpdateRunRecord(id=uuid4(), notice_id=uuid4(), agent_id=uuid4(), state="pending")
    store = FakeStore({}, {run.id: run})
    docker = FakeDocker()
    executor = UpgradeExecutor(store, docker, FakeManager(docker, tmp_path))
    sweeping, progressed = anyio.Event(), anyio.Event()

    async def blocked_sweep() -> None:
        sweeping.set()
        await anyio.sleep_forever()

    async def process(_run_id: UUID) -> None:
        if sweeping.is_set():
            progressed.set()

    async def clock_tick(_seconds: float) -> None:
        await anyio.lowlevel.checkpoint()

    def make_executor(_store: object, _docker: object, _manager: object) -> UpgradeExecutor:
        return executor

    monkeypatch.setattr(worker, "agent_manager", FakeManager(docker, tmp_path))
    monkeypatch.setattr(worker, "PostgresUpgradeStore", lambda: store)
    monkeypatch.setattr(worker, "UpgradeExecutor", make_executor)
    monkeypatch.setattr(executor, "process", process)
    monkeypatch.setattr(executor, "reconcile_success_artifacts", blocked_sweep)
    monkeypatch.setattr(worker.anyio, "sleep", clock_tick)
    # When the real worker starts both loops and its poll clock advances.
    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(worker.start_openclaw_update_worker)
            await progressed.wait()
            group.cancel_scope.cancel()
    # Then an active run was processed while the startup sweep was still blocked.
    assert sweeping.is_set()
    assert progressed.is_set()


async def test_sweep_retries_failure_only_on_its_slower_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the startup sweep fails once and a controlled clock advances its retry interval.
    docker = FakeDocker()
    executor = UpgradeExecutor(FakeStore({}, {}), docker, FakeManager(docker, tmp_path))
    retried = anyio.Event()
    events: list[str | float] = []

    async def reconcile() -> None:
        events.append("sweep")
        if len(events) == 1:
            raise OSError("temporary sweep failure")
        retried.set()

    async def advance(seconds: float) -> None:
        events.append(seconds)
        if retried.is_set():
            await anyio.sleep_forever()
        await anyio.lowlevel.checkpoint()

    monkeypatch.setattr(executor, "reconcile_success_artifacts", reconcile)
    monkeypatch.setattr(worker.anyio, "sleep", advance)
    # When the independent sweep loop starts, fails, waits, and retries.
    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(worker._sweep_success_artifacts, executor)
            await retried.wait()
            group.cancel_scope.cancel()
    # Then startup ran before any wait, and retry used a cadence longer than active polling.
    assert events == ["sweep", worker.ARTIFACT_SWEEP_SECONDS, "sweep", worker.ARTIFACT_SWEEP_SECONDS]
    assert worker.ARTIFACT_SWEEP_SECONDS > worker.POLL_SECONDS


class DockerlessManager:
    """Shared ``agent_manager`` stand-in whose Docker appears only after ``available`` is set."""

    def __init__(self, docker: FakeDocker) -> None:
        self.docker_client: FakeDocker | None = None
        self.available: bool = False
        self._docker: FakeDocker = docker
        self.reacquisitions: int = 0

    def reacquire_docker_client(self) -> FakeDocker | None:
        self.reacquisitions += 1
        if self.available and self.docker_client is None:
            self.docker_client = self._docker
        return self.docker_client


class WorkerHarness:
    """Runs the real worker as a budgeted owned loop on a fake clock and a parked sleep."""

    budget = 100.0

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clock = FakeClock()
        self.tasks = OwnedTasks(self.clock)
        self.pacer = Pacer()
        self.docker = FakeDocker()
        self.manager = DockerlessManager(self.docker)
        self.store = FakeStore({}, {})
        self.executor = UpgradeExecutor(self.store, self.docker, FakeManager(self.docker, root))
        self.built_with: list[FakeDocker | None] = []

        def make_executor(_store: object, _docker: object, _manager: object) -> UpgradeExecutor:
            self.built_with.append(self.manager.docker_client)
            return self.executor

        async def blocked_sweep() -> None:
            await anyio.sleep_forever()

        monkeypatch.setattr(worker, "agent_manager", self.manager)
        monkeypatch.setattr(worker, "PostgresUpgradeStore", lambda: self.store)
        monkeypatch.setattr(worker, "UpgradeExecutor", make_executor)
        monkeypatch.setattr(self.executor, "reconcile_success_artifacts", blocked_sweep)
        monkeypatch.setattr(worker.anyio, "sleep", self.pacer.sleep)

    def add_run(self) -> OpenClawUpdateRunRecord:
        run = OpenClawUpdateRunRecord(id=uuid4(), notice_id=uuid4(), agent_id=uuid4(), state="pending")
        self.store.runs[run.id] = run
        return run

    async def start(self) -> None:
        self.tasks.start(
            "openclaw_update",
            worker.start_openclaw_update_worker(),
            requirement="loop",
            progress_budget_seconds=self.budget,
        )
        await self.pacer.parked()

    async def advance(self, seconds: float) -> None:
        self.clock.now += seconds
        await self.pacer.release()


@pytest.fixture
def stalled_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WorkerHarness:
    return WorkerHarness(tmp_path, monkeypatch)


async def test_no_docker_without_active_runs_stays_ready_and_backs_off_with_a_cap(
    stalled_worker: WorkerHarness,
) -> None:
    # Given a dev box without Docker and nothing to upgrade.
    harness = stalled_worker
    await harness.start()
    # When far more than the budget passes across many retries.
    for _ in range(8):
        await harness.advance(harness.budget)
        assert harness.tasks.ready()
    # Then the worker kept retrying Docker with capped backoff and never failed readiness.
    assert harness.manager.reacquisitions == 9
    assert harness.pacer.waits == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0, 60.0, 60.0, 60.0]
    assert harness.built_with == []
    await harness.tasks.stop()


async def test_no_docker_with_active_runs_goes_stale_then_recovers_once_docker_is_installed_on_the_manager(
    stalled_worker: WorkerHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an active run and no Docker.
    harness = stalled_worker
    run = harness.add_run()
    processed: list[UUID] = []

    async def process(run_id: UUID) -> None:
        processed.append(run_id)

    monkeypatch.setattr(harness.executor, "process", process)
    await harness.start()
    # When the budget lapses without Docker.
    await harness.advance(harness.budget - 1)
    assert harness.tasks.ready()
    await harness.advance(2)
    # Then the stalled worker fails readiness without being cancelled.
    assert not harness.tasks.ready()
    assert not harness.tasks.required["openclaw_update"][0].done()
    # When Docker becomes reachable.
    harness.manager.available = True
    await harness.pacer.release()
    # Then the shared manager holds the client before the executor is built, the run is processed and readiness recovers.
    assert harness.manager.docker_client is harness.docker
    assert harness.built_with == [harness.docker]
    assert processed == [run.id]
    assert harness.tasks.ready()
    await harness.tasks.stop()


async def test_time_inside_executor_process_is_exempt_and_never_cancelled(
    stalled_worker: WorkerHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given Docker is available and an upgrade cutover that outlasts many budgets.
    harness = stalled_worker
    harness.manager.docker_client = harness.docker
    run = harness.add_run()
    inside, finish, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finished: list[UUID] = []

    async def process(run_id: UUID) -> None:
        inside.set()
        try:
            await finish.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finished.append(run_id)

    monkeypatch.setattr(harness.executor, "process", process)
    harness.tasks.start(
        "openclaw_update",
        worker.start_openclaw_update_worker(),
        requirement="loop",
        progress_budget_seconds=harness.budget,
    )
    await asyncio.wait_for(inside.wait(), 5)
    # When ten budgets elapse inside the cutover.
    harness.clock.now += harness.budget * 10
    # Then readiness holds and nothing cancelled or timed out the run.
    assert harness.tasks.ready()
    assert not cancelled.is_set()
    # When it completes, the budget restarts from then and the next pass is parked on the poll sleep.
    finish.set()
    await harness.pacer.parked()
    assert finished == [run.id]
    assert harness.tasks.ready()
    harness.clock.now += harness.budget - 1
    assert harness.tasks.ready()
    harness.clock.now += 2
    assert not harness.tasks.ready()
    await harness.tasks.stop()


@pytest.mark.parametrize("refusal", [DockerBusyError, SlotsBusyError])
async def test_a_run_a_lane_refuses_resumes_next_pass_without_a_crash_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: type[Exception]
) -> None:
    # Given two pending runs, the first of which the Docker lane or the guest I/O lane refuses past its retries.
    first = OpenClawUpdateRunRecord(id=uuid4(), notice_id=uuid4(), agent_id=uuid4(), state="pending")
    second = OpenClawUpdateRunRecord(id=uuid4(), notice_id=uuid4(), agent_id=uuid4(), state="pending")
    store = FakeStore({}, {first.id: first, second.id: second})
    docker = FakeDocker()
    executor = UpgradeExecutor(store, docker, FakeManager(docker, tmp_path))
    processed: list[UUID] = []
    deferred: list[tuple[UUID, UUID]] = []
    crashes: list[tuple[UUID, UUID]] = []

    async def process(run_id: UUID) -> None:
        if run_id == first.id:
            raise refusal
        processed.append(run_id)

    monkeypatch.setattr(executor, "process", process)
    monkeypatch.setattr(worker.logger, "info", lambda _message, run_id, agent_id: deferred.append((run_id, agent_id)))
    monkeypatch.setattr(
        worker.logger, "exception", lambda _message, run_id, agent_id: crashes.append((run_id, agent_id))
    )
    progress = LoopProgress(worker.PROGRESS_BUDGET_SECONDS, anyio.current_time)
    # When one pass drives both.
    assert await worker.drive_active_runs(store, executor, progress) == 2
    # Then the other run still ran, and the refused one is deferred to the next pass rather than logged as a crash.
    assert processed == [second.id]
    assert deferred == [(first.id, first.agent_id)]
    assert crashes == []


async def test_docker_is_reacquired_through_one_background_lane_slot_per_attempt(
    stalled_worker: WorkerHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a worker without Docker, and the lane its reacquisition must go through.
    harness = stalled_worker
    lane = BusyLane(monkeypatch, worker)
    with forbid_shared_threads(monkeypatch):
        await harness.start()
        # When Docker appears for its next attempt.
        harness.manager.available = True
        await harness.pacer.release()
    # Then both attempts were admitted at background priority, and the second installed the client.
    assert lane.admitted == [("reacquire_docker_client", DockerPriority.BACKGROUND)] * 2
    assert harness.manager.docker_client is harness.docker
    await harness.tasks.stop()


async def test_a_refused_reacquisition_never_ran_and_is_retried_after_the_backoff(
    stalled_worker: WorkerHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the lane refuses the worker's first reacquisition.
    harness = stalled_worker
    lane = BusyLane(monkeypatch, worker)
    lane.refuse_first(1)
    # When the worker starts without active runs.
    await harness.start()
    # Then the refused call never reached the manager, the worker backs off and stays ready.
    assert lane.refused == ["reacquire_docker_client"]
    assert harness.manager.reacquisitions == 0
    assert harness.pacer.waits == [5.0]
    assert harness.tasks.ready()
    # When the backoff ends with Docker available.
    harness.manager.available = True
    await harness.pacer.release()
    # Then the retry installs the client.
    assert harness.manager.reacquisitions == 1
    assert harness.manager.docker_client is harness.docker
    await harness.tasks.stop()
