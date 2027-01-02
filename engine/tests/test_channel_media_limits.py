from __future__ import annotations

import gzip
import hashlib
import random
import tempfile
import tracemalloc
import zlib
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import override
from uuid import uuid4

import anyio
import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.core.domain.channels import ChannelType
from app.records.channel_config import ChannelConfigRecord
from app.schemas.telegram import TelegramMessage
from app.services.channels import slack_submissions, telegram_media, whatsapp_cloud_media
from app.services.channels.media_limits import (
    EVENT_MAX_BYTES,
    READ_CHUNK_BYTES,
    MediaBudget,
    MediaDeadlineError,
    MediaTooLargeError,
    file_limit,
    limit_attachments,
    read_capped,
    spool_capped,
)
from app.services.channels.media_spool import media_spool
from app.services.channels.outbound_errors import retry_at
from app.services.channels.submissions import ChannelEvent
from app.services.document_parser import IMAGE_UPLOAD_MAX_BYTES, MAX_INPUT_BYTES
from app.services.storage_runtime import agent_files
from app.services.storage_runtime.base import ConditionalWriteResult, WriteCondition
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.upload_source import UploadSource
from channel_media_fixtures import (
    CountingStream,
    FakeClock,
    SlowStream,
    ack_clock,
    set_ack_budget,
    set_attachment_limit,
)
from channel_source_fixtures import Chunked, slices

__all__ = ["ack_clock"]

LIMIT = 1024 * 1024


async def read(
    handler: Callable[[httpx.Request], httpx.Response], limit: int = LIMIT, budget: MediaBudget | None = None
) -> bytes:
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client,
        client.stream("GET", "https://files.invalid/f") as response,
    ):
        return await read_capped(response, limit, budget)


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("photo.png", IMAGE_UPLOAD_MAX_BYTES),
        ("PHOTO.JPEG", IMAGE_UPLOAD_MAX_BYTES),
        ("screen-recording.mp4", MAX_INPUT_BYTES),
        ("logs.tar.gz", MAX_INPUT_BYTES),
        (".png", MAX_INPUT_BYTES),
        ("noextension", MAX_INPUT_BYTES),
    ],
)
def test_file_limit_picks_the_web_chat_cap_by_extension(filename, expected):
    # When / Then
    assert file_limit(filename) == expected


def test_event_budget_is_the_largest_single_web_upload():
    # Given
    budget = MediaBudget()
    # When
    budget.spend(EVENT_MAX_BYTES - 5)
    # Then: a file is limited by what the event has left, never above its own cap
    assert EVENT_MAX_BYTES == MAX_INPUT_BYTES
    assert budget.limit_for("photo.png") == 5
    assert MediaBudget().limit_for("photo.png") == IMAGE_UPLOAD_MAX_BYTES


async def test_read_capped_stops_one_chunk_past_the_limit_without_content_length():
    # Given: a body ten times the limit that never declares its size
    stream = CountingStream(total=10 * LIMIT)
    # When
    with pytest.raises(MediaTooLargeError) as raised:
        await read(lambda _: httpx.Response(200, stream=stream))
    # Then: nothing past the limit plus one read chunk was pulled
    assert raised.value.limit == LIMIT
    assert LIMIT < stream.consumed <= LIMIT + READ_CHUNK_BYTES
    assert raised.value.read == stream.consumed


async def test_read_capped_holds_the_body_once():
    # Given: an 8 MiB body in read-sized blocks
    size = 8 * 1024 * 1024
    # When
    tracemalloc.start()
    try:
        data = await read(lambda _: httpx.Response(200, stream=CountingStream(total=size)), limit=size)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # Then: a list of chunks joined at the end would peak at twice the body
    assert len(data) == size
    assert peak <= size + READ_CHUNK_BYTES


@asynccontextmanager
async def streamed(handler: Callable[[httpx.Request], httpx.Response]) -> AsyncGenerator[httpx.Response]:
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client,
        client.stream("GET", "https://files.invalid/f") as response,
    ):
        yield response


async def test_spool_capped_measures_the_body_on_disk_without_holding_it():
    # Given: an 8 MiB body in read-sized blocks
    size = 8 * 1024 * 1024
    # When
    tracemalloc.start()
    try:
        async with streamed(lambda _: httpx.Response(200, stream=CountingStream(total=size))) as response:
            with media_spool() as spool:
                await spool_capped(response, spool, size)
                peak = tracemalloc.get_traced_memory()[1]
                measured = (spool.size, spool.sha256, spool.source().size)
    finally:
        tracemalloc.stop()
    # Then: the spool holds the whole body, measured and hashed, and memory never held more than a few chunks of it
    assert measured == (size, hashlib.sha256(b"x" * size).hexdigest(), size)
    assert peak < size // 8


async def test_spool_capped_stops_one_chunk_past_the_limit_and_reports_what_it_pulled():
    # Given: a body ten times the limit that never declares its size, on an event budget
    stream = CountingStream(total=10 * LIMIT)
    budget = MediaBudget()
    # When
    async with streamed(lambda _: httpx.Response(200, stream=stream)) as response:
        with media_spool() as spool, pytest.raises(MediaTooLargeError) as raised:
            await spool_capped(response, spool, LIMIT, budget)
    # Then: nothing past the limit plus one chunk was pulled, nothing past the limit was kept, and the abort is charged
    assert raised.value.limit == LIMIT
    assert LIMIT < stream.consumed <= LIMIT + READ_CHUNK_BYTES
    assert raised.value.read == stream.consumed
    assert spool.size <= LIMIT
    budget.spend(raised.value.read)
    assert budget.remaining == EVENT_MAX_BYTES - stream.consumed


def test_a_spent_event_budget_refuses_the_next_file_instead_of_requesting_it():
    # Given: an aborted read overshoots what the event had left
    budget = MediaBudget(remaining=LIMIT)
    budget.spend(LIMIT + READ_CHUNK_BYTES)
    # When / Then
    with pytest.raises(MediaTooLargeError) as raised:
        budget.limit_for("notes.txt")
    assert raised.value.limit == 0
    assert budget.remaining == 0


async def test_read_capped_returns_a_body_of_exactly_the_limit():
    # Given
    stream = CountingStream(total=LIMIT)
    # When
    data = await read(lambda _: httpx.Response(200, stream=stream))
    # Then
    assert len(data) == LIMIT


async def test_read_capped_rejects_a_declared_oversize_before_reading_the_body():
    # Given
    stream = CountingStream(total=2 * LIMIT)
    # When
    with pytest.raises(MediaTooLargeError) as raised:
        await read(lambda _: httpx.Response(200, headers={"content-length": str(2 * LIMIT)}, stream=stream))
    # Then
    assert stream.consumed == 0
    assert raised.value.read == 0


async def test_read_capped_counts_decoded_bytes_not_wire_bytes():
    # Given: a body that is tiny on the wire but twice the limit once decoded
    wire = gzip.compress(b"\0" * (2 * LIMIT))
    assert len(wire) < LIMIT
    # When / Then
    with pytest.raises(MediaTooLargeError):
        await read(lambda _: httpx.Response(200, headers={"content-encoding": "gzip"}, content=wire))


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw-deflate"])
async def test_compressed_stream_bounds_combined_peak_before_aborting(encoding, record_property):
    # Given: the first wire chunk expands to sixteen times the cap; later chunks must stay unread.
    payload = b"x" * (16 * LIMIT)
    wire = gzip.compress(payload) if encoding == "gzip" else zlib.compress(payload)
    if encoding == "raw-deflate":
        wire = wire[2:-4]
    del payload

    class Wire(httpx.AsyncByteStream):
        consumed: int = 0

        @override
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for _ in range(10):
                self.consumed += 1
                # Allocate inside the measured interval, including the wire buffer retained by HTTPX at yield.
                yield memoryview(wire).tobytes()

    stream = Wire()
    # When: use an actual streaming Response, so HTTPX cannot predecode the fixture.
    tracemalloc.start()
    try:
        with pytest.raises(MediaTooLargeError) as raised:
            await read(
                lambda _: httpx.Response(
                    200,
                    headers={"content-encoding": "deflate" if encoding == "raw-deflate" else encoding},
                    stream=stream,
                )
            )
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    record_property("peak_bytes", peak)
    # Then: the whole allocation peak fits, including wire, tail, output, body, metadata and decoder state.
    assert peak <= LIMIT + READ_CHUNK_BYTES
    assert stream.consumed == 1
    assert LIMIT < raised.value.read <= LIMIT + READ_CHUNK_BYTES
    budget = MediaBudget(remaining=LIMIT)
    budget.spend(raised.value.read)
    assert budget.remaining == 0


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw-deflate"])
@pytest.mark.parametrize("size", [LIMIT, IMAGE_UPLOAD_MAX_BYTES, MAX_INPUT_BYTES])
async def test_compressed_stream_returns_exact_limit_with_bounded_combined_peak(encoding, size, record_property):
    # Given: a valid compressed body ending exactly at the decoded cap.
    payload = b"x" * size
    wire = gzip.compress(payload) if encoding == "gzip" else zlib.compress(payload)
    if encoding == "raw-deflate":
        wire = wire[2:-4]

    class Wire(httpx.AsyncByteStream):
        @override
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for offset in range(0, len(wire), 31):
                yield wire[offset : offset + 31]

    # When: fixture and expected payload predate tracing; streamed wire slices are allocated under tracing.
    tracemalloc.start()
    try:
        data = await read(
            lambda _: httpx.Response(
                200, headers={"content-encoding": "deflate" if encoding == "raw-deflate" else encoding}, stream=Wire()
            ),
            limit=size,
        )
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    record_property("peak_bytes", peak)
    # Then: this is stricter than the payload-only contract (fixed metadata and decoder state are also counted).
    assert data == payload
    assert peak <= size + READ_CHUNK_BYTES


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw-deflate"])
@pytest.mark.parametrize("same_chunk", [False, True])
async def test_compressed_trailing_input_is_rejected_with_bounded_memory(encoding, same_chunk):
    # Given: a completed stream followed by many individually permitted wire chunks.
    wire = gzip.compress(b"small") if encoding == "gzip" else zlib.compress(b"small")
    if encoding == "raw-deflate":
        wire = wire[2:-4]

    class Wire(httpx.AsyncByteStream):
        consumed: int = 0

        @override
        async def __aiter__(self) -> AsyncIterator[bytes]:
            self.consumed += 1
            yield wire + (b"trailing" if same_chunk else b"")
            for _ in range(100):
                self.consumed += 1
                yield b"x" * READ_CHUNK_BYTES

    stream = Wire()
    # When: trace wire allocation too, so accumulating zlib.unused_data violates the bound.
    tracemalloc.start()
    try:
        with pytest.raises(httpx.DecodingError, match="Trailing"):
            await read(
                lambda _: httpx.Response(
                    200,
                    headers={"content-encoding": "deflate" if encoding == "raw-deflate" else encoding},
                    stream=stream,
                )
            )
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # Then: no completed decoder accumulates trailing input, in this chunk or a later one.
    assert stream.consumed == (1 if same_chunk else 2)
    assert peak <= LIMIT + READ_CHUNK_BYTES


@pytest.mark.parametrize("total", [7, 2 * LIMIT])
async def test_stream_and_disk_file_are_released_on_success_and_oversize(monkeypatch, total):
    wire = gzip.compress(b"x" * total)
    finished = []

    class Wire(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.chunks = self._chunks()

        @override
        def __aiter__(self) -> AsyncIterator[bytes]:
            return self.chunks

        @override
        async def aclose(self) -> None:
            await self.chunks.aclose()

        async def _chunks(self) -> AsyncGenerator[bytes]:
            try:
                yield wire
            finally:
                finished.append(True)

    with tempfile.TemporaryFile(mode="w+b", buffering=0) as body:
        monkeypatch.setattr(tempfile, "TemporaryFile", lambda **kwargs: body)
        limit = min(total, LIMIT)
        if total > limit:
            with pytest.raises(MediaTooLargeError):
                await read(lambda _: httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Wire()), limit)
        else:
            assert (
                await read(lambda _: httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Wire()), limit)
                == b"x" * total
            )
        assert body.closed
        assert finished == [True]


async def test_transport_yields_exceeding_the_scratch_contract_fail_before_decoding():
    class Wire(httpx.AsyncByteStream):
        @override
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"x" * (READ_CHUNK_BYTES + 1)

    with pytest.raises(httpx.DecodingError, match="transport chunk"):
        await read(lambda _: httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Wire()))


@pytest.mark.parametrize("encoding", ["br", "zstd", "gzip, deflate", "unknown"])
async def test_unbounded_or_unknown_encodings_fail_before_reading(encoding):
    # Given / When
    stream = CountingStream(total=LIMIT)
    with pytest.raises(httpx.DecodingError):
        await read(lambda _: httpx.Response(200, headers={"content-encoding": encoding}, stream=stream))
    # Then
    assert stream.consumed == 0


@pytest.mark.parametrize("failure", ["status_503", "read_timeout"])
async def test_read_capped_lets_transient_failures_propagate(failure):
    # Given
    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "read_timeout":
            raise httpx.ReadTimeout("slow provider", request=request)
        return httpx.Response(503)

    # When / Then: the provider keeps its retry signal
    with pytest.raises(httpx.ReadTimeout if failure == "read_timeout" else httpx.HTTPStatusError):
        await read(handler)


@pytest.mark.parametrize("status", [401, 500])
async def test_a_refused_download_keeps_its_answer_and_never_names_its_url(status):
    # Given: a host refusing a URL that is itself the credential, as a signed link or one with an access token is
    url = "https://files.invalid/credential-42?access_token=credential-42"
    refused = httpx.MockTransport(lambda _: httpx.Response(status, headers={"Retry-After": "900"}))
    # When
    async with httpx.AsyncClient(transport=refused) as client, client.stream("GET", url) as response:
        with pytest.raises(httpx.HTTPStatusError) as failure:
            _ = await read_capped(response, LIMIT)
    # Then
    assert str(failure.value) == f"File host answered HTTP {status}"
    assert failure.value.response.status_code == status
    now = datetime.now(UTC)
    assert retry_at(failure.value, now) == now + timedelta(seconds=900)


@pytest.mark.parametrize("status", [206, 500])
async def test_any_status_leaves_the_status_to_the_caller_and_keeps_the_limit(status):
    # Given: a body whose status read_capped refuses before it takes a byte
    refused = Chunked([b"not ", b"found"])
    async with streamed(lambda _: httpx.Response(status, stream=refused)) as response:
        with pytest.raises(httpx.HTTPStatusError):
            await read_capped(response, LIMIT)
    assert refused.consumed == 0
    # When / Then: with the keyword the body is returned, and the caller reads the status itself
    async with streamed(lambda _: httpx.Response(status, stream=Chunked([b"not ", b"found"]))) as response:
        assert await read_capped(response, LIMIT, any_status=True) == b"not found"
    # Then: the size rule still holds, for a body that streams and for one that declares its size
    oversize = CountingStream(total=2 * LIMIT)
    async with streamed(lambda _: httpx.Response(status, stream=oversize)) as response:
        with pytest.raises(MediaTooLargeError):
            await read_capped(response, LIMIT, any_status=True)
    assert LIMIT < oversize.consumed <= LIMIT + READ_CHUNK_BYTES
    declared = CountingStream(total=2 * LIMIT)
    sizes = {"content-length": str(2 * LIMIT)}
    async with streamed(lambda _: httpx.Response(status, headers=sizes, stream=declared)) as response:
        with pytest.raises(MediaTooLargeError):
            await read_capped(response, LIMIT, any_status=True)
    assert declared.consumed == 0


@pytest.mark.parametrize(("count", "kept"), [(0, 0), (1, 1), (2, 2), (3, 2), (7, 2)])
def test_limit_attachments_keeps_the_first_descriptors_in_provider_order(monkeypatch, count, kept):
    # Given: a deliberately low limit and descriptors in provider order
    set_attachment_limit(monkeypatch, 2)
    descriptors = [f"descriptor-{index}" for index in range(count)]
    # When / Then: the first ones are kept and every other one is counted as skipped
    assert limit_attachments(descriptors) == (tuple(descriptors[:kept]), count - kept)


def test_attachment_limit_defaults_to_ten():
    assert Settings().CHANNEL_MEDIA_MAX_ATTACHMENTS == 10


@pytest.mark.parametrize("limit", [1, 10])
def test_attachment_limit_accepts_one_through_ten(limit):
    settings = Settings(CHANNEL_MEDIA_MAX_ATTACHMENTS=limit)
    assert limit == settings.CHANNEL_MEDIA_MAX_ATTACHMENTS


@pytest.mark.parametrize("limit", [-1, 0, 11])
def test_attachment_limit_rejects_values_outside_one_through_ten(limit):
    with pytest.raises(ValidationError):
        Settings(CHANNEL_MEDIA_MAX_ATTACHMENTS=limit)


def test_acknowledgement_budget_expires_the_configured_seconds_after_it_was_made(monkeypatch):
    # Given: a setting of 1.5 seconds and a clock the test moves
    set_ack_budget(monkeypatch, 1.5)
    clock = FakeClock()
    budget = MediaBudget.for_acknowledgement(clock)
    # When: 1.4 seconds pass
    clock.advance(1.4)
    # Then: files can still be requested
    budget.check()
    assert budget.limit_for("photo.png") == IMAGE_UPLOAD_MAX_BYTES
    # When: the setting's time is up
    clock.advance(0.2)
    # Then: no further file is requested
    with pytest.raises(MediaDeadlineError):
        budget.check()
    with pytest.raises(MediaDeadlineError):
        budget.limit_for("photo.png")


def test_a_budget_without_a_deadline_never_expires():
    # Given: the budget every other provider builds, and a clock that runs far ahead
    clock = FakeClock()
    budget = MediaBudget(clock=clock)
    clock.advance(10**9)
    # When / Then
    budget.check()
    assert budget.limit_for("photo.png") == IMAGE_UPLOAD_MAX_BYTES


async def test_read_capped_abandons_a_transfer_once_the_deadline_passes():
    # Given: a body that takes one clock second per chunk, and a budget that lasts 2.5 seconds
    clock = FakeClock()
    stream = SlowStream(clock, total=10 * LIMIT, step=1.0)
    # When
    with pytest.raises(MediaDeadlineError):
        await read(
            lambda _: httpx.Response(200, stream=stream),
            limit=10 * LIMIT,
            budget=MediaBudget(deadline=2.5, clock=clock),
        )
    # Then: it stopped at the first chunk that arrived late instead of pulling the whole body
    assert stream.consumed == 3 * READ_CHUNK_BYTES


async def test_read_capped_keeps_its_byte_limits_under_a_live_budget():
    # Given: a budget with plenty of time left
    budget = MediaBudget(deadline=100.0, clock=FakeClock())
    stream = CountingStream(total=10 * LIMIT)
    # When
    with pytest.raises(MediaTooLargeError) as raised:
        await read(lambda _: httpx.Response(200, stream=stream), budget=budget)
    # Then: the size limit trips exactly as it does without a budget, and a body that fits is returned whole
    assert LIMIT < stream.consumed <= LIMIT + READ_CHUNK_BYTES
    assert raised.value.read == stream.consumed
    assert len(await read(lambda _: httpx.Response(200, stream=CountingStream(total=LIMIT)), budget=budget)) == LIMIT


async def test_window_cuts_off_a_host_that_sends_nothing():
    # Given: a budget with a millisecond left
    budget = MediaBudget(deadline=0.001, clock=FakeClock())
    # When / Then: the awaited read is abandoned instead of waiting out the provider's own timeout
    with pytest.raises(MediaDeadlineError):
        async with budget.window():
            await anyio.Event().wait()


async def test_window_refuses_to_open_late_and_lets_other_errors_through():
    # Given: a budget with time left
    clock = FakeClock()
    budget = MediaBudget(deadline=1.0, clock=clock)
    # When / Then: the body runs, and its own failures are not mistaken for the deadline
    async with budget.window():
        pass
    with pytest.raises(ValueError, match="not a deadline"):
        async with budget.window():
            raise ValueError("not a deadline")
    # When: the deadline has passed
    clock.advance(2.0)
    entered = []
    # Then: the body never runs
    with pytest.raises(MediaDeadlineError):
        async with budget.window():
            entered.append(True)
    assert entered == []


async def test_window_of_a_budget_without_a_deadline_bounds_nothing():
    # Given / When / Then
    async with MediaBudget().window():
        pass
    with pytest.raises(ValueError, match="plain failure"):
        async with MediaBudget().window():
            raise ValueError("plain failure")


def test_acknowledgement_budget_setting_defaults_to_two_seconds():
    assert Settings().CHANNEL_MEDIA_ACK_BUDGET_SECONDS == 2.0


@pytest.mark.parametrize("seconds", [0.5, 30])
def test_acknowledgement_budget_setting_accepts_a_positive_time_up_to_thirty_seconds(seconds):
    settings = Settings(CHANNEL_MEDIA_ACK_BUDGET_SECONDS=seconds)
    assert seconds == settings.CHANNEL_MEDIA_ACK_BUDGET_SECONDS


@pytest.mark.parametrize("seconds", [-1, 0, 31])
def test_acknowledgement_budget_setting_rejects_values_outside_that_range(seconds):
    with pytest.raises(ValidationError):
        Settings(CHANNEL_MEDIA_ACK_BUDGET_SECONDS=seconds)


BODY_BYTES = 16 * 1024 * 1024


class RecordedBody(httpx.AsyncByteStream):
    """An attachment body of ``total`` bytes without Content-Length that records when the reader closes it."""

    def __init__(self, total: int, events: list[str]) -> None:
        self.total = total
        self.events = events

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        block = b"x" * READ_CHUNK_BYTES
        for _ in range(self.total // len(block)):
            yield block

    @override
    async def aclose(self) -> None:
        if "closed" not in self.events:
            self.events.append("closed")


class RecordingStorage(LocalStorageBackend):
    """The local backend, recording which create each upload used and the source it was given."""

    def __init__(self, root: Path, events: list[str]) -> None:
        super().__init__(str(root))
        self.events = events
        self.sources: list[tuple[UploadSource, WriteCondition | None]] = []

    @override
    async def create_bytes_if_absent(
        self, key: str, data: bytes, content_type: str | None = None
    ) -> ConditionalWriteResult:
        self.events.append("bytes store")
        return await super().create_bytes_if_absent(key, data, content_type)

    @override
    async def write_source_if_match(
        self,
        key: str,
        source: UploadSource,
        *,
        condition: WriteCondition | None = None,
        content_type: str | None = None,
    ) -> ConditionalWriteResult:
        self.events.append("source store")
        self.sources.append((source, condition))
        return await super().write_source_if_match(key, source, condition=condition, content_type=content_type)


async def fetch_and_store(
    provider: str, monkeypatch: pytest.MonkeyPatch, body: httpx.AsyncByteStream
) -> tuple[str, tuple[str, ...]]:
    """Run one provider's webhook fetch and store of a single ``logs.bin`` attachment served as ``body``."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "documents/logs.bin"}})
        if request.url.host == "graph.facebook.com":
            return httpx.Response(200, json={"url": "https://lookaside.fbsbx.com/media/file1"})
        return httpx.Response(200, stream=body)

    @asynccontextmanager
    async def client(**_kwargs: object) -> AsyncGenerator[httpx.AsyncClient]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            yield http

    module = {"slack": slack_submissions, "telegram": telegram_media, "whatsapp": whatsapp_cloud_media}[provider]
    monkeypatch.setattr(module, "public_http_client", client)
    config = ChannelConfigRecord(
        id=uuid4(), agent_id=uuid4(), channel_type=ChannelType(provider), app_id="123", app_secret="123:token"
    )
    if provider == "slack":
        content, attachments = await slack_submissions._fetch_files(
            config,
            [{"id": "F1", "name": "logs.bin", "url_private_download": "https://files.slack.com/logs.bin"}],
            "caption",
        )
        return content, tuple(f"{config.agent_id}/{attachment.path}" for attachment in attachments)
    event = ChannelEvent(
        config_id=config.id,
        agent_id=config.agent_id,
        provider=provider,
        event_key="native",
        sender_id="42",
        conversation_id="direct",
        text="caption",
        kind="document",
        media_ids=("file1",),
    )
    if provider == "telegram":
        message = TelegramMessage.model_validate(
            {
                "message_id": 1,
                "chat": {"id": 42, "type": "private"},
                "document": {"file_id": "file1", "file_name": "logs.bin"},
            }
        )
        enriched, content = await telegram_media.enrich_media(config, event, message)
    else:
        enriched, content = await whatsapp_cloud_media.enrich_media(
            config, event, {"id": "file1", "filename": "logs.bin"}
        )
    return content, tuple(f"{config.agent_id}/{attachment.path}" for attachment in enriched.attachments)


@pytest.mark.parametrize("provider", ["slack", "telegram", "whatsapp"])
async def test_webhook_attachments_are_stored_from_the_spool_once_the_response_is_closed(
    provider, monkeypatch, tmp_path, ack_clock, record_property
):
    # Given: a 16 MiB attachment streamed without Content-Length, a budget that cannot expire, and the local backend
    set_ack_budget(monkeypatch, 30)
    events: list[str] = []
    storage = RecordingStorage(tmp_path, events)
    monkeypatch.setattr(agent_files, "get_storage_backend", lambda: storage)
    # When
    tracemalloc.start()
    try:
        content, keys = await fetch_and_store(provider, monkeypatch, RecordedBody(BODY_BYTES, events))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    record_property("peak_bytes", peak)
    # Then: the attachment and its transcript line are what the bytes path produced
    (key,) = keys
    assert key.endswith("/workspace/uploads/logs.bin")
    assert content == "caption\n[file:workspace/uploads/logs.bin]"
    # And: the body reached storage as one source create, after the provider's response was closed
    assert events == ["closed", "source store"]
    ((source, condition),) = storage.sources
    assert (source.size, condition) == (BODY_BYTES, WriteCondition(require_absent=True))
    # And: no allocation came near the body's size, and the spool was removed once the store returned
    assert peak < BODY_BYTES // 4
    assert source.stream.closed
    with (tmp_path / key).open("rb") as stored:
        assert hashlib.file_digest(stored, "sha256").hexdigest() == hashlib.sha256(b"x" * BODY_BYTES).hexdigest()


def encoded(encoding: str, payload: bytes) -> bytes:
    """``payload`` as an HTTP body in the given coding: gzip, zlib-wrapped deflate or the raw deflate some servers send."""
    wire = gzip.compress(payload) if encoding == "gzip" else zlib.compress(payload)
    return wire[2:-4] if encoding == "raw-deflate" else wire


def coding(encoding: str) -> dict[str, str]:
    return {"content-encoding": "deflate" if encoding == "raw-deflate" else encoding}


def decoded_prefix(encoding: str, arrived: bytes) -> bytes:
    """Everything a zlib decoder can produce from the wire bytes that arrived."""
    wbits = {"gzip": zlib.MAX_WBITS | 16, "deflate": zlib.MAX_WBITS, "raw-deflate": -zlib.MAX_WBITS}[encoding]
    return zlib.decompressobj(wbits).decompress(arrived)


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw-deflate"])
@pytest.mark.parametrize("cut", ["header", "middle", "last_byte"])
async def test_a_compressed_body_cut_short_is_refused_with_what_it_pulled_still_measured(encoding, cut):
    # Given: a compressed stream whose wire stops before its end marker, though the part that arrived still decodes
    wire = encoded(encoding, random.Random(7).randbytes(40_000))
    arrived = wire[: {"header": 2, "middle": len(wire) // 2, "last_byte": len(wire) - 1}[cut]]
    prefix = decoded_prefix(encoding, arrived)
    # When: it is read into a spool
    with media_spool() as spool:
        body = Chunked(slices(arrived, 1000))
        async with streamed(lambda _: httpx.Response(200, headers=coding(encoding), stream=body)) as response:
            with pytest.raises(httpx.DecodingError, match="Truncated"):
                await spool_capped(response, spool, LIMIT)
        # Then: the abort held nothing back and dropped nothing, so a caller that carries on can charge what was pulled
        assert (spool.size, spool.sha256) == (len(prefix), hashlib.sha256(prefix).hexdigest())


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw-deflate"])
async def test_read_capped_refuses_a_compressed_body_cut_short(encoding):
    # Given: the same stream missing only its last byte
    wire = encoded(encoding, random.Random(7).randbytes(40_000))[:-1]
    # When / Then: the bytes adapter never hands back the shorter body
    with pytest.raises(httpx.DecodingError, match="Truncated"):
        await read(lambda _: httpx.Response(200, headers=coding(encoding), stream=Chunked(slices(wire, 1000))))


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw-deflate"])
async def test_a_cut_short_body_already_past_the_limit_is_still_oversize_and_charged(encoding):
    # Given: more than the limit decodes before the wire stops
    limit = READ_CHUNK_BYTES
    wire = encoded(encoding, random.Random(8).randbytes(4 * limit))[:-1]
    budget = MediaBudget()
    # When
    body = Chunked(slices(wire, 4096))
    async with streamed(lambda _: httpx.Response(200, headers=coding(encoding), stream=body)) as response:
        with media_spool() as spool, pytest.raises(MediaTooLargeError) as raised:
            await spool_capped(response, spool, limit, budget)
    # Then: it is oversize as before, and the aborted read is charged to the event
    assert limit < raised.value.read <= limit + READ_CHUNK_BYTES
    assert spool.size <= limit
    budget.spend(raised.value.read)
    assert budget.remaining == EVENT_MAX_BYTES - raised.value.read


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
async def test_an_empty_body_labelled_compressed_stays_an_empty_body(encoding):
    # Given / When / Then: no wire bytes at all is not a prefix of anything, as before
    assert await read(lambda _: httpx.Response(200, headers=coding(encoding), stream=Chunked([]))) == b""


@pytest.mark.parametrize(("encoding", "tail"), [("gzip", 8), ("deflate", 4), ("raw-deflate", 1)])
async def test_a_complete_compressed_body_whose_last_bytes_arrive_alone_is_accepted(encoding, tail):
    # Given: a complete stream whose trailer comes in a chunk of its own
    payload = random.Random(9).randbytes(30_000)
    wire = encoded(encoding, payload)
    # When / Then
    assert (
        await read(
            lambda _: httpx.Response(200, headers=coding(encoding), stream=Chunked([wire[:-tail], wire[-tail:]]))
        )
        == payload
    )


async def test_spool_capped_refuses_a_declared_size_the_spool_has_no_room_for():
    # Given: a spool already holding three quarters of the limit, as when one body arrives in ranges
    stream = CountingStream(total=LIMIT)
    # When: the next response declares half the limit
    with media_spool() as spool:
        spool.write(b"a" * (3 * LIMIT // 4))
        async with streamed(
            lambda _: httpx.Response(200, headers={"content-length": str(LIMIT // 2)}, stream=stream)
        ) as response:
            with pytest.raises(MediaTooLargeError) as raised:
                await spool_capped(response, spool, LIMIT)
    # Then: it is refused before a byte is read, and what the spool held counts as read
    assert (raised.value.limit, raised.value.read, stream.consumed) == (LIMIT, 3 * LIMIT // 4, 0)


async def test_spool_capped_bounds_the_total_not_each_response():
    # Given: the same spool, and a next response that never states its length
    stream = CountingStream(total=LIMIT)
    with media_spool() as spool:
        spool.write(b"a" * (3 * LIMIT // 4))
        # When
        async with streamed(lambda _: httpx.Response(200, stream=stream)) as response:
            with pytest.raises(MediaTooLargeError) as raised:
                await spool_capped(response, spool, LIMIT)
        # Then: it stopped one chunk past the total, and the spool never held more than the limit
        assert spool.size <= LIMIT
    assert LIMIT < raised.value.read <= LIMIT + READ_CHUNK_BYTES


async def test_spool_capped_refuses_a_body_already_in_memory_that_overflows_the_spool():
    # Given: a spool at three quarters of the limit and a response HTTPX already decoded, half the limit long
    with media_spool() as spool:
        spool.write(b"a" * (3 * LIMIT // 4))
        async with streamed(lambda _: httpx.Response(200, content=b"b" * (LIMIT // 2))) as response:
            # When / Then
            with pytest.raises(MediaTooLargeError) as raised:
                await spool_capped(response, spool, LIMIT)
        assert spool.size == 3 * LIMIT // 4
    assert raised.value.limit == LIMIT


async def test_spool_capped_accepts_responses_that_fill_the_spool_exactly():
    # Given: a spool at three quarters of the limit
    with media_spool() as spool:
        spool.write(b"a" * (3 * LIMIT // 4))
        # When: the next response is exactly the quarter that is left
        async with streamed(lambda _: httpx.Response(200, stream=CountingStream(total=LIMIT // 4))) as response:
            await spool_capped(response, spool, LIMIT)
        # Then
        assert spool.size == LIMIT


@pytest.mark.parametrize(
    "headers",
    [{}, {"Content-Range": "bytes 0-9/10"}, {"Content-Range": "bytes 4-9/10"}, {"Content-Range": "not a range"}],
    ids=["bare", "from the start", "from the middle", "malformed"],
)
async def test_a_partial_answer_is_refused_unread_unless_the_caller_asked_for_a_range(headers):
    # Given: a 206 on a request that carried no Range
    unasked = Chunked([b"0123456789"])
    # When / Then: spool_capped refuses it before a byte is read, and so does the bytes adapter
    with media_spool() as spool:
        async with streamed(lambda _: httpx.Response(206, headers=headers, stream=unasked)) as response:
            with pytest.raises(httpx.HTTPStatusError) as raised:
                await spool_capped(response, spool, LIMIT)
        assert (raised.value.response.status_code, spool.size, unasked.consumed) == (206, 0, 0)
    with pytest.raises(httpx.HTTPStatusError):
        _ = await read(lambda _: httpx.Response(206, headers=headers, stream=Chunked([b"0123456789"])))
    # And: a caller that sent a Range opts in, and the answer is spooled as it came
    with media_spool() as spool:
        async with streamed(
            lambda _: httpx.Response(206, headers=headers, stream=Chunked([b"0123456789"]))
        ) as response:
            await spool_capped(response, spool, LIMIT, allow_partial=True)
        assert spool.size == len(b"0123456789")
