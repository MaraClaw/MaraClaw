"""The default `open_read_stream`: ranged reads, each checked against the version the caller resolved."""

import hashlib
import io
from typing import override

import pytest

from app.services.storage_runtime.base import (
    StorageBackend,
    StorageReadChangedError,
    StorageReadLimitExceededError,
    StorageVersion,
)

KEY = "agent/report.bin"
DATA = b"0123456789ab"


class RangedStore(StorageBackend):
    """A store with no native stream: only ranged reads and a version lookup, with scripted replacements."""

    def __init__(self) -> None:
        self.data: bytes = DATA
        self.etag: str = "v1"
        self.present: bool = True
        self.reads: list[tuple[int, int | None]] = []
        # Read ordinal (1-based) -> (data, etag) the object holds from just before / just after that read.
        self.replaced_before: dict[int, tuple[bytes, str]] = {}
        self.replaced_after: dict[int, tuple[bytes, str]] = {}

    @override
    async def get_version(self, key: str) -> StorageVersion:
        return StorageVersion(key=key, exists=self.present, is_dir=False, size=len(self.data), etag=self.etag)

    @override
    async def read_bytes_bounded(self, key: str, max_bytes: int, *, offset: int | None = None) -> bytes:
        self.reads.append((max_bytes, offset))
        if replacement := self.replaced_before.get(len(self.reads)):
            self.data, self.etag = replacement
        start = offset or 0
        chunk = self.data[start : start + max_bytes]
        if replacement := self.replaced_after.get(len(self.reads)):
            self.data, self.etag = replacement
        return chunk


async def drain(store: RangedStore, step: int = 5) -> tuple[list[bytes], StorageReadChangedError | None]:
    """Every chunk the stream gave before it ended, and the failure that ended it early, if any."""
    stream = await store.open_read_stream(KEY, await store.get_version(KEY))
    received: list[bytes] = []
    try:
        while chunk := await stream.read(step):
            received.append(chunk)
    except StorageReadChangedError as failure:
        return received, failure
    finally:
        await stream.aclose()
    return received, None


async def test_each_read_is_one_ranged_chunk_at_its_offset_and_the_stream_ends_at_the_version_size():
    store = RangedStore()

    received, failure = await drain(store)

    assert (received, failure) == ([b"01234", b"56789", b"ab"], None)
    assert store.reads == [(5, 0), (5, 5), (2, 10)]


@pytest.mark.parametrize(
    ("when", "ordinal", "delivered"),
    [("before", 2, [b"01234"]), ("after", 1, []), ("after", 2, [b"01234"])],
)
async def test_a_replaced_object_ends_the_stream_instead_of_mixing_versions(
    when: str, ordinal: int, delivered: list[bytes]
):
    store = RangedStore()
    replacements = store.replaced_before if when == "before" else store.replaced_after
    replacements[ordinal] = (b"ABCDEFGHIJKL", "v2")

    received, failure = await drain(store)

    assert failure is not None
    assert received == delivered


async def test_a_short_read_under_the_same_version_ends_the_stream():
    store = RangedStore()
    store.replaced_before[2] = (b"0123456", "v1")

    received, failure = await drain(store)

    assert failure is not None
    assert received == [b"01234"]


async def test_an_object_replaced_since_it_was_resolved_is_refused_at_open_before_any_read():
    store = RangedStore()
    version = await store.get_version(KEY)
    store.etag = "v2"

    with pytest.raises(StorageReadChangedError):
        _ = await store.open_read_stream(KEY, version)

    assert store.reads == []


async def test_an_object_deleted_since_it_was_resolved_is_refused_at_open_before_any_read():
    store = RangedStore()
    version = await store.get_version(KEY)
    store.present = False

    with pytest.raises(FileNotFoundError):
        _ = await store.open_read_stream(KEY, version)

    assert store.reads == []


async def test_the_default_download_copies_the_object_hashes_it_and_names_the_version_it_read():
    store, destination = RangedStore(), io.BytesIO()
    version = await store.get_version(KEY)

    downloaded = await store.download_to(KEY, destination, expected=version, max_bytes=len(DATA))

    assert destination.getvalue() == DATA
    assert (downloaded.sha256, downloaded.version) == (hashlib.sha256(DATA).hexdigest(), version)


async def test_the_default_download_refuses_a_replaced_object_before_writing_a_byte():
    store, destination = RangedStore(), io.BytesIO()
    version = await store.get_version(KEY)
    store.etag = "v2"

    with pytest.raises(StorageReadChangedError):
        _ = await store.download_to(KEY, destination, expected=version, max_bytes=len(DATA))

    assert (destination.getvalue(), store.reads) == (b"", [])


async def test_the_default_download_refuses_an_object_over_the_cap_before_reading_a_byte():
    store, destination = RangedStore(), io.BytesIO()
    version = await store.get_version(KEY)

    with pytest.raises(StorageReadLimitExceededError):
        _ = await store.download_to(KEY, destination, expected=version, max_bytes=len(DATA) - 1)

    assert (destination.getvalue(), store.reads) == (b"", [])
