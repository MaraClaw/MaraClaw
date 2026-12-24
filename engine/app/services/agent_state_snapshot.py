"""Rules every agent state snapshot path shares: key layout, host digest, snapshot flock, one-off container, stores.

A snapshot is one `openclaw backup create` archive of the OpenClaw state the workspace mirror does not cover, kept in
S3 under `state-snapshots/<agent id>/`, an unmetered quota passthrough prefix. Contract: docs/agent-state-snapshots.md.

The bulk file work of a backup or a restore runs on `GUEST_IO_LANE`, never on the shared workers, and the room it needs on
the host disk is reserved for as long as its scratch directory exists (`reserved_room`): the scratch directory is removed
first (`discard_tree`) and the room given back last.
"""

import hashlib
import re
import shutil
import stat
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, ExitStack, aclosing, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from errno import ELOOP, ENOTDIR
from functools import partial
from pathlib import Path
from typing import Final
from uuid import UUID, uuid4

from anyio import current_time, sleep
from botocore.exceptions import BotoCoreError, ClientError
from pywhales import DockerClient
from pywhales.exceptions import DockerException, DockerTimeout

from app.config import get_settings
from app.core.logging import logger
from app.core.thread_slots import SlotsBusyError, SlotsClosedError
from app.services.agent_setup_lock import agent_flock, drain_on_cancel
from app.services.guest_io import GUEST_IO_LANE
from app.services.host_disk_headroom import Reservation, reserve_headroom
from app.services.storage_runtime.base import StorageBackend, StorageVersion
from app.services.storage_runtime.channel_files import lstat_guest_path
from app.services.workspace_mirror import durable_store, primary_store
from app.services.workspace_mirror_local import MARKER
from app.services.workspace_mirror_scope import LocalFile, in_scope, walk_local

PREFIX: Final = "state-snapshots"
GUEST_STATE_DIR: Final = "/home/node/custom-state"
CONTAINER_TMP: Final = "/tmp"  # noqa: S108 - a path inside the one-off container, never the host's temp directory
AGENT_DB: Final = "agents/main/agent/openclaw-agent.sqlite"
STATE_DB: Final = "state/openclaw.sqlite"
STATE_DBS: Final = (AGENT_DB, STATE_DB)
ARCHIVE_NAME: Final = "snapshot.tar.gz"
ROLE_LABEL: Final = "maraclaw.state-snapshot"
# Not the guest's `maraclaw.agent_id`: OOM events and guest scans read that label as the agent's guest.
AGENT_ID_LABEL: Final = "maraclaw.state-snapshot.agent_id"
ONE_OFF_MEMORY_BYTES: Final = 1024**3
ONE_OFF_CPUS: Final = 1.0
ONE_OFF_PIDS: Final = 128
# The command inside kills OpenClaw after 120 seconds; the CLI bound adds room for the container's start and exit.
ONE_OFF_TIMEOUT_SECONDS: Final = 300.0
WALK_MAX_ENTRIES: Final = 100_000
WALK_SECONDS: Final = 30.0
# How long a cleanup waits for a place on a full guest lane, and between tries, before it leaves the work to the sweep.
CLEANUP_SECONDS: Final = 30.0
CLEANUP_RETRY_SECONDS: Final = 0.25
STORAGE_ERRORS: Final = (BotoCoreError, ClientError, OSError, RuntimeError, ValueError)

_WORK_DIR = "_state_snapshots"
# The mirror's tree and the volatile roots, then the managed state roots `openclaw backup create` omits (2026.12.18).
_SKIPPED_ROOTS = frozenset(
    {
        "workspace",
        "logs",
        "tmp",
        "plugin-skills",
        ".pnpm-store",
        "dev",
        "git",
        "git-install",
        "npm",
        "npm-runtime",
        "plugin-runtime-deps",
        "tools",
    }
)
# What `openclaw backup create` leaves out of an archive of the state directory: the roots above except `logs`, of which
# only these files are left out, and `.pnpm-store`, which guests older than 2026.12.18 still pack.
_ARCHIVE_OMITTED_ROOTS = _SKIPPED_ROOTS - {"logs", ".pnpm-store"}
_ARCHIVE_OMITTED_LOGS = (".log", ".jsonl")
_SIDECARS = ("-wal", "-shm", "-journal")
_STAMP = "%Y%m%dT%H%M%S%f"
_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_NAME = re.compile(rf"(\d{{8}}T\d{{12}})Z_([0-9a-f]{{16}})_(none|{_UUID})\.tar\.gz(\.held)?")


class SnapshotBusyError(RuntimeError):
    """Another snapshot, restore or prefix deletion of the agent holds its snapshot flock."""


class SnapshotDeleteError(RuntimeError):
    """Storage failed to delete the agent's snapshot prefix."""


@dataclass(frozen=True, slots=True, order=True)
class SnapshotName:
    """One snapshot object; names order by creation time."""

    created_at: datetime
    digest: str
    tenant: str

    @property
    def file_name(self) -> str:
        return f"{self.created_at:{_STAMP}}Z_{self.digest}_{self.tenant}.tar.gz"

    def key(self, agent_id: UUID) -> str:
        return agent_prefix(agent_id) + self.file_name

    def held_key(self, agent_id: UUID) -> str:
        return f"{self.key(agent_id)}.held"


@dataclass(frozen=True, slots=True)
class SnapshotListing:
    versions: Mapping[SnapshotName, StorageVersion]
    held: frozenset[SnapshotName]

    def newest(self) -> SnapshotName | None:
        return max(self.versions, default=None)

    def restorable(self, tenant: str) -> SnapshotName | None:
        """The newest snapshot of `tenant` that carries no held marker."""
        return max((name for name in self.versions if name.tenant == tenant and name not in self.held), default=None)

    def superseded(self, current: SnapshotName) -> list[SnapshotName]:
        """Snapshots older than `current` that a prune may delete: every one without a held marker."""
        return sorted(name for name in self.versions if name < current and name not in self.held)


def agent_prefix(agent_id: UUID) -> str:
    return f"{PREFIX}/{agent_id}/"


def tenant_token(tenant_id: UUID | None) -> str:
    return "none" if tenant_id is None else str(tenant_id)


def new_snapshot_name(digest: str, tenant: str, now: datetime) -> SnapshotName:
    return SnapshotName(now.astimezone(UTC), digest, tenant)


def parse_name(file_name: str) -> tuple[SnapshotName, bool] | None:
    """The snapshot a key's last segment names and whether it is that snapshot's held marker; None for anything else."""
    match = _NAME.fullmatch(file_name)
    if match is None:
        return None
    stamp, digest, tenant, held = match.group(1, 2, 3, 4)
    try:
        created_at = datetime.strptime(stamp, _STAMP).replace(tzinfo=UTC)
    except ValueError:
        return None
    return SnapshotName(created_at, digest, tenant), held is not None


async def list_snapshots(store: StorageBackend, agent_id: UUID) -> SnapshotListing:
    """One flat listing of the agent's prefix, keeping each snapshot's size and ETag; keys that do not parse are ignored."""
    prefix = agent_prefix(agent_id)
    versions: dict[SnapshotName, StorageVersion] = {}
    held: set[SnapshotName] = set()
    async with aclosing(store.list_files_flat(prefix)) as entries:
        async for entry in entries:
            parsed = parse_name(entry.key.removeprefix(prefix))
            if parsed is None:
                continue
            name, marker = parsed
            if marker:
                held.add(name)
            else:
                versions[name] = entry.version()
    return SnapshotListing(versions, frozenset(held))


def snapshot_store() -> StorageBackend | None:
    """The store snapshots are taken into and restored from; None unless snapshots are on and the mirror is active."""
    return durable_store() if get_settings().AGENT_STATE_SNAPSHOT_ENABLED else None


def _excluded(rel: str) -> bool:
    """The mirror's files, the trees OpenClaw regenerates or treats as volatile, and the engine's own bookkeeping."""
    head = rel.partition("/")[0]
    return head in _SKIPPED_ROOTS or head == MARKER or head.startswith(".maraclaw-rpc") or in_scope(rel)


def covered_directory(rel: str) -> bool:
    return rel not in _SKIPPED_ROOTS


def _digested(rel: str) -> bool:
    return not _excluded(rel) and not rel.casefold().endswith("-shm")


def placeable(rel: str) -> bool:
    """Whether a restore places the archived file at `rel`: covered by snapshots and not a SQLite sidecar."""
    return not _excluded(rel) and not rel.casefold().endswith(_SIDECARS)


def walk_covered(root: Path, include: Callable[[str], bool]) -> list[LocalFile]:
    """The regular files below `root` that `include` accepts, walked within the one bound publication and restore share.

    `WalkLimitError` past `WALK_MAX_ENTRIES` entries or `WALK_SECONDS` seconds. A restore walks the archived tree with this
    same call, so a tree the digest could walk is a tree a restore can place.
    """
    return walk_local(
        root, deadline_seconds=WALK_SECONDS, max_entries=WALK_MAX_ENTRIES, descend=covered_directory, include=include
    )


def state_digest(agent_dir: Path, tenant: str) -> str:
    """16 hex digits over `tenant` and the path, size and mtime of every file snapshots cover; never follows a symlink.

    A tree past the walk bound raises `WalkLimitError`: a restore could not place it, so it is never snapshotted.
    """
    digest = hashlib.sha256(tenant.encode())
    for file in walk_covered(agent_dir, _digested):
        digest.update(f"\0{file.rel}\0{file.size}\0{file.mtime_ns}".encode(errors="surrogateescape"))
    return digest.hexdigest()[:16]


def archived_files(agent_dir: Path) -> list[LocalFile]:
    """The regular files an archive of the state can pack: all below `agent_dir` that `openclaw backup create` keeps.

    That is every file but the ones below the mirror's workspace, `tmp/` and the managed roots, and the `.log` and
    `.jsonl` files below `logs/`; the digest's own exclusions (the mirror's files, volatile files) do not apply, because
    the archive packs those. Walked within the bound `state_digest` shares, so `WalkLimitError` past it.
    """
    return walk_local(
        agent_dir,
        deadline_seconds=WALK_SECONDS,
        max_entries=WALK_MAX_ENTRIES,
        descend=lambda rel: rel not in _ARCHIVE_OMITTED_ROOTS,
        include=lambda rel: not (rel.startswith("logs/") and rel.endswith(_ARCHIVE_OMITTED_LOGS)),
    )


def has_host_state(agent_dir: Path) -> bool:
    """Whether either OpenClaw database is a regular file in the agent directory, reached without following a symlink."""
    for rel in STATE_DBS:
        try:
            info = lstat_guest_path(agent_dir, rel)
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno in (ELOOP, ENOTDIR):
                continue
            raise
        if stat.S_ISREG(info.st_mode):
            return True
    return False


def snapshot_lock(agent_dir: Path) -> AbstractAsyncContextManager[None]:
    """The agent's snapshot flock beside its setup lock, taken without waiting; `SnapshotBusyError` while it is held.

    Lock order is the exclusive setup lock first, then this flock, everywhere.
    """
    busy = SnapshotBusyError("A state snapshot of this agent is being taken, restored or deleted")
    return agent_flock(agent_dir, "snapshot", wait_seconds=0, busy=busy)


async def delete_agent_snapshots(agent_dir: Path, agent_id: UUID) -> None:
    """Delete the agent's snapshots and held markers from the S3 primary, whatever the snapshot and mirror settings.

    The caller holds the exclusive setup lock. `SnapshotBusyError` while a snapshot or restore of the agent runs and
    `SnapshotDeleteError` when storage fails both leave the caller's job pending.
    """
    store = primary_store()
    if store is None:
        return
    async with snapshot_lock(agent_dir):
        try:
            await store.delete_tree(agent_prefix(agent_id))
        except STORAGE_ERRORS as exc:
            raise SnapshotDeleteError(f"Deleting the state snapshots failed: {type(exc).__name__}") from exc


def work_root(agents_root: Path) -> Path:
    return agents_root / _WORK_DIR


def scratch_dir(agents_root: Path, *parts: str) -> Path:
    """The path of a fresh work directory below `parts`, not created: its removal can be registered before it exists."""
    return work_root(agents_root).joinpath(*parts, uuid4().hex)


def create_scratch(directory: Path) -> Path:
    directory.mkdir(mode=0o700, parents=True)
    return directory


def new_work_dir(agents_root: Path, *parts: str) -> Path:
    """A fresh private directory below the agents root, the only host tree Docker is handed for snapshot work."""
    return create_scratch(scratch_dir(agents_root, *parts))


class Room:
    """Room held on the guest data volume across awaits: what the operation has yet to write, as the ledger counts it."""

    def __init__(self, reservation: Reservation) -> None:
        self._reservation: Reservation = reservation

    async def resize(self, remaining_bytes: int) -> None:
        """Hold `remaining_bytes` instead of what is held: only what is not yet written (see `Reservation.resize`)."""
        await GUEST_IO_LANE.run(partial(self._reservation.resize, remaining_bytes))


@asynccontextmanager
async def reserved_room(path: Path, expected_bytes: int = 0) -> AsyncGenerator[Room]:
    """Hold `expected_bytes` of the volume holding `path` beside the floor and the copies running there, until the block ends.

    `OSError` with `ENOSPC` when the room is short, and `SlotsBusyError` when the guest lane is full: both before anything
    was written, and both temporary. Admission and `resize` wait on the ledger's lock, so they run on the guest lane. The
    release is one unlink and one close, so it runs inline: it must happen when the lane is full or closed, and a block that
    cleans up what it wrote ends before it. A caller cancelled during the admission waits for it, then gives the room back.
    """
    entered = ExitStack()
    try:
        reservation = await GUEST_IO_LANE.run(partial(entered.enter_context, reserve_headroom(path, expected_bytes)))
        yield Room(reservation)
    finally:
        entered.close()


async def finish_on_guest_lane(work: Callable[[], object], *, leftover: str) -> None:
    """Run cleanup `work` on the guest lane to its end, even for a caller that is cancelled, and never raise pressure.

    A full lane is waited out for `CLEANUP_SECONDS`, and no longer: a lane that stays full or is closed by shutdown leaves
    the work undone, and the log says what stays (`leftover`), so nothing claims a sweep that does not exist.
    """
    await drain_on_cancel(_finish(work, leftover))


async def _finish(work: Callable[[], object], leftover: str) -> None:
    deadline = current_time() + CLEANUP_SECONDS
    while True:
        try:
            _ = await GUEST_IO_LANE.run(work)
        except SlotsClosedError:
            logger.warning("[StateSnapshot] the guest I/O lane is closed; {}", leftover)
            return
        except SlotsBusyError:
            if current_time() >= deadline:
                logger.warning("[StateSnapshot] the guest I/O lane stayed full; {}", leftover)
                return
            await sleep(CLEANUP_RETRY_SECONDS)
        else:
            return


async def discard_tree(directory: Path) -> None:
    """Remove a scratch tree (missing is fine) on the guest lane; see `finish_on_guest_lane`."""
    await finish_on_guest_lane(
        partial(shutil.rmtree, directory, ignore_errors=True),
        leftover="the scratch tree stays until a sweep (a worker clears its backup scratch at start, a restore its agent's staging)",
    )


def run_one_off(
    client: DockerClient,
    image: str,
    script: str,
    *,
    name: str,
    role: str,
    agent_id: UUID,
    mounts: Mapping[Path, str],
    envs: Mapping[str, str],
    confined: bool = False,
    ulimits: Sequence[str] = (),
) -> str:
    """Run `script` under sh in a removed, network-less one-off container of `image` and return its stdout.

    The image's entrypoint (its validators and the guest bootstrap) does not run. Every mount is a bind whose source
    must exist: Docker refuses a missing one instead of creating it. A `confined` container only reads: its root
    filesystem and every mount are read-only, it holds no capabilities and cannot gain privileges. A CLI timeout
    force-removes the container, which the CLI itself leaves running. `ulimits` are Docker `--ulimit` specs; a `fsize` one
    bounds every file the container writes, which no mount's free space does.
    """
    try:
        return client.run(
            image,
            ["-c", script],
            entrypoint="sh",
            envs=envs,
            init=True,
            labels={ROLE_LABEL: role, AGENT_ID_LABEL: str(agent_id)},
            memory=ONE_OFF_MEMORY_BYTES,
            memory_swap=ONE_OFF_MEMORY_BYTES,
            cpus=ONE_OFF_CPUS,
            pids_limit=ONE_OFF_PIDS,
            mounts=[
                ["type=bind", f"source={source}", f"target={target}", *(["readonly=true"] if confined else [])]
                for source, target in mounts.items()
            ],
            name=name,
            networks=["none"],
            pull="never",
            read_only=confined,
            cap_drop=["ALL"] if confined else [],
            security_options=["no-new-privileges"] if confined else [],
            remove=True,
            workdir=CONTAINER_TMP,
            timeout=ONE_OFF_TIMEOUT_SECONDS,
            ulimit=list(ulimits),
        )
    except DockerTimeout:
        with suppress(DockerException):
            client.container.remove(name, force=True)
        raise
