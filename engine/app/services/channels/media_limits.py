"""Size limits and streamed downloads for inbound channel attachments.

Web chat caps an upload at ``IMAGE_UPLOAD_MAX_BYTES`` for images and ``MAX_INPUT_BYTES`` for everything else, picked by
filename extension (``app/api/upload.py``). Channel media follows the same decision, but is streamed: decoded bytes are
counted as they arrive and the read stops on the first decoded chunk past the limit. Decoding itself is bounded before
allocation. ``Content-Length`` is only an early reject, never an admission ticket.

A webhook that answers only after fetching and storing its files also carries a wall-clock deadline on the same budget
(``MediaBudget.for_acknowledgement``). Once it passes, no further file is fetched or stored: a fetch in progress is
abandoned, and a store is not started. A store that has already started runs to completion and is attached, because
storage cannot interrupt a write a worker thread has begun and abandoning it would leave a file in the workspace that no
message refers to. The overrun is at most that one store, limited by the storage client's timeouts. The event is accepted
with a note for each file left out.

A file body a webhook stores is read into an owned disk spool (``spool_capped`` into ``media_spool``) and published from it,
so it is never held in memory whole. ``read_capped`` is the bytes adapter over the same read, for small metadata responses
and for the providers that still store bytes. The agent image tools (``agent_tool_exec/image_downloads.py``) read generated
images and the replies of image providers with it too.
"""

from __future__ import annotations

import time
import zlib
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Never, TypeIs, override

import anyio
import httpx

from app.config import get_settings
from app.core.json_types import http_header
from app.services.channels.media_spool import ChunkSink, media_spool
from app.services.channels.outbound_errors import raise_for_status_without_url
from app.services.document_parser import IMAGE_EXTENSIONS, IMAGE_UPLOAD_MAX_BYTES, MAX_INPUT_BYTES

# One event may carry many files. Charge successful and aborted reads against the largest web upload allowance.
# The final read may exceed the allowance by one decoded chunk; exhausted events make no further media requests.
EVENT_MAX_BYTES: Final = MAX_INPUT_BYTES
READ_CHUNK_BYTES: Final = 64 * 1024
_MIB: Final = 1024 * 1024


@dataclass(slots=True)
class MediaTooLargeError(Exception):
    """A download passed its limit. Deterministic for a given file, so callers skip it instead of retrying.

    ``read`` is the decoded bytes pulled off the wire before the read was abandoned; callers charge it to the event.
    """

    limit: int
    read: int = 0

    @override
    def __str__(self) -> str:
        return f"Attachment is larger than {_size(self.limit)}"


class MediaDeadlineError(Exception):
    """The event's window closed before this file was fetched or before its store could start.

    The file is fine, so callers leave it out with a note.
    """


def file_limit(filename: str) -> int:
    """Web chat's per-file decision: image extensions get the image cap, everything else the file cap."""
    extension = Path(filename.lstrip(".")).suffix.lower()
    return IMAGE_UPLOAD_MAX_BYTES if extension in IMAGE_EXTENSIONS else MAX_INPUT_BYTES


@dataclass(slots=True)
class MediaBudget:
    """Decoded-byte allowance shared by every attachment of one native event, plus an optional wall-clock deadline.

    ``deadline`` is a reading of ``clock``; a budget without one never expires.
    """

    remaining: int = EVENT_MAX_BYTES
    deadline: float | None = None
    clock: Callable[[], float] = time.monotonic

    @classmethod
    def for_acknowledgement(cls, clock: Callable[[], float] = time.monotonic) -> MediaBudget:
        """A budget that expires ``CHANNEL_MEDIA_ACK_BUDGET_SECONDS`` from now: what a webhook may spend before it answers."""
        return cls(deadline=clock() + get_settings().CHANNEL_MEDIA_ACK_BUDGET_SECONDS, clock=clock)

    def check(self) -> None:
        """Raise ``MediaDeadlineError`` once the deadline has passed.

        Callers check before each fetch and before each store. A store that passed the check is never interrupted.
        """
        if self.deadline is not None and self.clock() >= self.deadline:
            raise MediaDeadlineError

    def limit_for(self, filename: str) -> int:
        """Largest body to accept for ``filename``; raises once the event is spent or late so no further request is made."""
        limit = min(file_limit(filename), self.remaining)
        if limit <= 0:
            raise MediaTooLargeError(limit=0)
        self.check()
        return limit

    @asynccontextmanager
    async def window(self) -> AsyncGenerator[None]:
        """Bound everything awaited inside by the time left, so a host that stops sending cannot outlast the deadline.

        For fetches only. Never wrap a store: storage finishes a write a worker thread has started before the cancellation
        is delivered, so the file would land and the cancellation would discard its result.
        """
        if self.deadline is None:
            yield
            return
        left = self.deadline - self.clock()
        if left <= 0:
            raise MediaDeadlineError
        with anyio.move_on_after(left) as scope:
            yield
        if scope.cancelled_caught:
            raise MediaDeadlineError

    def spend(self, size: int) -> None:
        """Charge bytes actually read, whether or not the file was kept."""
        self.remaining = max(0, self.remaining - size)


async def spool_capped(
    response: httpx.Response,
    sink: ChunkSink,
    limit: int,
    budget: MediaBudget | None = None,
    *,
    allow_partial: bool = False,
) -> None:
    """Write an open streaming response into ``sink`` under the rules of ``read_capped``, which raises the same way.

    ``limit`` bounds what the sink holds, not this response alone, so one body may arrive as several responses (WeCom's
    ranges): a declared or decoded size that does not fit in what is left is refused as the total passing the limit, and
    ``MediaTooLargeError.read`` counts what the sink already held. The caller owns the sink (a ``media_spool``), closes the
    response, and only then checks the budget and stores ``spool.source()``. ``read`` still counts the decoded bytes pulled
    before the abort, kept or not. A read that fails any other way leaves what it pulled in the sink, never trimmed: a
    caller that carries on charges ``sink.size``, one that gives up drops the spool unpublished.

    A 206 answers a request for a range, so it is refused (``HTTPStatusError``, before a byte is read) unless the caller
    sent one and says so with ``allow_partial``; it then checks the answer's Content-Range itself, as WeCom does.
    """
    try:
        content = _admitted_content(response, limit - sink.size, partial=allow_partial)
    except MediaTooLargeError as error:
        raise MediaTooLargeError(limit, sink.size + error.read) from error
    if content is not None:
        sink.write(content)
        return
    await _spool_stream(response, sink, limit, budget)


async def read_capped(
    response: httpx.Response, limit: int, budget: MediaBudget | None = None, *, any_status: bool = False
) -> bytes:
    """Read an open streaming response, raising ``MediaTooLargeError`` the moment decoded bytes pass ``limit``.

    With a ``budget`` the read is also abandoned with ``MediaDeadlineError`` once its deadline has passed, checked as each
    chunk arrives; a host that sends nothing is bounded by ``MediaBudget.window`` around the request instead.

    HTTP errors (including 5xx; their text never names the URL, which can be a signed one), a 206 that no range was
    asked for and timeouts propagate unchanged. An unbuffered disk spool (``media_spool``) holds the body
    until decoding finishes; all streaming generators are released before the single final allocation of at most ``limit``
    bytes. With C = min(64 KiB, (limit + 64 KiB) // 4), compressed transport yields must be at most C bytes.
    Identity yields may use min(64 KiB, 4C), since they have no decoder copies. Both bounds are checked before decoding.
    Wire, old/new unconsumed tails and decoder output use at most 4C <= limit + 64 KiB. The final body coexists with none
    of them. This excludes fixed Python metadata, decompressor state and OS disk cache. HTTPX retains native transport yields;
    a consumer cannot prevent an upstream transport from allocating an oversized yield before this check sees it.
    Attachment HTTP policy accepts identity, gzip and deflate only; other/stacked encodings fail closed with DecodingError
    before reading. In particular, Brotli's output-buffer limit is not an exact bound. Never fall back to HTTPX decoding.
    A compressed body whose wire ends before its stream does fails the same way, so it is never read as a shorter body;
    a body with no wire bytes at all stays an empty one.

    With ``any_status`` an error status and a 206 are read like any other body and the caller judges the status itself. The
    agent image tools ask for it, because the body of an error reply holds the provider's message. The size, encoding and
    chunk rules are the same.
    """
    content = _admitted_content(response, limit, any_status=any_status)
    if content is not None:
        return content
    with media_spool() as spool:
        await _spool_stream(response, spool, limit, budget)
        # One allocation of exactly the body: ``FileIO.readall`` on a file that was opened empty overallocates as it grows.
        return spool.source().body().read()


def _admitted_content(
    response: httpx.Response, limit: int, *, partial: bool = False, any_status: bool = False
) -> bytes | None:
    """Refuse an error status, an unrequested 206 or a declared oversize; the body HTTPX decoded, or None if unread.

    ``any_status`` leaves the first two to the caller.
    """
    if not any_status:
        raise_for_status_without_url(response, "File host")
        if response.status_code == 206 and not partial:
            message = "Attachment host answered 206 Partial Content to a request for the whole file"
            raise httpx.HTTPStatusError(message, request=response.request, response=response)
    declared = http_header(response.headers, "content-length")
    if declared.isdecimal() and int(declared) > limit:
        raise MediaTooLargeError(limit)
    if not response.is_stream_consumed:
        return None
    # HTTPX may already have decoded an in-memory response before this helper was called; do not copy it again.
    content = response.content
    if len(content) > limit:
        raise MediaTooLargeError(limit, read=min(len(content), limit + READ_CHUNK_BYTES))
    return content


async def _spool_stream(response: httpx.Response, sink: ChunkSink, limit: int, budget: MediaBudget | None) -> None:
    chunk_size = min(READ_CHUNK_BYTES, (limit + READ_CHUNK_BYTES) // 4)
    async with aclosing(_bounded_chunks(response, chunk_size)) as chunks:
        async for chunk in chunks:
            if budget is not None:
                budget.check()
            total = sink.size + len(chunk)
            if total > limit:
                raise MediaTooLargeError(limit, read=total)
            sink.write(chunk)
            del chunk


def _is_closable_wire(value: AsyncIterator[bytes]) -> TypeIs[AsyncGenerator[bytes, Never]]:
    return isinstance(value, AsyncGenerator)


async def _bounded_chunks(response: httpx.Response, chunk_size: int) -> AsyncGenerator[bytes | memoryview]:
    """Decode raw wire bytes with a hard output bound; never use an unbounded decoder flush."""
    encoding = http_header(response.headers, "content-encoding").strip().lower()
    if encoding not in {"", "identity", "gzip", "deflate"}:
        raise httpx.DecodingError(f"Unsupported attachment Content-Encoding: {encoding}", request=response.request)
    compressed = encoding in {"gzip", "deflate"}
    wire_limit = chunk_size if compressed else min(READ_CHUNK_BYTES, 4 * chunk_size)
    decoder = zlib.decompressobj(zlib.MAX_WBITS | 16 if encoding == "gzip" else zlib.MAX_WBITS)
    first_attempt = encoding == "deflate"
    wire_chunks = response.aiter_raw()
    if not _is_closable_wire(wire_chunks):
        raise httpx.StreamError("Attachment raw iterator must support explicit generator cleanup")
    received = False
    async with aclosing(wire_chunks) as wire:
        async for raw in wire:
            if len(raw) > wire_limit:
                raise httpx.DecodingError("Attachment transport chunk exceeds memory bound", request=response.request)
            if not compressed:
                yield memoryview(raw)
                continue
            received = received or bool(raw)
            if decoder.eof:
                raise httpx.DecodingError("Trailing attachment compressed data", request=response.request)
            pending = raw
            while True:
                try:
                    chunk = decoder.decompress(pending, chunk_size)
                except zlib.error as exc:
                    if not first_attempt:
                        raise httpx.DecodingError(str(exc), request=response.request) from exc
                    # HTTPX also accepts the common nonstandard raw-deflate HTTP representation.
                    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                    first_attempt = False
                    continue
                first_attempt = False
                if decoder.unused_data:
                    raise httpx.DecodingError("Trailing attachment compressed data", request=response.request)
                pending = decoder.unconsumed_tail
                output_full = len(chunk) == chunk_size
                yield chunk
                del chunk
                if decoder.eof or (not pending and not output_full):
                    break
        if received and not decoder.eof:
            # Everything decodable was already yielded and measured; the bytes it holds are an unfinished prefix.
            raise httpx.DecodingError("Truncated attachment compressed data", request=response.request)


def limit_attachments[Descriptor](descriptors: Sequence[Descriptor]) -> tuple[tuple[Descriptor, ...], int]:
    """Split a native message's eligible descriptors, in provider order, into those to process and the skipped count.

    Every eligible descriptor takes a slot, including one that later proves too large or fails to upload, so a skipped
    descriptor is never fetched to fill an earlier gap. Callers apply this before any lookup, token, download or write.
    """
    limit = get_settings().CHANNEL_MEDIA_MAX_ATTACHMENTS
    return tuple(descriptors[:limit]), max(0, len(descriptors) - limit)


def skipped_attachments_note(skipped: int) -> str:
    """The one notice a message carries when ``limit_attachments`` skipped ``skipped`` descriptors."""
    return f"[files skipped: {skipped} beyond the {get_settings().CHANNEL_MEDIA_MAX_ATTACHMENTS} attachment limit]"


def too_large_note(filename: str, limit: int) -> str:
    """Short transcript marker for a skipped file."""
    return f"[file skipped: {filename} exceeds the {_limit_label(filename, limit)}]"


def deadline_note(filename: str) -> str:
    """Short transcript marker for a file left out because the event's fetch window closed first."""
    return f"[file skipped: {filename} was not downloaded in time]"


def too_large_reply(filename: str, limit: int) -> str:
    """Sender-facing text for a skipped file."""
    return (
        f"Sorry, {filename} exceeds the {_limit_label(filename, limit)}, so I did not download it. "
        "Please send a smaller file."
    )


def _limit_label(filename: str, limit: int) -> str:
    if limit < file_limit(filename):
        return f"{_size(EVENT_MAX_BYTES)} per-message attachment limit"
    return f"{_size(limit)} file limit"


def _size(size: int) -> str:
    return f"{round(size / _MIB, 1):g} MiB"
