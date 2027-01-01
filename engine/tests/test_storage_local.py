from __future__ import annotations

import asyncio
import hashlib
import multiprocessing
import os
import shutil
import tracemalloc
from collections.abc import Iterator
from contextlib import AbstractContextManager
from io import FileIO
from multiprocessing.connection import Connection
from multiprocessing.synchronize import Barrier
from pathlib import Path
from stat import S_IMODE
from threading import Event, get_ident
from typing import BinaryIO, override
from unittest.mock import Mock

import anyio
import pytest
from fastapi import HTTPException
from tests.bounded_read_fakes import record_local_reads

from app.services.storage_runtime import local, local_contained, local_create
from app.services.storage_runtime.base import (
    AtomicCreateUnsupportedError,
    ConditionalWriteResult,
    CopyRequest,
    StorageBackend,
    StorageLinkRefusedError,
    StoragePage,
    StorageReadLimitExceededError,
    StorageVersion,
    WriteCondition,
    listed_files,
    walk_order,
)
from app.services.storage_runtime.bounded import BoundedReader
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.upload_source import UploadSource, open_upload_source
from materialize_fixtures import temp_files, temp_root
from storage_walk_fixtures import (
    EXPECTED_WALK,
    FILE_SIZE,
    ListOnlyBackend,
    build_tree_on_disk,
    s3_backend,
    shape,
    tree_client,
)

__all__ = ["temp_root"]


async def test_local_absence_condition_has_one_winner_when_writers_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    storage = LocalStorageBackend(str(tmp_path))
    original_version = storage.get_version
    observed = 0
    both_observed = anyio.Event()
    results: list[ConditionalWriteResult] = []
    payloads = (b"first complete upload", b"second complete upload")

    async def synchronized_version(key: str):
        nonlocal observed
        version = await original_version(key)
        observed += 1
        if observed <= 2:
            if observed == 2:
                both_observed.set()
            await both_observed.wait()
        return version

    monkeypatch.setattr(storage, "get_version", synchronized_version)

    async def create(data: bytes) -> None:
        results.append(
            await storage.write_bytes_if_match("report.txt", data, condition=WriteCondition(require_absent=True))
        )

    async with anyio.create_task_group() as tasks:
        for payload in payloads:
            tasks.start_soon(create, payload)

    assert sum(result.ok for result in results) == 1
    assert sum(result.conflict for result in results) == 1
    assert (tmp_path / "report.txt").read_bytes() in payloads


def create_from_process(root: str, payload: bytes, barrier: Barrier, result_pipe: Connection) -> None:
    storage = LocalStorageBackend(root)
    barrier.wait(timeout=20)
    result = anyio.run(storage.create_bytes_if_absent, "report.txt", payload)
    result_pipe.send(result.ok)
    result_pipe.close()


def test_local_atomic_creation_has_one_complete_winner_across_processes(tmp_path: Path):
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(4)
    payloads = [bytes([index]) * 100_000 for index in range(4)]
    channels = [context.Pipe(duplex=False) for _payload in payloads]
    processes = [
        context.Process(target=create_from_process, args=(str(tmp_path), payload, barrier, writer))
        for payload, (_reader, writer) in zip(payloads, channels, strict=True)
    ]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=30)
        assert all(process.exitcode == 0 for process in processes)
        assert all(reader.poll(1) for reader, _writer in channels)
        assert sum(reader.recv() for reader, _writer in channels) == 1
        assert (tmp_path / "report.txt").read_bytes() in payloads
        assert sorted(path.name for path in tmp_path.iterdir()) == ["report.txt"]
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()
        for reader, writer in channels:
            reader.close()
            writer.close()


async def test_local_key_is_invisible_until_complete_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    storage = LocalStorageBackend(str(tmp_path))
    publication_ready = Event()
    publish = Event()
    original_link = os.link
    payload = b"complete upload" * 10_000

    def pause_publication(
        source: str, destination: str, *, src_dir_fd: int, dst_dir_fd: int, follow_symlinks: bool
    ) -> None:
        with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=src_dir_fd), "rb") as stream:
            assert stream.read() == payload
        publication_ready.set()
        assert publish.wait(timeout=10)
        original_link(
            source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks
        )

    async def create() -> None:
        assert (await storage.create_bytes_if_absent("report.txt", payload)).ok

    monkeypatch.setattr(os, "link", pause_publication)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(create)
        try:
            assert await anyio.to_thread.run_sync(publication_ready.wait, 10)
            assert not await storage.exists("report.txt")
        finally:
            publish.set()
    assert (tmp_path / "report.txt").read_bytes() == payload
    assert sorted(await anyio.to_thread.run_sync(os.listdir, tmp_path)) == ["report.txt"]


@pytest.mark.parametrize("failure_stage", ["fsync", "link"])
async def test_local_atomic_create_cleans_temporary_files_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_stage: str
):
    storage = LocalStorageBackend(str(tmp_path))

    def fail(*args, **kwargs) -> None:
        raise OSError("injected storage failure")

    monkeypatch.setattr(os, failure_stage, fail)

    with pytest.raises(OSError, match="injected storage failure"):
        await storage.create_bytes_if_absent("report.txt", b"complete")

    assert await anyio.to_thread.run_sync(os.listdir, tmp_path) == []


async def test_atomic_creation_is_unsupported_instead_of_emulated_by_base_backend():
    with pytest.raises(AtomicCreateUnsupportedError):
        await StorageBackend().create_bytes_if_absent("report.txt", b"complete")


async def test_local_atomic_creation_preserves_existing_directory(tmp_path: Path):
    storage = LocalStorageBackend(str(tmp_path))
    (tmp_path / "report.txt").mkdir()

    result = await storage.create_bytes_if_absent("report.txt", b"complete")

    assert result.conflict
    assert not result.ok
    assert (tmp_path / "report.txt").is_dir()
    assert sorted(await anyio.to_thread.run_sync(os.listdir, tmp_path)) == ["report.txt"]


@pytest.mark.parametrize(("limit", "size"), [(0, 0), (0, 1), (8, 0), (8, 7), (8, 8), (8, 9), (8, 200_000)])
async def test_local_bounded_read_counts_actual_bytes_and_closes(tmp_path, monkeypatch, limit, size):
    from app.services.storage_runtime import local

    target = tmp_path / "report.bin"
    target.write_bytes(b"x" * size)
    backend = LocalStorageBackend(str(tmp_path))
    original = local.read_bounded
    consumed = 0
    streams = []

    class CountedReader:
        def __init__(self, stream: BoundedReader):
            self.stream = stream

        def read(self, requested: int) -> bytes:
            nonlocal consumed
            assert 0 < requested <= limit + 1 - consumed
            chunk = self.stream.read(requested)
            consumed += len(chunk)
            return chunk

    def observe(stream, max_bytes):
        streams.append(stream)
        return original(CountedReader(stream), max_bytes)

    async def forbidden(*_args):
        pytest.fail("bounded read must not hash or fully read the file")

    monkeypatch.setattr(local, "read_bounded", observe)
    for operation in ("read_bytes", "get_version", "stat"):
        monkeypatch.setattr(backend, operation, forbidden)

    if size > limit:
        with pytest.raises(StorageReadLimitExceededError) as raised:
            await backend.read_bytes_bounded("report.bin", limit)
        assert raised.value.size_bytes == limit + 1
    else:
        assert await backend.read_bytes_bounded("report.bin", limit) == b"x" * size

    assert consumed == min(size, limit + 1)
    assert len(streams) == 1
    assert streams[0].closed


@pytest.mark.parametrize("growth", ["after_inspection", "during_read"])
async def test_local_bounded_read_rejects_real_file_growth(tmp_path, monkeypatch, growth):
    from app.services.storage_runtime import local

    target = tmp_path / "growing.bin"
    target.write_bytes(b"ok")
    backend = LocalStorageBackend(str(tmp_path))
    assert await backend.is_file("growing.bin")
    original = local.read_bounded
    consumed = 0
    streams = []

    def grow():
        with target.open("ab", buffering=0) as writer:
            writer.write(b"x" * 200_000)

    class GrowingReader:
        def __init__(self, stream: BoundedReader):
            self.stream = stream

        def read(self, requested: int) -> bytes:
            nonlocal consumed
            chunk = self.stream.read(min(requested, 2) if consumed == 0 else requested)
            if consumed == 0 and growth == "during_read":
                grow()
            consumed += len(chunk)
            return chunk

    def observe(stream, max_bytes):
        streams.append(stream)
        return original(GrowingReader(stream), max_bytes)

    monkeypatch.setattr(local, "read_bounded", observe)
    if growth == "after_inspection":
        grow()

    with pytest.raises(StorageReadLimitExceededError):
        await backend.read_bytes_bounded("growing.bin", 65_536)

    assert consumed == 65_537
    assert target.stat().st_size == 200_002
    assert streams[0].closed


async def test_local_bounded_read_closes_file_on_read_error(tmp_path, monkeypatch):
    from app.services.storage_runtime import local

    (tmp_path / "report.bin").write_bytes(b"document")
    streams = []

    def fail(stream, max_bytes):
        streams.append(stream)
        raise OSError("read failed")

    monkeypatch.setattr(local, "read_bounded", fail)

    with pytest.raises(OSError, match="read failed"):
        await LocalStorageBackend(str(tmp_path)).read_bytes_bounded("report.bin", 8)

    assert streams[0].closed


async def test_local_bounded_read_preserves_missing_file_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        await LocalStorageBackend(str(tmp_path)).read_bytes_bounded("missing.bin", 8)


async def test_base_bounded_read_cannot_fall_back_to_full_read(monkeypatch):
    backend = StorageBackend()

    async def forbidden(*_args):
        pytest.fail("bounded contract must not emulate a bound with a full read")

    monkeypatch.setattr(backend, "read_bytes", forbidden)

    with pytest.raises(NotImplementedError):
        await backend.read_bytes_bounded("report.bin", 8)


@pytest.mark.parametrize("occupied", [False, True])
async def test_local_atomic_create_metadata_never_rereads_content(tmp_path, monkeypatch, occupied):
    backend = LocalStorageBackend(str(tmp_path))
    target = tmp_path / "report.bin"
    if occupied:
        with target.open("wb") as stream:
            stream.truncate(100_000_000)

    async def forbidden(*_args):
        pytest.fail("atomic create metadata must not reread the created file or conflict winner")

    for operation in ("read_bytes", "get_version", "stat"):
        monkeypatch.setattr(backend, operation, forbidden)

    result = await backend.create_bytes_if_absent("report.bin", b"new")

    assert result.ok is not occupied
    assert result.conflict is occupied
    if occupied:
        assert target.stat().st_size == 100_000_000
    else:
        assert result.current_version is not None
        assert result.current_version.size == 3
        assert target.read_bytes() == b"new"


@pytest.mark.parametrize("occupied", [False, True])
async def test_local_source_create_metadata_never_rereads_content(tmp_path, monkeypatch, occupied):
    root = tmp_path / "root"
    root.mkdir()
    backend = LocalStorageBackend(str(root))
    target = root / "report.bin"
    if occupied:
        with target.open("wb") as stream:
            stream.truncate(100_000_000)
    body = tmp_path / "body.bin"
    body.write_bytes(b"new")

    async def forbidden(*_args):
        pytest.fail("a streamed create must not reread the created file or conflict winner")

    for operation in ("read_bytes", "get_version", "stat"):
        monkeypatch.setattr(backend, operation, forbidden)

    with open_upload_source(body, with_md5=False) as source:
        result = await backend.write_source_if_match(
            "report.bin", source, condition=WriteCondition(require_absent=True)
        )

    assert result.ok is not occupied
    assert result.conflict is occupied
    if occupied:
        assert target.stat().st_size == 100_000_000
    else:
        assert result.current_version == await LocalStorageBackend(str(root)).get_version("report.bin")
        assert target.read_bytes() == b"new"


async def test_local_create_drains_the_writer_before_cancellation_closes_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = tmp_path / "body"
    body.write_bytes(b"complete attachment")
    backend = LocalStorageBackend(str(tmp_path))
    publish = local.publish_complete_file
    started, release = anyio.Event(), Event()

    def blocked(root: Path, relative: str, data: bytes | UploadSource) -> os.stat_result | None:
        anyio.from_thread.run_sync(started.set)
        assert release.wait(5)
        return publish(root, relative, data)

    monkeypatch.setattr(local, "publish_complete_file", blocked)
    source = open_upload_source(body, with_md5=False)

    async def upload() -> None:
        with source:
            await backend.write_source_if_match("saved", source, condition=WriteCondition(require_absent=True))

    task = asyncio.create_task(upload())
    try:
        with anyio.fail_after(5):
            await started.wait()
        task.cancel()
        await anyio.lowlevel.checkpoint()
        closed_while_writing = source.stream.closed
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not closed_while_writing
    assert source.stream.closed
    assert (tmp_path / "saved").read_bytes() == b"complete attachment"


@pytest.mark.parametrize("key", ["link/secret.txt", "link"])
async def test_local_storage_rejects_symlink_to_prefix_sibling_of_root(tmp_path: Path, key: str):
    root = tmp_path / "storage"
    sibling = tmp_path / "storage-other"
    root.mkdir()
    sibling.mkdir()
    (sibling / "secret.txt").write_text("secret")
    (root / "link").symlink_to(sibling, target_is_directory=True)
    backend = LocalStorageBackend(str(root))

    with pytest.raises(HTTPException) as raised:
        await backend.exists(key)
    with pytest.raises(HTTPException):
        await backend.read_bytes(key)
    with pytest.raises(HTTPException):
        await backend.write_bytes("link/written.txt", b"escaped")

    assert raised.value.status_code == 403
    assert raised.value.detail == "Path traversal not allowed"
    assert sorted(path.name for path in sibling.iterdir()) == ["secret.txt"]


async def test_local_storage_refuses_symlinks_that_stay_inside_root(tmp_path: Path):
    root = tmp_path / "storage"
    (root / "real").mkdir(parents=True)
    (root / "real" / "a.txt").write_text("inside")
    (root / "alias").symlink_to(root / "real", target_is_directory=True)
    backend = LocalStorageBackend(str(root))

    with pytest.raises(HTTPException) as raised:
        await backend.read_bytes("alias/a.txt")

    assert (raised.value.status_code, raised.value.detail) == (403, "Path traversal not allowed")


async def test_local_s3_and_list_only_backends_walk_the_same_tree_identically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Given
    build_tree_on_disk(tmp_path)
    local = LocalStorageBackend(str(tmp_path))
    backends: tuple[StorageBackend, ...] = (local, s3_backend(tree_client(), monkeypatch), ListOnlyBackend(local))
    # When
    walks = [[entry async for entry in backend.walk("w")] for backend in backends]
    # Then
    for entries in walks:
        assert shape(entries) == list(EXPECTED_WALK)
        assert {entry.size for entry in entries if not entry.is_dir} == {FILE_SIZE}


async def test_local_probes_listing_and_walk_run_off_the_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Given
    build_tree_on_disk(tmp_path)
    backend = LocalStorageBackend(str(tmp_path))
    resolve_threads: list[int] = []
    enter = local_contained.contained_parent

    def spy(root: Path, relative: str, *, create: bool = False) -> AbstractContextManager[tuple[int, str]]:
        resolve_threads.append(get_ident())
        return enter(root, relative, create=create)

    monkeypatch.setattr(local_contained, "contained_parent", spy)
    # When
    assert await backend.exists("w")
    assert await backend.is_dir("w")
    assert await backend.is_file("w/a.txt")
    _ = await backend.list_dir("w")
    _ = [entry async for entry in backend.walk("w")]
    # Then
    assert len(resolve_threads) > 4
    assert get_ident() not in resolve_threads


async def test_local_walk_scans_one_directory_at_a_time_and_stops_when_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Given
    build_tree_on_disk(tmp_path)
    backend = LocalStorageBackend(str(tmp_path))
    scanned: list[str] = []
    scan = backend._scan_directory

    def spy(key: str):
        scanned.append(key)
        return scan(key)

    monkeypatch.setattr(backend, "_scan_directory", spy)
    # When
    walk = backend.walk("w")
    names = [(await anext(walk)).name for _ in range(4)]
    await walk.aclose()
    # Then
    assert names == ["B.txt", "a-b.txt", "a.txt", "a"]
    assert scanned == ["w"]


@pytest.mark.parametrize("operation", ["exists", "is_dir", "is_file", "list_dir", "walk"])
async def test_local_probes_listing_and_walk_answer_403_for_keys_that_escape_the_root(tmp_path: Path, operation: str):
    # Given
    root = tmp_path / "storage"
    sibling = tmp_path / "storage-other"
    root.mkdir()
    sibling.mkdir()
    (root / "link").symlink_to(sibling, target_is_directory=True)
    backend = LocalStorageBackend(str(root))

    # When
    async def attempt() -> None:
        if operation == "walk":
            _ = [entry async for entry in backend.walk("link")]
        else:
            _ = await getattr(backend, operation)("link")

    with pytest.raises(HTTPException) as raised:
        await attempt()
    # Then
    assert raised.value.status_code == 403


# Sibling order of "w" by walk_order: hidden names stay (the API filters them), symlinks and .gitkeep never appear.
PAGED_ROOT = (
    ".env",
    ".hidden/",
    "B.txt",
    "a-b.txt",
    "a.txt",
    "a/",
    "a0",
    "b/",
    "empty/",
    "\u00e9.txt",
)


async def drain_pages(backend: StorageBackend, key: str, limit: int) -> list[list[str]]:
    pages: list[list[str]] = []
    after = ""
    while True:
        page = await backend.list_dir_page(key, limit=limit, after=after)
        pages.append([walk_order(entry) for entry in page.entries])
        if not page.has_more:
            return pages
        after = walk_order(page.entries[-1])


async def test_local_s3_and_list_only_backends_page_the_same_tree_identically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Given
    build_tree_on_disk(tmp_path)
    local = LocalStorageBackend(str(tmp_path))
    backends: tuple[StorageBackend, ...] = (local, s3_backend(tree_client(), monkeypatch), ListOnlyBackend(local))
    # When
    paged = [await drain_pages(backend, "w", 3) for backend in backends]
    # Then
    for pages in paged:
        assert pages == [list(PAGED_ROOT[index : index + 3]) for index in range(0, len(PAGED_ROOT), 3)]


async def test_local_page_resumes_after_a_folder_and_after_a_file(tmp_path: Path):
    # Given
    build_tree_on_disk(tmp_path)
    backend = LocalStorageBackend(str(tmp_path))
    # When
    after_folder = await backend.list_dir_page("w", limit=2, after="a/")
    after_file = await backend.list_dir_page("w", limit=2, after="a.txt")
    last = await backend.list_dir_page("w", limit=5, after="empty/")
    # Then
    assert [walk_order(entry) for entry in after_folder.entries] == ["a0", "b/"]
    assert after_folder.has_more
    assert [walk_order(entry) for entry in after_file.entries] == ["a/", "a0"]
    assert [walk_order(entry) for entry in last.entries] == ["\u00e9.txt"]
    assert not last.has_more


async def test_local_page_stats_only_the_returned_slice_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Given
    for index in range(40):
        _ = (tmp_path / f"f{index:02d}").write_bytes(b"x")
    backend = LocalStorageBackend(str(tmp_path))
    built: list[str] = []
    threads: list[int] = []
    entry_for = local_contained._storage_entry
    enter = local_contained.contained_parent

    def spy_entry(directory: int, name: str, prefix: str):
        built.append(name)
        return entry_for(directory, name, prefix)

    def spy_parent(root: Path, relative: str, *, create: bool = False) -> AbstractContextManager[tuple[int, str]]:
        threads.append(get_ident())
        return enter(root, relative, create=create)

    monkeypatch.setattr(local_contained, "_storage_entry", spy_entry)
    monkeypatch.setattr(local_contained, "contained_parent", spy_parent)
    # When
    page = await backend.list_dir_page("", limit=5, after="f09")
    # Then
    assert built == ["f10", "f11", "f12", "f13", "f14"]
    assert (len(page.entries), page.has_more) == (5, True)
    assert threads
    assert get_ident() not in threads


async def test_local_page_of_a_missing_directory_is_empty(tmp_path: Path):
    page = await LocalStorageBackend(str(tmp_path)).list_dir_page("nowhere", limit=3)

    assert (page.entries, page.has_more) == ([], False)


async def test_local_page_answers_403_for_a_key_that_escapes_the_root(tmp_path: Path):
    # Given
    root = tmp_path / "storage"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    # When
    with pytest.raises(HTTPException) as raised:
        _ = await LocalStorageBackend(str(root)).list_dir_page("link", limit=3)
    # Then
    assert raised.value.status_code == 403


@pytest.fixture
def linked_root(tmp_path: Path) -> Path:
    """Agent ``A`` holds links a guest planted into agent ``B``: one to a file and one to the whole directory."""
    root = tmp_path / "storage"
    (root / "A").mkdir(parents=True)
    (root / "B").mkdir()
    _ = (root / "B" / "secret.txt").write_bytes(b"other agent")
    (root / "A" / "up").symlink_to("../B", target_is_directory=True)
    (root / "A" / "leak.txt").symlink_to("../B/secret.txt")
    return root


LINKED_KEYS = {"final-file": "A/leak.txt", "final-directory": "A/up", "middle-directory": "A/up/secret.txt"}
LOCAL_OPERATIONS = (
    "exists",
    "is_file",
    "is_dir",
    "list_dir",
    "list_dir_page",
    "walk",
    "read_bytes",
    "read_bytes_bounded",
    "read_snapshot_bounded",
    "write_bytes",
    "create_bytes_if_absent",
    "delete",
    "delete_tree",
    "remove_empty_directory",
    "move_empty_directory",
    "move_empty_directory_to",
    "stat",
    "get_version",
    "get_version_bounded",
    "open_local_file",
    "materialize",
)


async def run_local_operation(backend: LocalStorageBackend, operation: str, key: str) -> object:
    match operation:
        case "list_dir_page":
            return await backend.list_dir_page(key, limit=10)
        case "walk":
            return [entry async for entry in backend.walk(key)]
        case "read_bytes_bounded" | "read_snapshot_bounded" | "get_version_bounded":
            return await getattr(backend, operation)(key, 1024)
        case "write_bytes" | "create_bytes_if_absent":
            return await getattr(backend, operation)(key, b"overwritten")
        case "move_empty_directory":
            return await backend.move_empty_directory(key, "A/elsewhere")
        case "move_empty_directory_to":
            (backend.root / "A" / "empty").mkdir(exist_ok=True)
            return await backend.move_empty_directory("A/empty", key)
        case "materialize":
            handle = await backend.materialize(key)
            handle.close()
            return handle
        case "open_local_file":
            opened = await backend.open_local_file(key)
            if opened is not None:
                opened[0].close()
            return opened
        case _:
            return await getattr(backend, operation)(key)


@pytest.mark.parametrize("operation", LOCAL_OPERATIONS)
@pytest.mark.parametrize("link", LINKED_KEYS)
async def test_local_storage_refuses_every_operation_through_a_link_below_the_root(
    linked_root: Path, temp_root: Path, operation: str, link: str
):
    # Given
    backend = LocalStorageBackend(str(linked_root))
    # When
    with pytest.raises(HTTPException) as raised:
        _ = await run_local_operation(backend, operation, LINKED_KEYS[link])
    # Then
    assert (raised.value.status_code, raised.value.detail) == (403, "Path traversal not allowed")
    assert [path.name for path in (linked_root / "B").iterdir()] == ["secret.txt"]
    assert (linked_root / "B" / "secret.txt").read_bytes() == b"other agent"
    assert (linked_root / "A" / "up").is_symlink()
    assert (linked_root / "A" / "leak.txt").is_symlink()
    assert temp_files(temp_root) == []


MISSING_ANSWERS: dict[str, object] = {
    "exists": False,
    "is_file": False,
    "is_dir": False,
    "list_dir": [],
    "list_dir_page": StoragePage([], False),
    "walk": [],
    "delete": None,
    "delete_tree": None,
    "remove_empty_directory": None,
    "move_empty_directory": True,
    "open_local_file": None,
}


TOO_LONG = "x" * 256


@pytest.mark.parametrize(
    "key",
    ["A/nowhere.txt", "A/nowhere/deeper.txt", f"A/{TOO_LONG}", f"A/{TOO_LONG}/deeper.txt"],
    ids=["file", "folder", "file-with-a-name-no-disk-takes", "folder-with-such-a-name"],
)
@pytest.mark.parametrize(
    "operation",
    [
        operation
        for operation in LOCAL_OPERATIONS
        if operation not in {"write_bytes", "create_bytes_if_absent", "move_empty_directory_to"}
    ],
)
async def test_local_storage_reports_missing_paths_as_missing(
    linked_root: Path, temp_root: Path, operation: str, key: str
):
    backend = LocalStorageBackend(str(linked_root))

    if operation in {"read_bytes", "read_bytes_bounded", "read_snapshot_bounded", "stat", "materialize"}:
        with pytest.raises(FileNotFoundError):
            _ = await run_local_operation(backend, operation, key)
    elif operation in {"get_version", "get_version_bounded"}:
        version = await run_local_operation(backend, operation, key)
        assert isinstance(version, StorageVersion)
        assert not version.exists
    else:
        assert await run_local_operation(backend, operation, key) == MISSING_ANSWERS[operation]
    assert not (linked_root / "A" / "nowhere").exists()
    assert temp_files(temp_root) == []


@pytest.mark.parametrize(
    "operation",
    [
        "read_bytes",
        "write_bytes",
        "get_version",
        "stat",
        "list_dir",
        "delete_tree",
        "move_empty_directory",
        "move_empty_directory_to",
    ],
)
async def test_local_storage_refuses_a_directory_swapped_for_a_link_during_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
):
    # Given: the guest swaps "real" for a link into agent B right when storage reaches it
    root = tmp_path / "storage"
    (root / "A" / "real").mkdir(parents=True)
    _ = (root / "A" / "real" / "a.txt").write_bytes(b"inside")
    (root / "B").mkdir()
    _ = (root / "B" / "a.txt").write_bytes(b"other agent")
    backend = LocalStorageBackend(str(root))
    original_open = os.open
    swapped: list[str] = []

    def swap_then_open(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == "real" and not swapped:
            swapped.append(path)
            (root / "A" / "real").rename(root / "A" / "moved")
            (root / "A" / "real").symlink_to("../B", target_is_directory=True)
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", swap_then_open)
    # When
    with pytest.raises(HTTPException) as raised:
        _ = await run_local_operation(backend, operation, "A/real" if operation == "list_dir" else "A/real/a.txt")
    # Then
    assert swapped
    assert raised.value.status_code == 403
    assert [path.name for path in (root / "B").iterdir()] == ["a.txt"]
    assert (root / "B" / "a.txt").read_bytes() == b"other agent"
    assert (root / "A" / "moved" / "a.txt").read_bytes() == b"inside"


async def test_local_move_empty_directory_leaves_one_that_holds_more_than_a_placeholder(linked_root: Path):
    # Given
    folder = linked_root / "A"
    for name in ("empty", "kept", "full", "linked", "unsayable", "folders/deep", "taken"):
        (folder / name).mkdir(parents=True)
    _ = (folder / "kept/.gitkeep").write_bytes(b"why")
    _ = (folder / "full/keep.md").write_bytes(b"keep")
    (folder / "linked/.gitkeep").symlink_to("../../B/secret.txt")
    _ = (folder / "unsayable/..\\up").write_bytes(b"the only copy")
    _ = (folder / "file.md").write_bytes(b"file")
    backend = LocalStorageBackend(str(linked_root))
    # When
    moved: dict[str, bool] = {}
    for name in ("empty", "kept", "full", "linked", "unsayable", "folders", "file.md", "missing", "file.md/x"):
        moved[name] = await backend.move_empty_directory(f"A/{name}", f"A/to/{name}")
    onto = await backend.move_empty_directory("A/taken", "A/to/empty")
    (folder / "own/folder").mkdir(parents=True)
    (folder / "own/.gitkeep").touch()
    kept = {
        name: await backend.move_empty_directory(f"A/{name}", f"A/to/{name}", keep=["folder"])
        for name in ("own", "full", "linked", "unsayable", "folders")
    }
    whole_storage = await backend.move_empty_directory("", "A/to/root")
    # Then
    assert [name for name, gone in moved.items() if gone] == ["empty", "kept", "missing", "file.md/x"]
    assert (onto, whole_storage) == (True, False)
    assert [name for name, made in kept.items() if made] == ["own"]
    assert (folder / "own/.gitkeep").exists()
    assert sorted(str(path.relative_to(folder / "to")) for path in (folder / "to").rglob("*")) == [
        "empty",
        "kept",
        "kept/.gitkeep",
        "own",
    ]
    assert (folder / "to/kept/.gitkeep").read_bytes() == b"why"
    assert (folder / "full/keep.md").read_bytes() == b"keep"
    assert (folder / "linked/.gitkeep").is_symlink()
    assert (folder / "unsayable/..\\up").read_bytes() == b"the only copy"
    with pytest.raises(NotADirectoryError):
        _ = await backend.move_empty_directory("A/folders/deep", "A/file.md")
    assert (folder / "folders/deep").is_dir()


async def test_local_move_empty_directory_moves_one_the_guest_removes_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Given
    folder = tmp_path / "A" / "kept"
    folder.mkdir(parents=True)
    (folder / ".gitkeep").touch()
    link = os.link

    def remove_first(source: str, target: str, *, src_dir_fd: int, dst_dir_fd: int, follow_symlinks: bool) -> None:
        shutil.rmtree(folder)
        link(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "link", remove_first)
    # When
    moved = await LocalStorageBackend(str(tmp_path)).move_empty_directory("A/kept", "A/to")
    # Then
    assert moved is True
    assert [path.name for path in (tmp_path / "A").iterdir()] == ["to"]


async def test_local_move_empty_directory_never_replaces_a_placeholder(tmp_path: Path):
    # Given
    for name in ("from", "to"):
        (tmp_path / "A" / name).mkdir(parents=True)
        _ = (tmp_path / "A" / name / ".gitkeep").write_text(name)
    # When
    moved = await LocalStorageBackend(str(tmp_path)).move_empty_directory("A/from", "A/to")
    # Then
    assert moved is False
    assert [(tmp_path / "A" / name / ".gitkeep").read_text() for name in ("from", "to")] == ["from", "to"]


async def test_a_directory_the_guest_renames_to_the_destination_keeps_its_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both sides are then one directory, whose `.gitkeep` is the only one."""
    folder = tmp_path / "A"
    (folder / "from").mkdir(parents=True)
    _ = (folder / "from/.gitkeep").write_text("kept")
    open_directory = local_create.open_directory

    def rename_first(parent: int, name: str, *, create: bool = False) -> int:
        if create and name == "to":
            _ = (folder / "from").rename(folder / "to")
        return open_directory(parent, name, create=create)

    monkeypatch.setattr(local_create, "open_directory", rename_first)

    assert not await LocalStorageBackend(str(tmp_path)).move_empty_directory("A/from", "A/to")
    assert (folder / "to/.gitkeep").read_text() == "kept"


async def test_local_move_empty_directory_goes_on_where_an_earlier_move_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Given: the guest had taken the right to remove the placeholder at the source away
    (tmp_path / "A" / "from").mkdir(parents=True)
    _ = (tmp_path / "A" / "from" / ".gitkeep").write_text("kept")
    backend = LocalStorageBackend(str(tmp_path))
    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", Mock(side_effect=PermissionError))
        with pytest.raises(PermissionError):
            _ = await backend.move_empty_directory("A/from", "A/to")
    # When
    moved = await backend.move_empty_directory("A/from", "A/to")
    # Then
    assert moved is True
    assert [path.name for path in (tmp_path / "A").iterdir()] == ["to"]
    assert (tmp_path / "A" / "to" / ".gitkeep").read_text() == "kept"


async def test_local_materialize_hands_out_an_owned_copy_and_leaves_the_file(tmp_path: Path, temp_root: Path):
    # Given
    (tmp_path / "A").mkdir()
    _ = (tmp_path / "A" / "report.xlsx").write_bytes(b"sheet")
    # When
    handle = await LocalStorageBackend(str(tmp_path)).materialize("A/report.xlsx")
    # Then
    assert handle is not None
    assert handle.owned
    assert (handle.path.parent, handle.path.suffix) == (temp_root, ".xlsx")
    assert handle.path.read_bytes() == b"sheet"
    handle.close()
    assert temp_files(temp_root) == []
    assert (tmp_path / "A" / "report.xlsx").read_bytes() == b"sheet"


@pytest.fixture
def storage_below_unreadable_folder(tmp_path: Path) -> Iterator[LocalStorageBackend]:
    """Storage whose parent folder can be passed through but not read (mode 0311), as on a locked-down host."""
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    parent = tmp_path / "locked"
    (parent / "storage" / "A").mkdir(parents=True)
    _ = (parent / "storage" / "A" / "report.txt").write_bytes(b"report")
    parent.chmod(0o311)
    try:
        yield LocalStorageBackend(str(parent / "storage"))
    finally:
        parent.chmod(0o755)


async def read_report(backend: LocalStorageBackend, operation: str) -> object:
    key = "A/report.txt"
    match operation:
        case "read_bytes":
            return await backend.read_bytes(key)
        case "read_bytes_bounded":
            return await backend.read_bytes_bounded(key, 100)
        case "read_snapshot_bounded":
            return (await backend.read_snapshot_bounded(key, 100)).data
        case "get_version":
            version = await backend.get_version(key)
            return (version.exists, version.size)
        case "materialize":
            handle = await backend.materialize(key)
            try:
                return handle.path.read_bytes()
            finally:
                handle.close()
        case "open_local_file":
            opened = await backend.open_local_file(key)
            assert opened is not None
            stream, info = opened
            with stream:
                return stream.read(), info.st_size
        case _:
            raise AssertionError(operation)


@pytest.mark.parametrize(
    ("operation", "expected"),
    [
        ("read_bytes", b"report"),
        ("read_bytes_bounded", b"report"),
        ("read_snapshot_bounded", b"report"),
        ("get_version", (True, 6)),
        ("materialize", b"report"),
        ("open_local_file", (b"report", 6)),
    ],
)
async def test_local_reads_need_no_read_access_to_the_folders_above_the_root(
    storage_below_unreadable_folder: LocalStorageBackend, temp_root: Path, operation: str, expected: object
):
    assert await read_report(storage_below_unreadable_folder, operation) == expected
    assert temp_files(temp_root) == []


@pytest.mark.parametrize(
    "operation",
    [
        "read_bytes",
        "read_bytes_bounded",
        "read_snapshot_bounded",
        "stat",
        "get_version",
        "get_version_bounded",
        "materialize",
        "open_local_file",
    ],
)
async def test_local_storage_refuses_a_file_swapped_for_a_link_during_the_call(
    tmp_path: Path, temp_root: Path, monkeypatch: pytest.MonkeyPatch, operation: str
):
    # Given: the guest swaps the file for a link into agent B right when storage reaches it
    root = tmp_path / "storage"
    (root / "A").mkdir(parents=True)
    _ = (root / "A" / "a.txt").write_bytes(b"inside")
    (root / "B").mkdir()
    _ = (root / "B" / "a.txt").write_bytes(b"other agent")
    backend = LocalStorageBackend(str(root))
    original_open = os.open
    swapped: list[str] = []

    def swap_then_open(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == "a.txt" and not swapped:
            swapped.append(path)
            (root / "A" / "a.txt").rename(root / "A" / "moved.txt")
            (root / "A" / "a.txt").symlink_to("../B/a.txt")
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", swap_then_open)
    # When
    with pytest.raises(HTTPException) as raised:
        _ = await run_local_operation(backend, operation, "A/a.txt")
    # Then
    assert swapped
    assert raised.value.status_code == 403
    assert (root / "B" / "a.txt").read_bytes() == b"other agent"
    assert (root / "A" / "moved.txt").read_bytes() == b"inside"
    assert temp_files(temp_root) == []


@pytest.mark.parametrize("key", ["B/secret.txt/deeper.txt", "A", "A/pipe"], ids=["file-mid-path", "directory", "fifo"])
@pytest.mark.parametrize(
    "operation", ["read_bytes", "read_bytes_bounded", "read_snapshot_bounded", "materialize", "open_local_file"]
)
async def test_local_storage_reads_nothing_that_is_not_a_regular_file(
    linked_root: Path, temp_root: Path, operation: str, key: str
):
    os.mkfifo(linked_root / "A" / "pipe")
    backend = LocalStorageBackend(str(linked_root))

    if operation == "open_local_file":
        assert await backend.open_local_file(key) is None
    else:
        with pytest.raises(FileNotFoundError):
            _ = await run_local_operation(backend, operation, key)
    assert temp_files(temp_root) == []


async def test_local_write_rewrites_an_existing_file_in_place(tmp_path: Path):
    # Given
    target = tmp_path / "A" / "notes.md"
    target.parent.mkdir()
    _ = target.write_bytes(b"a much longer original")
    target.chmod(0o600)
    before = target.stat()
    # When
    await LocalStorageBackend(str(tmp_path)).write_bytes("A/notes.md", b"short")
    # Then
    after = target.stat()
    assert target.read_bytes() == b"short"
    assert (after.st_ino, S_IMODE(after.st_mode)) == (before.st_ino, 0o600)


async def test_local_one_file_is_reported_as_the_listing_of_its_folder_reports_it(linked_root: Path):
    # Given
    folder = linked_root / "A"
    _ = (folder / "report.md").write_bytes(b"report")
    (folder / ".gitkeep").touch()
    (folder / "deep").mkdir()
    os.mkfifo(folder / "pipe")
    backend = LocalStorageBackend(str(linked_root))
    found: dict[str, bool] = {}
    # When
    for name in ("report.md", "pipe", ".gitkeep", "deep", "leak.txt", "up", "REPORT.md", "nowhere", "report.md/x"):
        key = f"A/{name}"
        one = await backend.listed_file(key)
        assert one == (await listed_files(backend, [key])).get(key)
        found[name] = one is not None
    # Then
    assert [name for name, listed in found.items() if listed] == ["report.md", "pipe"]
    with pytest.raises(StorageLinkRefusedError):
        _ = await backend.listed_file("A/up/secret.txt")


async def test_local_remove_empty_directory_removes_only_an_empty_directory(tmp_path: Path):
    # Given
    (tmp_path / "A" / "empty").mkdir(parents=True)
    (tmp_path / "A" / "full").mkdir()
    _ = (tmp_path / "A" / "full" / "keep.md").write_bytes(b"keep")
    _ = (tmp_path / "A" / "file.md").write_bytes(b"file")
    backend = LocalStorageBackend(str(tmp_path))
    # When
    for key in ("A/empty", "A/full", "A/file.md", "A/missing", ""):
        await backend.remove_empty_directory(key)
    # Then
    assert sorted(path.name for path in (tmp_path / "A").iterdir()) == ["file.md", "full"]
    assert (tmp_path / "A" / "full" / "keep.md").read_bytes() == b"keep"


async def test_local_remove_empty_directory_takes_links_and_placeholders_only_when_nothing_else_is_there(
    linked_root: Path,
):
    # Given
    hidden, shown = linked_root / "A" / "hidden", linked_root / "A" / "shown"
    for folder in (hidden, shown):
        folder.mkdir()
        _ = (folder / ".gitkeep").write_bytes(b"")
        (folder / "link").symlink_to("../../B", target_is_directory=True)
    _ = (shown / "keep.md").write_bytes(b"keep")
    unsayable = linked_root / "A" / "unsayable" / "..\\up"
    unsayable.mkdir(parents=True)
    _ = (unsayable / "x").write_bytes(b"in a folder no key can name")
    (unsayable.parent / ".gitkeep").touch()
    backend = LocalStorageBackend(str(linked_root))
    # When
    await backend.remove_empty_directory("A/hidden")
    assert len(list(hidden.iterdir())) == 2
    for key in ("A/hidden", "A/shown", "A/unsayable", "A/missing", ""):
        await backend.remove_empty_directory(key, unlisted=True)
    # Then
    assert not hidden.exists()
    assert sorted(path.name for path in shown.iterdir()) == [".gitkeep", "keep.md", "link"]
    assert (unsayable / "x").read_bytes() == b"in a folder no key can name"
    assert (linked_root / "B" / "secret.txt").read_bytes() == b"other agent"


async def test_local_batch_delete_leaves_a_file_edited_since_the_listing(tmp_path: Path):
    backend = LocalStorageBackend(str(tmp_path))
    for name in ("a", "b", "sub/c"):
        await backend.write_bytes(f"d/{name}", b"old")
    listed = [
        entry.version()
        for entry in [*await backend.list_dir("d"), *await backend.list_dir("d/sub")]
        if not entry.is_dir
    ]
    await backend.write_bytes("d/b", b"edited later")

    results = await backend.delete_batch_if_match(listed)

    assert {key: (result.ok, result.conflict) for key, result in results.items()} == {
        "d/a": (True, False),
        "d/b": (False, True),
        "d/sub/c": (True, False),
    }
    assert [entry.name for entry in await backend.list_dir("d/sub")] == []
    assert await backend.read_bytes("d/b") == b"edited later"
    assert not await backend.exists("d/a")


async def test_local_batch_delete_reports_a_vanished_file_as_absent(tmp_path: Path):
    backend = LocalStorageBackend(str(tmp_path))
    await backend.write_bytes("d/a", b"old")
    version = (await backend.list_dir("d"))[0].version()
    await backend.delete("d/a")

    result = (await backend.delete_batch_if_match([version]))["d/a"]

    assert (result.ok, result.conflict, result.current_version is not None and result.current_version.exists) == (
        False,
        True,
        False,
    )


async def test_local_batch_copy_streams_unchanged_files_and_refuses_edited_ones(tmp_path: Path):
    backend = LocalStorageBackend(str(tmp_path))
    await backend.write_bytes("s/a", b"alpha")
    await backend.write_bytes("s/b", b"bravo")
    listed = {entry.name: entry.version() for entry in await backend.list_dir("s")}
    await backend.write_bytes("s/b", b"bravo, edited")

    results = await backend.copy_batch_if_match(
        [CopyRequest(listed["a"], "t/deep/a"), CopyRequest(listed["b"], "t/deep/b")]
    )

    assert (results["s/a"].ok, results["s/b"].conflict) == (True, True)
    assert await backend.read_bytes("t/deep/a") == b"alpha"
    assert not await backend.exists("t/deep/b")
    assert await backend.read_bytes("s/a") == b"alpha"


async def seeded_copy(root: Path, *, destination: bytes | None) -> tuple[LocalStorageBackend, CopyRequest]:
    """The draft s/draft, to be copied over t/report, which is read as absent or as holding `destination`."""
    backend = LocalStorageBackend(str(root))
    await backend.write_bytes("s/draft", b"the draft")
    if destination is not None:
        await backend.write_bytes("t/report", destination)
    draft, report = await backend.get_version("s/draft"), await backend.get_version("t/report")
    return backend, CopyRequest(draft, "t/report", report)


@pytest.mark.parametrize("payload", ["bytes", "source"])
async def test_a_file_the_guest_swaps_for_a_link_after_it_was_written_is_not_read_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: str
):
    root = tmp_path / "root"
    storage = LocalStorageBackend(str(root))
    await storage.write_bytes("a/report.txt", b"before")
    condition = WriteCondition(version_token=(await storage.get_version("a/report.txt")).token)
    rewrite, written = local.write_contained_file, []

    def then_swap(root_path: Path, relative: str, data: bytes | UploadSource) -> object:
        answer = rewrite(root_path, relative, data)
        written.append(local_contained.read_version(root_path, relative, None))
        (root_path / relative).unlink()
        (root_path / relative).symlink_to(tmp_path / "elsewhere")
        return answer

    monkeypatch.setattr(local, "write_contained_file", then_swap)
    if payload == "bytes":
        result = await storage.write_bytes_if_match("a/report.txt", b"after", condition=condition)
    else:
        _ = (tmp_path / "after").write_bytes(b"after")
        with open_upload_source(tmp_path / "after", with_md5=False) as source:
            result = await storage.write_source_if_match("a/report.txt", source, condition=condition)

    assert result.ok
    assert result.current_version == written[0]


def left_in(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


async def test_local_batch_copy_replaces_the_destination_version_it_was_given_and_keeps_its_mode(tmp_path: Path):
    backend, request = await seeded_copy(tmp_path, destination=b"yesterday's report")
    (tmp_path / "t" / "report").chmod(0o600)

    result = (await backend.copy_batch_if_match([request]))["s/draft"]

    assert (result.ok, result.conflict, result.destination_conflict) == (True, False, False)
    assert left_in(tmp_path / "t") == {"report": b"the draft"}
    assert S_IMODE((tmp_path / "t" / "report").stat().st_mode) == 0o600
    assert (tmp_path / "s" / "draft").read_bytes() == b"the draft"


async def test_local_batch_copy_creates_a_destination_that_was_read_as_absent(tmp_path: Path):
    backend, request = await seeded_copy(tmp_path, destination=None)

    result = (await backend.copy_batch_if_match([request]))["s/draft"]

    assert (result.ok, result.destination_conflict) == (True, False)
    assert left_in(tmp_path / "t") == {"report": b"the draft"}


@pytest.mark.parametrize("rival", ["create", "edit", "delete"])
async def test_local_batch_copy_leaves_a_destination_that_changed_since_it_was_read(tmp_path: Path, rival: str):
    backend, request = await seeded_copy(tmp_path, destination=None if rival == "create" else b"yesterday's report")
    if rival == "delete":
        await backend.delete("t/report")
    else:
        await backend.write_bytes("t/report", b"their report, written while the move ran")

    result = (await backend.copy_batch_if_match([request]))["s/draft"]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, True)
    assert result.current_version is not None
    assert result.current_version.exists == (rival != "delete")
    theirs = {} if rival == "delete" else {"report": b"their report, written while the move ran"}
    assert left_in(tmp_path / "t") == theirs
    assert (tmp_path / "s" / "draft").read_bytes() == b"the draft"


async def test_local_batch_copy_without_a_destination_version_replaces_whatever_is_there(tmp_path: Path):
    backend, request = await seeded_copy(tmp_path, destination=b"yesterday's report")

    result = (await backend.copy_batch_if_match([CopyRequest(request.source, "t/report")]))["s/draft"]

    assert (result.ok, result.destination_conflict) == (True, False)
    assert left_in(tmp_path / "t") == {"report": b"the draft"}


async def test_local_batch_copy_that_fails_midway_leaves_the_destination_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    backend, request = await seeded_copy(tmp_path, destination=b"yesterday's report")

    def fail_after_a_few_bytes(source: BinaryIO, destination: BinaryIO, length: int = 0) -> None:
        _ = destination.write(source.read(3))
        raise OSError("disk full")

    monkeypatch.setattr(local_create.shutil, "copyfileobj", fail_after_a_few_bytes)

    with pytest.raises(OSError, match="disk full"):
        _ = await backend.copy_batch_if_match([CopyRequest(request.source, "t/report")])

    assert left_in(tmp_path / "t") == {"report": b"yesterday's report"}


async def test_local_batch_copy_leaves_the_destination_when_the_source_changes_while_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    backend, request = await seeded_copy(tmp_path, destination=b"yesterday's report")
    stream_source = shutil.copyfileobj

    def stream_then_edit_the_source(source: BinaryIO, destination: BinaryIO, length: int = 0) -> None:
        stream_source(source, destination, length)
        (tmp_path / "s" / "draft").write_bytes(b"the draft, edited while it was being copied")

    monkeypatch.setattr(local_create.shutil, "copyfileobj", stream_then_edit_the_source)

    result = (await backend.copy_batch_if_match([CopyRequest(request.source, "t/report")]))["s/draft"]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, False)
    assert result.current_version is not None
    assert result.current_version.exists
    assert left_in(tmp_path / "t") == {"report": b"yesterday's report"}
    assert (tmp_path / "s" / "draft").read_bytes() == b"the draft, edited while it was being copied"


@pytest.mark.parametrize("pinned", [False, True])
async def test_local_batch_copy_refuses_a_link_at_the_destination_and_never_erases_a_folder(
    tmp_path: Path, pinned: bool
):
    root = tmp_path / "root"
    backend, request = await seeded_copy(root, destination=None)
    secret = tmp_path / "secret.txt"
    _ = secret.write_bytes(b"outside the root")
    (root / "t").mkdir()
    (root / "t" / "report").symlink_to(secret)
    (root / "folder").mkdir()
    _ = (root / "folder" / "keep.md").write_bytes(b"keep")
    destination = request.destination_version if pinned else None

    with pytest.raises(StorageLinkRefusedError):
        _ = await backend.copy_batch_if_match([CopyRequest(request.source, "t/report", destination)])
    with pytest.raises(IsADirectoryError):
        _ = await backend.copy_batch_if_match([CopyRequest(request.source, "folder")])

    assert secret.read_bytes() == b"outside the root"
    assert (root / "t" / "report").is_symlink()
    assert left_in(root / "folder") == {"keep.md": b"keep"}


def edit_keeping_the_stamp(path: Path, data: bytes) -> None:
    """Put other bytes of the same length in a file and its modification time back, so no stamp can tell."""
    before = path.stat()
    assert len(data) == before.st_size
    _ = path.write_bytes(data)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_mtime_ns == before.st_mtime_ns


async def test_local_batch_copy_refuses_a_source_edited_in_place_with_its_stamp_restored(tmp_path: Path):
    backend, request = await seeded_copy(tmp_path, destination=b"yesterday's report")
    edit_keeping_the_stamp(tmp_path / "s" / "draft", b"THE DRAFT")

    result = (await backend.copy_batch_if_match([request]))["s/draft"]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, False)
    assert result.current_version is not None
    assert result.current_version.exists
    assert left_in(tmp_path / "t") == {"report": b"yesterday's report"}
    assert (tmp_path / "s" / "draft").read_bytes() == b"THE DRAFT"


async def test_local_batch_copy_refuses_a_destination_edited_in_place_with_its_stamp_restored(tmp_path: Path):
    backend, request = await seeded_copy(tmp_path, destination=b"yesterday's report")
    edit_keeping_the_stamp(tmp_path / "t" / "report", b"YESTERDAY'S REPORT")

    result = (await backend.copy_batch_if_match([request]))["s/draft"]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, True)
    assert left_in(tmp_path / "t") == {"report": b"YESTERDAY'S REPORT"}
    assert (tmp_path / "s" / "draft").read_bytes() == b"the draft"


SPARSE_BYTES = 100_000_000


def sparse_file(path: Path) -> None:
    """A file of `SPARSE_BYTES` that stores no blocks."""
    with path.open("wb") as stream:
        _ = stream.truncate(SPARSE_BYTES)


@pytest.mark.parametrize("operation", ["stat", "get_version"])
async def test_local_version_hashes_a_large_file_without_holding_it(tmp_path: Path, operation: str):
    # Given
    target = tmp_path / "recording.mp4"
    sparse_file(target)
    with target.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    backend = LocalStorageBackend(str(tmp_path))
    # When
    tracemalloc.start()
    try:
        described = await getattr(backend, operation)("recording.mp4")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # Then
    assert peak < 8 * 1024 * 1024
    assert described.content_hash == digest
    assert described.version_id == f"{target.stat().st_mtime_ns}:{SPARSE_BYTES}:{digest}"


async def test_local_bounded_version_refuses_a_file_over_the_limit_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    sparse_file(tmp_path / "recording.mp4")
    reads = record_local_reads(monkeypatch)

    with pytest.raises(StorageReadLimitExceededError) as raised:
        _ = await LocalStorageBackend(str(tmp_path)).get_version_bounded("recording.mp4", SPARSE_BYTES - 1)

    assert raised.value.size_bytes == SPARSE_BYTES
    assert reads == []


async def test_local_bounded_version_refuses_a_file_that_grows_while_it_is_hashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Given: the guest appends to the file after its first chunk was read
    target = tmp_path / "growing.bin"
    _ = target.write_bytes(b"ok")
    consumed: list[int] = []

    class GrowingFile(FileIO):
        @override
        def read(self, size: int | None = -1, /) -> bytes:
            chunk = super().read(size)
            assert isinstance(chunk, bytes)
            if not consumed:
                with target.open("ab") as writer:
                    _ = writer.write(b"x" * 200_000)
            consumed.append(len(chunk))
            return chunk

    monkeypatch.setattr(local_contained, "FileIO", GrowingFile)
    # When
    with pytest.raises(StorageReadLimitExceededError) as raised:
        _ = await LocalStorageBackend(str(tmp_path)).get_version_bounded("growing.bin", 65_536)
    # Then
    assert (sum(consumed), raised.value.size_bytes) == (65_537, 65_537)


async def changed_if_match(
    backend: LocalStorageBackend, change: str, key: str, body: Path, condition: WriteCondition | None
) -> ConditionalWriteResult:
    """Delete `key`, or overwrite it with the content of `body`, sent as bytes or as an open source."""
    with open_upload_source(body, with_md5=False) as source:
        match change:
            case "delete":
                return await backend.delete_if_match(key, condition=condition)
            case "bytes":
                return await backend.write_bytes_if_match(key, source.body().read(), condition=condition)
            case _:
                return await backend.write_source_if_match(key, source, condition=condition)


@pytest.mark.parametrize("condition", [None, WriteCondition()], ids=["none", "empty"])
@pytest.mark.parametrize("change", ["delete", "bytes", "source"])
async def test_local_change_without_a_version_to_match_reads_neither_the_old_file_nor_the_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, condition: WriteCondition | None
):
    # Given
    root, body = tmp_path / "root", tmp_path / "body"
    root.mkdir()
    sparse_file(root / "recording.mp4")
    _ = body.write_bytes(b"new")
    backend = LocalStorageBackend(str(root))
    # When
    with monkeypatch.context() as patch:
        reads = record_local_reads(patch)
        result = await changed_if_match(backend, change, "recording.mp4", body, condition)
    # Then
    assert reads == []
    assert (result.ok, result.conflict) == (True, False)
    assert left_in(root) == ({} if change == "delete" else {"recording.mp4": b"new"})
    assert result.current_version == await backend.get_version("recording.mp4")


@pytest.mark.parametrize("change", ["delete", "bytes", "source"])
async def test_local_change_with_a_stale_token_leaves_a_file_edited_in_place_with_its_stamp_restored(
    tmp_path: Path, change: str
):
    # Given
    root, body = tmp_path / "root", tmp_path / "body"
    backend = LocalStorageBackend(str(root))
    await backend.write_bytes("report.txt", b"old text")
    stale = WriteCondition(version_token=(await backend.get_version("report.txt")).token)
    edit_keeping_the_stamp(root / "report.txt", b"new text")
    _ = body.write_bytes(b"my text")
    # When
    result = await changed_if_match(backend, change, "report.txt", body, stale)
    # Then
    assert (result.ok, result.conflict) == (False, True)
    assert result.current_version == await backend.get_version("report.txt")
    assert left_in(root) == {"report.txt": b"new text"}


@pytest.mark.parametrize("key", ["missing.txt", "report.txt/deeper.txt"])
async def test_local_delete_without_a_version_to_match_answers_a_missing_key_as_gone(tmp_path: Path, key: str):
    _ = (tmp_path / "report.txt").write_bytes(b"report")

    result = await LocalStorageBackend(str(tmp_path)).delete_if_match(key)

    assert (result.ok, result.current_version) == (True, StorageVersion(key=key, exists=False, is_dir=False))
    assert left_in(tmp_path) == {"report.txt": b"report"}


@pytest.mark.parametrize("edited", [False, True])
async def test_local_batch_delete_checks_the_hash_a_full_version_carries(tmp_path: Path, edited: bool):
    backend = LocalStorageBackend(str(tmp_path))
    await backend.write_bytes("d/a", b"old text")
    version = await backend.get_version("d/a")
    if edited:
        edit_keeping_the_stamp(tmp_path / "d" / "a", b"new text")

    result = (await backend.delete_batch_if_match([version]))["d/a"]

    assert (result.ok, result.conflict) == (not edited, edited)
    assert (tmp_path / "d" / "a").exists() == edited


@pytest.mark.parametrize("operation", ["delete", "replace"])
@pytest.mark.parametrize("change", ["rename", "rewrite"])
async def test_a_path_changed_during_digest_verification_is_not_mutated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, change: str
):
    original = b"a" * (2 * 1024 * 1024)
    edited = b"b" + original[1:]
    backend, request = await seeded_copy(tmp_path, destination=original)
    path = tmp_path / "t" / "report"
    before = path.stat()
    raced = False

    class CompetingRead(FileIO):
        @override
        def read(self, size: int | None = -1, /) -> bytes:
            nonlocal raced
            chunk = super().read(size)
            assert isinstance(chunk, bytes)
            if not raced and os.path.samestat(before, os.fstat(self.fileno())):
                assert chunk
                assert len(chunk) < len(original)
                raced = True
                if change == "rename":
                    replacement = tmp_path / "new"
                    _ = replacement.write_bytes(edited)
                    _ = replacement.replace(path)
                else:
                    with path.open("r+b") as writer:
                        _ = writer.write(b"b")
                    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            return chunk

    monkeypatch.setattr(local_create, "FileIO", CompetingRead)
    if operation == "delete":
        assert request.destination_version is not None
        result = (await backend.delete_batch_if_match([request.destination_version]))["t/report"]
    else:
        result = (await backend.copy_batch_if_match([request]))["s/draft"]

    assert raced
    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, operation == "replace")
    assert left_in(path.parent) == {"report": edited}


async def test_a_restamped_source_edit_while_staging_cannot_publish_an_obsolete_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    backend, request = await seeded_copy(tmp_path, destination=b"old report")
    copy = shutil.copyfileobj

    def edit_after_read(source: BinaryIO, destination: BinaryIO, length: int = 0) -> None:
        copy(source, destination, length)
        edit_keeping_the_stamp(tmp_path / "s" / "draft", b"THE DRAFT")

    monkeypatch.setattr(local_create.shutil, "copyfileobj", edit_after_read)
    result = (await backend.copy_batch_if_match([request]))["s/draft"]
    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, False)
    assert left_in(tmp_path / "t") == {"report": b"old report"}


@pytest.mark.parametrize("linked", ["w/b", "w/b/two.md"])
async def test_a_link_planted_in_a_folder_being_deleted_leaves_only_its_own_file(tmp_path: Path, linked: str):
    root = tmp_path / "root"
    backend = LocalStorageBackend(str(root))
    versions = [
        (await backend.write_bytes_if_match(f"w/{name}", b"mine")).current_version
        for name in ("a/one.md", "b/two.md", "c/three.md")
    ]
    outside = tmp_path / "outside"
    outside.mkdir()
    _ = (outside / "two.md").write_bytes(b"theirs")
    (root / linked).rename(tmp_path / "moved")
    (root / linked).symlink_to(outside if linked == "w/b" else outside / "two.md")

    results = await backend.delete_batch_if_match([version for version in versions if version is not None])

    assert [result.ok for result in results.values()] == [True, False, True]
    assert not results["w/b/two.md"].key_gone
    assert left_in(outside) == {"two.md": b"theirs"}
    assert (root / linked).is_symlink()


@pytest.mark.skipif(os.geteuid() == 0, reason="root looks into any folder")
async def test_files_that_cannot_be_looked_at_are_never_said_to_be_gone(tmp_path: Path):
    backend = LocalStorageBackend(str(tmp_path / "root"))
    written = [
        (await backend.write_bytes_if_match(f"w/{name}", b"mine")).current_version
        for name in ("kept.md", "gone.md", "linked.md", "locked/file.md")
    ]
    versions = [version for version in written if version is not None]
    folder = tmp_path / "root/w"
    (folder / "gone.md").unlink()
    (folder / "linked.md").rename(tmp_path / "moved")
    (folder / "linked.md").symlink_to(tmp_path / "moved")

    assert await backend.gone_among(versions) == {"w/gone.md"}

    (folder / "locked").chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            _ = await backend.gone_among(versions)
    finally:
        (folder / "locked").chmod(0o755)
