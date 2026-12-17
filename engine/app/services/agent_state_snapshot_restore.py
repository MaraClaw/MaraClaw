"""Restore an agent's newest usable state snapshot before a start on a host that has no OpenClaw state.

Contract: docs/agent-state-snapshots.md. Transient failures, a short or full host disk and a full or closed guest I/O
lane included, fail the start with nothing placed; a snapshot this image must not restore gets a held marker and the
start goes on fresh. The archive's download and the files the restore container stages are reserved on the host disk
while the staging directory exists; the staging directory is removed first and the room given back last.
"""

import asyncio
import errno
import os
import re
import shutil
from contextlib import AsyncExitStack, suppress
from functools import partial
from pathlib import Path
from threading import Event
from typing import Final
from uuid import UUID

import anyio
from pywhales import ClientNotFoundError, DockerClient
from pywhales.exceptions import DockerException

from app.config import get_settings
from app.core.json_types import is_any_list, is_str_dict, json_loads_value
from app.core.logging import logger
from app.records.agent import AgentRecord
from app.services.agent_state_snapshot import (
    ARCHIVE_NAME,
    CONTAINER_TMP,
    GUEST_STATE_DIR,
    STATE_DBS,
    STORAGE_ERRORS,
    Room,
    SnapshotBusyError,
    SnapshotName,
    discard_tree,
    finish_on_guest_lane,
    has_host_state,
    list_snapshots,
    new_work_dir,
    placeable,
    reserved_room,
    run_one_off,
    snapshot_lock,
    snapshot_store,
    tenant_token,
    walk_covered,
    work_root,
)
from app.services.agent_state_snapshot_archive import ASSET_PAYLOAD, SnapshotRejectedError, expanded_bytes
from app.services.docker_capacity import DockerBusyError, run_docker
from app.services.guest_io import GUEST_IO_LANE
from app.services.host_disk_headroom import require_headroom
from app.services.storage_runtime.base import StorageBackend, StorageVersion
from app.services.storage_runtime.channel_files import delete_guest_file, link_guest_file
from app.services.workspace_mirror_scope import WalkLimitError

RESTORE_ROLE: Final = "restore"
REPORT_MAX_BYTES: Final = 1024 * 1024
_KILLED = 137
_RESTORE_SCRIPT: Final = (
    "openclaw --version > /work/version.txt 2> /work/version.log || exit 70; "
    f"timeout -s KILL 120 openclaw backup restore /work/in/{ARCHIVE_NAME} --target /work/stage --json "
    "> /work/result.json 2> /work/restore.log; echo $? > /work/exit_code"
)
_RESTORE_ENVS: Final = {
    "HOME": CONTAINER_TMP,
    "OPENCLAW_STATE_DIR": f"{CONTAINER_TMP}/openclaw-state",
    "TMPDIR": CONTAINER_TMP,
}
_IMAGE_VERSION = re.compile(r"OpenClaw (\S+)")
_VERSION = re.compile(r"(\d+(?:\.\d+)+)(?:[-+][0-9A-Za-z.-]+)?")
_NO_SPACE = re.compile(r"\bENOSPC\b|no space left on device", re.IGNORECASE)
_BLOCKED_PATH_ERRNOS = frozenset({errno.ELOOP, errno.ENOTDIR})


class AgentStateRestoreError(OSError):
    """The snapshot could not be restored now: the start fails with nothing placed, and a later start retries."""


class SnapshotRefusedError(Exception):
    """This image must not restore the snapshot: its archive, manifest or runtime version is unusable here."""


class PlacementAbandonedError(RuntimeError):
    """The caller of a placement gave up before it committed; the placement unlinked what it had linked."""


async def restore_agent_state(
    client: DockerClient, agent: AgentRecord, agent_dir: Path, guest_image: str
) -> frozenset[str]:
    """Place the agent's newest usable snapshot when the host has no OpenClaw state; return the relative paths placed.

    The caller holds the exclusive setup lock and goes on to pull the mirror and materialize storage, which must leave
    the returned paths alone. Without a snapshot store, with host state, or with no usable snapshot nothing happens.
    Any local failure, a short or full host disk and a full guest I/O lane included, is an `AgentStateRestoreError`, never a
    refusal.
    """
    store = snapshot_store()
    if store is None:
        return frozenset()
    try:
        if await GUEST_IO_LANE.run(partial(has_host_state, agent_dir)):
            return frozenset()
        async with snapshot_lock(agent_dir):
            return await _restore(store, client, agent, agent_dir, guest_image)
    except SnapshotBusyError as exc:
        raise AgentStateRestoreError("A state snapshot of this agent is being taken or deleted") from exc
    except AgentStateRestoreError:
        raise
    except (OSError, WalkLimitError) as exc:
        raise AgentStateRestoreError(f"A local step of the restore failed: {type(exc).__name__}") from exc


async def _restore(
    store: StorageBackend, client: DockerClient, agent: AgentRecord, agent_dir: Path, guest_image: str
) -> frozenset[str]:
    try:
        listing = await list_snapshots(store, agent.id)
    except STORAGE_ERRORS as exc:
        raise AgentStateRestoreError(f"Listing the state snapshots failed: {type(exc).__name__}") from exc
    chosen = listing.restorable(tenant_token(agent.tenant_id))
    if chosen is None:
        return frozenset()
    max_bytes = get_settings().AGENT_STATE_SNAPSHOT_MAX_BYTES
    listed = listing.versions[chosen]
    agents = agent_dir.parent
    if listed.size > max_bytes:
        await GUEST_IO_LANE.run(partial(require_headroom, work_root(agents)))
        await _hold(store, agent.id, chosen, f"the archive is over the {max_bytes} byte limit")
        return frozenset()
    staging = work_root(agents) / RESTORE_ROLE / str(agent.id)
    # What a crashed restore of this agent left is removed first, so the bytes it took are free for this one to ask for.
    await GUEST_IO_LANE.run(partial(shutil.rmtree, staging, ignore_errors=True))
    async with AsyncExitStack() as held:
        room = await held.enter_async_context(reserved_room(work_root(agents), listed.size))
        held.push_async_callback(discard_tree, staging)
        work = await GUEST_IO_LANE.run(partial(_new_restore_dir, agents, agent.id))
        archive = work / "in" / ARCHIVE_NAME
        await _download(store, chosen.key(agent.id), listed, archive, max_bytes)
        # The archive is on the disk now, so the disk shows its bytes: holding them as well would charge them twice while
        # the headers are read, and an expansion no larger than the archive would pass `resize` unchecked.
        await room.resize(0)
        try:
            await _stage(room, client, guest_image, agent.id, work)
            payload = await GUEST_IO_LANE.run(partial(restored_payload, work))
        except SnapshotRefusedError as exc:
            await room.resize(0)
            await GUEST_IO_LANE.run(partial(require_headroom, work))
            await _hold(store, agent.id, chosen, str(exc))
            return frozenset()
        placed = await _place(payload, agent_dir)
    logger.info("[StateSnapshot] restored agent={} snapshot={} files={}", agent.id, chosen.file_name, len(placed))
    return placed


def _new_restore_dir(agents: Path, agent_id: UUID) -> Path:
    """A fresh work directory with its `in` directory; the caller has removed what an earlier restore left."""
    work = new_work_dir(agents, RESTORE_ROLE, str(agent_id))
    try:
        (work / "in").mkdir()
    except OSError:
        shutil.rmtree(work.parent, ignore_errors=True)
        raise
    return work


async def _stage(room: Room, client: DockerClient, guest_image: str, agent_id: UUID, work: Path) -> None:
    """Run the restore container with room held for the files it extracts; the archive is already downloaded.

    The expansion is read from the archive's own headers, because what a gzip tar writes says nothing of its size. With the
    headroom check off nothing is held and the archive is not read.
    """
    if get_settings().HOST_DISK_HEADROOM_BYTES:
        try:
            expansion = await GUEST_IO_LANE.run(partial(expanded_bytes, work / "in" / ARCHIVE_NAME))
        except SnapshotRejectedError as exc:
            raise SnapshotRefusedError(str(exc)) from exc
        await room.resize(expansion)
    try:
        await run_docker(_restore_container, client, guest_image, agent_id, work)
    except (DockerBusyError, ClientNotFoundError, DockerException) as exc:
        raise AgentStateRestoreError(f"The restore container failed: {type(exc).__name__}") from exc
    # The stage is on the disk now, so the disk shows it and nothing more is held for it.
    await room.resize(0)


async def _place(payload: Path, agent_dir: Path) -> frozenset[str]:
    """Place the payload on the guest lane, all of it or none, even for a caller that is cancelled meanwhile.

    A caller cancelled while the placement still waits for a slot leaves the queue at once: no thread has begun it. One
    cancelled while a thread places keeps the slot until the thread has returned, and tells it to give up: the thread
    checks between links and once more before it commits (`place_restored_state`), and unlinks what it linked in that same
    call, with no second lane call that a full or closed lane could refuse. Without that the next start would find a
    complete restore it never asked for, whose paths the materialization that follows a restore does not know to skip.
    Only a cancellation that lands after the thread committed finds a whole placement (`linked`) to undo; that is one
    bounded try on the lane, and if the lane stays full or closed the whole placement stays, which the log says.
    """
    linked: list[str] = []
    abandoned = Event()
    placing = asyncio.create_task(
        GUEST_IO_LANE.run(partial(place_restored_state, payload, agent_dir, linked, abandoned))
    )
    cancelled = False
    with anyio.CancelScope(shield=True):
        while not placing.done():
            try:
                _ = await asyncio.wait((placing,))
            except asyncio.CancelledError:
                cancelled = True
                abandoned.set()
                _ = placing.cancel()
    if not cancelled:
        return placing.result()
    if not placing.cancelled():
        _ = placing.exception()
    if linked:
        await finish_on_guest_lane(
            partial(_unplace, agent_dir, linked),
            leftover="the restored files stay in place, a whole restore that no start asked for",
        )
    raise asyncio.CancelledError


async def _download(store: StorageBackend, key: str, listed: StorageVersion, target: Path, max_bytes: int) -> None:
    """Stream the archive into the work directory in one read pinned to the ETag the listing showed.

    The process temp directory is invisible to Docker, so this writes into the private work directory. A replaced
    object, a short body or a failing disk fails the restore as a transient error: no worker is writing to the
    file by then, and the caller removes the work directory.
    """
    try:
        with target.open("xb") as stream:
            _ = await store.download_to(key, stream, expected=listed, max_bytes=max_bytes)
    except STORAGE_ERRORS as exc:
        raise AgentStateRestoreError(f"Downloading the state snapshot failed: {type(exc).__name__}") from exc


def _restore_container(client: DockerClient, image: str, agent_id: UUID, work: Path) -> None:
    _ = run_one_off(
        client,
        image,
        _RESTORE_SCRIPT,
        name=f"maraclaw-state-restore-{agent_id}",
        role=RESTORE_ROLE,
        agent_id=agent_id,
        mounts={work: "/work"},
        envs=_RESTORE_ENVS,
    )


def _read_report(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        return stream.read(REPORT_MAX_BYTES).decode(errors="replace")


def parse_version(text: str) -> tuple[int, ...] | None:
    match = _VERSION.fullmatch(text)
    return None if match is None else tuple(int(part) for part in match.group(1).split("."))


def banner_version(banner: str) -> tuple[int, ...] | None:
    """The version in the output of `openclaw --version`, such as `OpenClaw 2026.12.1 (6a27c35)`."""
    line = _IMAGE_VERSION.search(banner)
    return None if line is None else parse_version(line.group(1))


def restored_payload(work: Path) -> Path:
    """The restored state directory below the stage, after the restore's outcome, manifest and version check out.

    `AgentStateRestoreError` when the restore never finished, `SnapshotRefusedError` when this image must not use it. A
    restore that exited non-zero on a host disk that is now short may have run out of room, so it is not a refusal.
    """
    try:
        exit_code = int(_read_report(work / "exit_code").strip())
    except (OSError, ValueError) as exc:
        raise AgentStateRestoreError("The restore container left no exit code") from exc
    if exit_code == _KILLED:
        raise AgentStateRestoreError("The restore was killed before it finished")
    if exit_code != 0:
        for path in (work / "restore.log", work / "result.json"):
            with suppress(FileNotFoundError):
                if _NO_SPACE.search(_read_report(path)):
                    raise AgentStateRestoreError("The restore container ran out of host disk space")
        raise SnapshotRefusedError(f"openclaw backup restore rejected the archive (exit code {exit_code})")
    try:
        image_version = banner_version(_read_report(work / "version.txt"))
        result = json_loads_value(_read_report(work / "result.json"))
    except (FileNotFoundError, ValueError) as exc:
        raise SnapshotRefusedError(f"The restore reports are unreadable: {type(exc).__name__}") from exc
    if image_version is None:
        raise SnapshotRefusedError("The image's OpenClaw version is unparseable")
    if not is_str_dict(result) or result.get("ok") is not True:
        raise SnapshotRefusedError("The restore did not report success")
    root = result.get("archiveRoot")
    if not isinstance(root, str) or not root or root in (".", "..") or "/" in root:
        raise SnapshotRefusedError("The restore reported no usable archive root")
    try:
        manifest = json_loads_value(_read_report(work / "stage" / root / "manifest.json"))
    except (FileNotFoundError, ValueError) as exc:
        raise SnapshotRefusedError(f"The archive manifest is unreadable: {type(exc).__name__}") from exc
    if not is_str_dict(manifest):
        raise SnapshotRefusedError("The archive manifest is not an object")
    runtime = manifest.get("runtimeVersion")
    snapshot_version = parse_version(runtime) if isinstance(runtime, str) else None
    if snapshot_version is None:
        raise SnapshotRefusedError("The snapshot's OpenClaw version is unparseable")
    if snapshot_version > image_version:
        raise SnapshotRefusedError(f"The snapshot was taken by OpenClaw {runtime}, newer than the image's")
    assets = manifest.get("assets")
    expected = {"kind": "state", "sourcePath": GUEST_STATE_DIR, "archivePath": f"{root}/{ASSET_PAYLOAD}"}
    if not is_any_list(assets) or len(assets) != 1 or not is_str_dict(asset := assets[0]):
        raise SnapshotRefusedError("The archive does not hold exactly one asset")
    if any(asset.get(field) != value for field, value in expected.items()):
        raise SnapshotRefusedError("The archive holds an asset outside the agent state directory")
    symlinks = result.get("symlinkCount")
    if isinstance(symlinks, int) and symlinks > 0:
        logger.warning("[StateSnapshot] {} symlinks in the snapshot are not restored", symlinks)
    return work / "stage" / root / ASSET_PAYLOAD


def place_restored_state(
    payload: Path, agent_dir: Path, placed: list[str] | None = None, abandoned: Event | None = None
) -> frozenset[str]:
    """Hard-link every placeable regular file of the restored payload where nothing sits in the agent directory yet.

    Links keep the archived inode and mode; nothing existing is replaced and symlinked parents are refused. The two
    OpenClaw databases go last, so an interrupted placement leaves the host without state and the next start restores
    again. A failure unlinks what this call placed and raises. `placed`, when given, receives each path the moment it is
    linked (and is emptied again by that unlinking), so a caller that never sees the return value can still take the
    links back. `abandoned` is set by a caller that gave up: it is checked before each link and once more after the last,
    which is the commit point, and a placement that finds it set unlinks what it linked and raises
    `PlacementAbandonedError`.
    """
    files = walk_covered(payload, placeable)
    agent_dir.mkdir(parents=True, exist_ok=True)
    linked = [] if placed is None else placed
    try:
        for file in sorted(files, key=lambda file: file.rel in STATE_DBS):
            if abandoned is not None and abandoned.is_set():
                raise PlacementAbandonedError
            try:
                made = link_guest_file(payload, agent_dir, file.rel)
            except OSError as exc:
                if exc.errno not in _BLOCKED_PATH_ERRNOS:
                    raise
                logger.warning("[StateSnapshot] left {} alone: a symlink or file blocks its path", file.rel)
                continue
            if made:
                linked.append(file.rel)
        if abandoned is not None and abandoned.is_set():
            raise PlacementAbandonedError
    except BaseException:
        _unplace(agent_dir, linked)
        raise
    return frozenset(linked)


def _unplace(agent_dir: Path, linked: list[str]) -> None:
    """Unlink the files a placement linked, newest first; what is already gone is fine."""
    while linked:
        with suppress(OSError):
            delete_guest_file(agent_dir, linked[-1])
        _ = linked.pop()


async def _hold(store: StorageBackend, agent_id: UUID, name: SnapshotName, reason: str) -> None:
    """Mark the snapshot held so no later start tries it again; an operator releases it by deleting the marker."""
    try:
        _ = await store.create_bytes_if_absent(name.held_key(agent_id), b"", content_type="text/plain")
    except STORAGE_ERRORS as exc:
        raise AgentStateRestoreError(f"Holding the state snapshot failed: {type(exc).__name__}") from exc
    logger.warning("[StateSnapshot] held snapshot={} agent={}, starting fresh: {}", name.file_name, agent_id, reason)
