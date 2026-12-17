"""Restoring an agent's state snapshot onto a host without OpenClaw state, before its guest starts."""

import asyncio
import errno
import fcntl
import random
import shutil
import stat
import tarfile
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from io import BytesIO
from pathlib import Path
from threading import Event
from typing import Any, cast
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from pywhales import DockerClient
from pywhales.exceptions import DockerException

from app.config import get_settings
from app.records.agent import AgentRecord
from app.runtime import thread_workers
from app.services import (
    agent_manager as manager_module,
    agent_materialize,
    agent_state_snapshot as snapshots,
    agent_state_snapshot_restore as restore,
)
from app.services.agent_manager import AgentManager, _GuestModels
from app.services.agent_state_snapshot import (
    AGENT_DB,
    ROLE_LABEL,
    SnapshotName,
    agent_prefix,
    new_snapshot_name,
    state_digest,
    tenant_token,
    work_root,
)
from app.services.agent_state_snapshot_restore import AgentStateRestoreError, place_restored_state
from app.services.docker_capacity import DockerBusyError
from app.services.host_disk_headroom import Reservation
from app.services.host_disk_ledger import HOLD_SUFFIX
from app.services.storage_runtime.s3 import S3StorageBackend
from app.services.workspace_mirror_scope import WalkLimitError
from guest_config_fakes import Saturation, saturate
from guest_io_fixtures import GUEST_LANE, fill_guest_lane
from host_disk_fakes import FLOOR, FakeDisk, fake_disk, full_disk, measured_disk, room_left
from im_token_cache_fakes import captured_app_log
from s3_wire_server import S3Server
from state_snapshot_fakes import (
    IMAGE_VERSION,
    STATE_ASSET,
    MemoryStore,
    ScriptedDocker,
    flock_free,
    openclaw_state,
    restore_by,
    write_archive,
    write_file,
)
from test_agent_state_snapshot_archive import inflated_database
from thread_lane_fixtures import ParkedThread, lane_gauge, turns

GUEST_IMAGE = "openclaw:guest"
MIB = 1024 * 1024
ROOM = 256 * MIB
STATE_FILES = frozenset(
    {
        AGENT_DB,
        "state/openclaw.sqlite",
        "knowledge/registry.sqlite",
        "knowledge/stores/0b6b3c1e/state.sqlite",
        ".openclaw-gateway-token",
        "agents/main/agent/auth-profiles.json",
    }
)


@dataclass
class Host:
    tmp: Path
    root: Path
    agent: AgentRecord
    store: MemoryStore
    docker: ScriptedDocker
    disk: FakeDisk

    @property
    def agent_dir(self) -> Path:
        return self.root / str(self.agent.id)

    def publish(
        self,
        day: int,
        *,
        tenant: str | None = None,
        token: bytes = b"gateway-token",
        runtime_version: str = IMAGE_VERSION,
        assets: Sequence[Mapping[str, object]] = (STATE_ASSET,),
        held: bool = False,
        padding: int = 0,
        inflated: int = 0,
    ) -> SnapshotName:
        """Store the snapshot of an idle agent whose gateway token is `token`.

        `padding` adds incompressible bytes and `inflated` adds that many MiB of database that gzips to almost nothing.
        """
        tenant = tenant_token(self.agent.tenant_id) if tenant is None else tenant
        name = new_snapshot_name("0" * 16, tenant, datetime(2026, 11, day, tzinfo=UTC))
        state = openclaw_state(self.tmp / "sources" / name.file_name)
        _ = write_file(state / ".openclaw-gateway-token", token, mode=0o600)
        if padding:
            _ = write_file(state / "knowledge" / "blob.bin", random.Random(1).randbytes(padding))
        if inflated:
            _ = inflated_database(state / "knowledge" / "big.sqlite", inflated)
        archive = self.tmp / "archives" / name.file_name
        _ = write_archive(archive, state, runtime_version=runtime_version, assets=assets)
        self.store.objects[name.key(self.agent.id)] = archive.read_bytes()
        if held:
            self.store.objects[name.held_key(self.agent.id)] = b""
        return name

    async def restore(self) -> frozenset[str]:
        client = cast("DockerClient", self.docker)
        return await restore.restore_agent_state(client, self.agent, self.agent_dir, GUEST_IMAGE)

    def held(self) -> list[str]:
        return sorted(key for key in self.store.objects if key.endswith(".held"))

    def files(self) -> list[str]:
        if not self.agent_dir.exists():
            return []
        return sorted(
            path.relative_to(self.agent_dir).as_posix() for path in self.agent_dir.rglob("*") if path.is_file()
        )

    def leftovers(self) -> list[Path]:
        work = work_root(self.root) / "restore" / str(self.agent.id)
        return [work, *work.rglob("*")] if work.exists() else []


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    """A new host: an agents root without the agent's directory, an S3 store and the image's restore command.

    The host volume has room for the floor and 256 MiB, with a reservation ledger of the test's own.
    """
    root = tmp_path / "agents"
    root.mkdir()
    agent = AgentRecord(id=uuid4(), name="Restored", creator_id=uuid4(), tenant_id=uuid4())
    store = MemoryStore()
    monkeypatch.setattr(restore, "snapshot_store", lambda: store)
    disk = fake_disk(monkeypatch, free=FLOOR + ROOM)
    return Host(tmp_path, root, agent, store, ScriptedDocker(restore_by()), disk)


async def test_a_new_host_gets_the_newest_unheld_snapshot_of_the_agents_tenant(host: Host) -> None:
    # Given snapshots: an older one, the expected one, a newer held one, a newest one of a former tenant, and a note.
    _ = host.publish(1, token=b"older")
    _ = host.publish(2, token=b"expected")
    held = host.publish(3, token=b"held", held=True)
    _ = host.publish(4, tenant="none", token=b"former tenant")
    host.store.objects[f"{agent_prefix(host.agent.id)}README"] = b"note"
    # When the start restores.
    placed = await host.restore()
    # Then the expected snapshot's OpenClaw state is placed with its modes, and nothing the mirror owns.
    assert (host.agent_dir / ".openclaw-gateway-token").read_bytes() == b"expected"
    assert placed == STATE_FILES
    assert host.files() == sorted(STATE_FILES)
    assert stat.S_IMODE((host.agent_dir / ".openclaw-gateway-token").stat().st_mode) == 0o600
    # And the restore ran the guest's image offline in a removed one-off that saw only its work directory, now gone.
    [run] = host.docker.runs
    assert (run.image, run.options["name"]) == (GUEST_IMAGE, f"maraclaw-state-restore-{host.agent.id}")
    assert (run.options["networks"], run.options["remove"], run.options["labels"][ROLE_LABEL]) == (
        ["none"],
        True,
        "restore",
    )
    assert list(run.mounts) == ["/work"]
    assert run.mounts["/work"].is_relative_to(work_root(host.root) / "restore" / str(host.agent.id))
    assert run.options["envs"]["HOME"] == "/tmp"
    assert (host.leftovers(), host.held()) == ([], [held.held_key(host.agent.id)])


@pytest.mark.parametrize("database", [AGENT_DB, "state/openclaw.sqlite"])
async def test_a_host_with_either_openclaw_database_restores_nothing(host: Host, database: str) -> None:
    _ = host.publish(1)
    _ = write_file(host.agent_dir / database, b"")
    assert await host.restore() == frozenset()
    assert (host.store.listed, host.docker.runs, host.files()) == ([], [], [database])


async def test_without_a_usable_snapshot_the_start_goes_on_fresh(host: Host) -> None:
    _ = host.publish(1, held=True)
    _ = host.publish(2, tenant="none")
    assert await host.restore() == frozenset()
    assert (host.docker.runs, host.agent_dir.exists()) == ([], False)


def _unavailable(operation: str) -> ClientError:
    return ClientError({"Error": {"Code": "ServiceUnavailable", "Message": "S3"}}, operation)


@pytest.mark.parametrize(
    "failure",
    [
        "listing",
        "download",
        "docker busy",
        "container failed",
        "restore killed",
        "snapshot busy",
        "placement",
        "short disk",
        "disk full while staging",
    ],
)
async def test_a_transient_failure_fails_the_start_with_nothing_placed_or_held(
    host: Host, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    # Given a snapshot and a failure a later start may not meet.
    _ = host.publish(1)

    def busy(_mounts: dict[str, Path]) -> str:
        raise DockerBusyError

    def failed(_mounts: dict[str, Path]) -> str:
        raise DockerException(["docker", "run"], 137, b"", b"")

    link = restore.link_guest_file
    linked: list[str] = []

    def link_then_fail(source: Path, root: Path, relative: str) -> bool:
        if len(linked) == 2:
            raise OSError(errno.EIO, "I/O error")
        linked.append(relative)
        return link(source, root, relative)

    match failure:
        case "listing":
            host.store.failures["list"] = _unavailable("ListObjectsV2")
        case "download":
            host.store.failures["read"] = _unavailable("GetObject")
        case "docker busy":
            host.docker.act = busy
        case "container failed":
            host.docker.act = failed
        case "restore killed":
            host.docker.act = restore_by(exit_code=137)
        case "snapshot busy":
            pass
        case "short disk":
            _ = full_disk(monkeypatch)
        case "disk full while staging":

            def disk_full(_agents: Path, *_parts: str) -> Path:
                raise OSError(errno.ENOSPC, "No space left on device")

            monkeypatch.setattr(restore, "new_work_dir", disk_full)
        case _:
            monkeypatch.setattr(restore, "link_guest_file", link_then_fail)
    lock = host.root / "_setup_locks" / f"{host.agent.id}.snapshot.lock"
    lock.parent.mkdir()
    with lock.open("a+b") as held:
        if failure == "snapshot busy":
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # When the start restores.
        with pytest.raises(AgentStateRestoreError) as raised:
            _ = await host.restore()
    # Then the start fails as a preflight OSError with nothing placed, held or left in the work directory.
    assert isinstance(raised.value, OSError)
    assert (host.files(), host.held(), host.leftovers()) == ([], [], [])


async def test_the_archive_needs_the_floor_and_its_own_size_free_before_anything_is_staged(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a snapshot and a disk one byte short of the floor plus the archive's size.
    name = host.publish(1)
    size = len(host.store.objects[name.key(host.agent.id)])
    disk = fake_disk(monkeypatch, free=FLOOR + size - 1)
    # When the start restores.
    with pytest.raises(AgentStateRestoreError):
        _ = await host.restore()
    # Then nothing was staged, run or held, and the check measured the volume the work directory would be created on.
    assert (host.docker.runs, work_root(host.root).exists(), host.held()) == ([], False, [])
    assert disk.asked == [host.root]
    # And with the room for the files the restore stages as well, the next start restores the same snapshot.
    disk.free = FLOOR + archive_expansion(host, name)
    assert await host.restore() == STATE_FILES


async def test_a_restore_that_leaves_the_disk_short_is_transient_where_the_same_exit_with_room_is_a_refusal(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a restore container that exits non-zero while the disk it extracted onto is now short.
    name = host.publish(1)
    disk = fake_disk(monkeypatch, free=FLOOR + archive_expansion(host, name))
    rejected = restore_by(exit_code=1)

    def filling(mounts: dict[str, Path]) -> str:
        disk.free = FLOOR - 1
        return rejected(mounts)

    host.docker.act = filling
    # When the start restores.
    with pytest.raises(AgentStateRestoreError):
        _ = await host.restore()
    # Then the snapshot is not held, nothing is placed or left, and the start may retry.
    assert (host.files(), host.held(), host.leftovers()) == ([], [], [])
    # And the same exit with room is the documented refusal.
    disk.free = FLOOR + archive_expansion(host, name)
    host.docker.act = rejected
    assert await host.restore() == frozenset()
    assert host.held() == [name.held_key(host.agent.id)]


@pytest.mark.parametrize("floor", [0, FLOOR])
async def test_container_disk_full_is_transient_even_if_no_headroom_check_now_detects_it(
    host: Host, monkeypatch: pytest.MonkeyPatch, floor: int
) -> None:
    name = host.publish(1)
    _ = fake_disk(monkeypatch, free=floor + archive_expansion(host, name), floor=floor)
    failed = restore_by(exit_code=1)

    def fail_with_full_disk(mounts: dict[str, Path]) -> str:
        _ = failed(mounts)
        _ = write_file(mounts["/work"] / "restore.log", b"Error: ENOSPC: no space left on device")
        return ""

    host.docker.act = fail_with_full_disk
    with pytest.raises(AgentStateRestoreError):
        _ = await host.restore()
    assert (host.files(), host.held(), host.leftovers()) == ([], [], [])
    host.docker.act = restore_by()
    assert await host.restore() == STATE_FILES


@pytest.mark.parametrize("refusal", ["newer runtime", "archive rejected", "foreign asset", "two assets", "too large"])
async def test_a_snapshot_this_image_must_not_restore_is_held_and_the_start_goes_on_fresh(
    host: Host, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    # Given a snapshot this image cannot use.
    match refusal:
        case "newer runtime":
            name = host.publish(1, runtime_version="2026.12.4")
        case "archive rejected":
            name = host.publish(1)
            host.docker.act = restore_by(exit_code=1)
        case "foreign asset":
            name = host.publish(1, assets=[{**STATE_ASSET, "sourcePath": "/home/node/.ssh"}])
        case "two assets":
            name = host.publish(1, assets=[STATE_ASSET, {**STATE_ASSET, "kind": "workspace"}])
        case _:
            name = host.publish(1)
            monkeypatch.setattr(get_settings(), "AGENT_STATE_SNAPSHOT_MAX_BYTES", 64)
    # When the start restores, and again.
    assert await host.restore() == frozenset()
    runs = len(host.docker.runs)
    assert await host.restore() == frozenset()
    # Then the snapshot is held and kept, nothing was placed, and the second start did not try it again.
    assert host.held() == [name.held_key(host.agent.id)]
    assert name.key(host.agent.id) in host.store.objects
    assert (host.files(), host.leftovers(), len(host.docker.runs)) == ([], [], runs)


@pytest.mark.parametrize(
    ("snapshot", "image", "restored"),
    [
        ("2026.9.30", "2026.11.12", True),
        ("2026.11.12", "2026.11.12", True),
        ("2026.11.12-beta.2", "2026.11.12", True),
        ("2026.11.13", "2026.11.12", False),
        ("2027.1.1", "2026.11.12", False),
        ("nightly", "2026.11.12", False),
        ("2026.11.12", "2026.12.1", True),
        ("2026.12.1", "2026.11.12", False),
        ("2026.12.2", "2026.12.1", False),
        ("2026.12.1", "2026.12.3", True),
        ("2026.12.3", "2026.12.1", False),
        ("2026.12.4", "2026.12.3", False),
    ],
)
async def test_versions_compare_numerically(host: Host, snapshot: str, image: str, restored: bool) -> None:
    _ = host.publish(1, runtime_version=snapshot)
    host.docker.act = restore_by(image_version=image)
    assert (await host.restore() == STATE_FILES) is restored
    assert (host.held() == []) is restored


def test_placement_leaves_the_mirror_sidecars_existing_files_and_symlinked_paths_alone(tmp_path: Path) -> None:
    # Given a restored payload with sidecars, mirror and volatile files, engine bookkeeping and a symlink.
    payload = openclaw_state(tmp_path / "payload")
    for rel in (
        "state/openclaw.sqlite-wal",
        "knowledge/registry.sqlite-journal",
        f"{AGENT_DB}-shm",
        "soul.md",
        "skills/web/SKILL.md",
        "logs/gateway.log",
        "tmp/scratch",
        "plugin-skills/web/SKILL.md",
        ".maraclaw-mirror-generation",
        ".maraclaw-rpc-port",
    ):
        _ = write_file(payload / rel, b"skip")
    _ = write_file(payload / "openclaw.json", b"archived config")
    _ = write_file(payload / "control" / "services.sqlite", b"services")
    _ = write_file(payload / "client" / "credentials.sqlite", b"credentials", mode=0o600)
    (payload / "token-link").symlink_to(payload / ".openclaw-gateway-token")
    # And a host that already has a config and a symlinked directory pointing elsewhere.
    agent_dir, elsewhere = tmp_path / "agent", tmp_path / "elsewhere"
    elsewhere.mkdir()
    _ = write_file(agent_dir / "openclaw.json", b"host config")
    (agent_dir / "control").symlink_to(elsewhere)
    # When the payload is placed.
    placed = place_restored_state(payload, agent_dir)
    # Then only absent OpenClaw state was linked in, with its archived modes, and nothing went through the symlink.
    assert placed == STATE_FILES | {"client/credentials.sqlite"}
    assert (agent_dir / "openclaw.json").read_bytes() == b"host config"
    assert list(elsewhere.iterdir()) == []
    assert not (agent_dir / "token-link").exists()
    for rel in placed:
        assert (agent_dir / rel).stat().st_mode == (payload / rel).stat().st_mode
    assert sorted(path.relative_to(agent_dir).as_posix() for path in agent_dir.rglob("*") if path.is_file()) == sorted(
        placed | {"openclaw.json"}
    )


def test_placement_walks_a_payload_within_the_same_bound_the_digest_does_and_no_further(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a state tree and the smallest walk bound its digest fits in.
    payload = openclaw_state(tmp_path / "payload")

    def digests_within(bound: int) -> bool:
        monkeypatch.setattr(snapshots, "WALK_MAX_ENTRIES", bound)
        try:
            _ = state_digest(payload, "none")
        except WalkLimitError:
            return False
        return True

    fits = next(bound for bound in range(1, 200) if digests_within(bound))
    # When the same tree is placed under that bound, it is placed.
    assert place_restored_state(payload, tmp_path / "placed") == STATE_FILES
    # And under a bound one entry smaller, neither the digest nor the placement walks it, and nothing is created.
    monkeypatch.setattr(snapshots, "WALK_MAX_ENTRIES", fits - 1)
    with pytest.raises(WalkLimitError):
        _ = state_digest(payload, "none")
    with pytest.raises(WalkLimitError):
        _ = place_restored_state(payload, tmp_path / "refused")
    assert not (tmp_path / "refused").exists()


def test_placement_creates_missing_directories_with_their_archived_modes(tmp_path: Path) -> None:
    # Given a payload whose credential and Knowledge directories are private while the vault's Git tree is not.
    payload = openclaw_state(tmp_path / "payload")
    _ = write_file(payload / "client" / "credentials.sqlite", b"credentials", mode=0o600)
    _ = write_file(payload / "knowledge" / "stores" / "0b6b3c1e" / "vault" / ".git" / "HEAD", b"ref: refs/heads/main")
    for rel, mode in (
        ("client", 0o700),
        ("agents", 0o700),
        ("knowledge", 0o700),
        ("knowledge/stores/0b6b3c1e/vault/.git", 0o755),
    ):
        (payload / rel).chmod(mode)
    agent_dir = tmp_path / "agent"
    # When it is placed on a host that has none of those directories.
    placed = place_restored_state(payload, agent_dir)
    # Then each directory placement created has the payload's mode, so OpenClaw accepts the private ones.
    directories = {parent.as_posix() for rel in placed for parent in Path(rel).parents} - {"."}
    assert {"client", "agents/main/agent", "knowledge/stores/0b6b3c1e/vault/.git"} <= directories
    for rel in directories:
        assert stat.S_IMODE((agent_dir / rel).stat().st_mode) == stat.S_IMODE((payload / rel).stat().st_mode), rel


async def test_a_rehydrating_start_restores_with_the_guest_image_before_the_mirror_and_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a manager whose restore, mirror pull and storage materialization are recorded.
    monkeypatch.setattr(manager_module.settings, "STORAGE_LOCAL_ROOT", str(tmp_path))
    manager = AgentManager.__new__(AgentManager)
    agent = AgentRecord(id=uuid4(), name="Ordered", creator_id=uuid4())
    agent_dir = tmp_path / str(agent.id)
    calls: list[tuple[object, ...]] = []

    class MaterializedError(Exception):
        pass

    async def restoring(_client: DockerClient, _agent: AgentRecord, directory: Path, image: str) -> frozenset[str]:
        calls.append(("restore", directory, image))
        return frozenset({AGENT_DB})

    async def pulling(_agent_id: object, directory: Path) -> None:
        calls.append(("pull", directory))

    async def materializing(_agent_id: object, *, restored: frozenset[str] = frozenset()) -> Path:
        calls.append(("materialize", restored))
        raise MaterializedError

    monkeypatch.setattr(restore, "restore_agent_state", restoring)
    monkeypatch.setattr(agent_materialize, "pull_durable_state", pulling)
    monkeypatch.setattr(manager, "_materialize_agent_dir", materializing)
    # When the guest's state is applied for a start.
    with pytest.raises(MaterializedError):
        _ = await manager._apply_guest_state(
            agent,
            _GuestModels(primary=None, fallback=None),
            rehydrate=True,
            client=cast("DockerClient", object()),
            guest_image="openclaw:exact",
        )
    # Then the snapshot was restored with the guest's image first, and materialization skips what it placed.
    assert calls == [
        ("restore", agent_dir, "openclaw:exact"),
        ("pull", agent_dir),
        ("materialize", frozenset({AGENT_DB})),
    ]


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Iterator[S3Server]:
    """A loopback S3 provider the restore reads its snapshots from, with the snapshot store pointed at it."""
    server = S3Server()
    server.start()
    store = S3StorageBackend(
        bucket="bucket", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
    )
    monkeypatch.setattr(restore, "snapshot_store", lambda: store)
    try:
        yield server
    finally:
        server.stop()


def ship(host: Host, server: S3Server) -> None:
    """Move what `host.publish` stored in memory onto the provider."""
    server.state.objects.update(host.store.objects)
    host.store.objects.clear()


def held_on(server: S3Server) -> list[str]:
    return sorted(key for key in server.state.objects if key.endswith(".held"))


@pytest.mark.parametrize("padding", [0, 16 * MIB], ids=["small", "16-MiB"])
async def test_a_restore_downloads_its_archive_with_one_get_and_no_range(host: Host, wire: S3Server, padding: int):
    name = host.publish(1, padding=padding)
    ship(host, wire)
    key = name.key(host.agent.id)

    placed = await host.restore()

    assert placed == STATE_FILES | ({"knowledge/blob.bin"} if padding else set())
    assert (wire.state.count("GET", key), wire.state.ranges(key), wire.state.count("HEAD", key)) == (1, [], 0)
    assert (held_on(wire), host.leftovers()) == ([], [])


@pytest.mark.parametrize("archive", [b"x", b""], ids=["one-byte", "empty"])
async def test_an_invalid_archive_is_downloaded_with_one_get_and_held(host: Host, wire: S3Server, archive: bytes):
    name = host.publish(1)
    key = name.key(host.agent.id)
    host.store.objects[key] = archive
    ship(host, wire)
    host.docker.act = restore_by(exit_code=1)

    placed = await host.restore()

    assert placed == frozenset()
    assert (wire.state.count("GET", key), wire.state.ranges(key)) == (1, [])
    assert (held_on(wire), host.files(), host.leftovers()) == ([name.held_key(host.agent.id)], [], [])


async def test_an_archive_replaced_after_the_listing_is_not_restored_and_stays_retryable(host: Host, wire: S3Server):
    listed = host.publish(1, token=b"listed")
    replacement = host.publish(2, token=b"replacement")
    key = listed.key(host.agent.id)
    wire.state.replace_next_get[key] = host.store.objects.pop(replacement.key(host.agent.id))
    ship(host, wire)

    with pytest.raises(AgentStateRestoreError):
        _ = await host.restore()

    assert (held_on(wire), host.files(), host.leftovers()) == ([], [], [])
    assert wire.state.count("GET", key) == 1
    # And the next start, with the listing current, restores what is stored now.
    assert await host.restore() == STATE_FILES


async def test_an_archive_that_ends_short_is_a_transient_failure_with_nothing_placed_or_held(
    host: Host, wire: S3Server
):
    name = host.publish(1)
    ship(host, wire)
    wire.state.short_bodies[name.key(host.agent.id)] = 100

    with pytest.raises(AgentStateRestoreError):
        _ = await host.restore()

    assert (held_on(wire), host.files(), host.leftovers()) == ([], [], [])


def archive_expansion(host: Host, name: SnapshotName) -> int:
    """The bytes extracting the stored archive writes: the sizes of its files, which gzip hides."""
    with tarfile.open(fileobj=BytesIO(host.store.objects[name.key(host.agent.id)])) as tar:
        return sum(member.size for member in tar if member.isfile())


def holds(host: Host) -> list[Path]:
    """The reservations running copies hold on the test volume's ledger right now."""
    return list((host.disk.ledger / str(host.root.stat().st_dev)).glob(f"*{HOLD_SUFFIX}"))


async def test_a_full_guest_lane_fails_the_start_with_nothing_placed_held_or_left_and_the_next_start_restores(
    host: Host,
) -> None:
    # Given a snapshot, and every place of the guest lane taken by work stuck on a stalled volume.
    _ = host.publish(1)
    stalled = fill_guest_lane()
    try:
        # When the start restores.
        with pytest.raises(AgentStateRestoreError) as raised:
            _ = await host.restore()
    finally:
        await stalled.release()
    # Then it fails as a transient preflight error: nothing placed, held, run or left behind.
    assert isinstance(raised.value, OSError)
    assert (host.files(), host.held(), host.leftovers(), host.docker.runs) == ([], [], [], [])
    # And the next start restores the same snapshot.
    assert await host.restore() == STATE_FILES


async def test_a_lane_that_fills_mid_restore_waits_to_remove_the_staging_and_holds_nothing(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a restore container after which every guest lane place is taken, and a stall that ends at the first wait.
    _ = host.publish(1)
    stalled: list[Saturation] = []
    waits: list[float] = []
    run = restore.run_docker

    async def restoring_then_stalling(*args: Any, **kwargs: Any) -> None:
        await run(*args, **kwargs)
        stalled.append(fill_guest_lane())

    async def waiting(seconds: float) -> None:
        waits.append(seconds)
        await stalled[0].release()

    monkeypatch.setattr(restore, "run_docker", restoring_then_stalling)
    monkeypatch.setattr(snapshots, "sleep", waiting)
    # When the start restores.
    with pytest.raises(AgentStateRestoreError):
        _ = await host.restore()
    # Then the staging, which holds the snapshot's secrets, was removed once the lane had room, and nothing is held.
    assert waits != []
    assert (host.files(), host.held(), host.leftovers(), holds(host)) == ([], [], [], [])
    # And the next start restores the same snapshot.
    monkeypatch.setattr(restore, "run_docker", run)
    assert await host.restore() == STATE_FILES


async def test_the_download_and_the_staging_hold_the_room_they_will_write_and_give_it_back(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a snapshot whose database gzips to almost nothing, and a look at the room left during each step.
    name = host.publish(1, inflated=4)
    archive_bytes = len(host.store.objects[name.key(host.agent.id)])
    expansion = archive_expansion(host, name)
    assert expansion > 4 * MIB > 20 * archive_bytes
    left: dict[str, int] = {}
    read = host.store.read_bytes_bounded

    async def reading(key: str, max_bytes: int, *, offset: int | None = None) -> bytes:
        _ = left.setdefault("download", room_left(host.root, host.disk.free))
        return await read(key, max_bytes, offset=offset)

    def restoring(mounts: dict[str, Path]) -> str:
        left["container"] = room_left(host.root, host.disk.free)
        return restore_by()(mounts)

    monkeypatch.setattr(host.store, "read_bytes_bounded", reading)
    host.docker.act = restoring
    # When the start restores.
    assert await host.restore() == STATE_FILES | {"knowledge/big.sqlite"}
    # Then the download held the archive's size, the container the expansion it extracts, and nothing is held after.
    assert left == {"download": ROOM - archive_bytes, "container": ROOM - expansion}
    assert (holds(host), room_left(host.root, host.disk.free)) == ([], ROOM)


async def test_an_expansion_the_room_cannot_hold_fails_the_start_transiently_and_the_same_snapshot_restores_later(
    host: Host,
) -> None:
    # Given a snapshot of 4 MiB of database that gzips to almost nothing, and room for its archive but not its files.
    name = host.publish(1, inflated=4)
    archive_bytes = len(host.store.objects[name.key(host.agent.id)])
    host.disk.free = FLOOR + archive_bytes + MIB
    # When the start restores.
    with pytest.raises(AgentStateRestoreError) as short:
        _ = await host.restore()
    # Then it is a short disk, not a verdict on the snapshot: nothing was run, placed, held or left, nor kept reserved.
    assert isinstance(short.value, OSError)
    assert (host.docker.runs, host.files(), host.held(), host.leftovers(), holds(host)) == ([], [], [], [], [])
    # And once the room is back, the next start restores the same snapshot.
    host.disk.free = FLOOR + ROOM
    assert await host.restore() == STATE_FILES | {"knowledge/big.sqlite"}
    assert host.held() == []


async def test_the_archive_already_downloaded_is_not_charged_again_while_its_expansion_is_read(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a snapshot, and a look at the room left while the downloaded archive's headers are read.
    _ = host.publish(1)
    seen: list[int] = []
    expanded = restore.expanded_bytes

    def reading(archive: Path) -> int:
        seen.append(room_left(host.root, host.disk.free))
        return expanded(archive)

    monkeypatch.setattr(restore, "expanded_bytes", reading)
    # When the start restores.
    assert await host.restore() == STATE_FILES
    # Then nothing was held for the download any more: its bytes are on the disk, which shows them.
    assert seen == [ROOM]


async def test_an_expansion_no_bigger_than_the_download_is_still_admitted_against_the_disk_that_is_left(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a snapshot, a volume that holds only what the floor and the archive's own bytes leave, and an archive whose
    # headers sum to less than the archive itself (incompressible files).
    name = host.publish(1)
    archive_bytes = len(host.store.objects[name.key(host.agent.id)])
    disk = measured_disk(monkeypatch, root=host.root, capacity=FLOOR + archive_bytes + 10)
    monkeypatch.setattr(restore, "expanded_bytes", lambda _archive: 100)
    # When the start restores.
    with pytest.raises(AgentStateRestoreError) as short:
        _ = await host.restore()
    # Then the 100 bytes it would stage were checked against what the download left free, and refused as a short disk:
    # nothing was run, placed, held or left.
    assert isinstance(short.value, OSError)
    assert (host.docker.runs, host.files(), host.held(), host.leftovers()) == ([], [], [], [])
    assert [path.name for path in (disk.ledger / str(host.root.stat().st_dev)).iterdir()] == ["admission.lock"]
    # And with the room for them, the next start restores the same snapshot.
    disk.capacity = FLOOR + archive_bytes + 100 + MIB
    assert await host.restore() == STATE_FILES


@pytest.mark.parametrize("ending", ["restored", "container failed"])
async def test_the_staging_is_removed_before_the_room_is_given_back(
    host: Host, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    # Given a note of each reservation's start and end and of each directory removed.
    _ = host.publish(1)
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
        parts = Path(path).relative_to(host.root).parts
        events.append(f"removed {parts[1]} at depth {len(parts)}")

    def failed(_mounts: dict[str, Path]) -> str:
        raise DockerBusyError

    monkeypatch.setattr(snapshots, "reserve_headroom", watched)
    monkeypatch.setattr(shutil, "rmtree", removing)
    if ending == "container failed":
        host.docker.act = failed
        with pytest.raises(AgentStateRestoreError):
            _ = await host.restore()
    else:
        assert await host.restore() == STATE_FILES
    # Then the agent's staging directory was the last thing removed, while the room was still held.
    assert (events.count("reserved"), events.count("released")) == (1, 1)
    assert events[-2:] == ["removed restore at depth 3", "released"]


async def test_cancelling_a_restore_during_placement_waits_for_the_thread_then_takes_back_what_it_linked(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a placement parked on its third link inside the guest lane.
    _ = host.publish(1)
    placing = ParkedThread()
    linked: list[str] = []
    link = restore.link_guest_file

    def parking(source: Path, root: Path, relative: str) -> bool:
        placed = link(source, root, relative)
        linked.append(relative)
        if len(linked) == 3:
            placing.run()
        return placed

    monkeypatch.setattr(restore, "link_guest_file", parking)
    lock = host.root / "_setup_locks" / f"{host.agent.id}.snapshot.lock"
    task = asyncio.create_task(host.restore())
    try:
        await asyncio.wait_for(placing.entered.wait(), 10)
        # When the start is cancelled.
        _ = task.cancel()
        await turns()
        # Then it still waits for the thread: the slot, the snapshot flock and the staging it links from stay taken.
        assert not task.done()
        assert lane_gauge(GUEST_LANE, "running") == 1
        assert not flock_free(lock)
        assert len(host.files()) == 3
        assert host.leftovers() != []
        # When the thread returns and finishes the placement.
        placing.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
    finally:
        placing.release.set()
    # Then what it placed was taken back, so the next start restores again instead of finding half of a restore.
    assert (host.files(), host.held(), host.leftovers(), holds(host)) == ([], [], [], [])
    assert (flock_free(lock), lane_gauge(GUEST_LANE, "running")) == (True, 0)
    monkeypatch.setattr(restore, "link_guest_file", link)
    assert await host.restore() == STATE_FILES


async def test_a_restore_cancelled_as_the_guest_lane_closes_still_takes_back_everything_it_linked(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a placement parked on its third link inside the guest lane.
    _ = host.publish(1)
    placing = ParkedThread()
    linked: list[str] = []
    link = restore.link_guest_file

    def parking(source: Path, root: Path, relative: str) -> bool:
        placed = link(source, root, relative)
        linked.append(relative)
        if len(linked) == 3:
            placing.run()
        return placed

    monkeypatch.setattr(restore, "link_guest_file", parking)
    lock = host.root / "_setup_locks" / f"{host.agent.id}.snapshot.lock"
    task = asyncio.create_task(host.restore())
    try:
        await asyncio.wait_for(placing.entered.wait(), 10)
        # When the start is cancelled and the runtime closes its thread lanes before the thread has returned.
        _ = task.cancel()
        await turns()
        await thread_workers.close_thread_lanes()
        placing.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
    finally:
        placing.release.set()
        thread_workers.reopen_thread_workers()
    # Then the placement the thread finished was taken back although no lane could do it, nothing is held, and the
    # snapshot flock is free: no start finds a restore it never asked for.
    assert (host.files(), host.held(), holds(host)) == ([], [], [])
    assert (flock_free(lock), lane_gauge(GUEST_LANE, "running")) == (True, 0)
    # And the next start restores the same snapshot.
    monkeypatch.setattr(restore, "link_guest_file", link)
    assert await host.restore() == STATE_FILES


@pytest.mark.parametrize("lane", ["open", "closed"])
async def test_a_cancel_that_lands_after_the_placement_committed_leaves_all_of_it_or_none(
    host: Host, monkeypatch: pytest.MonkeyPatch, lane: str
) -> None:
    # Given a placement that has committed and whose thread is still held on its way out of the guest lane.
    _ = host.publish(1)
    committed = ParkedThread()
    place = restore.place_restored_state

    def committing(
        payload: Path, agent_dir: Path, placed: list[str] | None = None, _abandoned: object = None
    ) -> frozenset[str]:
        result = place(payload, agent_dir, placed)
        committed.run()
        return result

    monkeypatch.setattr(restore, "place_restored_state", committing)
    task = asyncio.create_task(host.restore())
    try:
        with captured_app_log() as lines:
            await asyncio.wait_for(committed.entered.wait(), 10)
            # When the start is cancelled, with the lane open or closed by shutdown.
            _ = task.cancel()
            await turns()
            if lane == "closed":
                await thread_workers.close_thread_lanes()
            committed.release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 10)
    finally:
        committed.release.set()
        thread_workers.reopen_thread_workers()
    # Then the files are all taken back, or, when no lane could take them back, all of them stay and the log says so:
    # never a part of the state, and nothing is held.
    if lane == "open":
        assert host.files() == []
    else:
        assert host.files() == sorted(STATE_FILES)
        assert any("the restored files stay in place" in line for line in lines)
    assert (host.held(), holds(host), flock_free(host.root / "_setup_locks" / f"{host.agent.id}.snapshot.lock")) == (
        [],
        [],
        True,
    )


async def test_cancelling_a_placement_still_waiting_for_a_slot_leaves_the_queue_at_once(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a restore whose placement finds every thread of the guest lane taken, so that it waits in the queue.
    _ = host.publish(1)
    place = restore.place_restored_state
    started: list[str] = []

    def spying(
        payload: Path, agent_dir: Path, placed: list[str] | None = None, abandoned: Event | None = None
    ) -> frozenset[str]:
        started.append("placement")
        return place(payload, agent_dir, placed, abandoned)

    real = restore.GUEST_IO_LANE
    stalled: list[Saturation] = []
    queued, left = asyncio.Event(), asyncio.Event()

    class Lane:
        async def run[T](self, work: Callable[[], T], *, abandon_on_cancel: bool = False) -> T:
            if not (isinstance(work, partial) and work.func is spying):
                return await real.run(work, abandon_on_cancel=abandon_on_cancel)
            stalled.append(saturate(real, real.size))
            queued.set()
            try:
                return await real.run(work, abandon_on_cancel=abandon_on_cancel)
            except asyncio.CancelledError:
                left.set()
                raise

    monkeypatch.setattr(restore, "place_restored_state", spying)
    monkeypatch.setattr(restore, "GUEST_IO_LANE", Lane())
    task = asyncio.create_task(host.restore())
    try:
        await asyncio.wait_for(queued.wait(), 10)
        # When the start is cancelled.
        _ = task.cancel()
        # Then the placement leaves the queue at once, while every thread is still taken: no thread is waited for to
        # begin work that would only be given up.
        await asyncio.wait_for(left.wait(), 2)
    finally:
        await stalled[0].release()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    # And nothing was ever placed or held, and the agent's directory was not created.
    assert (started, host.files(), host.agent_dir.exists(), host.held(), holds(host)) == ([], [], False, [], [])


async def test_a_killed_restores_leftovers_count_as_used_room_until_removed_and_nothing_stays_reserved(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a snapshot, and the 11 MiB a killed restore of this agent left in its staging directory on a small volume.
    name = host.publish(1, inflated=1)
    archive_bytes = len(host.store.objects[name.key(host.agent.id)])
    capacity = FLOOR + 12 * MIB
    stale = work_root(host.root) / "restore" / str(host.agent.id) / "killed" / "in"
    _ = write_file(stale / "snapshot.tar.gz", bytes(capacity - FLOOR - archive_bytes // 2))
    disk = measured_disk(monkeypatch, root=host.root, capacity=capacity)
    assert disk.free < FLOOR + archive_bytes
    # When the start restores.
    assert await host.restore() == STATE_FILES | {"knowledge/big.sqlite"}
    # Then the leftover was removed first, so its bytes did not refuse the restore, and no room stays reserved for it.
    assert (stale.exists(), host.leftovers()) == (False, [])
    assert [path.name for path in (disk.ledger / str(host.root.stat().st_dev)).iterdir()] == ["admission.lock"]
