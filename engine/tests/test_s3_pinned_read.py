"""`open_pinned`: one GET pinned to an ETag, refused before a byte is used, and read to exactly its declared length."""

import errno
import hashlib
from collections.abc import Mapping
from io import BytesIO
from threading import Event
from typing import override

import pytest
from botocore.exceptions import ClientError, IncompleteReadError

from app.services.storage_runtime.base import StorageReadChangedError, StorageReadLimitExceededError, StorageVersion
from app.services.storage_runtime.object_failures import StorageObjectRefusedError
from app.services.storage_runtime.s3_read import DownloadStoppedError, PinnedBody, copy_pinned, open_pinned

DATA = b"0123456789"
EXPECTED = StorageVersion(key="k", exists=True, is_dir=False, size=len(DATA), etag="e1")


class Body(BytesIO):
    """A provider body that can end early, the way a dropped connection does."""

    def __init__(self, data: bytes, *, incomplete: bool = False) -> None:
        super().__init__(data)
        self.incomplete: bool = incomplete
        self.reads: int = 0

    @override
    def read(self, size: int | None = -1, /) -> bytes:
        self.reads += 1
        chunk = super().read(size)
        if self.incomplete and not chunk:
            raise IncompleteReadError(actual_bytes=len(DATA) - 1, expected_bytes=len(DATA))
        return chunk


def answer(body: Body, *, etag: str = "e1", length: int = len(DATA)) -> Mapping[str, object]:
    return {"Body": body, "ETag": f'"{etag}"', "ContentLength": length}


def provider_refusal(status: int, code: str) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": ""}, "ResponseMetadata": {"HTTPStatusCode": status}}, "GetObject"
    )


def open_answer(response: Mapping[str, object], max_bytes: int | None = None) -> PinnedBody:
    return open_pinned(lambda: response, "k", EXPECTED, max_bytes)


def drain(body: PinnedBody, step: int = 4) -> bytes:
    received = bytearray()
    while chunk := body.read(step):
        received += chunk
    return bytes(received)


def test_a_body_with_the_expected_identity_reads_to_exactly_its_length_and_then_ends():
    body = Body(DATA)
    pinned = open_answer(answer(body))

    assert drain(pinned) == DATA
    assert pinned.read(4) == b""
    assert (pinned.version.etag, pinned.version.size) == ("e1", len(DATA))
    pinned.close()
    assert body.closed


@pytest.mark.parametrize(
    ("etag", "length"), [("e2", len(DATA)), ("e1", len(DATA) + 1)], ids=["other-etag", "other-length"]
)
def test_a_response_that_is_not_the_expected_object_is_refused_with_its_body_closed(etag: str, length: int):
    body = Body(DATA)

    with pytest.raises(StorageReadChangedError):
        _ = open_answer(answer(body, etag=etag, length=length))

    assert body.closed


def test_a_declared_length_over_the_cap_is_refused_before_any_read_and_the_body_closed():
    body = Body(DATA)

    with pytest.raises(StorageReadLimitExceededError):
        _ = open_answer(answer(body), max_bytes=len(DATA) - 1)

    assert body.closed
    assert body.reads == 0


@pytest.mark.parametrize(
    ("status", "code", "failure"),
    [
        (412, "PreconditionFailed", StorageReadChangedError),
        (404, "NoSuchKey", FileNotFoundError),
        (403, "InvalidObjectState", StorageObjectRefusedError),
    ],
)
def test_a_provider_refusal_keeps_its_meaning(status: int, code: str, failure: type[Exception]):
    def refuse() -> Mapping[str, object]:
        raise provider_refusal(status, code)

    with pytest.raises(failure):
        _ = open_pinned(refuse, "k", EXPECTED)


@pytest.mark.parametrize("incomplete", [False, True], ids=["eof", "incomplete-read"])
def test_a_body_that_ends_before_its_declared_length_is_a_changed_object(incomplete: bool):
    pinned = open_answer(answer(Body(DATA[:6], incomplete=incomplete)))

    with pytest.raises(StorageReadChangedError):
        _ = drain(pinned)


def test_a_body_that_runs_past_its_declared_length_is_over_the_cap():
    pinned = open_answer(answer(Body(DATA + b"!"), length=len(DATA)))

    with pytest.raises(StorageReadLimitExceededError):
        _ = drain(pinned)


class Destination(BytesIO):
    """A file that runs out of room after `room` bytes, and can note when its first write happened."""

    def __init__(self, room: int | None = None, on_first_write: Event | None = None) -> None:
        super().__init__()
        self.room: int | None = room
        self.on_first_write: Event | None = on_first_write

    @override
    def write(self, buffer, /) -> int:
        if self.on_first_write is not None:
            self.on_first_write.set()
        size = memoryview(buffer).nbytes
        if self.room is not None and size > self.room:
            raise OSError(errno.ENOSPC, "No space left on device")
        if self.room is not None:
            self.room -= size
        return super().write(buffer)


def copy(body: Body, destination: Destination, stop: Event | None = None, *, length: int | None = None):
    return copy_pinned(
        lambda: answer(body, length=len(DATA) if length is None else length),
        "k",
        destination,
        EXPECTED if length is None else StorageVersion("k", True, False, size=length, etag="e1"),
        1 << 30,
        Event() if stop is None else stop,
    )


def test_a_pinned_copy_writes_every_byte_once_hashes_it_and_closes_the_body():
    body, destination = Body(DATA), Destination()

    downloaded = copy(body, destination)

    assert destination.getvalue() == DATA
    assert downloaded.sha256 == hashlib.sha256(DATA).hexdigest()
    assert (downloaded.version.etag, downloaded.version.size) == ("e1", len(DATA))
    assert body.closed


def test_a_pinned_copy_to_a_full_destination_fails_with_the_body_closed():
    body, destination = Body(DATA), Destination(room=len(DATA) - 1)

    with pytest.raises(OSError, match="No space left") as full:
        _ = copy(body, destination)

    assert (full.value.errno, body.closed) == (errno.ENOSPC, True)


def test_a_pinned_copy_asked_to_stop_writes_no_further_chunk_and_closes_the_body():
    chunks = 2 * (1 << 20) + 1
    body, stop = Body(bytes(chunks)), Event()
    destination = Destination(on_first_write=stop)

    with pytest.raises(DownloadStoppedError):
        _ = copy(body, destination, stop, length=chunks)

    assert (destination.tell(), body.closed) == (1 << 20, True)


def test_a_pinned_copy_asked_to_stop_before_it_starts_sends_no_request():
    stop, requests = Event(), []
    stop.set()

    def get() -> Mapping[str, object]:
        requests.append("GET")
        return answer(Body(DATA))

    with pytest.raises(DownloadStoppedError):
        _ = copy_pinned(get, "k", Destination(), EXPECTED, 1 << 30, stop)

    assert requests == []


@pytest.mark.parametrize("etag", ["e2"])
def test_a_pinned_copy_of_a_replaced_object_writes_nothing(etag: str):
    body, destination = Body(DATA), Destination()

    with pytest.raises(StorageReadChangedError):
        _ = copy_pinned(lambda: answer(body, etag=etag), "k", destination, EXPECTED, 1 << 30, Event())

    assert (destination.getvalue(), body.closed) == (b"", True)


def test_a_pinned_copy_of_a_body_that_ends_early_is_a_changed_object_with_the_body_closed():
    body = Body(DATA[:6], incomplete=True)

    with pytest.raises(StorageReadChangedError):
        _ = copy(body, Destination())

    assert body.closed
