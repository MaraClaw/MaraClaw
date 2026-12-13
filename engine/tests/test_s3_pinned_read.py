"""`open_pinned`: one GET pinned to an ETag, refused before a byte is used, and read to exactly its declared length."""

from collections.abc import Mapping
from io import BytesIO
from typing import override

import pytest
from botocore.exceptions import ClientError, IncompleteReadError

from app.services.storage_runtime.base import StorageReadChangedError, StorageReadLimitExceededError, StorageVersion
from app.services.storage_runtime.object_failures import StorageObjectRefusedError
from app.services.storage_runtime.s3_read import PinnedBody, open_pinned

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
