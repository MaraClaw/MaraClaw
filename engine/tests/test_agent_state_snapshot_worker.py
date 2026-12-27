"""The agent_state_snapshot loop: which agents it snapshots, under which locks, and what it publishes and prunes."""

import asyncio
import fcntl
import os
import shutil
import sqlite3
import tarfile
from collections.abc import Generator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from pywhales import DockerClient

from app.config import get_settings
from app.records.agent import AgentRecord
from app.records.organization_plan import OrganizationPlanId
from app.services import (
    agent_state_snapshot as snapshots,
    agent_state_snapshot_archive as archives,
    agent_state_snapshot_tracker as tracking,
    agent_state_snapshot_worker as worker,
)
from app.services.agent_state_snapshot import (
    AGENT_DB,
    GUEST_STATE_DIR,
    ROLE_LABEL,
    STATE_DB,
    agent_prefix,
    new_snapshot_name,
    parse_name,
    tenant_token,
    work_root,
)
from app.services.agent_state_snapshot_archive import ASSET_PAYLOAD
from app.services.agent_state_snapshot_backup import BACKUP_SLACK_BYTES, backup_budget
from app.services.agent_state_snapshot_tracker import SnapshotOutcome, SnapshotTracker
from app.services.host_disk_headroom import Reservation, reserve_headroom
from app.services.host_disk_ledger import HOLD_SUFFIX
from app.services.openclaw_update_gate import OpenClawUpdateInProgressError
from app.services.storage_runtime.base import ConditionalWriteResult, WriteCondition
from app.services.storage_runtime.upload_source import UploadSource
from guest_config_fakes import Saturation
from guest_io_fixtures import GUEST_LANE, fill_guest_lane
from host_disk_fakes import FLOOR, FakeDisk, fake_disk, full_disk, room_left
from im_token_cache_fakes import captured_app_log
from state_snapshot_fakes import (
    ARCHIVE_ROOT,
    CallsHere,
    Clock,
    MemoryStore,
    ScriptedDocker,
    agent_database,
    backup_of,
    backup_report,
    crashed,
    flock_free,
    openclaw_state,
    write_file,
)
from test_agent_state_snapshot_archive import inflated_database
from thread_lane_fixtures import ParkedThread, lane_gauge, turns
from worker_progress_fixtures import WorkerHTTP, worker_http

__all__ = ["worker_http"]

MIB = 1024 * 1024
ROOM = 256 * MIB
COVERED_FILES = (
    AGENT_DB,
    "state/openclaw.sqlite",
    "knowledge/registry.sqlite",
    "knowledge/stores/0b6b3c1e/state.sqlite",
    ".openclaw-gateway-token",
    "agents/main/agent/auth-profiles.json",
)


class Agents:
    """The agents table as `agent_dao` reads it; a test may change `rows` between reads."""

    def __init__(self, *agents: AgentRecord) -> None:
        self.rows: dict[UUID, AgentRecord] = {agent.id: agent for agent in agents}
        self.reads: list[UUID] = []
        self.pages: list[UUID | None] = []

    async def get(self, agent_id: UUID) -> AgentRecord | None:
        self.reads.append(agent_id)
        return self.rows.get(agent_id)

    async def list_workspace_mirror_page(self, after_id: UUID | None, limit: int) -> list[AgentRecord]:
        self.pages.append(after_id)
        return sorted(
            (agent for agent in self.rows.values() if after_id is None or agent.id > after_id), key=lambda a: a.id
        )[:limit]


@dataclass
class World:
    root: Path
    agent: AgentRecord
    store: MemoryStore
    agents: Agents
    docker: ScriptedDocker
    tracker: SnapshotTracker
    disk: FakeDisk

    @property
    def agent_dir(self) -> Path:
        return self.root / str(self.agent.id)

    def lock(self, suffix: str) -> Path:
        return self.root / "_setup_locks" / f"{self.agent.id}{suffix}"

    async def snapshot(self) -> SnapshotOutcome:
        return await worker.snapshot_agent(cast("DockerClient", self.docker), self.agent, self.tracker, cadence=None)

    def names(self) -> list[str]:
        prefix = agent_prefix(self.agent.id)
        return sorted(key.removeprefix(prefix) for key in self.store.objects if key.startswith(prefix))


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    """One idle agent with OpenClaw state under an agents root, an empty S3 store and a backup that succeeds.

    The host volume has room for the floor and 256 MiB, with a reservation ledger of the test's own.
    """
    root = tmp_path / "agents"
    agent = AgentRecord(
        id=uuid4(), name="Snapshot", creator_id=uuid4(), tenant_id=uuid4(), openclaw_image_id="openclaw:pinned"
    )
    _ = openclaw_state(root / str(agent.id))
    store, agents = MemoryStore(), Agents(agent)

    async def allowed(_agent_id: UUID) -> None:
        return None

    monkeypatch.setattr(worker, "snapshot_store", lambda: store)
    monkeypatch.setattr(worker, "agent_state_dir", lambda agent_id: root / str(agent_id))
    monkeypatch.setattr(worker, "agents_root", lambda: root)
    monkeypatch.setattr(worker, "agent_dao", agents)
    monkeypatch.setattr(worker, "assert_no_active_run", allowed)
    monkeypatch.setattr(worker, "assert_transfer_ready", allowed)
    monkeypatch.setattr(archives, "IsolatedCalls", CallsHere)
    disk = fake_disk(monkeypatch, free=FLOOR + ROOM)
    return World(root, agent, store, agents, ScriptedDocker(backup_of()), SnapshotTracker(), disk)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """The tracker's monotonic clock, stepped by the test."""
    clock = Clock()
    monkeypatch.setattr(tracking, "_monotonic", clock)
    return clock


def interval() -> float:
    return get_settings().AGENT_STATE_SNAPSHOT_INTERVAL_SECONDS


async def test_a_changed_agent_is_backed_up_under_both_locks_then_published_and_pruned_under_the_snapshot_flock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given older snapshots of the agent: one plain, one held, one of a former tenant, and a note that is no snapshot.
    agent_id, tenant = world.agent.id, tenant_token(world.agent.tenant_id)
    old = new_snapshot_name("0" * 16, tenant, datetime(2026, 1, 1, tzinfo=UTC))
    held = new_snapshot_name("1" * 16, tenant, datetime(2026, 1, 2, tzinfo=UTC))
    former = new_snapshot_name("2" * 16, "none", datetime(2026, 1, 3, tzinfo=UTC))
    world.store.objects |= {name.key(agent_id): b"old" for name in (old, held, former)}
    world.store.objects |= {held.held_key(agent_id): b"", f"{agent_prefix(agent_id)}README": b"note"}
    locks: dict[str, tuple[bool, bool]] = {}
    backup, upload = world.docker.act, world.store.write_source_if_match

    def backing_up(mounts: dict[str, Path]) -> str:
        locks["backup"] = (flock_free(world.lock(".lock")), flock_free(world.lock(".snapshot.lock")))
        return backup(mounts)

    async def uploading(
        key: str, source: UploadSource, *, condition: WriteCondition | None = None, content_type: str | None = None
    ) -> ConditionalWriteResult:
        locks["upload"] = (flock_free(world.lock(".lock")), flock_free(world.lock(".snapshot.lock")))
        return await upload(key, source, condition=condition, content_type=content_type)

    world.docker.act = backing_up
    monkeypatch.setattr(world.store, "write_source_if_match", uploading)
    # When the worker snapshots the agent.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    # Then turns were held off only during the backup; the snapshot flock covered the upload too.
    assert locks == {"backup": (False, False), "upload": (True, False)}
    # And one new snapshot was created only if absent, the older unheld ones pruned, the held one and the note kept.
    [(key, condition, content_type)] = world.store.writes
    parsed = parse_name(key.removeprefix(agent_prefix(agent_id)))
    assert parsed is not None
    new, is_marker = parsed
    assert (is_marker, new.tenant) == (False, tenant)
    assert (condition, content_type) == (WriteCondition(require_absent=True), "application/gzip")
    assert world.names() == sorted(
        [held.file_name, held.held_key(agent_id).rpartition("/")[2], new.file_name, "README"]
    )
    with tarfile.open(fileobj=BytesIO(world.store.objects[key])) as tar:
        assert f"{ARCHIVE_ROOT}/{ASSET_PAYLOAD}/{AGENT_DB}" in tar.getnames()
    # And the backup ran the agent's image offline in a removed, labelled one-off on the agent and a work directory.
    [run] = world.docker.runs
    assert (run.image, run.options["name"]) == ("openclaw:pinned", f"maraclaw-state-snapshot-{agent_id}")
    assert (run.options["networks"], run.options["pull"], run.options["remove"]) == (["none"], "never", True)
    assert run.options["labels"][ROLE_LABEL] == "create"
    assert run.options["envs"]["OPENCLAW_STATE_DIR"] == GUEST_STATE_DIR
    assert run.mounts[GUEST_STATE_DIR] == world.agent_dir
    assert run.mounts["/out"].is_relative_to(work_root(world.root) / "create")
    # And the work directory, which held the archive's secrets, is gone.
    assert list((work_root(world.root) / "create").iterdir()) == []


async def test_an_unchanged_agent_is_skipped_without_docker_also_by_a_restarted_worker(world: World) -> None:
    # Given a published snapshot.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    # When the next pass, and a restarted worker that only lists the prefix once, find the same state.
    assert await world.snapshot() == SnapshotOutcome.UNCHANGED
    world.tracker = SnapshotTracker()
    listed = len(world.store.listed)
    assert await world.snapshot() == SnapshotOutcome.UNCHANGED
    # Then neither ran another backup.
    assert len(world.store.listed) == listed + 1
    assert len(world.docker.runs) == 1


@pytest.mark.parametrize("held", [".lock", ".snapshot.lock"])
async def test_a_held_setup_lock_or_snapshot_flock_skips_the_agent_this_pass(world: World, held: str) -> None:
    # Given a turn holding the setup lock, or a restore holding the snapshot flock.
    world.lock(held).parent.mkdir(parents=True, exist_ok=True)
    with world.lock(held).open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # When the worker reaches the agent, without waiting.
        async with asyncio.timeout(5):
            outcome = await world.snapshot()
    # Then it is skipped with nothing run or written, and the next pass snapshots it.
    assert (outcome, world.docker.runs, world.store.writes) == (SnapshotOutcome.BUSY, [], [])
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED


@pytest.mark.parametrize("state", ["no directory", "no databases", "deleted", "upgrading", "transfer pending"])
async def test_an_agent_without_state_or_eligibility_never_reaches_docker(
    world: World, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    # Given an agent that has no host state, lost its row, or is being upgraded or transferred.
    expected = SnapshotOutcome.INELIGIBLE

    async def upgrading(_agent_id: UUID) -> None:
        raise OpenClawUpdateInProgressError

    async def transferring(_agent_id: UUID) -> None:
        raise HTTPException(status_code=423, detail="transfer_cleanup_pending")

    match state:
        case "no directory":
            world.agent = AgentRecord(id=uuid4(), name="Fresh", creator_id=uuid4())
            expected = SnapshotOutcome.NO_STATE
        case "no databases":
            (world.agent_dir / AGENT_DB).unlink()
            (world.agent_dir / "state" / "openclaw.sqlite").unlink()
            expected = SnapshotOutcome.NO_STATE
        case "deleted":
            world.agents.rows.clear()
        case "upgrading":
            monkeypatch.setattr(worker, "assert_no_active_run", upgrading)
        case _:
            monkeypatch.setattr(worker, "assert_transfer_ready", transferring)
    # When the worker reaches it.
    assert await world.snapshot() == expected
    # Then no container ran, nothing was written, and no agent directory was created.
    assert (world.docker.runs, world.store.writes) == ([], [])
    assert world.agent_dir.exists() is (state != "no directory")


async def test_a_tenant_change_between_backup_and_upload_discards_the_snapshot(world: World) -> None:
    # Given a company transfer that moves the agent while its backup runs.
    backup = world.docker.act

    def transferred(mounts: dict[str, Path]) -> str:
        world.agents.rows[world.agent.id] = AgentRecord(
            id=world.agent.id, name=world.agent.name, creator_id=world.agent.creator_id, tenant_id=uuid4()
        )
        return backup(mounts)

    world.docker.act = transferred
    # When the worker finishes the backup.
    assert await world.snapshot() == SnapshotOutcome.INELIGIBLE
    # Then nothing was uploaded under the old tenant.
    assert (world.store.writes, world.names()) == ([], [])


@pytest.mark.parametrize(
    "spoil",
    [
        pytest.param("report", id="unverified backup"),
        pytest.param("mid-run", id="session mid-run"),
        pytest.param("too large", id="over the size limit"),
    ],
)
async def test_a_rejected_backup_keeps_the_previous_snapshot_and_is_retried_only_after_its_backoff(
    world: World, clock: Clock, monkeypatch: pytest.MonkeyPatch, spoil: str
) -> None:
    # Given a current snapshot, then a change whose backup must not be published.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    previous = world.names()
    _ = (world.agent_dir / AGENT_DB).unlink()
    match spoil:
        case "report":
            _ = agent_database(world.agent_dir / AGENT_DB)
            world.docker.act = backup_of(backup_report(verified=False))
        case "mid-run":
            _ = agent_database(world.agent_dir / AGENT_DB, entries=[{"lifecycleRunId": "run-1"}])
        case _:
            _ = agent_database(world.agent_dir / AGENT_DB)
            monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_MAX_BYTES", 64)
    # When the worker snapshots the change.
    assert await world.snapshot() == SnapshotOutcome.REJECTED
    # Then the previous snapshot stays current and the agent is left alone for two intervals.
    assert world.names() == previous
    clock.advance(2 * interval() - 1)
    assert await world.snapshot() == SnapshotOutcome.BACKING_OFF
    assert len(world.docker.runs) == 2
    # And once they have passed it is tried again.
    clock.advance(1)
    assert await world.snapshot() == SnapshotOutcome.REJECTED
    assert len(world.docker.runs) == 3


async def test_failures_back_off_twice_as_long_each_time_up_to_the_cap_and_a_published_snapshot_clears_it(
    world: World, clock: Clock
) -> None:
    # Given a backup container that keeps failing.
    world.docker.act = crashed()
    # When each retry comes the moment its backoff ends.
    for intervals in (2, 4, 8, 16, 24, 24):
        assert await world.snapshot() == SnapshotOutcome.FAILED
        # Then it waited twice as long as the retry before, up to 24 intervals.
        clock.advance(intervals * interval() - 1)
        assert await world.snapshot() == SnapshotOutcome.BACKING_OFF
        clock.advance(1)
    # And a published snapshot clears it: the next failure waits two intervals again.
    world.docker.act = backup_of()
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    _ = write_file(world.agent_dir / ".openclaw-gateway-token", b"rotated", mode=0o600)
    world.docker.act = crashed()
    assert await world.snapshot() == SnapshotOutcome.FAILED
    clock.advance(2 * interval() - 1)
    assert await world.snapshot() == SnapshotOutcome.BACKING_OFF
    clock.advance(1)
    assert await world.snapshot() == SnapshotOutcome.FAILED


async def test_an_unchanged_result_clears_the_backoff(world: World, clock: Clock) -> None:
    # Given a current snapshot and a change whose backup fails twice, so the next wait is eight intervals.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    token = world.agent_dir / ".openclaw-gateway-token"
    original, stamp = token.read_bytes(), token.stat().st_mtime_ns
    _ = write_file(token, b"rotated", mode=0o600)
    world.docker.act = crashed()
    for intervals in (2, 4):
        assert await world.snapshot() == SnapshotOutcome.FAILED
        clock.advance(intervals * interval())
    # When the state goes back to what was published.
    _ = write_file(token, original, mode=0o600)
    os.utime(token, ns=(stamp, stamp))
    assert await world.snapshot() == SnapshotOutcome.UNCHANGED
    # Then a later failure waits two intervals, not eight.
    _ = write_file(token, b"rotated again", mode=0o600)
    assert await world.snapshot() == SnapshotOutcome.FAILED
    clock.advance(2 * interval())
    assert await world.snapshot() == SnapshotOutcome.FAILED


async def test_a_backing_off_agent_is_skipped_before_its_digest_and_before_either_lock(
    world: World, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an agent whose backup failed, and a turn holding its setup lock.
    world.docker.act = crashed()
    assert await world.snapshot() == SnapshotOutcome.FAILED
    digests: list[Path] = []
    digest = worker.state_digest

    def counting(agent_dir: Path, tenant: str) -> str:
        digests.append(agent_dir)
        return digest(agent_dir, tenant)

    monkeypatch.setattr(worker, "state_digest", counting)
    world.lock(".lock").parent.mkdir(parents=True, exist_ok=True)
    with world.lock(".lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # When the worker reaches the agent inside its backoff.
        async with asyncio.timeout(5):
            outcome = await world.snapshot()
    # Then it is skipped as backing off: not busy, with no digest walked and no second container.
    assert (outcome, digests, len(world.docker.runs)) == (SnapshotOutcome.BACKING_OFF, [], 1)


async def test_an_ineligible_pass_does_not_start_a_backoff(world: World) -> None:
    # Given an agent whose row is gone.
    row = world.agents.rows.pop(world.agent.id)
    assert await world.snapshot() == SnapshotOutcome.INELIGIBLE
    # When its row is back, the very next pass snapshots it.
    world.agents.rows[row.id] = row
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED


async def test_a_busy_pass_does_not_extend_a_backoff_that_has_run_out(world: World, clock: Clock) -> None:
    # Given a failed backup and a backoff that has run out.
    world.docker.act = crashed()
    assert await world.snapshot() == SnapshotOutcome.FAILED
    clock.advance(2 * interval())
    # When a turn holds the setup lock at the next pass.
    world.lock(".lock").parent.mkdir(parents=True, exist_ok=True)
    with world.lock(".lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert await world.snapshot() == SnapshotOutcome.BUSY
    # Then the pass after it is not delayed.
    world.docker.act = backup_of()
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED


@pytest.mark.parametrize("growth", ["before the backup", "while the backup runs"])
async def test_a_tree_past_the_walk_bound_is_rejected_unpublished_and_backed_off(
    world: World, clock: Clock, monkeypatch: pytest.MonkeyPatch, growth: str
) -> None:
    # Given a current snapshot and a change, in a tree past the walk bound before the backup or by its end.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    previous, limit = world.names(), snapshots.WALK_MAX_ENTRIES
    _ = write_file(world.agent_dir / ".openclaw-gateway-token", b"rotated", mode=0o600)
    backup = world.docker.act

    def outgrown() -> None:
        monkeypatch.setattr(snapshots, "WALK_MAX_ENTRIES", 2)

    def growing(mounts: dict[str, Path]) -> str:
        outgrown()
        return backup(mounts)

    if growth == "before the backup":
        outgrown()
    else:
        world.docker.act = growing
    # When the worker snapshots the change.
    assert await world.snapshot() == SnapshotOutcome.REJECTED
    # Then nothing was published, no work directory is left, and the agent backs off instead of looking changed.
    assert world.names() == previous
    assert list((work_root(world.root) / "create").iterdir()) == []
    assert len(world.docker.runs) == (1 if growth == "before the backup" else 2)
    clock.advance(2 * interval() - 1)
    assert await world.snapshot() == SnapshotOutcome.BACKING_OFF
    # And once the tree fits the bound again, the next attempt publishes it.
    monkeypatch.setattr(snapshots, "WALK_MAX_ENTRIES", limit)
    world.docker.act = backup
    clock.advance(1)
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED


async def test_a_short_host_disk_fails_the_pass_before_any_scratch_directory_and_keeps_the_previous_snapshot(
    world: World, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a current snapshot, a change, and a host disk one byte short of its headroom.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    previous, runs = world.names(), len(world.docker.runs)
    shutil.rmtree(work_root(world.root))
    _ = write_file(world.agent_dir / ".openclaw-gateway-token", b"rotated", mode=0o600)
    disk = full_disk(monkeypatch)
    # When the worker snapshots the change.
    assert await world.snapshot() == SnapshotOutcome.FAILED
    # Then no container ran and no scratch directory was created, and the previous snapshot stays current.
    assert (len(world.docker.runs), world.names(), work_root(world.root).exists()) == (runs, previous, False)
    assert disk.asked == [world.root]
    # And the agent backs off; once the disk has room for the floor and the archive the backup may write, it publishes.
    disk.free = FLOOR + backup_cap(world)
    clock.advance(2 * interval())
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    assert world.names() != previous


def test_an_agent_left_without_a_snapshot_for_three_intervals_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    monkeypatch.setattr(tracking, "_monotonic", clock)
    tracker, agent_id = SnapshotTracker(), uuid4()
    with captured_app_log() as lines:
        tracker.behind(agent_id)
        clock.advance(3 * interval())
        tracker.behind(agent_id)
        assert not any(str(agent_id) in line for line in lines)
        clock.advance(1)
        tracker.behind(agent_id)
        assert any(f"agent={agent_id} has had no current snapshot" in line for line in lines)
    tracker.current(agent_id)
    assert tracker.behind_since == {}


def test_budget_is_one_interval_plus_one_page_read_plus_one_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_INTERVAL_SECONDS", 600.0)
    assert worker.progress_budget_seconds() == 600.0 + worker.PAGE_READ_SECONDS + worker.AGENT_SECONDS


async def test_the_loop_clears_its_own_leftovers_then_snapshots_every_agent_and_beats(
    world: World, monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    # Given leftovers of a crashed worker: a backup container and a work directory, beside a restore's work directory.
    create, restore = work_root(world.root) / "create" / "stale", work_root(world.root) / "restore" / "running"
    create.mkdir(parents=True)
    restore.mkdir(parents=True)
    world.docker.container.labelled[f"{ROLE_LABEL}=create"] = ["stale-backup"]
    second = AgentRecord(id=uuid4(), name="Stopped", creator_id=uuid4())
    world.agents.rows[second.id] = second
    monkeypatch.setattr(worker.agent_manager, "docker_client", world.docker)

    async def pro_tiers(tenant_ids: Sequence[UUID]) -> dict[UUID, OrganizationPlanId]:
        return dict.fromkeys(tenant_ids, OrganizationPlanId.PRO)

    monkeypatch.setattr(worker, "sleep", worker_http.pacing.wait)
    monkeypatch.setattr(worker.tenant_dao, "tiers_for", pro_tiers)
    # When the loop starts and finishes its first pass.
    task = worker_http.start_loop(
        "agent_state_snapshot",
        worker.start_agent_state_snapshot_worker(),
        budget_seconds=worker.progress_budget_seconds(),
    )
    assert await worker_http.pacing.next_wait() == get_settings().AGENT_STATE_SNAPSHOT_INTERVAL_SECONDS
    # Then only the backup leftovers were removed, the agent with state was published, and the loop slept the interval.
    assert world.docker.container.removed == [("stale-backup", True)]
    assert (create.exists(), restore.exists()) == (False, True)
    assert len(world.names()) == 1
    assert not (world.root / str(second.id)).exists()
    assert world.agents.pages == [None]
    worker_http.pacing.now += worker.progress_budget_seconds() - 1
    await worker_http.ready(expected=True)
    assert not task.done()


def covered_bytes(world: World) -> int:
    """What the archive of the fixture's agent packs before compression: its covered files, not the mirror's."""
    return sum((world.agent_dir / rel).stat().st_size for rel in COVERED_FILES)


def backup_cap(world: World) -> int:
    """The most bytes the fixture agent's backup may write: its container's file size limit and the room held for it."""
    budget = backup_budget(world.agent_dir)
    assert budget is not None
    return budget.file_bytes


def holds(world: World) -> list[Path]:
    """The reservations running copies hold on the test volume's ledger right now."""
    return list((world.disk.ledger / str(world.root.stat().st_dev)).glob(f"*{HOLD_SUFFIX}"))


async def test_a_full_guest_lane_leaves_the_agent_busy_with_nothing_written_and_no_backoff(world: World) -> None:
    # Given every place of the guest lane taken by work stuck on a stalled volume.
    stalled = fill_guest_lane()
    try:
        # When the worker reaches the agent.
        outcome = await world.snapshot()
    finally:
        await stalled.release()
    # Then it is skipped as busy, with no container, no scratch directory and no upload, and no backoff.
    assert (outcome, world.docker.runs, world.store.writes) == (SnapshotOutcome.BUSY, [], [])
    assert (work_root(world.root).exists(), world.tracker.backing_off(world.agent.id)) == (False, False)
    # And the very next pass, with the lane free, publishes.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED


async def test_a_lane_that_fills_during_the_pass_ends_it_busy_and_still_gets_the_scratch_directory_removed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a backup after which every place of the guest lane is taken, and a stall that ends at the first cleanup wait.
    stalled: list[Saturation] = []
    waits: list[float] = []
    run = worker.run_docker

    async def backing_up_then_stalling(*args: Any, **kwargs: Any) -> str:
        stdout = await run(*args, **kwargs)
        assert isinstance(stdout, str)
        stalled.append(fill_guest_lane())
        return stdout

    async def waiting(seconds: float) -> None:
        waits.append(seconds)
        await stalled[0].release()

    monkeypatch.setattr(worker, "run_docker", backing_up_then_stalling)
    monkeypatch.setattr(snapshots, "sleep", waiting)
    # When the worker snapshots the agent.
    assert await world.snapshot() == SnapshotOutcome.BUSY
    # Then it waited for the lane rather than leave the archive's secrets behind, and nothing was published or held.
    assert waits != []
    assert (list((work_root(world.root) / "create").iterdir()), world.store.writes) == ([], [])
    assert room_left(world.root, world.disk.free) == ROOM
    assert not world.tracker.backing_off(world.agent.id)


def file_limit(world: World, run: int = -1) -> int:
    """The soft file size limit the backup container `run` was started with, which must equal its hard limit."""
    [limit] = world.docker.runs[run].options["ulimit"]
    soft, _, hard = limit.removeprefix("fsize=").partition(":")
    assert soft == hard
    return int(soft)


async def test_the_backup_container_cannot_write_a_file_past_its_cap_and_the_room_held_is_that_cap(
    world: World,
) -> None:
    # Given a backup that looks at the room other copies have while its container runs.
    held: list[int] = []
    backup = world.docker.act

    def backing_up(mounts: dict[str, Path]) -> str:
        held.append(room_left(world.root, world.disk.free))
        return backup(mounts)

    world.docker.act = backing_up
    # When the worker snapshots the agent.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    # Then the container's file size limit and the room held for it are the same cap, which lets the archive through.
    cap = file_limit(world)
    assert cap == backup_cap(world)
    assert held == [ROOM - cap]
    [published] = [data for key, data in world.store.objects.items() if key.endswith(".tar.gz")]
    assert len(published) <= cap
    # And the cap is the state the archive packs plus a margin, no cheque for gigabytes.
    assert covered_bytes(world) <= cap <= covered_bytes(world) + 32 * MIB
    # And none is held afterwards.
    assert room_left(world.root, world.disk.free) == ROOM


async def test_the_cap_grows_with_what_the_archive_may_pack_and_ignores_what_it_leaves_out(
    world: World, clock: Clock
) -> None:
    # Given a first backup, then 5 MiB of log data the archive packs beside 5 MiB of workspace file it never does.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    first = file_limit(world)
    _ = write_file(world.agent_dir / "logs" / "trace.bin", bytes(5 * MIB))
    _ = write_file(world.agent_dir / "workspace" / "dataset.bin", bytes(5 * MIB))
    _ = write_file(world.agent_dir / ".openclaw-gateway-token", b"rotated", mode=0o600)
    # When the worker backs the changed agent up again.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    # Then the cap rose by the logs and not by the workspace.
    assert 5 * MIB <= file_limit(world) - first < 6 * MIB


def held_during_backup(world: World) -> list[int]:
    """Where the room other copies have is noted, once per run, as the backup container starts."""
    held: list[int] = []
    backup = world.docker.act

    def backing_up(mounts: dict[str, Path]) -> str:
        held.append(room_left(world.root, world.disk.free))
        return backup(mounts)

    world.docker.act = backing_up
    return held


async def test_without_a_live_bookkeeping_database_the_cap_is_the_limit_and_the_byte_that_proves_it_over(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a size limit far below what the state packs, and no database for the backup to write its row into.
    (world.agent_dir / STATE_DB).unlink()
    monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_MAX_BYTES", 64)
    held = held_during_backup(world)
    # When the worker snapshots the agent.
    assert await world.snapshot() == SnapshotOutcome.REJECTED
    # Then the container may write the limit plus one byte, so an archive over the limit is still told apart, and the
    # room held is that.
    assert file_limit(world) == 65
    assert held == [ROOM - 65]


async def test_a_live_bookkeeping_database_bigger_than_the_archive_limit_still_fits_the_container_that_writes_its_row(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the smallest archive limit and a bookkeeping database three times bigger that gzips to almost nothing.
    monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_MAX_BYTES", MIB)
    (world.agent_dir / STATE_DB).unlink()
    size = inflated_database(world.agent_dir / STATE_DB, 3).stat().st_size
    assert size > 2 * MIB
    # And a backup that records itself in that database as one of a stopped guest does, noting what it must be able to
    # write and the room held while it does.
    held, database_bytes = held_during_backup(world), []
    backup = world.docker.act

    def recording(mounts: dict[str, Path]) -> str:
        database = mounts[GUEST_STATE_DIR] / STATE_DB
        with closing(sqlite3.connect(database)) as db:
            _ = db.execute("INSERT INTO facts VALUES ('backup')")
            db.commit()
        database_bytes.append(database.stat().st_size)
        return backup(mounts)

    world.docker.act = recording
    # When the worker snapshots the agent.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    # Then the container's file size limit is room for the whole database and its row, which the archive limit is not.
    cap = file_limit(world)
    assert cap >= database_bytes[0] > MIB + 1
    assert cap == size + BACKUP_SLACK_BYTES
    # And the room held is that cap.
    assert held == [ROOM - cap]
    [published] = [data for key, data in world.store.objects.items() if key.endswith(".tar.gz")]
    assert len(published) <= MIB


async def test_an_archive_over_the_limit_is_still_rejected_when_a_live_database_widens_the_cap(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a size limit far below what the state packs, and the fixture's live bookkeeping database.
    monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_MAX_BYTES", 64)
    live = (world.agent_dir / STATE_DB).stat().st_size
    held = held_during_backup(world)
    # When the worker snapshots the agent.
    assert await world.snapshot() == SnapshotOutcome.REJECTED
    # Then the container was given the database and the margin, more than the limit and its byte, and the room held is
    # that.
    assert file_limit(world) == live + BACKUP_SLACK_BYTES
    assert file_limit(world) > 65
    assert held == [ROOM - file_limit(world)]
    # And the archive it wrote, over the limit, was not published.
    assert world.names() == []


async def test_the_disk_must_have_room_for_the_whole_cap_a_live_database_widens(
    world: World, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the smallest archive limit and a bookkeeping database bigger than it, so the cap is far above the limit.
    monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_MAX_BYTES", MIB)
    (world.agent_dir / STATE_DB).unlink()
    _ = inflated_database(world.agent_dir / STATE_DB, 3)
    cap = backup_cap(world)
    assert cap > MIB + 1
    # And a host disk a byte short of the floor and that cap.
    world.disk.free = FLOOR + cap - 1
    # When the worker snapshots the agent, the pass fails before any container or scratch directory.
    assert await world.snapshot() == SnapshotOutcome.FAILED
    assert (world.docker.runs, work_root(world.root).exists()) == ([], False)
    # And with the one byte there, the backup after its backoff publishes.
    world.disk.free = FLOOR + cap
    clock.advance(2 * interval())
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED


async def test_with_the_headroom_check_off_the_backup_is_neither_capped_nor_reserved(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a host that does not check its disk, and a note of what its backup is given.
    disk = fake_disk(monkeypatch, free=0, floor=0)
    # When the worker snapshots the agent.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    # Then the container has no file size limit and no room was asked of the disk or held.
    assert world.docker.runs[0].options["ulimit"] == []
    assert (disk.asked, list(disk.ledger.rglob("*"))) == ([], [])


async def test_room_other_copies_hold_refuses_the_backup_before_any_scratch_and_it_goes_through_once_they_end(
    world: World, clock: Clock
) -> None:
    # Given other copies holding all the room above the floor but a few bytes short of this backup's.
    with reserve_headroom(world.root, ROOM - backup_cap(world) + 1):
        # When the worker snapshots the agent.
        assert await world.snapshot() == SnapshotOutcome.FAILED
    # Then no container ran and no scratch directory was created.
    assert (world.docker.runs, work_root(world.root).exists()) == ([], False)
    # And once the other copies are over, the next pass after its backoff publishes.
    clock.advance(2 * interval())
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED


@pytest.mark.parametrize("ending", ["published", "backup crashed"])
async def test_the_scratch_directory_is_removed_before_the_room_is_given_back(
    world: World, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    # Given a note of each reservation's start and end and of each directory removed.
    events: list[str] = []
    reserve = snapshots.reserve_headroom

    @contextmanager
    def watched(path: Path, expected_bytes: int = 0) -> Generator[Reservation]:
        with reserve(path, expected_bytes) as reservation:
            events.append("reserved")
            try:
                yield reservation
            finally:
                events.append("released")

    rmtree = shutil.rmtree

    def removing(path: Path, *, ignore_errors: bool = False) -> None:
        rmtree(path, ignore_errors=ignore_errors)
        parts = Path(path).relative_to(world.root).parts
        events.append(f"removed {parts[1]} at depth {len(parts)}")

    monkeypatch.setattr(snapshots, "reserve_headroom", watched)
    monkeypatch.setattr(shutil, "rmtree", removing)
    if ending == "backup crashed":
        world.docker.act = crashed()
    # When the worker snapshots the agent.
    assert await world.snapshot() == (SnapshotOutcome.PUBLISHED if ending == "published" else SnapshotOutcome.FAILED)
    # Then the work directory the archive sat in was the last thing removed, while the room was still held.
    assert events[0] == "reserved"
    assert events[-2:] == ["removed create at depth 3", "released"]


async def test_an_archive_that_expands_into_more_room_than_is_left_fails_the_pass_without_rejecting_it(
    world: World, clock: Clock
) -> None:
    # Given a current snapshot, then a change whose 4 MiB database gzips to almost nothing.
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    previous = world.names()
    _ = inflated_database(world.agent_dir / "knowledge" / "big.sqlite", 4)
    backup = world.docker.act

    def backing_up(mounts: dict[str, Path]) -> str:
        report = backup(mounts)
        world.disk.free = FLOOR + MIB
        return report

    world.docker.act = backing_up
    # When the backup leaves the host with 1 MiB beyond its floor, and the worker checks the archive.
    assert await world.snapshot() == SnapshotOutcome.FAILED
    # Then it failed for the room, not rejected as a damaged archive: the previous snapshot stays and nothing is left.
    assert world.names() == previous
    assert list((work_root(world.root) / "create").iterdir()) == []
    assert room_left(world.root, world.disk.free) == MIB
    # And with the room back, the same change is published after the backoff.
    world.disk.free = FLOOR + ROOM
    world.docker.act = backup
    clock.advance(2 * interval())
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
    assert world.names() != previous


async def test_cancelling_the_pass_while_the_archive_is_checked_waits_for_the_thread_before_cleaning_up(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an archive check stuck on a slow volume inside the guest lane.
    reading = ParkedThread()
    inspect = worker.inspect_archive

    def stuck(archive: Path, scratch: Path, max_bytes: int) -> None:
        inspect(archive, scratch, max_bytes)
        reading.run()

    monkeypatch.setattr(worker, "inspect_archive", stuck)
    task = asyncio.create_task(world.snapshot())
    try:
        await asyncio.wait_for(reading.entered.wait(), 10)
        # When the pass is cancelled.
        _ = task.cancel()
        await turns()
        # Then it still waits for the thread: its slot, scratch directory, snapshot flock and room stay taken.
        assert not task.done()
        assert lane_gauge(GUEST_LANE, "running") == 1
        assert list((work_root(world.root) / "create").iterdir()) != []
        assert not flock_free(world.lock(".snapshot.lock"))
        assert len(holds(world)) == 1
        # When the thread returns.
        reading.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
    finally:
        reading.release.set()
    # Then the scratch directory is gone, the flock and the slot are free and nothing was published.
    assert list((work_root(world.root) / "create").iterdir()) == []
    assert flock_free(world.lock(".snapshot.lock"))
    assert (lane_gauge(GUEST_LANE, "running"), world.store.writes, holds(world)) == (0, [], [])
    # And the next pass publishes: a cancellation is no failure to back off from.
    monkeypatch.setattr(worker, "inspect_archive", inspect)
    assert await world.snapshot() == SnapshotOutcome.PUBLISHED
