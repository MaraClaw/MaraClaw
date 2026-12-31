import asyncio
import errno
import hashlib
import os
import socket
import tempfile
import threading
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

import anyio
import pytest
from botocore.exceptions import ClientError

from app.services import agent_context_cache
from app.services.agent_tool_exec import workspace_temp
from app.services.storage_runtime.base import StorageBackend, StorageReadLimitExceededError, StorageSnapshot
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.s3 import S3StorageBackend
from im_token_cache_fakes import captured_app_log
from storage_walk_fixtures import PagedS3Client, s3_backend
from test_storage_s3 import CountedBody


@pytest.fixture
def workspace_backend(tmp_path, monkeypatch):
    backend = LocalStorageBackend(str(tmp_path / "storage"))
    monkeypatch.setattr(workspace_temp, "get_storage_backend", lambda: backend)
    monkeypatch.setattr(workspace_temp.tempfile, "tempdir", str(tmp_path))
    created = []

    # A class, because modules first imported during a test still write `TemporaryDirectory[str]`.
    class RetainedTemporaryDirectory(tempfile.TemporaryDirectory[str]):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(workspace_temp.tempfile, "TemporaryDirectory", RetainedTemporaryDirectory)

    @asynccontextmanager
    async def local_locks(*args, **kwargs):
        yield

    monkeypatch.setattr(workspace_temp, "workspace_locks", local_locks)
    yield backend
    assert all(not Path(temp.name).exists() for temp in created)


@pytest.mark.parametrize("action", ["unchanged", "edit", "delete", "remote_replace_edit", "remote_replace_delete"])
async def test_snapshot_manifest_drives_real_local_flush_and_changed_path_invalidation(
    workspace_backend, monkeypatch, action
):
    backend = workspace_backend
    agent = uuid.uuid4()
    key = f"{agent}/memory/memory.md"
    await backend.write_bytes(key, b"original")
    invalidated = []

    async def invalidate(agent_id, *paths):
        invalidated.append((agent_id, paths))

    monkeypatch.setattr(agent_context_cache, "invalidate_for_workspace_paths", invalidate)
    temp = await workspace_temp._prepare_temp_workspace(agent, paths=["memory"])
    try:
        entry = temp.manifest["memory/memory.md"]
        assert entry.base_hash == hashlib.sha256(b"original").hexdigest()
        assert entry.base_version_token == (await backend.get_version(key)).token
        if action.startswith("remote_replace"):
            replacement = backend.root / "replacement"
            await anyio.to_thread.run_sync(replacement.write_bytes, b"remote")
            await anyio.to_thread.run_sync(replacement.replace, backend.root / key)
        target = temp.root / "memory/memory.md"
        if action.endswith("edit"):
            target.write_bytes(b"edited")
        elif action.endswith("delete"):
            target.unlink()

        result = await workspace_temp.flush_temp_workspace(temp)
    finally:
        root = temp.root
        temp.cleanup()

    expected = {"updated": [], "deleted": [], "conflicted": [], "skipped": []}
    outcome = {
        "unchanged": "skipped",
        "edit": "updated",
        "delete": "deleted",
        "remote_replace_edit": "conflicted",
        "remote_replace_delete": "conflicted",
    }[action]
    expected[outcome] = ["memory/memory.md"]
    assert result == expected
    assert invalidated == ([(agent, ("memory/memory.md",))] if action in {"edit", "delete"} else [])
    if action == "delete":
        assert not (backend.root / key).exists()
    else:
        assert (backend.root / key).read_bytes() == {"edit": b"edited", "unchanged": b"original"}.get(action, b"remote")
    assert not root.exists()


@pytest.mark.parametrize(
    ("sizes", "admitted", "failure"),
    [
        ([8], [8], False),
        ([9], [], True),
        ([8, 2], [8, 2], False),
        ([8, 3, 2], [8, 2], False),
        ([8, 2, 0], [8, 2, 0], False),
        ([8, 2, 9], [], True),
    ],
)
async def test_snapshot_workspace_preserves_file_rejection_and_aggregate_skip(
    workspace_backend, tmp_path, monkeypatch, sizes, admitted, failure
):
    backend = workspace_backend
    agent = uuid.uuid4()
    for index, size in enumerate(sizes):
        await backend.write_bytes(f"{agent}/workspace/{index}", b"x" * size)
    monkeypatch.setattr(workspace_temp, "TOOL_MATERIALIZE_MAX_FILE_BYTES", 8)
    monkeypatch.setattr(workspace_temp, "TOOL_MATERIALIZE_MAX_TOTAL_BYTES", 10)

    if failure:
        with pytest.raises(StorageReadLimitExceededError):
            await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
        assert list(tmp_path.glob("maraclaw-agent-*")) == []
    else:
        temp = await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
        try:
            assert [entry.size for entry in temp.manifest.values()] == admitted
            assert sum(entry.size for entry in temp.manifest.values()) <= 10
        finally:
            temp.cleanup()


@pytest.mark.parametrize(
    ("sizes", "copied"),
    [
        ({"enterprise_info/a": 8, "memory/b": 3, "memory/c": 2}, ["enterprise_info/a", "memory/c"]),
        ({"memory/a": 8, "enterprise_info/b": 3, "enterprise_info/c": 2}, ["enterprise_info/c", "memory/a"]),
        ({"enterprise_info/a": 9}, None),
    ],
)
async def test_named_company_files_share_the_limits_of_the_own_files(workspace_backend, monkeypatch, sizes, copied):
    backend = workspace_backend
    agent = uuid.uuid4()
    for path, size in sizes.items():
        folder, name = path.split("/")
        prefix = "enterprise_info_tenant-a" if folder == "enterprise_info" else f"{agent}/{folder}"
        await backend.write_bytes(f"{prefix}/{name}", b"x" * size)
    monkeypatch.setattr(workspace_temp, "TOOL_MATERIALIZE_MAX_FILE_BYTES", 8)
    monkeypatch.setattr(workspace_temp, "TOOL_MATERIALIZE_MAX_TOTAL_BYTES", 10)

    if copied is None:
        with pytest.raises(StorageReadLimitExceededError):
            await workspace_temp._prepare_temp_workspace(
                agent, tenant_id="tenant-a", paths=list(sizes), company_files=True
            )
        return
    temp = await workspace_temp._prepare_temp_workspace(
        agent, tenant_id="tenant-a", paths=list(sizes), company_files=True
    )
    try:
        files = {path.relative_to(temp.root).as_posix(): path for path in temp.root.rglob("*") if path.is_file()}
        assert sorted(files) == copied
        assert {name: path.stat().st_size for name, path in files.items()} == {name: sizes[name] for name in copied}
    finally:
        temp.cleanup()


@pytest.mark.parametrize("failure", ["provider", "cancel"])
async def test_snapshot_preparation_failure_removes_temp_directory(workspace_backend, tmp_path, monkeypatch, failure):
    agent = uuid.uuid4()
    await workspace_backend.write_bytes(f"{agent}/workspace/input", b"data")
    started = anyio.Event()

    async def fail_snapshot(key, cap):
        started.set()
        if failure == "provider":
            raise OSError("provider failed")
        await anyio.sleep_forever()

    monkeypatch.setattr(workspace_backend, "read_snapshot_bounded", fail_snapshot)

    if failure == "provider":
        with pytest.raises(OSError, match="provider failed"):
            await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
    else:

        async def prepare():
            await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(prepare)
            with anyio.fail_after(5):
                await started.wait()
            tasks.cancel_scope.cancel()

    assert list(tmp_path.glob("maraclaw-agent-*")) == []


async def test_snapshot_workspace_aggregate_skip_consumes_only_remaining_cap_plus_one(tmp_path, monkeypatch):
    agent = uuid.uuid4()
    backend = S3StorageBackend(bucket="bucket")
    bodies = {f"{agent}/workspace/{index}": CountedBody(b"x" * size) for index, size in enumerate([8, 3, 2])}

    headed: list[str] = []

    class Client:
        def list_objects_v2(self, **kwargs):
            return {"Contents": [{"Key": key} for key in bodies if key.startswith(kwargs["Prefix"])]}

        def get_object(self, **kwargs):
            return {"Body": bodies[kwargs["Key"]], "ContentLength": 0, "ETag": '"opaque"'}

        def head_object(self, **kwargs):
            headed.append(kwargs["Key"])
            if kwargs["Key"] not in bodies:
                raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
            return {"ContentLength": 0, "ETag": '"opaque"'}

    monkeypatch.setattr(backend, "_client_or_raise", Client)
    monkeypatch.setattr(backend, "_read_client_or_raise", Client)
    monkeypatch.setattr(workspace_temp, "get_storage_backend", lambda: backend)
    monkeypatch.setattr(workspace_temp.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(workspace_temp, "TOOL_MATERIALIZE_MAX_FILE_BYTES", 8)
    monkeypatch.setattr(workspace_temp, "TOOL_MATERIALIZE_MAX_TOTAL_BYTES", 10)

    temp = await workspace_temp._prepare_temp_workspace(agent, paths=[f"workspace/{index}" for index in range(3)])
    try:
        assert {key: entry.size for key, entry in temp.manifest.items()} == {"workspace/0": 8, "workspace/2": 2}
        assert [(body.consumed, body.close_count) for body in bodies.values()] == [(8, 1), (3, 1), (2, 1)]
        # Each file is asked for once, so no key is asked twice.
        assert sorted(headed) == sorted(bodies)
    finally:
        temp.cleanup()


async def test_a_file_too_large_to_write_back_is_logged_by_agent_and_never_by_name(workspace_backend, monkeypatch):
    agent = uuid.uuid4()
    temp = await workspace_temp._prepare_temp_workspace(agent, paths=[])
    try:
        (temp.root / "workspace/marker-42.md").write_bytes(b"x" * 9)
        temp.selected_paths.append("workspace")
        monkeypatch.setattr(workspace_temp, "TOOL_MATERIALIZE_MAX_FILE_BYTES", 8)

        with captured_app_log() as log:
            result = await workspace_temp.flush_temp_workspace(temp)

        assert result["conflicted"] == ["workspace/marker-42.md"]
        [line] = log
        assert f"agent {agent}" in line
        assert "8 bytes" in line
        assert "marker-42" not in line
    finally:
        temp.cleanup()


@dataclass
class DownloadS3Client(PagedS3Client):
    """`PagedS3Client` that also answers GET and HEAD, and records the keys they ask for."""

    downloaded: list[str] = field(default_factory=list)
    headed: list[str] = field(default_factory=list)

    def get_object(self, **kwargs: str) -> dict[str, object]:
        size = self.keys[kwargs["Key"]]
        self.downloaded.append(kwargs["Key"])
        return {"Body": BytesIO(b"x" * size), "ContentLength": size, "ETag": '"etag"'}

    def head_object(self, **kwargs: str) -> dict[str, object]:
        self.headed.append(kwargs["Key"])
        if kwargs["Key"] not in self.keys:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": self.keys[kwargs["Key"]], "ETag": '"etag"'}


class WatchedReads:
    """Stands in for `read_snapshot_bounded` of a backend, counts its running calls and lets `hold(name)` delay them."""

    def __init__(
        self, backend: StorageBackend, monkeypatch: pytest.MonkeyPatch, hold: Callable[[str], Awaitable[None]]
    ):
        self.read = backend.read_snapshot_bounded
        self.hold = hold
        self.asked: list[str] = []
        self.ended: list[str] = []
        self.running = 0
        self.highest = 0
        self.eight_asked = anyio.Event()
        self._one_ended = anyio.Event()
        monkeypatch.setattr(backend, "read_snapshot_bounded", self)

    async def __call__(self, key: str, max_bytes: int) -> StorageSnapshot:
        name = key.rpartition("/")[2]
        self.asked.append(name)
        self.running += 1
        self.highest = max(self.highest, self.running)
        if len(self.asked) == 8:
            self.eight_asked.set()
        try:
            await self.hold(name)
            return await self.read(key, max_bytes)
        finally:
            self.running -= 1
            self.ended.append(name)
            self._one_ended.set()
            self._one_ended = anyio.Event()

    async def wait_ended(self, count: int) -> None:
        while len(self.ended) < count:
            await self._one_ended.wait()


@asynccontextmanager
async def preparing(
    agent: uuid.UUID, path: str, scope: anyio.CancelScope | None = None
) -> AsyncGenerator[asyncio.Task[None]]:
    """The copy as a task of its own, which a test can cancel; everything in the block ends within the bound."""

    async def copy() -> None:
        with scope or nullcontext():
            await workspace_temp._prepare_temp_workspace(agent, paths=[path])

    task = asyncio.create_task(copy())
    try:
        with anyio.fail_after(5):
            yield task
    finally:
        task.cancel()
        _ = await asyncio.wait({task}, timeout=5)


async def write_numbered(backend: StorageBackend, agent: uuid.UUID, sizes: list[int]) -> None:
    for index, size in enumerate(sizes):
        await backend.write_bytes(f"{agent}/workspace/{index:02}", b"x" * size)


def limit_to_eight_and_ten(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace_temp, "TOOL_MATERIALIZE_MAX_FILE_BYTES", 8)
    monkeypatch.setattr(workspace_temp, "TOOL_MATERIALIZE_MAX_TOTAL_BYTES", 10)


async def test_snapshot_workspace_asks_s3_once_for_each_file_and_folder(workspace_backend, monkeypatch):
    agent = uuid.uuid4()
    root = f"{agent}/workspace"
    names = ("a.txt", "b.txt", "c.txt", "one/a.txt", "one/b.txt", "one/c.txt", "two/a.txt", "two/b.txt")
    client = DownloadS3Client(keys={f"{root}/{name}": 3 for name in names})
    backend = s3_backend(client, monkeypatch)
    monkeypatch.setattr(workspace_temp, "get_storage_backend", lambda: backend)

    temp = await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
    try:
        assert {path: (temp.root / path).read_bytes() for path in temp.manifest} == {
            f"workspace/{name}": b"xxx" for name in names
        }
    finally:
        temp.cleanup()

    listed = [call["Prefix"] for call in client.list_calls if "MaxKeys" not in call]
    folders_probed = [call["Prefix"] for call in client.list_calls if "MaxKeys" in call]
    assert sorted(client.downloaded) == sorted(client.keys)
    assert listed == [f"{root}/", f"{root}/one/", f"{root}/two/"]
    # The two probes of the selected path: is it a file, is it a folder.
    assert (client.headed, folders_probed) == ([root], [f"{root}/"])


async def test_snapshot_workspace_ends_for_a_folder_with_an_empty_segment_in_a_key(workspace_backend, monkeypatch):
    agent = uuid.uuid4()
    root = f"{agent}/workspace"
    client = DownloadS3Client(keys={f"{root}/{name}": 3 for name in ("a.txt", "/x.txt", "one/b.txt", "one//y.txt")})
    backend = s3_backend(client, monkeypatch)
    monkeypatch.setattr(workspace_temp, "get_storage_backend", lambda: backend)

    with anyio.fail_after(5):
        temp = await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
    try:
        assert {path: (temp.root / path).read_bytes() for path in temp.manifest} == {
            "workspace/a.txt": b"xxx",
            "workspace/one/b.txt": b"xxx",
        }
    finally:
        temp.cleanup()


async def test_snapshot_workspace_takes_the_primary_when_a_legacy_name_is_of_the_other_kind(monkeypatch, tmp_path):
    # Given: "a" was a file and is a folder now, "b" was a folder and is a file now, and "c" is both in S3
    agent = uuid.uuid4()
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    for name in ("a", "b/old.txt"):
        await legacy.write_bytes(f"{agent}/workspace/{name}", b"legacy")
    current = {f"{agent}/workspace/{name}": 3 for name in ("a/new.txt", "b", "c", "c/hidden.txt")}
    backend = FallbackStorageBackend(s3_backend(DownloadS3Client(keys=current), monkeypatch), legacy)
    monkeypatch.setattr(workspace_temp, "get_storage_backend", lambda: backend)

    temp = await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
    try:
        assert {path: (temp.root / path).read_bytes() for path in temp.manifest} == {
            "workspace/a/new.txt": b"xxx",
            "workspace/b": b"xxx",
            "workspace/c": b"xxx",
        }
    finally:
        temp.cleanup()


async def test_snapshot_workspace_downloads_eight_files_at_once_in_listing_order(workspace_backend, monkeypatch):
    agent = uuid.uuid4()
    await write_numbered(workspace_backend, agent, [1] * 20)
    first = {"00", "01", "02"}

    async def hold(name: str) -> None:
        await reads.eight_asked.wait()
        if name in first:
            await reads.wait_ended(20 - len(first))

    reads = WatchedReads(workspace_backend, monkeypatch, hold)
    with anyio.fail_after(5):
        temp = await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
    temp.cleanup()

    assert reads.highest == 8
    assert set(reads.ended[-3:]) == first
    assert list(temp.manifest) == [f"workspace/{index:02}" for index in range(20)]


async def test_snapshot_workspace_total_limit_follows_the_listing_not_the_downloads(workspace_backend, monkeypatch):
    agent = uuid.uuid4()
    await write_numbered(workspace_backend, agent, [8, 3, 2])
    limit_to_eight_and_ten(monkeypatch)

    async def hold(name: str) -> None:
        if name == "00":
            await reads.wait_ended(1)

    reads = WatchedReads(workspace_backend, monkeypatch, hold)
    with anyio.fail_after(5):
        temp = await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
    temp.cleanup()

    assert [(path, entry.size) for path, entry in temp.manifest.items()] == [("workspace/00", 8), ("workspace/02", 2)]
    assert reads.ended == ["02", "00"]


async def test_snapshot_workspace_refuses_a_listed_file_over_the_limit_before_any_download(
    workspace_backend, monkeypatch
):
    agent = uuid.uuid4()
    await write_numbered(workspace_backend, agent, [8, 2, 9])
    limit_to_eight_and_ten(monkeypatch)

    async def hold(_name: str) -> None:
        return

    reads = WatchedReads(workspace_backend, monkeypatch, hold)
    with pytest.raises(StorageReadLimitExceededError) as refused:
        await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])

    assert (refused.value.size_bytes, reads.asked) == (9, [])


def change_after_listing(
    backend: LocalStorageBackend, monkeypatch: pytest.MonkeyPatch, sizes: dict[str, int | None]
) -> None:
    """Once the folder is listed, delete a named file (None) or write it again with that many new bytes."""
    list_dir = backend.list_dir

    async def listed_then_changed(key: str):
        entries = await list_dir(key)
        for name, size in sizes.items():
            path = backend.root / key / name
            if size is None:
                path.unlink()
            else:
                path.write_bytes(b"n" * size)
        return entries

    monkeypatch.setattr(backend, "list_dir", listed_then_changed)


@pytest.mark.parametrize(
    ("listed", "first_becomes", "copied"),
    [
        ([4, 2], None, {"workspace/01": b"xx"}),
        ([4, 2], 8, {"workspace/00": b"n" * 8, "workspace/01": b"xx"}),
        ([2, 8], 4, {"workspace/01": b"x" * 8}),
        ([2, 8], 9, None),
    ],
    ids=["deleted", "grown_and_fits", "grown_and_left_out", "grown_over_the_file_limit"],
)
async def test_snapshot_workspace_follows_a_file_that_changed_after_the_listing(
    workspace_backend, monkeypatch, listed, first_becomes, copied
):
    agent = uuid.uuid4()
    await write_numbered(workspace_backend, agent, listed)
    limit_to_eight_and_ten(monkeypatch)
    change_after_listing(workspace_backend, monkeypatch, {"00": first_becomes})

    if copied is None:
        with pytest.raises(StorageReadLimitExceededError):
            await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
        return
    temp = await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
    try:
        assert {path.relative_to(temp.root).as_posix(): path.read_bytes() for path in temp.root.rglob("0*")} == copied
        assert list(temp.manifest) == list(copied)
        for path, entry in temp.manifest.items():
            version = await workspace_backend.get_version(entry.storage_key)
            assert (entry.size, entry.base_hash) == (len(copied[path]), hashlib.sha256(copied[path]).hexdigest())
            assert entry.base_version_token == version.token
    finally:
        temp.cleanup()


async def test_snapshot_workspace_reads_grown_files_again_in_listing_order(workspace_backend, monkeypatch):
    agent = uuid.uuid4()
    await write_numbered(workspace_backend, agent, [2, 2])
    limit_to_eight_and_ten(monkeypatch)
    change_after_listing(workspace_backend, monkeypatch, {"00": 8, "01": 7})

    async def hold(name: str) -> None:
        if name == "00":
            await reads.wait_ended(1)

    reads = WatchedReads(workspace_backend, monkeypatch, hold)
    with anyio.fail_after(5):
        temp = await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
    temp.cleanup()

    # Only one of the two fits now, and it is the one listed first although its download failed last.
    assert reads.ended == ["01", "00", "00", "01"]
    assert [(path, entry.size) for path, entry in temp.manifest.items()] == [("workspace/00", 8)]


async def test_snapshot_workspace_skips_a_named_pipe_and_a_socket(workspace_backend, monkeypatch):
    agent = uuid.uuid4()
    await workspace_backend.write_bytes(f"{agent}/workspace/notes.md", b"notes")
    folder = workspace_backend.root / str(agent) / "workspace"
    os.mkfifo(folder / "pipe")
    # By its bare name: the system allows a socket path of only about 100 characters.
    monkeypatch.chdir(folder)
    with socket.socket(socket.AF_UNIX) as bound:
        bound.bind("socket")
        assert [entry.name for entry in await workspace_backend.list_dir(f"{agent}/workspace")] == [
            "notes.md",
            "pipe",
            "socket",
        ]
        with anyio.fail_after(5):
            temp = await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
    try:
        assert [path.name for path in (temp.root / "workspace").iterdir()] == ["notes.md"]
        assert list(temp.manifest) == ["workspace/notes.md"]
    finally:
        temp.cleanup()


@pytest.mark.parametrize("code", [errno.ENXIO, errno.EOPNOTSUPP])
async def test_snapshot_workspace_skips_an_entry_that_the_system_opens_as_no_file(workspace_backend, monkeypatch, code):
    agent = uuid.uuid4()
    await write_numbered(workspace_backend, agent, [1, 1])

    async def hold(name: str) -> None:
        if name == "00":
            raise OSError(code, os.strerror(code))

    _ = WatchedReads(workspace_backend, monkeypatch, hold)
    temp = await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
    temp.cleanup()

    assert list(temp.manifest) == ["workspace/01"]


async def test_snapshot_workspace_download_error_stops_the_others_and_reaches_the_caller(
    workspace_backend, tmp_path, monkeypatch
):
    agent = uuid.uuid4()
    await write_numbered(workspace_backend, agent, [1] * 12)

    async def hold(name: str) -> None:
        await reads.eight_asked.wait()
        if name == "03":
            raise OSError("provider failed")
        await anyio.sleep_forever()

    reads = WatchedReads(workspace_backend, monkeypatch, hold)
    with anyio.fail_after(5), pytest.raises(OSError, match="provider failed"):
        await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])

    assert (reads.running, len(reads.asked)) == (0, 8)
    assert list(tmp_path.glob("maraclaw-agent-*")) == []


async def test_snapshot_workspace_cancelled_during_downloads_asks_for_no_further_file(
    workspace_backend, tmp_path, monkeypatch
):
    agent = uuid.uuid4()
    await write_numbered(workspace_backend, agent, [1] * 12)

    async def hold(_name: str) -> None:
        await anyio.sleep_forever()

    reads = WatchedReads(workspace_backend, monkeypatch, hold)
    async with preparing(agent, "workspace") as task:
        await reads.eight_asked.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert (reads.running, len(reads.asked)) == (0, 8)
    assert list(tmp_path.glob("maraclaw-agent-*")) == []


class HeldWrite:
    """Stands in for `_write_local_file` and holds the write of one file on its thread until the test releases it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, name: str, error: OSError | None = None):
        self.write = workspace_temp._write_local_file
        self.name = name
        self.error = error
        self.started = threading.Event()
        self.released = threading.Event()
        monkeypatch.setattr(workspace_temp, "_write_local_file", self)

    def __call__(self, target: Path, data: bytes) -> None:
        if target.name == self.name:
            self.started.set()
            assert self.released.wait(5)
            if self.error is not None:
                raise self.error
        self.write(target, data)

    async def wait_started(self) -> None:
        assert await anyio.to_thread.run_sync(self.started.wait, 5)


async def test_snapshot_workspace_cancelled_during_a_write_ends_after_the_write(
    workspace_backend, tmp_path, monkeypatch
):
    agent = uuid.uuid4()
    await write_numbered(workspace_backend, agent, [1])
    held = HeldWrite(monkeypatch, "00")

    async with preparing(agent, "workspace/00") as task:
        try:
            await held.wait_started()
            task.cancel()
            for _ in range(10):  # more turns of the loop than a cancelled copy needs to end
                await anyio.lowlevel.checkpoint()
            ended_early = task.done()
        finally:
            held.released.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert not ended_early
    assert list(tmp_path.glob("maraclaw-agent-*")) == []


@pytest.mark.parametrize("cancelled", ["task", "scope"])
@pytest.mark.parametrize("ending", ["write_lands", "write_fails", "after_a_failed_download"])
async def test_snapshot_workspace_cancelled_during_a_write_of_a_folder_is_a_cancellation(
    workspace_backend, tmp_path, monkeypatch, ending, cancelled
):
    agent = uuid.uuid4()
    await write_numbered(workspace_backend, agent, [1] * 12)
    held = HeldWrite(monkeypatch, "00", OSError("disk full") if ending == "write_fails" else None)
    fail_download = anyio.Event()
    stopped = anyio.Event()

    async def hold(name: str) -> None:
        if name == "01":
            await fail_download.wait()
            raise OSError("provider failed")
        if name != "00":
            try:
                await anyio.sleep_forever()
            finally:
                stopped.set()

    reads = WatchedReads(workspace_backend, monkeypatch, hold)
    scope = anyio.CancelScope()
    async with preparing(agent, "workspace", scope) as task:
        cancel = task.cancel if cancelled == "task" else scope.cancel
        try:
            await reads.eight_asked.wait()
            await held.wait_started()
            if ending == "after_a_failed_download":
                fail_download.set()
                await stopped.wait()
                cancel()
            else:
                cancel()
                await stopped.wait()
        finally:
            held.released.set()
        if cancelled == "task":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task  # the scope ends its own cancellation, and no error passes it

    assert scope.cancelled_caught == (cancelled == "scope")

    assert (reads.running, len(reads.asked)) == (0, 8)
    assert list(tmp_path.glob("maraclaw-agent-*")) == []


async def test_snapshot_workspace_copies_a_file_that_only_the_fallback_store_has(
    workspace_backend, tmp_path, monkeypatch
):
    agent = uuid.uuid4()
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    await workspace_backend.write_bytes(f"{agent}/workspace/both.md", b"primary")
    await legacy.write_bytes(f"{agent}/workspace/both.md", b"old")
    await legacy.write_bytes(f"{agent}/workspace/older/legacy.md", b"legacy")
    backend = FallbackStorageBackend(workspace_backend, legacy, promote=False)
    monkeypatch.setattr(workspace_temp, "get_storage_backend", lambda: backend)

    temp = await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
    try:
        assert {path: (temp.root / path).read_bytes() for path in temp.manifest} == {
            "workspace/older/legacy.md": b"legacy",
            "workspace/both.md": b"primary",
        }
    finally:
        temp.cleanup()
    assert not await workspace_backend.exists(f"{agent}/workspace/older/legacy.md")


@pytest.mark.parametrize("folder_first", [True, False])
async def test_snapshot_workspace_copies_the_file_when_a_folder_has_its_name(
    workspace_backend, monkeypatch, folder_first
):
    agent = uuid.uuid4()
    file_key = f"{agent}/workspace/a"
    client = DownloadS3Client(keys={file_key: 3, f"{file_key}/b": 2})
    backend = s3_backend(client, monkeypatch)
    list_dir = backend.list_dir

    async def ordered(key: str):
        return sorted(await list_dir(key), key=lambda entry: entry.is_dir, reverse=folder_first)

    monkeypatch.setattr(backend, "list_dir", ordered)
    monkeypatch.setattr(workspace_temp, "get_storage_backend", lambda: backend)

    temp = await workspace_temp._prepare_temp_workspace(agent, paths=["workspace"])
    try:
        assert {path: (temp.root / path).read_bytes() for path in temp.manifest} == {"workspace/a": b"xxx"}
    finally:
        temp.cleanup()
    assert client.downloaded == [file_key]
