import asyncio
import errno
import io
from collections.abc import Iterator, Mapping
from pathlib import Path
from threading import Event, Lock, Semaphore
from typing import Unpack, override

import pytest
from botocore.response import StreamingBody

from app.core.thread_lanes import ThreadLane
from app.core.thread_slots import SlotsBusyError
from app.services.storage_runtime.base import StorageReadStream
from app.services.storage_runtime.s3 import S3StorageBackend
from app.services.storage_runtime.s3_connection import S3Client, S3GetArguments
from s3_wire_server import Gate, S3Server
from thread_lane_fixtures import forbid_shared_threads


@pytest.fixture
def server() -> Iterator[S3Server]:
    wire = S3Server()
    wire.start()
    try:
        yield wire
    finally:
        wire.stop()


def backend_for(server: S3Server, lane_size: int = 32) -> S3StorageBackend:
    return S3StorageBackend(
        bucket="bucket",
        endpoint_url=server.endpoint,
        access_key_id="key",
        secret_access_key="secret",
        thread_lane_size=lane_size,
    )


class Probe:
    """Blocking work that records how many calls run at once."""

    def __init__(self) -> None:
        self.entered = Semaphore(0)
        self.gate = Event()
        self.running = 0
        self.peak = 0
        self.started = 0
        self._lock = Lock()

    def work(self) -> str:
        with self._lock:
            self.started += 1
            self.running += 1
            self.peak = max(self.peak, self.running)
        self.entered.release()
        assert self.gate.wait(10)
        with self._lock:
            self.running -= 1
        return "done"

    async def wait_entered(self, count: int) -> None:
        for _ in range(count):
            assert await asyncio.to_thread(self.entered.acquire, True, 10)


@pytest.mark.parametrize(("lane_size", "pool", "expected"), [(32, 3, 3), (2, 50, 2), (5, 5, 5)])
def test_lane_never_outgrows_the_boto_pool(lane_size, pool, expected):
    backend = S3StorageBackend(bucket="bucket", max_pool_connections=pool, thread_lane_size=lane_size)
    assert backend.lane.size == expected
    assert backend.max_pool_connections >= backend.lane.size


async def test_lane_runs_at_most_its_size_and_queues_the_rest():
    lane, probe = ThreadLane(2), Probe()
    calls = [asyncio.create_task(lane.run(probe.work)) for _ in range(5)]
    await probe.wait_entered(2)
    await asyncio.sleep(0)
    assert probe.started == 2
    probe.gate.set()
    assert await asyncio.wait_for(asyncio.gather(*calls), 10) == ["done"] * 5
    assert probe.peak == 2


async def test_abandoned_call_returns_at_once_but_keeps_its_slot_until_the_thread_ends():
    lane, held, follower = ThreadLane(1), Probe(), Probe()
    follower.gate.set()
    abandoned = asyncio.create_task(lane.run(held.work, abandon_on_cancel=True))
    await held.wait_entered(1)
    abandoned.cancel()
    with pytest.raises(asyncio.CancelledError):
        await abandoned
    queued = asyncio.create_task(lane.run(follower.work))
    await asyncio.sleep(0)
    assert follower.started == 0
    held.gate.set()
    assert await asyncio.wait_for(queued, 10) == "done"
    assert (held.peak, follower.peak) == (1, 1)


async def test_a_call_cancelled_while_waiting_for_a_slot_never_runs_and_holds_nothing():
    lane, held, skipped, later = ThreadLane(1), Probe(), Probe(), Probe()
    later.gate.set()
    running = asyncio.create_task(lane.run(held.work))
    await held.wait_entered(1)
    waiting = asyncio.create_task(lane.run(skipped.work))
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    held.gate.set()
    assert await asyncio.wait_for(running, 10) == "done"
    assert await asyncio.wait_for(lane.run(later.work), 10) == "done"
    assert skipped.started == 0


async def test_a_full_lane_refuses_the_next_call_without_running_it_and_the_rest_complete():
    lane, held, queued, refused = ThreadLane(1, max_waiters=1), Probe(), Probe(), Probe()
    queued.gate.set()
    running = asyncio.create_task(lane.run(held.work))
    await held.wait_entered(1)
    waiting = asyncio.create_task(lane.run(queued.work))
    await asyncio.sleep(0)
    with pytest.raises(SlotsBusyError):
        await lane.run(refused.work)
    held.gate.set()
    assert await asyncio.wait_for(asyncio.gather(running, waiting), 10) == ["done", "done"]
    assert refused.started == 0
    assert await asyncio.wait_for(lane.run(lambda: 7), 10) == 7


async def test_work_errors_reach_the_caller_and_free_the_slot():
    lane = ThreadLane(1)

    def fail() -> None:
        raise OSError("provider down")

    with pytest.raises(OSError, match="provider down"):
        await lane.run(fail)
    assert await asyncio.wait_for(lane.run(lambda: 7), 10) == 7


async def test_every_s3_operation_runs_on_the_lane_and_none_on_shared_threads(
    server: S3Server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    backend = backend_for(server)
    source = tmp_path / "source.bin"
    source.write_bytes(b"from a file")
    with forbid_shared_threads(monkeypatch):
        await backend.write_bytes("dir/a.txt", b"alpha", "text/plain")
        assert (await backend.create_bytes_if_absent("dir/b.txt", b"beta")).ok
        assert (await backend.create_file_if_absent("dir/c.bin", source)).ok
        assert await backend.exists("dir/a.txt")
        assert await backend.is_file("dir/b.txt")
        assert await backend.is_dir("dir")
        assert (await backend.get_version("dir/a.txt")).exists
        assert (await backend.stat("dir/b.txt")).size == 4
        assert await backend.read_bytes("dir/a.txt") == b"alpha"
        assert await backend.read_bytes_bounded("dir/a.txt", 5) == b"alpha"
        assert (await backend.read_snapshot_bounded("dir/b.txt", 10)).data == b"beta"
        assert [entry.name for entry in await backend.list_dir("dir")] == ["a.txt", "b.txt", "c.bin"]
        assert len((await backend.list_dir_page("dir", limit=2)).entries) == 2
        assert [entry.name async for entry in backend.walk("dir")] == ["a.txt", "b.txt", "c.bin"]
        assert [entry.name async for entry in backend.list_files_flat("dir")] == ["a.txt", "b.txt", "c.bin"]
        assert await backend.presign_download_url("dir/a.txt", "a.txt") is not None
        stream = await backend.open_read_stream("dir/b.txt", await backend.get_version("dir/b.txt"))
        assert await stream.read(10) == b"beta"
        assert await stream.read(10) == b""
        await stream.aclose()
        copied = io.BytesIO()
        _ = await backend.download_to(
            "dir/b.txt", copied, expected=await backend.get_version("dir/b.txt"), max_bytes=10
        )
        assert copied.getvalue() == b"beta"
        materialized = await backend.materialize("dir/c.bin")
        try:
            assert materialized.path.read_bytes() == b"from a file"
        finally:
            materialized.close()
        await backend.delete("dir/a.txt")
        await backend.delete_tree("dir")
    assert server.state.objects == {}


MIB = 1024 * 1024
STREAMED = bytes(range(256)) * (2 * MIB // 256)
KEY = "dir/big.bin"


class SpyBody:
    """A provider body that notes when it is closed, and whether a read was still running at that moment."""

    def __init__(self, body: StreamingBody) -> None:
        self._body = body
        self.closed = Event()
        self.closed_mid_read = False
        self.entered = Semaphore(0)
        self._reading = False

    def read(self, amt: int | None = None) -> bytes:
        self._reading = True
        self.entered.release()
        try:
            chunk = self._body.read(amt)
            assert isinstance(chunk, bytes)
            return chunk
        finally:
            self._reading = False

    def close(self) -> None:
        self.closed_mid_read = self.closed_mid_read or self._reading
        self._body.close()
        self.closed.set()


class SpyClient:
    """Stands in for the read client and wraps the body of every GET it makes."""

    def __init__(self, client: S3Client) -> None:
        self._client = client
        self.bodies: list[SpyBody] = []
        self.opened = Event()

    def get_object(self, **request: Unpack[S3GetArguments]) -> Mapping[str, object]:
        response = self._client.get_object(**request)
        provider_body = response["Body"]
        assert isinstance(provider_body, StreamingBody)
        body = SpyBody(provider_body)
        self.bodies.append(body)
        self.opened.set()
        return {**response, "Body": body}


def spied_backend(server: S3Server, monkeypatch: pytest.MonkeyPatch) -> tuple[S3StorageBackend, SpyClient]:
    """A lane of one thread over the 2 MiB object stored under `KEY`, reading through a spying client."""
    server.state.objects[KEY] = STREAMED
    backend = backend_for(server, lane_size=1)
    spy = SpyClient(backend._read_client_or_raise())
    monkeypatch.setattr(backend, "_read_client_or_raise", lambda: spy)
    return backend, spy


async def open_stream(
    server: S3Server, monkeypatch: pytest.MonkeyPatch
) -> tuple[S3StorageBackend, StorageReadStream, SpyClient]:
    backend, spy = spied_backend(server, monkeypatch)
    return backend, await backend.open_read_stream(KEY, await backend.get_version(KEY)), spy


async def test_a_slow_receiver_holds_no_lane_slot_between_chunks(server: S3Server, monkeypatch: pytest.MonkeyPatch):
    backend, stream, _ = await open_stream(server, monkeypatch)

    assert await stream.read(MIB) == STREAMED[:MIB]
    assert await asyncio.wait_for(backend.lane.run(lambda: 7), 10) == 7  # the receiver is slow: nothing is read ahead
    assert await stream.read(MIB) == STREAMED[MIB:]
    assert await stream.read(MIB) == b""
    await stream.aclose()
    assert server.state.count("GET", KEY) == 1
    assert server.state.ranges(KEY) == []


async def test_a_disconnect_between_chunks_closes_the_provider_body_and_frees_the_slot(
    server: S3Server, monkeypatch: pytest.MonkeyPatch
):
    backend, stream, spy = await open_stream(server, monkeypatch)
    _ = await stream.read(MIB)

    await stream.aclose()
    await stream.aclose()

    assert spy.bodies[0].closed.is_set()
    assert await asyncio.wait_for(backend.lane.run(lambda: 7), 10) == 7


async def test_a_disconnect_during_a_read_leaves_the_close_to_the_worker_still_reading(
    server: S3Server, monkeypatch: pytest.MonkeyPatch
):
    gate = server.state.read_gates[KEY] = Gate(after_bytes=MIB)
    backend, stream, spy = await open_stream(server, monkeypatch)
    body = spy.bodies[0]
    assert await stream.read(MIB) == STREAMED[:MIB]
    pending = asyncio.create_task(stream.read(MIB))
    await asyncio.to_thread(body.entered.acquire, True, 10)
    await asyncio.to_thread(body.entered.acquire, True, 10)

    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    await stream.aclose()
    follower = asyncio.create_task(backend.lane.run(lambda: 7))
    await asyncio.sleep(0)

    assert not body.closed.is_set(), "the body is never closed under a worker that is reading it"
    assert not follower.done(), "the abandoned read still holds the only slot"
    gate.release.set()
    assert await asyncio.wait_for(follower, 10) == 7
    assert body.closed.is_set()
    assert not body.closed_mid_read


class FullDisk(io.BytesIO):
    """A destination that is out of room."""

    @override
    def write(self, buffer, /) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")


async def test_a_download_cancelled_during_a_gated_get_leaves_a_closed_body_a_quiet_destination_and_a_free_slot(
    server: S3Server, monkeypatch: pytest.MonkeyPatch
):
    gate = server.state.read_gates[KEY] = Gate(after_bytes=MIB)
    backend, spy = spied_backend(server, monkeypatch)
    destination = io.BytesIO()
    download = asyncio.create_task(
        backend.download_to(KEY, destination, expected=await backend.get_version(KEY), max_bytes=4 * MIB)
    )
    await asyncio.to_thread(spy.opened.wait, 10)
    body = spy.bodies[0]
    await asyncio.to_thread(body.entered.acquire, True, 10)
    await asyncio.to_thread(body.entered.acquire, True, 10)

    download.cancel()
    await asyncio.sleep(0)
    assert not download.done(), "the destination is not handed back while a worker may still write to it"
    gate.release.set()
    with pytest.raises(asyncio.CancelledError):
        await download

    written = len(destination.getvalue())
    assert (body.closed.is_set(), body.closed_mid_read) == (True, False)
    assert await asyncio.wait_for(backend.lane.run(lambda: 7), 10) == 7
    assert len(destination.getvalue()) == written
    assert written < len(STREAMED)


async def test_a_download_to_a_full_destination_fails_with_the_body_closed_and_the_slot_free(
    server: S3Server, monkeypatch: pytest.MonkeyPatch
):
    backend, spy = spied_backend(server, monkeypatch)

    with pytest.raises(OSError, match="No space left") as full:
        _ = await backend.download_to(KEY, FullDisk(), expected=await backend.get_version(KEY), max_bytes=4 * MIB)

    assert full.value.errno == errno.ENOSPC
    assert spy.bodies[0].closed.is_set()
    assert await asyncio.wait_for(backend.lane.run(lambda: 7), 10) == 7
    assert server.state.count("GET", KEY) == 1
