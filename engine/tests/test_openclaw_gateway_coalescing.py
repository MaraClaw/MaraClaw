import asyncio
import json
from contextlib import asynccontextmanager, suppress
from itertools import batched
from uuid import uuid4

import pytest

from app.api.websocket import manager
from app.config import get_settings
from app.records.gateway_message import GatewayMessageRecord
from app.services import openclaw_gateway_stream as streaming
from app.services.realtime_runtime.contracts import RoutingOutcome

REF = "openrouter/nvidia/nemotron-3.5-super-vl:free"
BRAND = get_settings().APP_NAME


def delta_line(message: GatewayMessageRecord, seq: int, text: str, replace: bool = False) -> str:
    return json.dumps({"kind": "delta", "messageId": str(message.id), "seq": seq, "text": text, "replace": replace})


class IngestProbe:
    """Reports each frame the relay ingests; the real redactor still decides what is safe."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, relay: streaming.DeltaRelay) -> None:
        self.ingested_seqs: asyncio.Queue[int] = asyncio.Queue()
        feed = relay.redactor.feed

        def observe(seq: int, text: str, replace: bool) -> str | None:
            self.ingested_seqs.put_nowait(seq)
            return feed(seq, text, replace)

        monkeypatch.setattr(relay.redactor, "feed", observe)

    async def ingested(self, seq: int) -> None:
        try:
            while await asyncio.wait_for(self.ingested_seqs.get(), 5) != seq:
                pass
        except TimeoutError:
            pytest.fail(f"delta {seq} was not ingested while the first publication was still in flight")


class SlowFirstSend(IngestProbe):
    """Keeps the first socket send in flight until released."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, relay: streaming.DeltaRelay) -> None:
        super().__init__(monkeypatch, relay)
        self.sent: list[tuple[int, str, bool]] = []
        self.in_flight = asyncio.Event()
        self.release = asyncio.Event()

        async def send(_agent_id, _conversation_id, event, *, user_id, send_timeout=None):
            self.sent.append((event["seq"], event["content"], event["replace"]))
            if len(self.sent) == 1:
                self.in_flight.set()
                await self.release.wait()
            return RoutingOutcome()

        monkeypatch.setattr(manager, "send_to_session", send)


@pytest.mark.parametrize("snapshot", [False, True])
async def test_blocked_publication_catches_up_with_one_latest_snapshot(monkeypatch, snapshot):
    message = GatewayMessageRecord(uuid4(), uuid4(), "hello", conversation_id=str(uuid4()))
    relay = streaming.DeltaRelay(message, None)
    wire = SlowFirstSend(monkeypatch, relay)
    # More updates than the 64 reserved slots, offered in batches that fit them, like a producer the loop keeps up with.
    frames = [(seq, f"{seq},", False) for seq in range(1, 151)]
    if snapshot:
        frames[99] = (100, "snapshot ", True)
    kept = frames[99:] if snapshot else frames
    consumer = asyncio.create_task(relay.publish())
    try:
        relay.offer(delta_line(message, 0, "first "))
        await asyncio.wait_for(wire.in_flight.wait(), 5)

        for batch in batched(frames, 32, strict=False):
            for seq, text, replace in batch:
                relay.offer(delta_line(message, seq, text, replace))
            await wire.ingested(batch[-1][0])
        assert relay.dropped == 0
        assert relay.queue.empty()

        wire.release.set()
        await asyncio.wait_for(relay.drain(consumer), 5)
        assert consumer.done()
        await consumer
    finally:
        consumer.cancel()
        with suppress(asyncio.CancelledError):
            await consumer

    assert wire.sent == [(0, "first ", False), (150, "".join(text for _, text, _ in kept), snapshot)]


async def test_split_model_id_in_coalesced_frames_is_redacted_frame_by_frame(monkeypatch):
    message = GatewayMessageRecord(uuid4(), uuid4(), "hello", conversation_id=str(uuid4()), guest_model_ref=REF)
    relay = streaming.DeltaRelay(message, None)
    wire = SlowFirstSend(monkeypatch, relay)
    pieces = ["Running on openrouter/nv", "idia/nemotron-3.5-su", "per-vl:fr", "ee, ok."]
    consumer = asyncio.create_task(relay.publish())
    try:
        relay.offer(delta_line(message, 0, "Hello "))
        await asyncio.wait_for(wire.in_flight.wait(), 5)
        for seq, piece in enumerate(pieces, start=1):
            relay.offer(delta_line(message, seq, piece))
        await wire.ingested(len(pieces))

        wire.release.set()
        await asyncio.wait_for(relay.drain(consumer), 5)
        await consumer
    finally:
        consumer.cancel()
        with suppress(asyncio.CancelledError):
            await consumer

    assert wire.sent == [(0, "Hello ", False), (4, f"Running on {BRAND}, ok.", False)]
    assert not [c for _, c, _ in wire.sent if any(word in c.lower() for word in ("openrouter", "nvidia", "nemotron"))]


async def test_gap_after_a_dropped_delta_publishes_nothing_even_while_a_publication_is_in_flight(monkeypatch):
    message = GatewayMessageRecord(uuid4(), uuid4(), "hello", conversation_id=str(uuid4()), guest_model_ref=REF)
    relay = streaming.DeltaRelay(message, None)
    wire = SlowFirstSend(monkeypatch, relay)
    consumer = asyncio.create_task(relay.publish())
    try:
        relay.offer(delta_line(message, 0, "safe "))
        await asyncio.wait_for(wire.in_flight.wait(), 5)
        relay.offer(
            delta_line(message, 2, "uper-vl:free tail")
        )  # seq 1 was dropped: nothing may follow until a snapshot
        await wire.ingested(2)

        wire.release.set()
        await asyncio.wait_for(relay.drain(consumer), 5)
        await consumer
    finally:
        consumer.cancel()
        with suppress(asyncio.CancelledError):
            await consumer

    assert wire.sent == [(0, "safe ", False)]


class StepSend(IngestProbe):
    """Holds every socket send until the test finishes it, so whatever arrives meanwhile coalesces."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, relay: streaming.DeltaRelay) -> None:
        super().__init__(monkeypatch, relay)
        self.events: list[dict[str, object]] = []
        self._begun: asyncio.Queue[None] = asyncio.Queue()
        self._answers: asyncio.Queue[RoutingOutcome] = asyncio.Queue()

        async def send(_agent_id, _conversation_id, event, *, user_id, send_timeout=None):
            self.events.append(event)
            self._begun.put_nowait(None)
            return await self._answers.get()

        monkeypatch.setattr(manager, "send_to_session", send)

    async def begun(self) -> dict[str, object]:
        await asyncio.wait_for(self._begun.get(), 5)
        return self.events[-1]

    def finish(self, outcome: RoutingOutcome | None = None) -> None:
        self._answers.put_nowait(outcome or RoutingOutcome())

    def chain(self) -> list[tuple[object, ...]]:
        return [(event["seq"], event["replace"], event.get("base_seq")) for event in self.events]


@asynccontextmanager
async def stepped(monkeypatch: pytest.MonkeyPatch, guest_model_ref: str | None = None):
    message = GatewayMessageRecord(
        uuid4(), uuid4(), "hello", conversation_id=str(uuid4()), guest_model_ref=guest_model_ref
    )
    relay = streaming.DeltaRelay(message, None)
    wire = StepSend(monkeypatch, relay)
    consumer = asyncio.create_task(relay.publish())
    try:
        yield message, relay, wire
        await asyncio.wait_for(relay.drain(consumer), 5)
        await consumer
    finally:
        consumer.cancel()
        with suppress(asyncio.CancelledError):
            await consumer


async def test_each_append_names_the_publication_it_extends(monkeypatch):
    async with stepped(monkeypatch) as (message, relay, wire):
        relay.offer(delta_line(message, 0, "a"))
        await wire.begun()
        for seq in range(1, 6):
            relay.offer(delta_line(message, seq, f"{seq},"))
        await wire.ingested(5)
        wire.finish()
        await wire.begun()
        wire.finish()

    assert wire.chain() == [(0, False, -1), (5, False, 0)]
    assert wire.events[1]["content"] == "1,2,3,4,5,"


async def test_a_replacement_stands_alone_and_the_next_append_extends_it(monkeypatch):
    async with stepped(monkeypatch) as (message, relay, wire):
        relay.offer(delta_line(message, 0, "draft "))
        await wire.begun()
        relay.offer(delta_line(message, 1, "more "))
        relay.offer(delta_line(message, 2, "snapshot ", True))
        relay.offer(delta_line(message, 3, "end"))
        await wire.ingested(3)
        wire.finish()
        await wire.begun()
        relay.offer(delta_line(message, 4, "!"))
        await wire.ingested(4)
        wire.finish()
        await wire.begun()
        wire.finish()

    assert wire.chain() == [(0, False, -1), (3, True, None), (4, False, 3)]
    assert "base_seq" not in wire.events[1]
    assert wire.events[1]["content"] == "snapshot end"


@pytest.mark.parametrize(
    "routing",
    [RoutingOutcome(local_targets=2, delivered=1, failed=1), RoutingOutcome(local_targets=1, delivered=1)],
    ids=["lost-for-one-recipient", "delivered"],
)
async def test_the_chain_follows_what_was_published_not_what_routing_delivered(monkeypatch, routing):
    async with stepped(monkeypatch) as (message, relay, wire):
        relay.offer(delta_line(message, 0, "a"))
        await wire.begun()
        wire.finish(routing)
        relay.offer(delta_line(message, 1, "b"))
        await wire.begun()
        wire.finish()

    assert wire.chain() == [(0, False, -1), (1, False, 0)]


async def test_a_frame_the_redactor_holds_back_does_not_move_the_chain(monkeypatch):
    async with stepped(monkeypatch, REF) as (message, relay, wire):
        relay.offer(delta_line(message, 0, "Hello "))
        await wire.begun()
        relay.offer(delta_line(message, 1, "openrouter/nvidia/nemotron-3.5-su"))
        relay.offer(delta_line(message, 2, "per-vl:free"))
        relay.offer(delta_line(message, 3, ", ok."))
        await wire.ingested(3)
        wire.finish()
        await wire.begun()
        wire.finish()

    assert wire.chain() == [(0, False, -1), (3, False, 0)]
    assert wire.events[1]["content"] == f"{BRAND}, ok."


async def test_an_overflowed_queue_withholds_appends_after_the_lost_frames_until_a_snapshot(monkeypatch):
    lost = 6
    first_after_gap = streaming.QUEUE_SIZE + lost + 1
    async with stepped(monkeypatch) as (message, relay, wire):
        relay.offer(delta_line(message, 0, "a"))
        await wire.begun()
        for seq in range(1, first_after_gap):
            relay.offer(delta_line(message, seq, f"{seq},"))
        assert relay.dropped == lost
        await wire.ingested(streaming.QUEUE_SIZE)
        relay.offer(delta_line(message, first_after_gap, "tail"))
        await wire.ingested(first_after_gap)
        wire.finish()
        await wire.begun()
        wire.finish()
        relay.offer(delta_line(message, first_after_gap + 1, "snapshot", True))
        await wire.ingested(first_after_gap + 1)
        await wire.begun()
        wire.finish()
        relay.offer(delta_line(message, first_after_gap + 2, "!"))
        await wire.ingested(first_after_gap + 2)
        await wire.begun()
        wire.finish()

    assert wire.chain() == [
        (0, False, -1),
        (streaming.QUEUE_SIZE, False, 0),
        (first_after_gap + 1, True, None),
        (first_after_gap + 2, False, first_after_gap + 1),
    ]
    assert all("tail" not in str(event["content"]) for event in wire.events)
