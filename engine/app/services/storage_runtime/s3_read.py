"""Blocking S3 response ownership, including cancellation of the awaiter."""

import asyncio
import hashlib
import re
from collections.abc import Callable, Mapping
from contextlib import closing
from functools import partial
from threading import Event, Lock
from typing import BinaryIO, Protocol, TypeIs, override

import anyio
from botocore.exceptions import ClientError, IncompleteReadError, ResponseStreamingError

from app.core.json_types import json_as_int
from app.core.thread_lanes import ThreadLane
from app.services.storage_runtime.base import (
    DOWNLOAD_CHUNK_BYTES,
    DownloadedObject,
    MaterializedFile,
    StorageReadChangedError,
    StorageReadLimitExceededError,
    StorageReadStream,
    StorageSnapshot,
    StorageVersion,
    content_hash_bytes,
)
from app.services.storage_runtime.bounded import read_bounded
from app.services.storage_runtime.object_failures import refused_object
from app.services.storage_runtime.owned_copy import materialize_copy
from app.services.storage_runtime.s3_connection import response_publication_id, response_version_id
from app.services.storage_runtime.s3_types import client_error_response


class _ResponseBody(Protocol):
    def read(self, amt: int | None = None) -> bytes: ...

    def close(self) -> None: ...


def _is_response_body(value: object) -> TypeIs[_ResponseBody]:
    return callable(getattr(value, "read", None)) and callable(getattr(value, "close", None))


def _get_response(get_object: Callable[[], Mapping[str, object]]) -> Mapping[str, object]:
    try:
        return get_object()
    except ClientError as exc:
        if client_error_response(exc).get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            raise FileNotFoundError from exc
        refused = refused_object(exc)
        if refused is not None:
            raise refused from exc
        raise


def _response_body(response: Mapping[str, object]) -> _ResponseBody:
    body = response["Body"]
    if not _is_response_body(body):
        raise TypeError("S3 get_object response is missing a readable, closable Body")
    return body


def _open_body(get_object: Callable[[], Mapping[str, object]], range_offset: int | None = None) -> _ResponseBody:
    response = _get_response(get_object)
    body = _response_body(response)
    if range_offset is not None:
        content_range = str(response.get("ContentRange", ""))
        parsed = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", content_range)
        if parsed is None or int(parsed[1]) != range_offset:
            body.close()
            raise OSError("S3 provider did not honor the requested byte range")
    return body


def read_object(
    get_object: Callable[[], Mapping[str, object]], max_bytes: int | None, range_offset: int | None = None
) -> bytes:
    """Own GET, read and close in one worker, even after the awaiter abandons it.

    Cancellation cannot interrupt a blocking SDK call. The worker completes the
    bounded read (subject to the client's read timeout) and always closes its body.
    """
    try:
        body = _open_body(get_object, range_offset)
    except ClientError as exc:
        if range_offset is not None and client_error_response(exc).get("Error", {}).get("Code") in {
            "416",
            "InvalidRange",
            "RequestedRangeNotSatisfiable",
        }:
            return b""
        raise
    with closing(body):
        if max_bytes is None:
            return body.read()
        return (
            read_bounded(body, max_bytes, range_read=True)
            if range_offset is not None
            else read_bounded(body, max_bytes)
        )


def _response_version(response: Mapping[str, object], key: str, size: int) -> StorageVersion:
    """The identity a GET response states for `key`, with the `size` actually read."""
    etag = str(response.get("ETag") or "").strip('"')
    return StorageVersion(
        key=key,
        exists=True,
        is_dir=False,
        size=size,
        modified_at=str(response.get("LastModified") or ""),
        etag=etag,
        version_id=response_version_id(response),
        publication_id=response_publication_id(response),
        content_hash=etag,
    )


def read_object_snapshot(get_object: Callable[[], Mapping[str, object]], key: str, max_bytes: int) -> StorageSnapshot:
    """Own one GET, bounded content, identity and close even when abandoned; a body that ends early is a change."""
    response = _get_response(get_object)
    with closing(_response_body(response)) as body:
        declared_size = json_as_int(response.get("ContentLength"))
        if declared_size > max_bytes:
            raise StorageReadLimitExceededError(max_bytes, declared_size)
        try:
            data = read_bounded(body, max_bytes)
        except IncompleteReadError, ResponseStreamingError:
            raise StorageReadChangedError(key) from None
        if len(data) < declared_size:
            raise StorageReadChangedError(key)
        return StorageSnapshot(
            data=data, version=_response_version(response, key, len(data)), sha256=content_hash_bytes(data)
        )


async def materialize_object(
    lane: ThreadLane, get_object: Callable[[], Mapping[str, object]], suffix: str
) -> MaterializedFile:
    """Stream the object into a temp file made by a `lane` worker; the returned handle owns it."""
    return await materialize_copy(
        lambda: closing(_open_body(get_object)), suffix, partial(lane.run, abandon_on_cancel=True)
    )


class PinnedBody:
    """A GET body that delivers exactly the length its response declared: never more, and an early end is a change."""

    def __init__(self, key: str, body: _ResponseBody, version: StorageVersion) -> None:
        self.version: StorageVersion = version
        self._key: str = key
        self._body: _ResponseBody = body
        self._length: int = version.size
        self._remaining: int = version.size

    def read(self, amt: int) -> bytes:
        """At most `amt` bytes; `b""` only after the declared length was delivered.

        Reading up to the last declared byte asks for one more, so a body that runs over its length is seen, not served.
        """
        wanted = amt if amt < self._remaining else self._remaining + 1
        try:
            chunk = self._body.read(wanted)
        except IncompleteReadError, ResponseStreamingError:
            raise StorageReadChangedError(self._key) from None
        if len(chunk) > self._remaining:
            raise StorageReadLimitExceededError(self._length, self._length + len(chunk) - self._remaining)
        if not chunk and self._remaining:
            raise StorageReadChangedError(self._key)
        self._remaining -= len(chunk)
        return chunk

    def close(self) -> None:
        self._body.close()


def open_pinned(
    get_object: Callable[[], Mapping[str, object]], key: str, expected: StorageVersion, max_bytes: int | None = None
) -> PinnedBody:
    """Send one GET that names `expected` and hand back its body once the response proves to be that object.

    A provider that refuses the precondition (412), answers with another ETag or announces another size than
    `expected`, or a size over `max_bytes`, is refused before a byte is read, and the body is closed on every refusal.
    A missing key is `FileNotFoundError` and an archived object a `StorageObjectRefusedError`, as for every GET.
    """
    try:
        response = _get_response(get_object)
    except ClientError as exc:
        if client_error_response(exc).get("ResponseMetadata", {}).get("HTTPStatusCode") == 412:
            raise StorageReadChangedError(key) from exc
        raise
    body = _response_body(response)
    try:
        stated = _response_version(response, key, json_as_int(response.get("ContentLength")))
        if stated.etag != expected.etag or stated.size != expected.size:
            raise StorageReadChangedError(key)
        if max_bytes is not None and stated.size > max_bytes:
            raise StorageReadLimitExceededError(max_bytes, stated.size)
    except BaseException:
        body.close()
        raise
    return PinnedBody(key, body, stated)


class DownloadStoppedError(Exception):
    """A pinned copy was told to stop between two chunks, by a caller that no longer wants the object."""


def copy_pinned(
    get_object: Callable[[], Mapping[str, object]],
    key: str,
    destination: BinaryIO,
    expected: StorageVersion,
    max_bytes: int,
    stop: Event,
) -> DownloadedObject:
    """Own one pinned GET, its copy into `destination` with a SHA-256 of the bytes, and the close, on one worker.

    `destination` is written by this worker only, one chunk at a time. `stop` is checked before the request and after
    every chunk is read, so a caller that gave up gets `DownloadStoppedError` within a chunk; the body is closed on
    every exit. The identity returned is the one the GET stated.
    """
    if stop.is_set():
        raise DownloadStoppedError
    with closing(open_pinned(get_object, key, expected, max_bytes)) as body:
        digest = hashlib.sha256()
        while chunk := body.read(DOWNLOAD_CHUNK_BYTES):
            if stop.is_set():
                raise DownloadStoppedError
            digest.update(chunk)
            _ = destination.write(chunk)
        return DownloadedObject(body.version, digest.hexdigest())


async def download_pinned(
    lane: ThreadLane,
    get_object: Callable[[], Mapping[str, object]],
    key: str,
    destination: BinaryIO,
    expected: StorageVersion,
    max_bytes: int,
) -> DownloadedObject:
    """Run `copy_pinned` as one lane call; return or raise only once no worker can still write to `destination`.

    A cancelled caller tells the worker to stop and waits for it (shielded), so the caller can close `destination`
    or remove what holds it as soon as this raises.
    """
    stop = Event()
    call = asyncio.ensure_future(
        lane.run(partial(copy_pinned, get_object, key, destination, expected, max_bytes, stop))
    )
    try:
        return await asyncio.shield(call)
    except asyncio.CancelledError:
        stop.set()
        _ = call.cancel()
        with anyio.CancelScope(shield=True):
            _ = await asyncio.wait((call,))
        if not call.cancelled():
            _ = call.exception()
        raise


class _LaneReadStream(StorageReadStream):
    """One pinned GET read a chunk per lane call, so the consumer's pace is the only pace.

    Between calls no lane slot is held and nothing is read ahead. The body is closed only while no worker is inside it:
    a close asked for during a call is left to that worker, which closes the body as it returns.
    """

    def __init__(self, lane: ThreadLane, key: str) -> None:
        self._lane: ThreadLane = lane
        self._key: str = key
        self._guard: Lock = Lock()
        self._body: PinnedBody | None = None
        self._working: bool = False
        self._closing: bool = False

    def open(self, get_object: Callable[[], Mapping[str, object]], expected: StorageVersion) -> None:
        with self._guard:
            if self._closing:
                return
            self._working = True
        try:
            body = open_pinned(get_object, self._key, expected)
            with self._guard:
                self._body = body
        finally:
            self._rest()

    @override
    async def read(self, size: int) -> bytes:
        return await self._lane.run(partial(self._read, size), abandon_on_cancel=True)

    def _read(self, size: int) -> bytes:
        with self._guard:
            body = None if self._closing else self._body
            if body is None:
                return b""
            self._working = True
        try:
            return body.read(size)
        finally:
            self._rest()

    def _rest(self) -> None:
        """A worker leaves the body; it closes it when a close was asked for meanwhile."""
        with self._guard:
            self._working = False
            abandoned = self._body if self._closing else None
        if abandoned is not None:
            abandoned.close()

    @override
    async def aclose(self) -> None:
        with self._guard:
            self._closing = True
            idle = None if self._working else self._body
        if idle is not None:
            idle.close()


async def open_pinned_stream(
    lane: ThreadLane, get_object: Callable[[], Mapping[str, object]], key: str, expected: StorageVersion
) -> StorageReadStream:
    """Open the GET on a `lane` worker and return the stream that reads it a chunk per lane call."""
    stream = _LaneReadStream(lane, key)
    try:
        await lane.run(partial(stream.open, get_object, expected), abandon_on_cancel=True)
    except BaseException:
        await stream.aclose()
        raise
    return stream
