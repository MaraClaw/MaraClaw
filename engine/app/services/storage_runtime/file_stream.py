"""Serve an open local file, or a stored object relayed from one version-pinned read, as an HTTP response."""

import os
import re
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from datetime import UTC
from email.utils import formatdate, parsedate_to_datetime
from typing import BinaryIO, override

import anyio
from starlette.background import BackgroundTask
from starlette.datastructures import Headers
from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from app.core.logging import logger
from app.services.storage_runtime.base import StorageBackend, StorageReadChangedError, StorageReadStream, StorageVersion

_CHUNK_BYTES = 1024 * 1024
# One `bytes=` range of `a-b`, `a-` or `-n`. Eighteen digits per bound keep `int` far from any limit; a longer number is
# treated as malformed, and a malformed range is ignored.
_BYTE_RANGE = re.compile(r"bytes=([0-9]{0,18})-([0-9]{0,18})")
# The files are behind a login: a shared cache must not keep them, and a browser must revalidate before reusing one.
_CACHE_CONTROL = "private, no-cache"


def stream_chunks(stream: BinaryIO, size: int) -> Iterator[bytes]:
    """Read at most `size` bytes, so a file that grew after its length was announced cannot overrun it."""
    with stream:
        remaining = size
        while remaining > 0 and (chunk := stream.read(min(_CHUNK_BYTES, remaining))):
            remaining -= len(chunk)
            yield chunk


def file_etag(info: os.stat_result) -> str:
    """The ETag of a file, from its modification time and size alone, so nothing is hashed."""
    return f'"{info.st_mtime_ns:x}-{info.st_size:x}"'


def etag_matches(if_none_match: str, etag: str) -> bool:
    """Whether an `If-None-Match` value names `etag` (weak comparison), in a list or with `*`."""
    listed = {tag.strip().removeprefix("W/") for tag in if_none_match.split(",")}
    return "*" in listed or etag.removeprefix("W/") in listed


def file_response(
    request_headers: Headers,
    stream: BinaryIO,
    info: os.stat_result,
    *,
    media_type: str,
    headers: Mapping[str, str],
) -> Response:
    """Answer a GET for the open file `stream` (`info` is its `fstat`) with validators, one byte range or a 304.

    The ETag is derived from the modification time and size alone, so nothing is hashed. `If-None-Match` (weak
    comparison) decides a 304, and only without it `If-Modified-Since` does. A single `bytes=` range gets a 206, or a
    416 when nothing in the file can satisfy it; any other `Range` is ignored, and so is one whose `If-Range` is not
    the exact ETag or a strong Last-Modified value. `headers` go on the 200 and 206 only. The stream is closed here for a 304 or
    416; otherwise the body closes it, and a background task does when the body never starts.
    """
    etag = file_etag(info)
    modified = formatdate(info.st_mtime, usegmt=True)
    validators = {"Accept-Ranges": "bytes", "ETag": etag, "Last-Modified": modified, "Cache-Control": _CACHE_CONTROL}
    if _is_not_modified(request_headers, etag, info.st_mtime):
        stream.close()
        return Response(status_code=304, headers=validators)
    size = info.st_size
    # RFC 9110 8.8.2.2: two writes within one second share a Last-Modified, so the date is a strong validator only
    # once the file is a second old. A weak date must not resume a range, or the client splices two versions together.
    strong_modified = modified if info.st_mtime + 1 <= time.time() else None
    selected = _requested_range(request_headers, etag, strong_modified, size)
    if selected is not None and not selected:
        stream.close()
        return Response(status_code=416, headers={**validators, "Content-Range": f"bytes */{size}"})
    response_headers = {**headers, **validators}
    if selected is None:
        status, length = 200, size
    else:
        status, length = 206, len(selected)
        response_headers["Content-Range"] = f"bytes {selected.start}-{selected.stop - 1}/{size}"
        _ = stream.seek(selected.start)
    response_headers["Content-Length"] = str(length)
    return StreamingResponse(
        stream_chunks(stream, length),
        status_code=status,
        media_type=media_type,
        headers=response_headers,
        background=BackgroundTask(stream.close),
    )


async def storage_response(
    storage: StorageBackend, key: str, version: StorageVersion, *, media_type: str, headers: Mapping[str, str]
) -> Response:
    """Answer a GET with the whole object `version` describes, announcing its size and relaying one read of it.

    The read is opened and checked against `version` before the response exists, so an object that is gone or was
    replaced raises `FileNotFoundError` or `StorageReadChangedError` here, for the caller to answer with its own
    status, instead of becoming a truncated 200. The response owns the stream and closes it however the transfer ends.
    """
    stream = await storage.open_read_stream(key, version)
    return _StoredObjectResponse(
        stream, key, version.size, media_type=media_type, headers={**headers, "Content-Length": str(version.size)}
    )


class _StoredObjectResponse(StreamingResponse):
    """A streaming response that owns its read stream and closes it when the transfer ends, however it ends."""

    def __init__(
        self, stream: StorageReadStream, key: str, size: int, *, media_type: str, headers: Mapping[str, str]
    ) -> None:
        super().__init__(_stored_chunks(stream, key, size), media_type=media_type, headers=headers)
        self._stream: StorageReadStream = stream

    @override
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._stream.aclose()


async def _stored_chunks(stream: StorageReadStream, key: str, size: int) -> AsyncIterator[bytes]:
    """Pull a chunk of at most `_CHUNK_BYTES` each time the client has taken the last one.

    A replaced object or a body that ends early raises before the next chunk goes out, so the transfer ends short of
    its `Content-Length` and bytes of two versions never reach the client.
    """
    sent = 0
    try:
        while chunk := await stream.read(_CHUNK_BYTES):
            sent += len(chunk)
            yield chunk
    except StorageReadChangedError:
        owner = key.partition("/")[0]
        logger.warning("Download of a file of {} stopped at byte {} of {}: the file changed", owner, sent, size)
        raise


def _is_not_modified(request_headers: Headers, etag: str, mtime: float) -> bool:
    if (tags := request_headers.get("if-none-match")) is not None:
        return etag_matches(tags, etag)
    if (since := request_headers.get("if-modified-since")) is None:
        return False
    try:
        date = parsedate_to_datetime(since)
    except TypeError, ValueError:
        return False
    if date.tzinfo is None:
        date = date.replace(tzinfo=UTC)
    return date.timestamp() >= int(mtime)


def _requested_range(request_headers: Headers, etag: str, modified: str | None, size: int) -> range | None:
    """The bytes asked for, empty when the file has none of them, or None when the whole file is to be sent."""
    requested = _BYTE_RANGE.fullmatch(request_headers.get("range", ""))
    if requested is None or request_headers.get("if-range", etag) not in {etag, modified}:
        return None
    first, last = requested.groups()
    if not first and not last:
        return None
    if not first:
        return range(size - min(int(last), size), size)
    if last and int(first) > int(last):
        return None
    return range(int(first), min(int(last) + 1, size) if last else size)
