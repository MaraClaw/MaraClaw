import base64
import hashlib
import tracemalloc
from collections.abc import Callable, Iterable, Iterator
from functools import partial
from itertools import repeat
from typing import Literal

import anyio
import pytest
from pydantic import JsonValue, ValidationError

from app.services.channels import zalo_personal_media_transport as transport_module
from app.services.channels.media_spool import MediaSpool, media_spool
from app.services.channels.zalo_personal_media_transport import CHUNK_BYTES, MediaTransferError, MediaTransport
from app.services.channels.zalo_personal_protocol import MediaChunk, MediaEnd, MediaOffer, Message, child_frame

type Step = Callable[[str], MediaChunk | MediaEnd]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def offered(kind: Literal["image", "file"] = "file") -> Message:
    return Message(
        type="message",
        id="m",
        token="t",
        message_id="m",
        thread_id="2",
        sender_id="2",
        from_me=False,
        timestamp=1,
        text="",
        media=MediaOffer(source_id="a" * 64, kind=kind, filename="a.bin"),
    )


def chunk_frame(transfer: str, *, seq: int, data: bytes) -> MediaChunk:
    return MediaChunk(
        type="media_chunk",
        id=f"chunk-{seq}",
        token="t",
        transfer_id=transfer,
        seq=seq,
        data=base64.b64encode(data).decode(),
    )


def end_frame(transfer: str, *, size: int, sha256: str) -> MediaEnd:
    return MediaEnd(type="media_end", id="end", token="t", transfer_id=transfer, size=size, sha256=sha256)


def body_script(
    chunks: Iterable[bytes], *, size: int | None = None, sha256: str | None = None, end: bool = True
) -> Iterator[Step]:
    """The frames the bridge sends for ``chunks`` and an end marker, each built only when it is asked for."""
    digest, total = hashlib.sha256(), 0
    for seq, data in enumerate(chunks):
        digest.update(data)
        total += len(data)
        yield partial(chunk_frame, seq=seq, data=data)
    if end:
        yield partial(
            end_frame, size=total if size is None else size, sha256=digest.hexdigest() if sha256 is None else sha256
        )


class Bridge:
    """The Node side of one inbound transfer: after media_get and after every media_ack it sends the next scripted frame."""

    def __init__(self, script: Iterator[Step]) -> None:
        self.script = script
        self.written: list[dict[str, JsonValue]] = []
        self.acknowledged: list[tuple[int, int]] = []
        self.spool: MediaSpool | None = None
        self.transport = MediaTransport(self.write, "t")

    async def write(self, frame: dict[str, JsonValue]) -> None:
        self.written.append(frame)
        if frame["type"] == "media_ack":
            assert self.spool is not None
            assert isinstance(frame["seq"], int)
            self.acknowledged.append((frame["seq"], self.spool.size))
        if frame["type"] in ("media_get", "media_ack"):
            step = next(self.script, None)
            if step is not None:
                await self.transport.handle(step(str(frame["transfer_id"])))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fault", "code", "kept"),
    [
        ("sequence", "invalid", 0),
        ("digest", "digest_mismatch", 3),
        ("short", "digest_mismatch", 3),
        ("oversize", "too_large", 60),
    ],
)
async def test_download_integrity_failure_cancels_with_bounded_code_and_releases_transfer(
    fault, code, kept, monkeypatch
):
    scripts = {
        "sequence": iter([partial(chunk_frame, seq=1, data=b"abc")]),
        "digest": body_script([b"abc"], sha256=hashlib.sha256(b"wrong").hexdigest()),
        "short": body_script([b"abc"], size=10),
        "oversize": body_script([b"x" * 60, b"x" * 60]),
    }
    monkeypatch.setattr(transport_module, "FILE_BYTES", 100)
    bridge = Bridge(scripts[fault])
    with media_spool() as spool:
        bridge.spool = spool
        with pytest.raises(MediaTransferError, match=code):
            await bridge.transport.download(offered(), spool)
        assert spool.size == kept
    assert bridge.written[-1]["type"] == "media_error"
    assert bridge.written[-1]["code"] == code
    assert len([frame for frame in bridge.written if frame["type"] == "media_ack"]) == (1 if kept else 0)
    assert bridge.transport.transfers == {}
    bridge.transport.close()


@pytest.mark.anyio
async def test_each_chunk_is_acknowledged_only_once_it_is_in_the_spool():
    body = bytes(range(256)) * 600
    bridge = Bridge(body_script([body[start : start + CHUNK_BYTES] for start in range(0, len(body), CHUNK_BYTES)]))
    with media_spool() as spool:
        bridge.spool = spool
        await bridge.transport.download(offered(), spool)
        assert spool.source().body().read() == body
        assert spool.sha256 == hashlib.sha256(body).hexdigest()
    assert bridge.acknowledged == [(0, CHUNK_BYTES), (1, 2 * CHUNK_BYTES), (2, len(body))]
    assert bridge.transport.transfers == {}
    bridge.transport.close()


@pytest.mark.anyio
async def test_a_large_transfer_is_never_held_whole():
    size = 16 * 1024 * 1024
    block = bytes(range(256)) * (CHUNK_BYTES // 256)
    bridge = Bridge(body_script(repeat(block, size // CHUNK_BYTES)))
    with media_spool() as spool:
        bridge.spool = spool
        tracemalloc.start()
        try:
            await bridge.transport.download(offered(), spool)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert spool.size == size
    assert peak < size // 4, f"peak {peak} bytes while receiving {size}"
    bridge.transport.close()


@pytest.mark.anyio
async def test_a_stalled_transfer_expires_under_the_transfer_deadline(monkeypatch):
    monkeypatch.setattr(transport_module, "TRANSFER_SECONDS", 0.05)
    bridge = Bridge(body_script([b"abc"], end=False))
    with media_spool() as spool:
        bridge.spool = spool
        with pytest.raises(MediaTransferError, match="expired"):
            await bridge.transport.download(offered(), spool)
        assert spool.size == 3
    assert bridge.written[-1]["type"] == "media_error"
    assert bridge.written[-1]["code"] == "expired"
    assert bridge.transport.transfers == {}
    bridge.transport.close()


@pytest.mark.anyio
async def test_cancelled_media_wait_does_not_keep_a_live_transfer():
    started = anyio.Event()
    frames = []

    async def write(frame: dict[str, JsonValue]) -> None:
        frames.append(frame)
        started.set()

    transport = MediaTransport(write, "t")
    async with anyio.create_task_group() as tasks:

        async def wait_for_media():
            async with transport.open() as transfer:
                await transport.emit("media_get", transfer.id, message_id="m", source_id="a" * 64, limit=1)
                await transfer.next()

        tasks.start_soon(wait_for_media)
        await started.wait()
        tasks.cancel_scope.cancel()
    assert transport.transfers == {}
    assert frames[-1]["type"] == "media_error"
    assert frames[-1]["code"] == "expired"
    transport.close()


@pytest.mark.parametrize("data", ["AAAA=", "AA", "____", base64.b64encode(bytes(65537)).decode()])
def test_python_child_contract_refuses_noncanonical_or_oversized_chunks(data):
    with pytest.raises(ValidationError):
        child_frame.validate_python(
            {"id": "i", "token": "t", "type": "media_chunk", "transfer_id": "t", "seq": 0, "data": data}
        )
