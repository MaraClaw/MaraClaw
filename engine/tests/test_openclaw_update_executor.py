"""OpenClaw cutover executor: success, rollback paths, interrupted recovery and desired-state CAS."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import tarfile
import threading
import uuid
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import cast, override

import pytest
from anyio import Event, create_task_group, fail_after
from anyio.abc import TaskStatus
from pywhales import DockerClient
from pywhales.exceptions import DockerException

from app.core.domain.agents import AgentStatus
from app.core.thread_slots import SlotsBusyError
from app.records.agent import AgentRecord
from app.records.openclaw_update import OpenClawUpdateRunRecord, RunJournal, RunState
from app.runtime.tasks import capped_backoff
from app.services import guest_folder_copies, openclaw_update_executor as executor_module
from app.services.agent_manager import guest_container_name
from app.services.agent_setup_lock import WorkspaceLockTimeoutError, setup_workspace_lock
from app.services.agent_state_snapshot import AGENT_DB
from app.services.docker_capacity import DockerBusyError, DockerPriority
from app.services.guest_environment import GATEWAY_AUTH_ENV, GATEWAY_KEY_ENV, GATEWAY_KEY_FILENAME
from app.services.guest_folder_copies import DockerCopyError
from app.services.guest_folders import put_back_guest_folders
from app.services.guest_identity import GuestOwnershipError
from app.services.openclaw_convergence import remove_convergence_copies
from app.services.openclaw_gateway_config import GATEWAY_AUTH_FILENAME
from app.services.openclaw_keys import mint_openclaw_gateway_key
from app.services.openclaw_update_docker import ContainerInfo, UpgradeDocker
from app.services.openclaw_update_executor import (
    DOWNGRADE_REFUSED,
    GATEWAY_REFUSED,
    NOT_READY,
    PREFLIGHT_FAILED,
    READY_PASSES,
    SCHEMA_REFUSED,
    UpgradeExecutor,
)
from app.services.openclaw_update_floor import newest_stamp
from app.services.openclaw_update_preflight import AGENT, STATE, Staged, discard, stage
from app.services.openclaw_update_snapshot import (
    commit_snapshot,
    drop_snapshot,
    preflight_path,
    restore_snapshot,
    snapshot_path,
)
from app.services.storage_runtime.local_contained import MAX_DEPTH
from docker_lane_fakes import BusyLane
from guest_io_fixtures import BusyFiles
from host_disk_fakes import FLOOR, fake_disk, private_ledger
from openclaw_update_fakes import (
    NEW_IMAGE,
    OLD_IMAGE,
    REGISTRY_IMAGE,
    FakeContainer,
    FakeDocker,
    FakeManager,
    FakeStore,
    printed,
    record_backoff,
    refused_gateway,
    use_probe_clock,
    use_target_image,
    write_config,
    write_state_db,
)
from state_snapshot_fakes import agent_database
from test_guest_folder_copies import docker_cli
from test_openclaw_convergence import plant_copies
from thread_lane_fixtures import ParkedThread, forbid_shared_threads, turns


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.agent: AgentRecord = AgentRecord(
            id=uuid.uuid4(),
            name="Ada",
            creator_id=uuid.uuid4(),
            status=AgentStatus.RUNNING,
            container_id="old-id",
            container_port=18800,
        )
        self.run: OpenClawUpdateRunRecord = OpenClawUpdateRunRecord(
            id=uuid.uuid4(), notice_id=uuid.uuid4(), agent_id=self.agent.id, state="pending"
        )
        self.docker: FakeDocker = FakeDocker()
        self.docker.containers["old-id"] = FakeContainer(
            "old-id", guest_container_name(self.agent.id), OLD_IMAGE, agent_id=str(self.agent.id)
        )
        self.manager: FakeManager = FakeManager(self.docker, tmp_path)
        self.store: FakeStore = FakeStore({self.agent.id: self.agent}, {self.run.id: self.run})
        self.agent_dir: Path = self.manager._agent_dir(self.agent.id)
        (self.agent_dir / "workspace").mkdir(parents=True)
        (self.agent_dir / "workspace" / "memory.md").write_text("before", encoding="utf-8")
        self.executor: UpgradeExecutor = UpgradeExecutor(
            self.store, self.docker, self.manager, ready_timeout=10, ready_interval=0
        )

    @property
    def stored_run(self) -> OpenClawUpdateRunRecord:
        return self.store.runs[self.run.id]

    @property
    def stored_agent(self) -> AgentRecord:
        return self.store.agents[self.agent.id]

    def running_names(self) -> dict[str, str]:
        return {c.name: c.id for c in self.docker.containers.values()}


@pytest.fixture
def h(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Harness:
    harness = Harness(tmp_path)
    use_probe_clock(monkeypatch, harness.docker)
    use_target_image(monkeypatch)
    return harness


def write_databases(h: Harness) -> None:
    """The state and agent databases of a guest that last ran the previous OpenClaw."""
    write_state_db(h.agent_dir, "2026.11.13")
    _ = agent_database(h.agent_dir / AGENT_DB)


def assert_rolled_back(h: Harness) -> None:
    """The replacement never started, and the original is canonical, running, pinned and on its own state."""
    assert h.manager.starts == []
    assert h.running_names() == {guest_container_name(h.agent.id): "old-id"}
    original = h.docker.containers["old-id"]
    assert (original.running, original.restart) == (True, "unless-stopped")
    assert (h.stored_agent.container_id, h.stored_agent.openclaw_image_id) == ("old-id", OLD_IMAGE)
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    assert not snapshot_path(h.agent_dir, h.run.id).exists()
    assert not preflight_path(h.agent_dir, h.run.id).exists()


@pytest.mark.parametrize("initial_status", ["running", "stopped"])
async def test_success_publishes_new_container_pins_target_and_cleans_old_artifacts(h: Harness, initial_status: str):
    h.store.agents[h.agent.id] = replace(h.agent, status=initial_status)
    h.docker.containers["old-id"].running = initial_status == "running"
    # When the run executes against a healthy agent.
    await h.executor.process(h.run.id)
    # Then the DB points at the new writer, pinned to the immutable pulled image id, in one atomic publication.
    assert h.stored_run.state == "succeeded"
    new_id = h.stored_agent.container_id
    assert new_id is not None
    assert new_id != "old-id"
    assert h.stored_agent.openclaw_image_id == NEW_IMAGE
    assert h.stored_agent.container_port == 18900
    assert h.stored_agent.status == initial_status
    assert h.docker.containers[new_id].running == (initial_status == "running")
    # And the replacement ran the immutable id without rehydrating; the old parked container and snapshot are gone.
    assert h.manager.starts == [(NEW_IMAGE, False)]
    assert "old-id" not in h.docker.containers
    assert not snapshot_path(h.agent_dir, h.run.id).exists()
    assert (h.agent_dir / "workspace" / "written-by-new-writer.txt").is_file()


@pytest.mark.parametrize("starts", [True, False], ids=["upgraded", "rolled back"])
async def test_an_upgrade_keeps_the_key_and_the_token_only_the_old_container_still_holds(h: Harness, starts: bool):
    # Given a guest that lost both files, but not the environment its container was made with.
    key, key_hash = mint_openclaw_gateway_key()
    h.store.agents[h.agent.id] = replace(h.agent, api_key_hash=key_hash)
    h.docker.containers["old-id"].env = (f"{GATEWAY_KEY_ENV}={key}", f"{GATEWAY_AUTH_ENV}=the-token")
    (h.agent_dir / GATEWAY_KEY_FILENAME).mkdir()
    held: list[str] = []

    def look() -> None:
        held.extend(
            (h.agent_dir / name).read_text(encoding="utf-8") for name in (GATEWAY_KEY_FILENAME, GATEWAY_AUTH_FILENAME)
        )

    async def started() -> None:
        look()

    h.manager.after_start, h.manager.on_start_failure, h.manager.fail_start = started, look, not starts
    # When it is upgraded.
    await h.executor.process(h.run.id)
    # Then the replacement is made with both, and the key a manager was given goes on working either way.
    assert h.stored_run.state == ("succeeded" if starts else "failed")
    assert held == [key, "the-token"]
    assert h.stored_agent.api_key_hash == key_hash


async def test_an_upgrade_puts_a_folder_the_guest_linked_back_before_the_target_reads_it(h: Harness):
    # Given a guest that moved its state elsewhere in its own folder and left a link to it.
    write_databases(h)
    (h.agent_dir / "state").rename(h.agent_dir / "moved")
    (h.agent_dir / "state").symlink_to("moved")
    # When it is upgraded.
    await h.executor.process(h.run.id)
    # Then the target image was asked about the databases, and the state is a folder again.
    assert h.stored_run.state == "succeeded"
    assert h.docker.preflighted == [NEW_IMAGE]
    assert not (h.agent_dir / "state").is_symlink()
    assert newest_stamp(h.agent_dir) is not None


async def test_an_upgrade_brings_a_folder_the_guest_moved_into_its_container_back_first(h: Harness, tmp_path: Path):
    # Given a guest whose state lives in its container, where a link leads to it.
    write_databases(h)
    h.docker.moved_out = tmp_path / "container"
    h.docker.moved_out.mkdir()
    (h.agent_dir / "state").rename(h.docker.moved_out / "state")
    (h.agent_dir / "state").symlink_to("/home/node/state")
    # When it is upgraded.
    await h.executor.process(h.run.id)
    # Then it came back from the stopped container before the target image was asked about the databases.
    assert h.stored_run.state == "succeeded"
    calls = [name for name, _ in h.docker.calls]
    assert calls.index("stop") < calls.index("bring_back")
    assert ("bring_back", "old-id:state") in h.docker.calls
    assert h.docker.preflighted == [NEW_IMAGE]
    assert newest_stamp(h.agent_dir) is not None


@pytest.mark.parametrize(
    "failure",
    [
        "too large",
        DockerCopyError("docker cp failed"),
        OSError(errno.ENOSPC, "Host disk headroom is short"),
        tarfile.ReadError("The archive ends in a file"),
        ValueError("A name in the archive leads out of the folder"),
        OverflowError("timestamp out of range"),
    ],
    ids=lambda failure: failure if isinstance(failure, str) else type(failure).__name__,
)
async def test_an_upgrade_that_cannot_bring_a_folder_back_returns_to_the_container_that_has_it(
    h: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | Exception
):
    # Given a guest with two folders in its container, the second of which does not come back.
    write_databases(h)
    h.docker.moved_out = tmp_path / "container/home/node"
    h.docker.moved_out.mkdir(parents=True)
    for name in ("agents", "state"):
        (h.agent_dir / name).rename(h.docker.moved_out / name)
        (h.agent_dir / name).symlink_to(f"/home/node/{name}")
    bring_back = FakeDocker.bring_back
    command = docker_cli(tmp_path, tmp_path / "container", h.agent_dir)
    real = UpgradeDocker(cast("DockerClient", SimpleNamespace(docker_cmd=command)))

    def failing(docker: FakeDocker, reference: str, agent_dir: Path, path: PurePosixPath) -> Sequence[PurePosixPath]:
        if path.name != "state":
            return bring_back(docker, reference, agent_dir, path)
        if isinstance(failure, Exception):
            raise failure
        return real.bring_back(reference, agent_dir, path)

    monkeypatch.setattr(FakeDocker, "bring_back", failing)
    monkeypatch.setattr(guest_folder_copies, "_MOST_BYTES", 4096)
    _ = private_ledger(monkeypatch)
    # When it is upgraded.
    await h.executor.process(h.run.id)
    # Then the old container runs again, with the folder still in it and the link to it, and has lost nothing.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "cutover_failed")
    assert_rolled_back(h)
    assert h.docker.preflighted == []
    assert (h.agent_dir / "state").readlink() == Path("/home/node/state")
    assert (h.docker.moved_out / "state/openclaw.sqlite").is_file()
    assert (h.agent_dir / AGENT_DB).is_file()
    assert sorted(path.name for path in h.agent_dir.iterdir()) == ["agents", "state", "workspace"]


@pytest.mark.parametrize("deep", [False, True])
async def test_an_upgrade_brings_back_what_a_second_link_leads_to_or_returns_to_the_container(
    h: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deep: bool
):
    # Given a guest whose link leads to its container only through another one, to a folder of any or of too many levels.
    write_databases(h)
    there = tmp_path / "container/home/node/moved"
    there.parent.mkdir(parents=True)
    (h.agent_dir / "state").rename(there)
    if deep:
        (there / "/".join("d" * (MAX_DEPTH + 1))).mkdir(parents=True)
    (h.agent_dir / "state").symlink_to("state2")
    (h.agent_dir / "state2").symlink_to("/home/node/moved")
    command = docker_cli(tmp_path, tmp_path / "container", h.agent_dir)
    real = UpgradeDocker(cast("DockerClient", SimpleNamespace(docker_cmd=command)))
    monkeypatch.setattr(FakeDocker, "bring_back", lambda _self, *given: real.bring_back(*given))
    _ = private_ledger(monkeypatch)
    # When it is upgraded.
    await h.executor.process(h.run.id)
    # Then the target image was asked about its history, or the old container runs again and still has it.
    assert h.docker.preflighted == ([] if deep else [NEW_IMAGE])
    assert h.stored_run.state == ("failed" if deep else "succeeded")
    assert (h.agent_dir / "state").is_symlink() is deep
    assert (there / "openclaw.sqlite").is_file()
    if deep:
        assert_rolled_back(h)
    else:
        assert newest_stamp(h.agent_dir) is not None
    assert [path.name for path in h.agent_dir.iterdir() if "displaced" in path.name] == []


@pytest.mark.parametrize("initial_status", ["running", "stopped"])
async def test_success_removes_the_convergence_copies_the_new_guest_wrote(h: Harness, initial_status: str):
    # Given a replacement guest whose first start writes OpenClaw's convergence copies, and a file beside them.
    h.store.agents[h.agent.id] = replace(h.agent, status=initial_status)
    h.docker.containers["old-id"].running = initial_status == "running"
    copies: list[Path] = []
    bystander = h.agent_dir / "openclaw.json.bak"

    async def first_start() -> None:
        copies.extend(plant_copies(h.agent_dir))
        _ = bystander.write_text("{}", encoding="utf-8")

    h.manager.after_start = first_start
    # When the run executes against a healthy agent.
    await h.executor.process(h.run.id)
    # Then the run succeeded, the copies are gone and nothing else in the state directory was touched.
    assert h.stored_run.state == "succeeded"
    assert len(copies) == 3
    assert [copy for copy in copies if copy.exists()] == []
    assert bystander.is_file()
    assert (h.agent_dir / "workspace" / "written-by-new-writer.txt").is_file()


async def test_cleanup_ownership_refusal_preserves_published_success_and_continues_cleanup(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the parked guest's ownership is refused when cleanup inspects it after publication.
    foreign_owner = str(uuid.uuid4())
    inspect = FakeDocker.inspect

    def inspect_after_publication(docker: FakeDocker, reference: str) -> ContainerInfo | None:
        if reference == "old-id" and h.stored_run.state == "succeeded":
            docker.containers[reference].agent_id = foreign_owner
        return inspect(docker, reference)

    warnings: list[tuple[uuid.UUID, GuestOwnershipError]] = []

    def record_warning(_message: str, run_id: uuid.UUID, error: GuestOwnershipError) -> None:
        assert h.stored_run.state == "succeeded"
        warnings.append((run_id, error))

    monkeypatch.setattr(FakeDocker, "inspect", inspect_after_publication)
    monkeypatch.setattr(executor_module.logger, "warning", record_warning)
    # When the healthy replacement is published and post-success cleanup runs.
    await h.executor.process(h.run.id)
    # Then the new writer remains published, the foreign guest is untouched, and snapshot cleanup still completes.
    assert h.stored_run.state == "succeeded"
    assert h.stored_agent.status == "running"
    assert h.stored_agent.openclaw_image_id == NEW_IMAGE
    new_id = h.stored_agent.container_id
    assert new_id is not None
    assert new_id != "old-id"
    assert h.docker.containers[new_id].running
    parked = f"{guest_container_name(h.agent.id)}-prev-{str(h.run.id)[:8]}"
    assert h.docker.calls == [("restart", "old-id=no"), ("stop", "old-id"), ("rename", f"old-id->{parked}")]
    assert h.docker.containers["old-id"].agent_id == foreign_owner
    assert not snapshot_path(h.agent_dir, h.run.id).exists()
    assert len(warnings) == 1
    run_id, refusal = warnings[0]
    assert run_id == h.run.id
    assert (refusal.reference, refusal.actual_agent_id) == ("old-id", foreign_owner)


async def test_old_container_is_parked_with_no_restart_before_the_snapshot_and_new_start(h: Harness):
    await h.executor.process(h.run.id)
    calls = h.docker.calls[:3]
    parked = f"{guest_container_name(h.agent.id)}-prev-{str(h.run.id)[:8]}"
    assert calls == [("restart", "old-id=no"), ("stop", "old-id"), ("rename", f"old-id->{parked}")]


async def test_pull_failure_fails_the_run_and_leaves_the_old_guest_untouched(h: Harness):
    h.docker.pull_error = True
    await h.executor.process(h.run.id)
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "pull_failed")
    assert h.docker.calls == []
    assert h.docker.containers["old-id"].running
    assert h.stored_agent.container_id == "old-id"
    assert h.manager.starts == []


@pytest.mark.parametrize("status", ["error", "creating"])
async def test_ineligible_agent_fails_not_running_without_mutation(h: Harness, status: str):
    h.store.agents[h.agent.id] = replace(h.agent, status=status)
    await h.executor.process(h.run.id)
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "not_running")
    assert h.docker.calls == []


@pytest.mark.parametrize("initial_status", ["running", "stopped"])
async def test_new_container_start_failure_rolls_back_state_and_restarts_the_original(h: Harness, initial_status: str):
    h.store.agents[h.agent.id] = replace(h.agent, status=initial_status)
    h.docker.containers["old-id"].running = initial_status == "running"
    # Given the new writer dirties the shared state before it fails.
    h.manager.fail_start = True
    await h.executor.process(h.run.id)
    # Then the run failed, the writer's changes were discarded and the original is canonical, running and pinned.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "start_failed")
    assert not (h.agent_dir / "workspace" / "written-by-new-writer.txt").exists()
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    original = h.docker.containers["old-id"]
    assert original.name == guest_container_name(h.agent.id)
    assert original.running == (initial_status == "running")
    assert h.stored_agent.status == initial_status
    assert original.restart == "unless-stopped"
    assert h.stored_agent.openclaw_image_id == OLD_IMAGE
    assert h.stored_agent.container_id == "old-id"


@pytest.mark.parametrize("short_of", ["the floor", "the floor and the agent directory"])
async def test_a_short_host_disk_fails_the_cutover_before_the_snapshot_and_brings_the_original_back(
    h: Harness, monkeypatch: pytest.MonkeyPatch, short_of: str
) -> None:
    # Given a host disk one byte short of its headroom, or of its headroom plus the agent directory the snapshot copies.
    disk = fake_disk(monkeypatch, free=FLOOR - 1 if short_of == "the floor" else FLOOR + len("before") - 1)
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then the snapshot failed like any copy failure: nothing was copied, the new image never started.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "cutover_failed")
    assert not snapshot_path(h.agent_dir, h.run.id).parent.exists()
    assert h.manager.starts == []
    assert disk.asked == [h.agent_dir.parent]
    # And the original guest is canonical and running again with its state as it was.
    original = h.docker.containers["old-id"]
    assert (original.name, original.running) == (guest_container_name(h.agent.id), True)
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    assert (h.stored_agent.container_id, h.stored_agent.openclaw_image_id) == ("old-id", OLD_IMAGE)


async def test_readiness_failure_removes_new_writer_before_restoring_state(h: Harness):
    h.docker.ready_results = {}
    created: list[str] = []

    def never_ready(reference: str) -> None:
        if reference.startswith("new-"):
            created.append(reference)
            h.docker.ready_results[reference] = [False] * 100

    h.docker.on_ready = never_ready
    await h.executor.process(h.run.id)
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "not_ready")
    assert created, "readiness was probed on the new writer"
    removal = h.docker.calls.index(("remove", created[0]))
    assert removal < h.docker.calls.index(("start", "old-id"))
    assert set(h.running_names()) == {guest_container_name(h.agent.id)}
    assert h.running_names()[guest_container_name(h.agent.id)] == "old-id"
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"


async def test_readiness_needs_consecutive_passes_not_one_lucky_probe(h: Harness):
    # Given probes that pass, fail, then pass twice.
    def script_probes(reference: str) -> None:
        _ = h.docker.ready_results.setdefault(reference, [True, False, True, True])

    h.docker.on_ready = script_probes
    await h.executor.process(h.run.id)
    assert READY_PASSES == 2
    assert h.stored_run.state == "succeeded"


@pytest.mark.parametrize("stamp", [write_state_db, write_config])
async def test_a_target_older_than_the_state_is_refused_before_anything_is_stopped(
    h: Harness, stamp: Callable[[Path, str], None]
):
    # Given state a 2026.12.1 gateway created (the stamp of its state database) or last wrote (the stamp of its config), and a
    # target image that runs 2026.11.13.
    stamp(h.agent_dir, "2026.12.1")
    h.docker.target_version = (2026, 11, 13)
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then it is refused with its own code and nothing was stopped, renamed, journaled, snapshotted or started.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", DOWNGRADE_REFUSED)
    assert h.docker.calls == []
    assert h.manager.starts == []
    assert h.stored_run.journal == h.run.journal
    assert not snapshot_path(h.agent_dir, h.run.id).parent.exists()
    # And the old guest keeps running on its own image.
    assert h.docker.containers["old-id"].running
    assert (h.stored_agent.container_id, h.stored_agent.openclaw_image_id) == ("old-id", None)


async def test_a_target_older_than_the_config_is_refused_though_the_state_database_allows_it(h: Harness):
    # Given the state database a 2026.12.6 gateway created, a config 2026.12.7 wrote since, and a target that runs 2026.12.6.
    write_state_db(h.agent_dir, "2026.12.6")
    write_config(h.agent_dir, "2026.12.7")
    h.docker.target_version = (2026, 12, 6)
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then the newer of the two stamps refuses it, and nothing was stopped.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", DOWNGRADE_REFUSED)
    assert h.docker.calls == []
    assert h.docker.containers["old-id"].running


@pytest.mark.parametrize("stamp", [write_state_db, write_config])
@pytest.mark.parametrize(("written_by", "target"), [("2026.11.12", (2026, 12, 1)), ("2026.12.1", (2026, 12, 1))])
async def test_a_target_at_or_above_the_state_upgrades(
    h: Harness, written_by: str, target: tuple[int, ...], stamp: Callable[[Path, str], None]
):
    # Given state written by an older or the same OpenClaw as the target runs.
    stamp(h.agent_dir, written_by)
    h.docker.target_version = target
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then the upgrade goes through, after one version read of the pinned target.
    assert h.stored_run.state == "succeeded"
    assert h.stored_agent.openclaw_image_id == NEW_IMAGE
    assert h.docker.versions_read == [NEW_IMAGE]


async def test_the_target_image_reads_the_snapshots_databases_before_the_replacement_starts(h: Harness) -> None:
    # Given the databases of a guest on the previous OpenClaw.
    write_databases(h)
    seen: list[tuple[list[str], bool, list[tuple[str, bool]]]] = []

    def read_copies(staged: Staged) -> None:
        names = sorted(path.name for path in staged.directory.iterdir())
        seen.append((names, snapshot_path(h.agent_dir, h.run.id).is_dir(), list(h.manager.starts)))

    copies_at_start: list[bool] = []

    async def started() -> None:
        copies_at_start.append(preflight_path(h.agent_dir, h.run.id).exists())

    h.docker.on_preflight = read_copies
    h.manager.after_start = started
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then the immutable target image read copies of both databases after the snapshot was committed and before anything
    # started, and the cutover went on.
    assert seen == [(["openclaw-agent.sqlite", "openclaw.sqlite"], True, [])]
    assert h.docker.preflighted == [NEW_IMAGE]
    assert h.stored_run.state == "succeeded"
    # And the copies did not outlive the preflight: the replacement started without them.
    assert copies_at_start == [False]


async def test_an_agent_with_no_databases_has_nothing_to_preflight(h: Harness) -> None:
    await h.executor.process(h.run.id)
    assert h.stored_run.state == "succeeded"
    assert h.docker.preflighted == []
    assert not preflight_path(h.agent_dir, h.run.id).exists()


@pytest.mark.parametrize(
    ("output", "failure", "code"),
    [
        pytest.param(
            printed("newer-state-on-1113", STATE, AGENT), None, SCHEMA_REFUSED, id="a database newer than the target"
        ),
        pytest.param(
            printed("random-bytes", STATE, AGENT), None, PREFLIGHT_FAILED, id="a database it cannot vouch for"
        ),
        pytest.param("", None, PREFLIGHT_FAILED, id="no output"),
        pytest.param(None, DockerException(["docker", "run"], 125), PREFLIGHT_FAILED, id="a one-off that failed"),
        pytest.param(None, OSError("docker is unreachable"), PREFLIGHT_FAILED, id="a one-off that never ran"),
    ],
)
async def test_a_target_that_cannot_open_the_databases_rolls_the_cutover_back_before_it_starts(
    h: Harness, output: str | None, failure: Exception | None, code: str
) -> None:
    # Given the target image refuses a database, cannot vouch for it, or its one-off container does not report.
    write_databases(h)
    h.docker.preflight_output, h.docker.preflight_error = output, failure
    copies: list[Path] = []
    h.docker.on_preflight = lambda staged: copies.append(staged.directory)
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then the run failed with the code that tells which, after the target image looked at the copies once.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", code)
    assert h.docker.preflighted == [NEW_IMAGE]
    # And, like an unready replacement, nothing started and the original is back on its restored state; no copy is left.
    assert_rolled_back(h)
    assert [path.exists() for path in copies] == [False]


async def test_a_database_that_cannot_be_consolidated_fails_the_cutover_before_the_one_off_runs(h: Harness) -> None:
    # Given a state database a snapshot copy opens and an agent database SQLite cannot read.
    write_state_db(h.agent_dir, "2026.11.13")
    (h.agent_dir / AGENT_DB).parent.mkdir(parents=True)
    (h.agent_dir / AGENT_DB).write_bytes(b"not a database " * 300)
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then no container was asked, the run failed as one whose preflight could not run, and the original is back.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", PREFLIGHT_FAILED)
    assert h.docker.preflighted == []
    assert_rolled_back(h)


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ({}, GATEWAY_REFUSED),
        ({"ExitCode": 137}, NOT_READY),
        ({"Status": "running", "Restarting": False, "ExitCode": 0}, NOT_READY),
    ],
)
async def test_a_replacement_whose_gateway_exited_78_fails_at_once_and_rolls_back(
    h: Harness, state: dict[str, object], code: str
):
    # Given a replacement that never answers and whose container Docker reports like the 2026.11.13 crash loop of the lab.
    probed: list[str] = []

    def never_ready(reference: str) -> None:
        if reference.startswith("new-"):
            probed.append(reference)
            h.docker.ready_results[reference] = [False] * 100
            h.docker.run_states[reference] = refused_gateway(state)

    h.docker.on_ready = never_ready
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then exit status 78 ends the wait with its own code after one probe; any other state waits out the window.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", code)
    assert (len(probed) == 1) == (code == GATEWAY_REFUSED)
    # And the rollback is the usual one: the new writer is gone, the original runs again on its own state and image.
    assert h.docker.calls.index(("remove", probed[0])) < h.docker.calls.index(("start", "old-id"))
    assert h.running_names() == {guest_container_name(h.agent.id): "old-id"}
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    assert h.stored_agent.openclaw_image_id == OLD_IMAGE


async def test_run_in_cutover_rolls_back_instead_of_rolling_forward(h: Harness):
    # Given a worker died after the new writer started: parked original, committed snapshot, dirty state.
    canonical = guest_container_name(h.agent.id)
    parked = f"{canonical}-prev-{str(h.run.id)[:8]}"
    h.docker.containers["old-id"].name = parked
    h.docker.containers["old-id"].running = False
    h.docker.containers["old-id"].restart = "no"
    h.docker.containers["new-1"] = FakeContainer("new-1", canonical, NEW_IMAGE, agent_id=str(h.agent.id))
    _ = commit_snapshot(h.agent_dir, h.run.id)
    (h.agent_dir / "workspace" / "memory.md").write_text("after the new writer", encoding="utf-8")
    journal = RunJournal(
        target_image_id=NEW_IMAGE,
        old_container_id="old-id",
        old_image_id=OLD_IMAGE,
        canonical_name=canonical,
        parked_name=parked,
    )
    h.store.runs[h.run.id] = replace(h.run, state="cutover", journal=journal)
    # When another worker takes the run.
    await h.executor.process(h.run.id)
    # Then it rolled back (and never started anything new).
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "interrupted")
    assert "new-1" not in h.docker.containers
    assert h.docker.containers["old-id"].name == canonical
    assert h.docker.containers["old-id"].running
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    assert h.manager.starts == []
    assert h.stored_agent.openclaw_image_id == OLD_IMAGE


async def test_interrupted_cutover_stops_original_before_restore(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a worker died just after journaling cutover, before stopping the original or taking a snapshot.
    canonical = guest_container_name(h.agent.id)
    journal = RunJournal(
        target_image_id=NEW_IMAGE,
        old_container_id="old-id",
        old_image_id=OLD_IMAGE,
        canonical_name=canonical,
        parked_name=f"{canonical}-prev-{str(h.run.id)[:8]}",
    )
    h.store.runs[h.run.id] = replace(h.run, state="cutover", journal=journal)
    observed: list[tuple[str, bool]] = []

    def observe_restore(agent_dir: Path, run_id: uuid.UUID) -> bool:
        observed.append(("restore", h.docker.containers["old-id"].running))
        return restore_snapshot(agent_dir, run_id)

    monkeypatch.setattr(executor_module, "restore_snapshot", observe_restore)
    # When another worker recovers the interrupted run.
    await h.executor.process(h.run.id)
    # Then restore runs with the original stopped, before it resumes service.
    assert observed == [("restore", False)]
    assert h.docker.containers["old-id"].running
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "interrupted")


async def test_crash_between_the_rename_steps_is_finished_by_recovery(h: Harness):
    # Given the restore's first rename (agent dir -> discard) finished and nothing else did.
    canonical = guest_container_name(h.agent.id)
    parked = f"{canonical}-prev-{str(h.run.id)[:8]}"
    h.docker.containers["old-id"].name = parked
    h.docker.containers["old-id"].running = False
    _ = commit_snapshot(h.agent_dir, h.run.id)
    (h.agent_dir / "workspace" / "memory.md").write_text("new writer", encoding="utf-8")
    discard = h.agent_dir.with_name(f"{h.agent_dir.name}.rollback-{str(h.run.id)[:8]}")
    h.agent_dir.rename(discard)
    journal = RunJournal(
        target_image_id=NEW_IMAGE,
        old_container_id="old-id",
        old_image_id=OLD_IMAGE,
        canonical_name=canonical,
        parked_name=parked,
    )
    h.store.runs[h.run.id] = replace(h.run, state="cutover", journal=journal)
    await h.executor.process(h.run.id)
    assert h.stored_run.failure_code == "interrupted"
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    assert h.docker.containers["old-id"].running


async def test_admin_stop_during_cutover_never_resurrects_the_agent(h: Harness):
    # Given a disable lands while the new writer is becoming ready.
    def disable(reference: str) -> None:
        if reference.startswith("new-"):
            h.store.agents[h.agent.id] = replace(h.store.agents[h.agent.id], status="stopped")

    h.docker.on_ready = disable
    await h.executor.process(h.run.id)
    # Then publication's CAS refused, the writer is gone, and the original stays stopped under its canonical name.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "publish_conflict")
    assert h.stored_agent.status == "stopped"
    assert h.stored_agent.container_id == "old-id"
    original = h.docker.containers["old-id"]
    assert original.name == guest_container_name(h.agent.id)
    assert not original.running
    assert len(h.docker.containers) == 1


async def test_deleted_agent_during_cutover_removes_every_container_and_resurrects_nothing(h: Harness):
    def delete(reference: str) -> None:
        if reference.startswith("new-"):
            h.store.agents.pop(h.agent.id, None)

    h.docker.on_ready = delete
    await h.executor.process(h.run.id)
    assert h.docker.containers == {}
    assert h.agent.id not in h.store.agents
    assert h.stored_run.state == "failed"


async def test_rollback_failure_is_visible_and_keeps_artifacts(h: Harness):
    # Given the new start fails and the parked original disappears before rollback can restart it.
    h.manager.fail_start = True

    def lose_original() -> None:
        del h.docker.containers["old-id"]

    h.manager.on_start_failure = lose_original
    await h.executor.process(h.run.id)
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "rollback_failed")
    assert h.stored_agent.status == "error"
    assert h.stored_agent.openclaw_image_id == OLD_IMAGE
    assert list(h.agent_dir.parent.glob("*.rollback-*")), "discarded writer state is preserved for inspection"


async def test_a_second_worker_finding_a_terminal_run_does_nothing(h: Harness):
    await h.executor.process(h.run.id)
    calls_after_first = list(h.docker.calls)
    await h.executor.process(h.run.id)
    assert h.docker.calls == calls_after_first


@pytest.mark.parametrize("state", ["pending", "cutover"])
async def test_busy_workspace_leaves_active_run_untouched(
    h: Harness, monkeypatch: pytest.MonkeyPatch, state: RunState
) -> None:
    before = replace(h.run, state=state, journal=RunJournal(old_container_id="old-id"))
    h.store.runs[before.id] = before
    monkeypatch.setattr(executor_module, "LIFECYCLE_LOCK_TIMEOUT_SECONDS", 0)
    release, processed = Event(), Event()

    async def hold_lock(*, task_status: TaskStatus[None]) -> None:
        async with setup_workspace_lock(h.agent_dir):
            task_status.started()
            await release.wait()

    async def process() -> None:
        await h.executor.process(before.id)
        processed.set()

    async with create_task_group() as group:
        await group.start(hold_lock)
        try:
            with fail_after(5):
                group.start_soon(process)
                await processed.wait()
            assert h.stored_run == before
            assert h.store.writes == []
            assert h.docker.pulled == h.docker.inspected == h.docker.calls == h.manager.starts == []
            assert h.docker.probe_clock == 0
        finally:
            release.set()


class _PausedFailingPull(FakeDocker):
    """Fail the pull only after the test lets the other worker take ownership."""

    loop: asyncio.AbstractEventLoop
    pulling: Event
    fail_pull: threading.Event

    @override
    def pull(self, reference: str) -> str:
        self.pulled.append(reference)
        self.loop.call_soon_threadsafe(self.pulling.set)
        assert self.fail_pull.wait(5)
        raise DockerException(["docker", "pull", reference], 1)


@pytest.mark.parametrize("owner_finished", [False, True])
async def test_second_workers_failed_pull_cannot_terminate_a_run_the_first_worker_owns(
    h: Harness, monkeypatch: pytest.MonkeyPatch, owner_finished: bool
) -> None:
    monkeypatch.setattr(executor_module, "LIFECYCLE_LOCK_TIMEOUT_SECONDS", 0)
    release, at_publication_gate, first_done, second_done = Event(), Event(), Event(), Event()

    async def hold_before_publication() -> None:
        at_publication_gate.set()
        await release.wait()

    failing = _PausedFailingPull(containers=h.docker.containers)
    failing.loop, failing.pulling, failing.fail_pull = asyncio.get_running_loop(), Event(), threading.Event()
    h.manager.after_start = hold_before_publication

    async def process(executor: UpgradeExecutor, done: Event) -> None:
        await executor.process(h.run.id)
        done.set()

    async with create_task_group() as group:
        try:
            group.start_soon(process, UpgradeExecutor(h.store, failing, h.manager), second_done)
            with fail_after(5):
                await failing.pulling.wait()
                group.start_soon(process, h.executor, first_done)
                await at_publication_gate.wait()
                if owner_finished:
                    release.set()
                    await first_done.wait()
                before = h.stored_run
                writes_before = list(h.store.writes)
                failing.fail_pull.set()
                await second_done.wait()
                assert h.stored_run == before
                assert h.store.writes == writes_before
                assert len(failing.pulled) == 1
                assert failing.inspected == failing.calls == []
        finally:
            failing.fail_pull.set()
            release.set()

    assert h.stored_run.state == "succeeded"
    assert h.stored_agent.openclaw_image_id == NEW_IMAGE


async def test_failed_pull_still_terminates_a_run_nobody_has_started(h: Harness):
    h.docker.pull_error = True
    await h.executor.process(h.run.id)
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "pull_failed")


@pytest.mark.parametrize("foreign_ref", ["new-id", "canonical", "old-id"])
async def test_rollback_preflights_all_labels_before_removing_any_writer(h: Harness, foreign_ref: str) -> None:
    # Given recovery has an owned writer followed by a foreign canonical holder (or a foreign journal ID).
    canonical = f"maraclaw-agent-{h.agent.id}"
    h.docker.containers["old-id"].name = f"{canonical}-prev"
    h.docker.containers["old-id"].agent_id = str(uuid.uuid4() if foreign_ref == "old-id" else h.agent.id)
    for ref, name in (("new-id", "new-writer"), ("canonical", canonical)):
        h.docker.containers[ref] = FakeContainer(
            ref, name, NEW_IMAGE, agent_id=str(uuid.uuid4() if ref == foreign_ref else h.agent.id)
        )
    journal = RunJournal(old_container_id="old-id", new_container_id="new-id", canonical_name=canonical)
    run = replace(h.run, state="cutover", journal=journal)
    # When recovery tries to restore the original.
    with pytest.raises(GuestOwnershipError) as error:
        await h.executor._restore_original(run, h.agent_dir, journal)
    # Then every reference was checked before any stop, remove, rename or filesystem restore.
    assert error.value.agent_id == h.agent.id
    assert h.docker.calls == []
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"


async def test_recovery_keeps_legacy_journal_names_compatible(h: Harness) -> None:
    # Given an interrupted upgrade journal produced by the shipped short-name implementation.
    canonical = f"maraclaw-agent-{str(h.agent.id)[:8]}"
    original = h.docker.containers["old-id"]
    original.name = f"{canonical}-prev"
    original.agent_id = str(h.agent.id)
    h.docker.containers["new-id"] = FakeContainer("new-id", canonical, NEW_IMAGE, agent_id=str(h.agent.id))
    journal = RunJournal(old_container_id="old-id", canonical_name=canonical)
    h.store.runs[h.run.id] = replace(h.run, state="cutover", journal=journal)
    # When the interrupted upgrade is recovered.
    await h.executor.process(h.run.id)
    # Then the labeled legacy original is restored without rewriting the persisted journal name.
    assert h.stored_run.failure_code == "interrupted"
    assert original.name == canonical
    assert set(h.docker.containers) == {"old-id"}


@pytest.mark.parametrize("foreign_ref", ["old-id", "canonical"])
async def test_cutover_rejects_foreign_refs_before_journaling_or_stopping(h: Harness, foreign_ref: str) -> None:
    # Given a foreign persisted guest or full-name holder before the cutover starts.
    owner = str(uuid.uuid4())
    if foreign_ref == "old-id":
        h.docker.containers["old-id"].agent_id = owner
    else:
        h.docker.containers["old-id"].name = "legacy-name"
        h.docker.containers["foreign"] = FakeContainer(
            "foreign", guest_container_name(h.agent.id), NEW_IMAGE, agent_id=owner
        )
    # When the worker processes the pending upgrade under its real exclusion lock.
    with pytest.raises(GuestOwnershipError):
        await h.executor.process(h.run.id)
    # Then neither Docker nor the recovery journal was mutated.
    assert h.docker.calls == []
    assert h.stored_run.state == "pending"
    assert h.stored_run.journal == {}


class _WorkerCrash(BaseException):
    """Simulate process death without entering the executor's exception rollback."""


@pytest.fixture
async def leaked(h: Harness, monkeypatch: pytest.MonkeyPatch) -> Harness:
    # Given publication commits, but the worker dies before either cleanup operation.
    async def crash(_run: OpenClawUpdateRunRecord, _agent_dir: Path, _old_id: str = "") -> None:
        raise _WorkerCrash

    with monkeypatch.context() as patch:
        patch.setattr(h.executor, "_cleanup_success", crash)
        with pytest.raises(_WorkerCrash):
            await h.executor.process(h.run.id)
    assert h.stored_run.state == "succeeded"
    assert snapshot_path(h.agent_dir, h.run.id).is_dir()
    assert "old-id" in h.docker.containers
    h.docker.calls.clear()
    return h


async def test_reconcile_reclaims_published_crash_artifacts_and_is_idempotent(leaked: Harness) -> None:
    # Given a changed parked name and unrelated lookalikes, including a colliding short run ID.
    h = leaked
    h.docker.containers["old-id"].name = "renamed-by-operator"
    sibling_id = uuid.UUID(hex=h.run.id.hex[:8] + ("0" * 23) + "1")
    sibling = snapshot_path(h.agent_dir, sibling_id)
    sibling.mkdir()
    parked = h.stored_run.journal.get("parked_name")
    assert parked is not None
    h.docker.containers["unrelated"] = FakeContainer("unrelated", parked, OLD_IMAGE)
    # When a restarted executor sweeps, and another restart repeats the same candidate.
    unmarked = h.stored_run.journal
    await UpgradeExecutor(h.store, h.docker, h.manager).reconcile_success_artifacts()
    # A worker that died after the cleanup and before the mark leaves the journal as it was.
    h.store.runs[h.run.id] = replace(h.stored_run, journal=unmarked)
    await UpgradeExecutor(h.store, h.docker, h.manager).reconcile_success_artifacts()
    # Then only the journal's old ID and full-UUID snapshot were removed, exactly once, and the run is marked.
    assert h.docker.calls == [("remove", "old-id")]
    assert set(h.docker.containers) == {h.stored_agent.container_id, "unrelated"}
    assert not snapshot_path(h.agent_dir, h.run.id).exists()
    assert sibling.is_dir()
    assert (h.agent_dir / "workspace" / "written-by-new-writer.txt").read_text() == "new"
    assert h.stored_run.state == "succeeded"
    assert "artifacts_removed_at" in h.stored_run.journal


async def test_a_cleaned_run_is_not_visited_again(h: Harness) -> None:
    # Given an upgrade whose parked guest and snapshot were both removed right after publication.
    await h.executor.process(h.run.id)
    assert h.stored_run.state == "succeeded"
    h.docker.inspected.clear()
    # When later sweeps run while another owner holds the workspace, which a sweep waits for without a limit.
    async with setup_workspace_lock(h.agent_dir):
        with fail_after(5):
            for _ in range(3):
                await h.executor.reconcile_success_artifacts()
    # Then none of them asked for the lock or looked at Docker.
    assert h.docker.inspected == []


@pytest.mark.parametrize("state", ["pending", "cutover"])
async def test_reconcile_skips_agents_with_active_runs(leaked: Harness, state: str) -> None:
    # Given another upgrade has claimed this agent.
    h = leaked
    active = replace(h.run, id=uuid.uuid4(), state="pending" if state == "pending" else "cutover")
    h.store.runs[active.id] = active
    # When old successful artifacts are revisited.
    await h.executor.reconcile_success_artifacts()
    # Then neither artifact is touched while the agent has an active run.
    assert h.docker.calls == []
    assert "old-id" in h.docker.containers
    assert snapshot_path(h.agent_dir, h.run.id).is_dir()
    assert "artifacts_removed_at" not in h.stored_run.journal


@pytest.mark.parametrize("owner", [None, "foreign-agent"])
async def test_reconcile_refuses_foreign_or_unlabelled_container_but_drops_snapshot(
    leaked: Harness, owner: str | None
) -> None:
    # Given Docker now reports a mismatched or missing ownership label.
    h = leaked
    h.docker.containers["old-id"].agent_id = owner
    # When the completed journal is reconciled.
    await h.executor.reconcile_success_artifacts()
    # Then refusal preserves the guest and published state, without blocking filesystem cleanup.
    assert h.docker.calls == []
    assert "old-id" in h.docker.containers
    assert h.stored_run.state == "succeeded"
    assert not snapshot_path(h.agent_dir, h.run.id).exists()
    assert "artifacts_removed_at" not in h.stored_run.journal


@pytest.mark.parametrize("by_name", [False, True])
async def test_reconcile_never_removes_the_live_guest_even_via_a_journal_alias(leaked: Harness, by_name: bool) -> None:
    # Given a stale/corrupted journal points at the current guest, directly or via its name.
    h = leaked
    live = h.stored_agent.container_id
    assert live is not None
    reference = h.docker.containers[live].name if by_name else live
    h.store.runs[h.run.id] = replace(h.stored_run, journal=RunJournal(old_container_id=reference))
    # When cleanup resolves the journal reference.
    await h.executor.reconcile_success_artifacts()
    # Then neither the live guest nor any non-journalled container is removed.
    assert h.docker.calls == []
    assert h.docker.containers[live].running
    assert "old-id" in h.docker.containers


@pytest.mark.parametrize("code", ["start_failed", "rollback_failed"])
async def test_reconcile_preserves_failed_run_artifacts(leaked: Harness, code: str) -> None:
    # Given the journal belongs to a failed run, including unrecoverable rollback.
    h = leaked
    h.store.runs[h.run.id] = replace(h.stored_run, state="failed", failure_code=code)
    # When the periodic sweep runs.
    await h.executor.reconcile_success_artifacts()
    # Then both artifacts remain available for operator recovery.
    assert h.docker.calls == []
    assert "old-id" in h.docker.containers
    assert snapshot_path(h.agent_dir, h.run.id).is_dir()


def _assert_exclusive_workspace_lock(agent_dir: Path) -> None:
    lock_path = agent_dir.parent / "_setup_locks" / f"{agent_dir.name}.lock"
    with lock_path.open("a+b") as lock, pytest.raises(BlockingIOError):
        fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)


async def test_reconcile_rereads_terminal_state_under_exclusive_lock(
    leaked: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a stale succeeded candidate whose durable state changes before its locked reread.
    h = leaked
    observed: list[uuid.UUID] = []
    get_run = FakeStore.get_run

    async def reread(store: FakeStore, run_id: uuid.UUID) -> OpenClawUpdateRunRecord | None:
        _assert_exclusive_workspace_lock(h.agent_dir)
        observed.append(run_id)
        store.runs[run_id] = replace(store.runs[run_id], state="failed", failure_code="rollback_failed")
        return await get_run(store, run_id)

    monkeypatch.setattr(FakeStore, "get_run", reread)
    # When the candidate is processed under the actual filesystem flock.
    await h.executor.reconcile_success_artifacts()
    # Then stale state cannot authorize either removal.
    assert observed == [h.run.id]
    assert h.docker.calls == []
    assert snapshot_path(h.agent_dir, h.run.id).is_dir()


async def test_reconcile_holds_exclusive_lock_through_both_removals(
    leaked: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given probes on the real removal seams, not a replacement lock implementation.
    h = leaked
    observed: list[str] = []
    remove = FakeDocker.remove

    def remove_locked(docker: FakeDocker, reference: str) -> None:
        _assert_exclusive_workspace_lock(h.agent_dir)
        observed.append("container")
        remove(docker, reference)

    def drop_locked(agent_dir: Path, run_id: uuid.UUID, *, strict: bool) -> None:
        _assert_exclusive_workspace_lock(agent_dir)
        observed.append("snapshot")
        drop_snapshot(agent_dir, run_id, strict=strict)

    monkeypatch.setattr(FakeDocker, "remove", remove_locked)
    monkeypatch.setattr(executor_module, "drop_snapshot", drop_locked)
    # When both artifacts are reclaimed.
    await h.executor.reconcile_success_artifacts()
    # Then the exclusive lock covers the Docker and filesystem mutations.
    assert observed == ["container", "snapshot"]


async def test_reconcile_advances_past_full_batches_of_already_clean_runs(leaked: Harness) -> None:
    # Given a full first page needs no cleanup, followed by the crashed run.
    h = leaked
    for index in range(1, 101):
        run = replace(h.stored_run, id=uuid.UUID(int=h.run.id.int - index), journal=RunJournal())
        h.store.runs[run.id] = run
    # When two bounded passes traverse the keyset.
    await h.executor.reconcile_success_artifacts()
    assert h.docker.calls == []
    await h.executor.reconcile_success_artifacts()
    # Then the already-clean prefix does not starve the leaked artifacts.
    assert h.docker.calls == [("remove", "old-id")]
    assert not snapshot_path(h.agent_dir, h.run.id).exists()


async def test_fake_succeeded_query_filters_by_completion_time_and_pages() -> None:
    # Given old, failed and active journals alongside recently completed runs.
    since = datetime(2026, 1, 1, tzinfo=UTC)
    agent_id = uuid.uuid4()
    base = OpenClawUpdateRunRecord(
        id=uuid.UUID(int=1), notice_id=uuid.uuid4(), agent_id=agent_id, state="succeeded", created_at=since
    )
    records = [replace(base, id=uuid.UUID(int=index)) for index in range(1, 103)]
    records.extend(
        [replace(base, id=uuid.UUID(int=103), state="failed"), replace(base, id=uuid.UUID(int=104), state="cutover")]
    )
    store = FakeStore({}, {run.id: run for run in records})
    store.updated_at[base.id] = since - timedelta(days=1)
    # When the store is traversed from its bounded first page.
    first = await store.list_recent_succeeded(since, None)
    second = await store.list_recent_succeeded(since, first[-1].id)
    # Then only recent successful completions are returned, with no duplicates or skipped tail.
    assert [run.id.int for run in first] == list(range(2, 102))
    assert [run.id.int for run in second] == [102]


async def test_reconcile_advances_past_a_full_batch_it_leaves_unmarked(leaked: Harness) -> None:
    # Given a full first page whose foreign containers can never be removed, followed by the crashed run.
    h = leaked
    h.docker.containers["foreign"] = FakeContainer("foreign", "foreign", OLD_IMAGE, agent_id="foreign-agent")
    for index in range(1, 101):
        run = replace(
            h.stored_run, id=uuid.UUID(int=h.run.id.int - index), journal=RunJournal(old_container_id="foreign")
        )
        h.store.runs[run.id] = run
    # When two bounded passes traverse the keyset.
    await h.executor.reconcile_success_artifacts()
    assert h.docker.calls == []
    await h.executor.reconcile_success_artifacts()
    # Then the runs that stay listed do not starve the leaked artifacts behind them.
    assert h.docker.calls == [("remove", "old-id")]
    assert "artifacts_removed_at" in h.stored_run.journal


@pytest.mark.parametrize("operation", ["container", "snapshot"])
async def test_reconcile_retries_a_logged_cleanup_failure(
    leaked: Harness, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    # Given one post-success cleanup operation fails while the other can finish.
    h = leaked

    def refuse_remove(_docker: FakeDocker, _reference: str) -> None:
        raise DockerException(["docker", "remove"], 1)

    def refuse_drop(_agent_dir: Path, _run_id: uuid.UUID, *, strict: bool) -> None:
        raise OSError("snapshot temporarily unavailable")

    with monkeypatch.context() as patch:
        if operation == "container":
            patch.setattr(FakeDocker, "remove", refuse_remove)
        else:
            patch.setattr(executor_module, "drop_snapshot", refuse_drop)
        await h.executor.reconcile_success_artifacts()
    assert ("old-id" in h.docker.containers) == (operation == "container")
    assert snapshot_path(h.agent_dir, h.run.id).exists() == (operation == "snapshot")
    assert "artifacts_removed_at" not in h.stored_run.journal
    # When another executor retries the succeeded journal after the transient failure clears.
    await UpgradeExecutor(h.store, h.docker, h.manager).reconcile_success_artifacts()
    # Then the surviving artifact is reclaimed without altering publication.
    assert "old-id" not in h.docker.containers
    assert not snapshot_path(h.agent_dir, h.run.id).exists()
    assert h.stored_run.state == "succeeded"
    assert "artifacts_removed_at" in h.stored_run.journal


async def test_reconcile_does_not_read_a_failed_snapshot_lookup_as_removed(leaked: Harness) -> None:
    # Given the snapshots' directory is a symlink loop, so that looking anything up in it fails.
    h = leaked
    snapshots = snapshot_path(h.agent_dir, h.run.id).parent
    aside = snapshots.rename(snapshots.with_name("aside"))
    snapshots.symlink_to(snapshots)
    # When the sweep comes to drop the snapshot.
    await h.executor.reconcile_success_artifacts()
    # Then the failure is not taken for "already gone", so the run stays unmarked.
    assert "artifacts_removed_at" not in h.stored_run.journal
    # When the directory can be read again and a later sweep retries.
    snapshots.unlink()
    _ = aside.rename(snapshots)
    await UpgradeExecutor(h.store, h.docker, h.manager).reconcile_success_artifacts()
    # Then the snapshot is removed and the run is marked.
    assert not snapshot_path(h.agent_dir, h.run.id).exists()
    assert "artifacts_removed_at" in h.stored_run.journal


async def test_a_failed_snapshot_lookup_does_not_fail_a_rollback(h: Harness) -> None:
    # Given the snapshots' directory is a symlink loop, so the cutover can neither copy into it nor look anything up.
    snapshots = snapshot_path(h.agent_dir, h.run.id).parent
    snapshots.symlink_to(snapshots)
    # When the upgrade fails at the copy and is rolled back.
    await h.executor.process(h.run.id)
    # Then the original guest serves again and the agent is not reported as broken.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "cutover_failed")
    assert h.stored_agent.status == "running"
    assert h.docker.containers["old-id"].running


async def test_post_publication_store_error_never_rolls_back_success(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the fresh active-run lookup fails after the success transaction committed.
    async def unavailable(_store: FakeStore, _agent_id: uuid.UUID) -> OpenClawUpdateRunRecord | None:
        raise OSError("store temporarily unavailable")

    monkeypatch.setattr(FakeStore, "active_for_agent", unavailable)
    # When immediate cleanup encounters that database boundary failure.
    with pytest.raises(OSError, match="store temporarily unavailable"):
        await h.executor.process(h.run.id)
    # Then the live replacement stays published and rollback artifacts remain for the sweep.
    assert h.stored_run.state == "succeeded"
    assert h.stored_agent.openclaw_image_id == NEW_IMAGE
    assert h.stored_agent.container_id != "old-id"
    assert not h.docker.containers["old-id"].running
    assert snapshot_path(h.agent_dir, h.run.id).is_dir()


async def test_reconcile_rereads_after_waiting_for_another_workspace_owner(
    leaked: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the candidate is discovered while another worker owns the real workspace lock.
    h = leaked
    listed, completed = Event(), Event()
    list_recent = FakeStore.list_recent_succeeded

    async def discovered(store: FakeStore, since: datetime, after: uuid.UUID | None) -> list[OpenClawUpdateRunRecord]:
        runs = await list_recent(store, since, after)
        listed.set()
        return runs

    async def sweep() -> None:
        await h.executor.reconcile_success_artifacts()
        completed.set()

    monkeypatch.setattr(FakeStore, "list_recent_succeeded", discovered)
    # When the lock holder changes state after discovery but before releasing the workspace.
    with fail_after(5):
        async with create_task_group() as group:
            async with setup_workspace_lock(h.agent_dir):
                group.start_soon(sweep)
                await listed.wait()
                h.store.runs[h.run.id] = replace(h.stored_run, state="failed", failure_code="rollback_failed")
                assert not completed.is_set()
                assert h.docker.calls == []
            await completed.wait()
    # Then the sweep uses the fresh locked state, not the originally selected candidate.
    assert h.docker.calls == []
    assert snapshot_path(h.agent_dir, h.run.id).is_dir()


async def test_reconcile_skips_a_run_marked_while_it_waited(leaked: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given the candidate is discovered while another worker owns the real workspace lock.
    h = leaked
    h.docker.inspected.clear()
    listed, completed = Event(), Event()
    list_recent = FakeStore.list_recent_succeeded

    async def discovered(store: FakeStore, since: datetime, after: uuid.UUID | None) -> list[OpenClawUpdateRunRecord]:
        runs = await list_recent(store, since, after)
        listed.set()
        return runs

    async def sweep() -> None:
        await h.executor.reconcile_success_artifacts()
        completed.set()

    monkeypatch.setattr(FakeStore, "list_recent_succeeded", discovered)
    # When that owner marks the artifacts removed after discovery but before releasing the workspace.
    with fail_after(5):
        async with create_task_group() as group:
            async with setup_workspace_lock(h.agent_dir):
                group.start_soon(sweep)
                await listed.wait()
                await h.store.mark_artifacts_removed(h.run.id)
                assert not completed.is_set()
            await completed.wait()
    # Then the sweep returns on the fresh locked reread, before any cleanup.
    assert h.docker.inspected == []
    assert "old-id" in h.docker.containers
    assert snapshot_path(h.agent_dir, h.run.id).is_dir()


FILE_WORK = (
    put_back_guest_folders,
    commit_snapshot,
    restore_snapshot,
    drop_snapshot,
    newest_stamp,
    stage,
    discard,
    remove_convergence_copies,
)
# The file steps of an upgrade with no databases to preflight, in the order they run: the guest's last state stamp is
# read before the journal; the folders put back, the copy, the staging, the replacement's convergence cleanup and the
# leftover snapshot follow.
BEFORE_THE_START = ["newest_stamp", "put_back_guest_folders", "commit_snapshot", "stage"]
CUTOVER_FILE_STEPS = [*BEFORE_THE_START, "remove_convergence_copies", "drop_snapshot"]
ROLLBACK_FILE_STEPS = [*BEFORE_THE_START, "restore_snapshot", "drop_snapshot"]


@contextmanager
def file_work_only(monkeypatch: pytest.MonkeyPatch) -> Generator[BusyFiles]:
    """The shared workers are forbidden and only file work may reach the guest lane: a Docker call there fails."""
    files = BusyFiles(monkeypatch, executor_module, only=FILE_WORK)
    with forbid_shared_threads(monkeypatch):
        yield files


def _parked(h: Harness) -> str:
    return f"{guest_container_name(h.agent.id)}-prev-{str(h.run.id)[:8]}"


def _backoff_steps(attempts: int) -> list[float]:
    return [
        capped_backoff(
            refusals,
            base_seconds=executor_module.BUSY_RETRY_BASE_SECONDS,
            cap_seconds=executor_module.BUSY_RETRY_CAP_SECONDS,
        )
        for refusals in range(attempts - 1)
    ]


@pytest.mark.parametrize("fail_start", [False, True])
@pytest.mark.parametrize(
    ("image", "resolution"),
    [
        (REGISTRY_IMAGE, ["pull", "image_id", "openclaw_version"]),
        ("openclaw:2026.12.1", ["image_id", "openclaw_version"]),
    ],
)
async def test_every_docker_call_of_an_upgrade_takes_its_own_background_slot(
    h: Harness, monkeypatch: pytest.MonkeyPatch, fail_start: bool, image: str, resolution: list[str]
) -> None:
    # Given the lane the executor reaches and snapshot copies as the only work left on anyio's threads.
    use_target_image(monkeypatch, image)
    lane = BusyLane(monkeypatch, executor_module)
    h.manager.fail_start = fail_start
    # When an upgrade, or the rollback of one, runs end to end.
    with file_work_only(monkeypatch):
        await h.executor.process(h.run.id)
    # Then each call the Docker adapter served was admitted on its own, at background priority.
    served = len(h.docker.pulled) + len(h.docker.resolved) + len(h.docker.inspected) + len(h.docker.calls)
    served += len(h.docker.versions_read) + len(h.docker.states_read)
    served += int(h.docker.probe_clock / h.docker.probe_seconds)
    assert len(lane.admitted) == served
    assert {priority for _operation, priority in lane.admitted} == {DockerPriority.BACKGROUND}
    # And a registry image is pulled, its pin inspected and its OpenClaw version read in three admissions, a local one in two.
    assert [operation for operation, _priority in lane.admitted][: len(resolution)] == resolution
    # And the replacement's own lifecycle calls inherit that priority.
    assert h.manager.priorities == [DockerPriority.BACKGROUND]
    assert h.stored_run.state == ("failed" if fail_start else "succeeded")


@pytest.mark.parametrize("step", ["set_restart", "stop", "rename", "ready"])
async def test_a_few_refusals_delay_a_cutover_step_without_skipping_or_repeating_it(
    h: Harness, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    # Given the lane refuses the first three calls of one journaled cutover step.
    lane = BusyLane(monkeypatch, executor_module)
    delays = record_backoff(monkeypatch, h.docker)
    lane.refuse_first(3, step)
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then the step waited with doubling delays, and every mutation still ran exactly once, in order.
    assert lane.refused == [step] * 3
    assert [delay for delay in delays if delay > 0] == [1.0, 2.0, 4.0]
    assert h.stored_run.state == "succeeded"
    assert h.docker.calls == [
        ("restart", "old-id=no"),
        ("stop", "old-id"),
        ("rename", f"old-id->{_parked(h)}"),
        ("remove", "old-id"),
    ]


@pytest.mark.parametrize("step", ["stop", "rename", "set_restart", "start", "ready"])
async def test_a_few_refusals_delay_a_rollback_step_without_skipping_or_repeating_it(
    h: Harness, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    # Given the new start fails and the lane then refuses the first three calls of one rollback step.
    lane = BusyLane(monkeypatch, executor_module)
    delays = record_backoff(monkeypatch, h.docker)
    h.manager.fail_start = True
    left = 3

    def refusing(operation: str) -> bool:
        nonlocal left
        if operation != step or not h.manager.starts or left == 0:
            return False
        left -= 1
        return True

    lane.refusing = refusing
    # When the run rolls back.
    await h.executor.process(h.run.id)
    # Then it waited, then finished the same rollback as without refusals: nothing skipped, nothing replayed.
    canonical = guest_container_name(h.agent.id)
    assert lane.refused == [step] * 3
    assert [delay for delay in delays if delay > 0] == [1.0, 2.0, 4.0]
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "start_failed")
    assert h.docker.calls == [
        ("restart", "old-id=no"),
        ("stop", "old-id"),
        ("rename", f"old-id->{_parked(h)}"),
        ("stop", "old-id"),
        ("rename", f"old-id->{canonical}"),
        ("restart", "old-id=unless-stopped"),
        ("start", "old-id"),
    ]
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    assert (h.stored_agent.status, h.stored_agent.container_id, h.stored_agent.openclaw_image_id) == (
        "running",
        "old-id",
        OLD_IMAGE,
    )


@pytest.mark.parametrize("admission", ["backoff", "queued"])
@pytest.mark.parametrize("fail_start", [False, True], ids=["cutover", "rollback"])
async def test_a_healthy_guest_keeps_its_readiness_budget_behind_a_busy_lane(
    h: Harness, monkeypatch: pytest.MonkeyPatch, admission: str, fail_start: bool
) -> None:
    lane = BusyLane(monkeypatch, executor_module)
    _ = record_backoff(monkeypatch, h.docker)
    h.manager.fail_start = fail_start
    h.executor.ready_timeout = executor_module.READY_TIMEOUT_SECONDS
    refusals = executor_module.BUSY_RETRY_ATTEMPTS - 1 if admission == "backoff" else 0
    left = refusals

    def busy(operation: str) -> bool:
        nonlocal left
        if operation != "ready":
            return False
        if left:
            left -= 1
            return True
        left = refusals
        if admission == "queued":
            # Admission takes a whole readiness window, but each admitted probe passes in a second.
            h.docker.probe_clock += h.executor.ready_timeout
        return False

    lane.refusing = busy
    await h.executor.process(h.run.id)

    if fail_start:
        assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "start_failed")
        assert h.running_names() == {guest_container_name(h.agent.id): "old-id"}
        assert (h.stored_agent.status, h.stored_agent.openclaw_image_id) == ("running", OLD_IMAGE)
    else:
        assert h.stored_run.state == "succeeded"
        assert h.stored_agent.openclaw_image_id == NEW_IMAGE
    assert lane.refused == ["ready"] * (READY_PASSES * refusals)
    assert [operation for operation, _priority in lane.admitted].count("ready") == READY_PASSES


@pytest.mark.parametrize("phase", ["before_new_writer", "after_new_writer"])
async def test_a_lane_that_outlasts_every_retry_leaves_the_run_in_cutover_for_the_next_pass_to_roll_back(
    h: Harness, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    # Given a lane that refuses every call of the journaled run, from its first step or once the new writer exists.
    lane = BusyLane(monkeypatch, executor_module)
    delays = record_backoff(monkeypatch, h.docker)
    after_writer = phase == "after_new_writer"
    lane.refusing = lambda _operation: h.stored_run.state == "cutover" and (bool(h.manager.starts) or not after_writer)
    # When the pass runs.
    with pytest.raises(DockerBusyError):
        await h.executor.process(h.run.id)
    # Then each of the cutover step and the rollback spent exactly its attempts, with capped doubling delays.
    attempts = executor_module.BUSY_RETRY_ATTEMPTS
    assert len(lane.refused) == 2 * attempts
    assert [delay for delay in delays if delay > 0] == _backoff_steps(attempts) * 2
    # And no terminal state was invented: the run is still journaled in cutover and the agent is as published.
    assert h.stored_run.state == "cutover"
    assert (h.stored_agent.status, h.stored_agent.container_id, h.stored_agent.openclaw_image_id) == (
        "running",
        "old-id",
        None,
    )
    # When the lane frees and the next pass finds the interrupted run.
    lane.lift()
    await h.executor.process(h.run.id)
    # Then the rollback completes: the original is canonical, running and pinned, the new writer and its state are gone.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "interrupted")
    original = h.docker.containers["old-id"]
    assert (original.name, original.running, original.restart) == (
        guest_container_name(h.agent.id),
        True,
        "unless-stopped",
    )
    assert set(h.docker.containers) == {"old-id"}
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    assert not (h.agent_dir / "workspace" / "written-by-new-writer.txt").exists()
    assert h.stored_agent.openclaw_image_id == OLD_IMAGE


@pytest.mark.parametrize("step", ["pull", "image_id", "inspect"])
async def test_a_refusal_before_the_cutover_is_journaled_skips_the_pass_and_the_next_one_upgrades(
    h: Harness, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    # Given the lane refuses the pull, the inspection of its pin or the one that precedes the journal, once.
    lane = BusyLane(monkeypatch, executor_module)
    lane.refuse_first(1, step)
    # When the pass runs.
    with pytest.raises(DockerBusyError):
        await h.executor.process(h.run.id)
    # Then nothing was written or mutated, and the run is still pending.
    assert lane.refused == [step]
    assert h.stored_run == h.run
    assert h.store.writes == h.docker.calls == h.manager.starts == []
    # When the next pass runs.
    await h.executor.process(h.run.id)
    # Then it upgrades normally.
    assert h.stored_run.state == "succeeded"


async def test_a_refusal_after_publication_leaves_the_parked_guest_for_the_sweep(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the lane refuses the cleanup calls once the run has succeeded.
    lane = BusyLane(monkeypatch, executor_module)
    lane.refusing = lambda operation: h.stored_run.state == "succeeded" and operation in ("inspect", "remove")
    # When the run publishes and cleans up.
    await h.executor.process(h.run.id)
    # Then the success stands, the parked guest is left, and the file cleanup still ran.
    assert h.stored_run.state == "succeeded"
    assert lane.refused == ["inspect"]
    assert "old-id" in h.docker.containers
    assert not snapshot_path(h.agent_dir, h.run.id).exists()
    assert "artifacts_removed_at" not in h.stored_run.journal
    # When the lane frees and the sweep revisits the run.
    lane.lift()
    await h.executor.reconcile_success_artifacts()
    # Then the parked guest is removed.
    assert "old-id" not in h.docker.containers
    assert "artifacts_removed_at" in h.stored_run.journal


async def test_a_start_the_lane_refuses_is_not_replayed_and_the_original_comes_back(h: Harness) -> None:
    # Given the replacement start is refused by the lane after dirtying shared state.
    h.manager.busy_start = True
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then the start ran once, the run rolled back, and the original is canonical and running with its state.
    assert h.manager.starts == [(NEW_IMAGE, False)]
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "cutover_failed")
    original = h.docker.containers["old-id"]
    assert (original.name, original.running) == (guest_container_name(h.agent.id), True)
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    assert not (h.agent_dir / "workspace" / "written-by-new-writer.txt").exists()


async def test_a_few_refusals_delay_the_preflight_without_replaying_it(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given databases to preflight and a lane that refuses the first three calls of the one-off container.
    write_databases(h)
    lane = BusyLane(monkeypatch, executor_module)
    delays = record_backoff(monkeypatch, h.docker)
    lane.refuse_first(3, "preflight")
    # When the run executes, with only file work left on anyio's threads.
    with file_work_only(monkeypatch):
        await h.executor.process(h.run.id)
    # Then the one-off waited with doubling delays and ran once, admitted at background priority.
    assert lane.refused == ["preflight"] * 3
    assert [delay for delay in delays if delay > 0] == [1.0, 2.0, 4.0]
    assert h.docker.preflighted == [NEW_IMAGE]
    assert ("preflight", DockerPriority.BACKGROUND) in lane.admitted
    assert h.stored_run.state == "succeeded"


async def test_a_lane_that_outlasts_the_preflights_retries_rolls_the_cutover_back(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a lane that refuses every call of the one-off container.
    write_databases(h)
    lane = BusyLane(monkeypatch, executor_module)
    delays = record_backoff(monkeypatch, h.docker)
    lane.refusing = lambda operation: operation == "preflight"
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then the step spent exactly its attempts and the cutover failed like any other journaled step that gave up.
    attempts = executor_module.BUSY_RETRY_ATTEMPTS
    assert lane.refused == ["preflight"] * attempts
    assert [delay for delay in delays if delay > 0] == _backoff_steps(attempts)
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "cutover_failed")
    assert h.docker.preflighted == []
    # And the original is back with its state, the copies gone.
    assert_rolled_back(h)


@pytest.mark.parametrize("fail_start", [False, True], ids=["cutover", "rollback"])
async def test_every_file_step_of_an_upgrade_runs_on_the_guest_lane_and_none_on_a_shared_worker(
    h: Harness, monkeypatch: pytest.MonkeyPatch, fail_start: bool
) -> None:
    # Given an upgrade, or the rollback of one, with the event loop's own workers forbidden.
    h.manager.fail_start = fail_start
    # When it runs end to end.
    with file_work_only(monkeypatch) as files:
        await h.executor.process(h.run.id)
    # Then every step that touches the guest's files ran on the guest lane, in order.
    assert files.admitted == (ROLLBACK_FILE_STEPS if fail_start else CUTOVER_FILE_STEPS)
    assert h.stored_run.state == ("failed" if fail_start else "succeeded")


async def test_the_preflight_copies_are_staged_and_discarded_on_the_guest_lane(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_databases(h)
    with file_work_only(monkeypatch) as files:
        await h.executor.process(h.run.id)
    assert files.admitted == [
        *BEFORE_THE_START,
        "discard",
        "remove_convergence_copies",
        "drop_snapshot",
    ]
    assert h.stored_run.state == "succeeded"


@pytest.mark.parametrize("step", ["put_back_guest_folders", "commit_snapshot", "stage", "remove_convergence_copies"])
async def test_a_few_refusals_delay_a_cutover_file_step_without_skipping_or_repeating_it(
    h: Harness, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    # Given the guest lane refuses the first three calls of one journaled cutover step.
    files = BusyFiles(monkeypatch, executor_module)
    delays = record_backoff(monkeypatch, h.docker)
    files.refuse_first(3, step)
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then the step waited with doubling delays and every file step still ran exactly once, in order.
    assert files.refused == [step] * 3
    assert [delay for delay in delays if delay > 0] == [1.0, 2.0, 4.0]
    assert files.admitted == CUTOVER_FILE_STEPS
    assert h.stored_run.state == "succeeded"


@pytest.mark.parametrize("step", ["restore_snapshot", "drop_snapshot"])
async def test_a_few_refusals_delay_a_rollback_file_step_without_skipping_or_repeating_it(
    h: Harness, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    # Given the new start fails and the guest lane then refuses the first three calls of one rollback step.
    files = BusyFiles(monkeypatch, executor_module)
    delays = record_backoff(monkeypatch, h.docker)
    h.manager.fail_start = True
    files.refuse_first(3, step)
    # When the run rolls back.
    await h.executor.process(h.run.id)
    # Then it waited, then finished the same rollback as without refusals, with the original on its own state.
    assert files.refused == [step] * 3
    assert [delay for delay in delays if delay > 0] == [1.0, 2.0, 4.0]
    assert files.admitted == ROLLBACK_FILE_STEPS
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "start_failed")
    assert h.running_names() == {guest_container_name(h.agent.id): "old-id"}
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    assert not (h.agent_dir / "workspace" / "written-by-new-writer.txt").exists()
    assert (h.stored_agent.status, h.stored_agent.openclaw_image_id) == ("running", OLD_IMAGE)


@pytest.mark.parametrize("refusals", [3, 100], ids=["for a moment", "for good"])
async def test_a_full_config_lane_delays_the_secrets_of_an_upgrade_and_is_no_verdict(
    h: Harness, monkeypatch: pytest.MonkeyPatch, refusals: int
) -> None:
    # Given the lane that writes a guest's secrets turns the upgrade away.
    delays = record_backoff(monkeypatch, h.docker)
    asked: list[bool] = []

    async def refused(*_: object) -> None:
        asked.append(len(asked) < refusals)
        if asked[-1]:
            raise SlotsBusyError

    monkeypatch.setattr(executor_module, "restore_gateway_secrets", refused)
    # When the pass runs, then it waits and goes on, or leaves the run in cutover for the next pass to roll back.
    with pytest.raises(SlotsBusyError) if refusals == 100 else nullcontext():
        await h.executor.process(h.run.id)
    tries = min(refusals + 1, executor_module.BUSY_RETRY_ATTEMPTS)
    assert len(asked) == tries
    assert [delay for delay in delays if delay > 0] == _backoff_steps(tries)
    assert h.stored_run.state == ("cutover" if refusals == 100 else "succeeded")


async def test_a_refusal_before_the_cutover_is_journaled_skips_the_pass_for_the_guest_lane_too(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the guest lane refuses the read of the state stamp that precedes the journal, once.
    files = BusyFiles(monkeypatch, executor_module)
    files.refuse_first(1, "newest_stamp")
    # When the pass runs.
    with pytest.raises(SlotsBusyError):
        await h.executor.process(h.run.id)
    # Then nothing was written or mutated, and the run is still pending.
    assert files.refused == ["newest_stamp"]
    assert h.stored_run == h.run
    assert h.store.writes == h.docker.calls == h.manager.starts == []
    # When the next pass runs.
    await h.executor.process(h.run.id)
    # Then it upgrades normally.
    assert h.stored_run.state == "succeeded"


@pytest.mark.parametrize("step", ["put_back_guest_folders", "commit_snapshot", "stage", "remove_convergence_copies"])
async def test_a_file_step_the_guest_lane_refuses_past_its_retries_leaves_the_run_in_cutover_with_no_verdict(
    h: Harness, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    # Given the guest lane refuses every call of one journaled cutover step and admits every other file step.
    files = BusyFiles(monkeypatch, executor_module)
    delays = record_backoff(monkeypatch, h.docker)
    files.refusing = lambda name: name == step
    # When the pass runs.
    with pytest.raises(SlotsBusyError):
        await h.executor.process(h.run.id)
    # Then the step spent exactly its attempts, and no other file step ran in the pass: no restore, no drop, no repeat.
    attempts = executor_module.BUSY_RETRY_ATTEMPTS
    assert files.refused == [step] * attempts
    assert files.admitted == CUTOVER_FILE_STEPS[: CUTOVER_FILE_STEPS.index(step)]
    assert [delay for delay in delays if delay > 0] == _backoff_steps(attempts)
    # And no verdict was recorded and nothing was undone or started past the swap: the run is still journaled in cutover.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("cutover", None)
    assert h.docker.calls == [("restart", "old-id=no"), ("stop", "old-id"), ("rename", f"old-id->{_parked(h)}")]
    assert h.manager.starts == ([(NEW_IMAGE, False)] if step == "remove_convergence_copies" else [])
    assert (h.stored_agent.status, h.stored_agent.container_id, h.stored_agent.openclaw_image_id) == (
        "running",
        "old-id",
        None,
    )
    assert snapshot_path(h.agent_dir, h.run.id).is_dir() == (step in ("stage", "remove_convergence_copies"))
    # When the lane frees and the next pass finds the interrupted run.
    files.lift()
    await h.executor.process(h.run.id)
    # Then it rolls back like any interrupted run: the original is canonical, running, pinned and on its own state.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "interrupted")
    assert h.running_names() == {guest_container_name(h.agent.id): "old-id"}
    original = h.docker.containers["old-id"]
    assert (original.running, original.restart) == (True, "unless-stopped")
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    assert not (h.agent_dir / "workspace" / "written-by-new-writer.txt").exists()
    assert (h.stored_agent.status, h.stored_agent.openclaw_image_id) == ("running", OLD_IMAGE)
    assert not snapshot_path(h.agent_dir, h.run.id).exists()


async def test_a_start_a_thread_lane_refuses_once_the_writer_exists_is_no_verdict_either(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a replacement start that creates its writer and dirties the workspace before a lane it waits on turns it away.
    start = h.manager.start_container

    async def refused(agent: AgentRecord, *, image: str | None = None, rehydrate: bool = True) -> str | None:
        _ = await start(agent, image=image, rehydrate=rehydrate)
        raise SlotsBusyError

    monkeypatch.setattr(h.manager, "start_container", refused)
    # When the pass runs.
    with pytest.raises(SlotsBusyError):
        await h.executor.process(h.run.id)
    # Then no verdict was recorded and the pass removed and restored nothing: the run is still journaled in cutover.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("cutover", None)
    assert h.manager.starts == [(NEW_IMAGE, False)]
    assert h.docker.calls == [("restart", "old-id=no"), ("stop", "old-id"), ("rename", f"old-id->{_parked(h)}")]
    assert (h.agent_dir / "workspace" / "written-by-new-writer.txt").exists()
    # When the next pass finds the interrupted run.
    await h.executor.process(h.run.id)
    # Then the writer and its state are gone and the original is canonical, running and on its own state.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "interrupted")
    assert h.running_names() == {guest_container_name(h.agent.id): "old-id"}
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    assert not (h.agent_dir / "workspace" / "written-by-new-writer.txt").exists()
    assert (h.stored_agent.status, h.stored_agent.openclaw_image_id) == ("running", OLD_IMAGE)


async def test_a_refused_discard_leaves_the_preflight_copies_for_the_cleanup_and_keeps_the_verdict(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given databases to preflight, and a guest lane that turns away the removal of their copies.
    write_databases(h)
    files = BusyFiles(monkeypatch, executor_module)
    files.refusing = lambda name: name == "discard"
    seen: list[bool] = []
    h.docker.on_preflight = lambda staged: seen.append(preflight_path(h.agent_dir, h.run.id).is_dir())
    # When the run executes.
    await h.executor.process(h.run.id)
    # Then the preflight's verdict stands and the upgrade publishes, and the end-of-run cleanup removed the copies.
    assert (seen, files.refused) == ([True], ["discard"])
    assert h.stored_run.state == "succeeded"
    assert not preflight_path(h.agent_dir, h.run.id).exists()


async def test_a_rollback_the_lane_keeps_refusing_leaves_the_run_in_cutover_for_the_next_pass(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a start that fails after dirtying the workspace, and a guest lane that then refuses every restore.
    files = BusyFiles(monkeypatch, executor_module)
    delays = record_backoff(monkeypatch, h.docker)
    h.manager.fail_start = True
    files.refusing = lambda name: name == "restore_snapshot"
    # When the pass runs.
    with pytest.raises(SlotsBusyError):
        await h.executor.process(h.run.id)
    # Then the rollback spent exactly its attempts, and no terminal state or failed rollback was invented.
    attempts = executor_module.BUSY_RETRY_ATTEMPTS
    assert files.refused == ["restore_snapshot"] * attempts
    assert [delay for delay in delays if delay > 0] == _backoff_steps(attempts)
    assert h.stored_run.state == "cutover"
    assert (h.stored_agent.status, h.stored_agent.container_id, h.stored_agent.openclaw_image_id) == (
        "running",
        "old-id",
        None,
    )
    # And the snapshot of the original state is still there to restore.
    assert snapshot_path(h.agent_dir, h.run.id).is_dir()
    # When the lane frees and the next pass finds the interrupted run.
    files.lift()
    await h.executor.process(h.run.id)
    # Then the rollback completes: the original is canonical, running, pinned and on its own state.
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "interrupted")
    assert h.running_names() == {guest_container_name(h.agent.id): "old-id"}
    assert (h.agent_dir / "workspace" / "memory.md").read_text(encoding="utf-8") == "before"
    assert not (h.agent_dir / "workspace" / "written-by-new-writer.txt").exists()
    assert (h.stored_agent.status, h.stored_agent.openclaw_image_id) == ("running", OLD_IMAGE)
    assert not snapshot_path(h.agent_dir, h.run.id).exists()


async def test_a_refusal_after_publication_leaves_the_snapshot_for_the_sweep(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the guest lane refuses the snapshot cleanup once the run has succeeded.
    files = BusyFiles(monkeypatch, executor_module)
    files.refusing = lambda name: name == "drop_snapshot" and h.stored_run.state == "succeeded"
    # When the run publishes and cleans up.
    await h.executor.process(h.run.id)
    # Then the success stands, the parked guest was still removed first, and the snapshot is left.
    assert h.stored_run.state == "succeeded"
    assert files.refused == ["drop_snapshot"]
    assert "old-id" not in h.docker.containers
    assert snapshot_path(h.agent_dir, h.run.id).is_dir()
    assert "artifacts_removed_at" not in h.stored_run.journal
    # When the lane frees and the sweep revisits the run.
    files.lift()
    await h.executor.reconcile_success_artifacts()
    # Then the snapshot is removed.
    assert not snapshot_path(h.agent_dir, h.run.id).exists()
    assert "artifacts_removed_at" in h.stored_run.journal


async def test_a_cancelled_worker_keeps_the_workspace_lock_until_the_snapshot_copy_has_returned(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a snapshot copy parked on the guest lane's thread while the run holds the workspace lock.
    copy = ParkedThread()

    def parked_copy(agent_dir: Path, run_id: uuid.UUID) -> Path:
        copy.run()
        return commit_snapshot(agent_dir, run_id)

    monkeypatch.setattr(executor_module, "commit_snapshot", parked_copy)
    running = asyncio.create_task(h.executor.process(h.run.id))
    try:
        await asyncio.wait_for(copy.entered.wait(), 5)
        # When the worker is cancelled.
        _ = running.cancel()
        await turns()
        # Then it still waits for the copy: the workspace stays locked and the run stays journaled.
        assert not running.done()
        assert h.stored_run.state == "cutover"
        with pytest.raises(WorkspaceLockTimeoutError):
            async with setup_workspace_lock(h.agent_dir, timeout_seconds=0):
                pass
    finally:
        copy.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 5)
    # And once the copy returned the workspace is free, and the next pass rolls the interrupted run back.
    async with setup_workspace_lock(h.agent_dir, timeout_seconds=0):
        pass
    await h.executor.process(h.run.id)
    assert (h.stored_run.state, h.stored_run.failure_code) == ("failed", "interrupted")
    assert_rolled_back(h)
