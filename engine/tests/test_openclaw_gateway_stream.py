import asyncio
import json
import sys
from contextlib import contextmanager, suppress
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import pytest
from pydantic import ValidationError
from pywhales import DockerClient

from app.api.websocket import manager
from app.config import get_settings
from app.dao.openclaw_turn_input_dao import TurnInput, openclaw_turn_input_dao
from app.records.chat import ChatSessionRecord
from app.records.gateway_message import GatewayMessageRecord
from app.services import (
    openclaw_gateway_delivery as delivery,
    openclaw_gateway_rpc as rpc,
    openclaw_gateway_stream as streaming,
)
from app.services.realtime_runtime.contracts import RoutingOutcome
from app.services.turn_timing import TurnTimeline
from test_openclaw_gateway_coalescing import IngestProbe, delta_line
from test_openclaw_gateway_rpc import _Turn, no_channel_media, wire_terminal

__all__ = ["no_channel_media"]

REF = "openrouter/nvidia/nemotron-3.5-super-vl:free"
BRAND = get_settings().APP_NAME


@pytest.mark.parametrize("canonical", [False, True])
async def test_web_chunks_arrive_in_order_before_authoritative_done(monkeypatch, tmp_path, canonical):
    turn = _Turn(monkeypatch, tmp_path)
    turn.message.sender_user_id = turn.agent.creator_id
    session = ChatSessionRecord(uuid4(), turn.agent.id, turn.agent.creator_id, is_primary=canonical)
    turn.message.conversation_id = str(session.id)
    timeline = TurnTimeline(turn.message.id, turn.agent.id, None)
    events = []
    release = Event()

    async def send(agent_id, conversation_id, event, *, user_id, send_timeout=None):
        if event["type"] == "chunk":
            assert send_timeout == delivery.CHUNK_SEND_TIMEOUT_SECONDS
        assert agent_id == str(turn.agent.id)
        assert conversation_id == turn.message.conversation_id
        assert user_id == str(turn.agent.creator_id)
        events.append(event)
        if event["type"] == "chunk" and event["content"] == "replacement":
            release.set()
        return RoutingOutcome()

    @contextmanager
    def execute(_container, argv, *, stream, timeout):
        assert stream is True
        assert timeout == 960
        payload = json.loads((tmp_path / argv[-1].split("/")[-1]).read_text())
        assert payload["version"] == 2
        assert payload["stream"] is True

        def chunks():
            first = json.dumps({"kind": "delta", "messageId": turn.message_id, "seq": 0, "text": "a"})
            second = json.dumps(
                {"kind": "delta", "messageId": turn.message_id, "seq": 2, "text": "replacement", "replace": True}
            )
            data = (first + "\nnot json\n" + second + "\n").encode()
            yield "stdout", data[:17]
            yield "stderr", b"ignored diagnostic\n"
            yield "stdout", data[17:]
            assert release.wait(5), "chunks must reach the socket while exec is still running"
            yield "stdout", wire_terminal(turn.message_id).encode()

        yield chunks()

    monkeypatch.setattr(
        openclaw_turn_input_dao, "load", AsyncMock(return_value=TurnInput(session, False, False, False, ()))
    )
    monkeypatch.setattr(manager, "send_to_session", send)
    monkeypatch.setattr(rpc, "_execute", lambda *_: pytest.fail("web must use streaming exec"))
    monkeypatch.setattr(rpc, "_policy", streaming.EXEC_POLICY)
    monkeypatch.setattr(
        "app.services.agent_manager.agent_manager.docker_client",
        SimpleNamespace(
            container=SimpleNamespace(
                execute=execute, inspect=lambda _: SimpleNamespace(state=SimpleNamespace(running=True))
            )
        ),
    )

    outcome = await asyncio.wait_for(rpc.execute_gateway_turn(turn.agent, turn.message, timing=timeline), 5)
    assert isinstance(outcome, rpc.TerminalOutcome)
    assistant_id = uuid4()
    turn.message.result = outcome.text
    await delivery.publish_report(turn.agent, delivery.RecordedReport(turn.message, assistant_id))

    assert [event["type"] for event in events[:-1]] == ["chunk"] * (len(events) - 1)
    assert events[-1]["type"] == "done"
    # The replacement may supersede the append before it was published; either way the latest snapshot arrives last.
    assert [(event["seq"], event["content"], event["replace"]) for event in events[:-1]] in (
        [(2, "replacement", True)],
        [(0, "a", False), (2, "replacement", True)],
    )
    assert all(event["turn_id"] == turn.message_id for event in events)
    assert events[-1]["message_id"] == str(assistant_id) != turn.message_id
    assert events[-1]["content"] == "answer"
    assert "first_delta" in timeline.marks


@pytest.mark.parametrize("origin", ["slack", "whatsapp", "agent", "missing", "burst", "canonical_im"])
async def test_im_and_nonweb_turns_use_final_only_exec(monkeypatch, tmp_path, origin):
    turn = _Turn(monkeypatch, tmp_path)
    canonical = origin in {"burst", "canonical_im"}
    session = (
        ChatSessionRecord(uuid4(), turn.agent.id, turn.agent.creator_id, is_primary=True)
        if canonical
        else ChatSessionRecord(uuid4(), turn.agent.id, turn.agent.creator_id, source_channel=origin)
    )
    turn.message.conversation_id = str(session.id)
    turn.message.routing_reason = "selected_model"
    turn_input = TurnInput(
        None if origin == "missing" else session, origin == "burst", origin == "canonical_im", False, ()
    )
    monkeypatch.setattr(openclaw_turn_input_dao, "load", AsyncMock(return_value=turn_input))
    outcome = await turn.run()
    assert isinstance(outcome, rpc.TerminalOutcome)
    assert turn.executed == 1


def test_a_provider_turn_on_the_canonical_session_shared_with_web_stays_final_only():
    canonical = ChatSessionRecord(uuid4(), uuid4(), uuid4(), is_primary=True)
    web = TurnInput(canonical, False, False, False, ())
    provider = TurnInput(canonical, False, True, False, ())
    personal = TurnInput(canonical, True, False, False, ())
    assert [streaming.streams_to_web(turn_input) for turn_input in (web, provider, personal)] == [True, False, False]


@pytest.mark.parametrize(
    ("kind", "personal", "im", "streams"),
    [
        ("none", True, True, False),
        ("slack", False, False, False),
        ("web", False, False, True),
        ("web", True, True, True),
        ("group", True, True, True),
        ("canonical", False, False, True),
        ("canonical", True, False, False),
        ("canonical", False, True, False),
        ("canonical", True, True, False),
    ],
)
def test_streaming_reads_personal_and_im_origin_only_for_a_canonical_session(kind, personal, im, streams):
    agent_id, user_id = uuid4(), uuid4()
    sessions = {
        "none": None,
        "slack": ChatSessionRecord(uuid4(), agent_id, user_id, source_channel="slack"),
        "web": ChatSessionRecord(uuid4(), agent_id, user_id),
        "group": ChatSessionRecord(uuid4(), agent_id, user_id, is_primary=True, is_group=True),
        "canonical": ChatSessionRecord(uuid4(), agent_id, user_id, is_primary=True),
    }
    assert streaming.streams_to_web(TurnInput(sessions[kind], personal, im, False, ())) is streams


@pytest.mark.parametrize("attempts", [1, 3])
async def test_every_dispatch_attempt_loads_the_turn_input_once(monkeypatch, tmp_path, attempts):
    turn = _Turn(monkeypatch, tmp_path)
    session = ChatSessionRecord(uuid4(), turn.agent.id, turn.agent.creator_id, is_primary=True)
    turn.message.conversation_id = str(session.id)
    load = AsyncMock(return_value=TurnInput(session, False, False, False, ()))
    versions = []

    def execute(*args):
        versions.append(json.loads((tmp_path / args[-2]).read_text())["version"])
        return wire_terminal(turn.message_id)

    monkeypatch.setattr(openclaw_turn_input_dao, "load", load)
    monkeypatch.setattr(rpc, "response_guard", AsyncMock(return_value=None))
    monkeypatch.setattr(rpc.DeltaRelay, "execute", execute)
    for attempt in range(1, attempts + 1):
        outcome = await rpc.execute_gateway_turn(turn.agent, turn.message, attempt=attempt)
        assert isinstance(outcome, rpc.TerminalOutcome)
    assert load.await_args_list == [call(turn.message)] * attempts
    assert versions == [2] * attempts


async def test_turn_input_failure_prevents_dispatch_without_a_fallback(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    turn.message.conversation_id = str(uuid4())
    load = AsyncMock(side_effect=RuntimeError("projection read failed"))
    monkeypatch.setattr(openclaw_turn_input_dao, "load", load)
    monkeypatch.setattr(
        rpc.DeltaRelay, "execute", lambda *_: pytest.fail("a failed read must not fall back to streaming")
    )
    outcome = await turn.run()
    assert outcome == rpc.NotAdmittedOutcome(turn.message_id, "not_submitted", "prepare_failed", None)
    assert turn.executed == 0
    assert load.await_count == 1
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


async def test_overflow_bounds_scheduled_callbacks_and_drops_without_blocking():
    message = GatewayMessageRecord(uuid4(), uuid4(), "hello")
    relay = streaming.DeltaRelay(message, None)

    def flood():
        for _ in range(streaming.QUEUE_SIZE + 100):
            relay.offer("{}")

    await asyncio.wait_for(asyncio.to_thread(flood), 5)
    assert relay.dropped == 100
    # A thread that finishes before the loop watches it hands back its result without a loop turn, so the callbacks
    # `offer` scheduled may not have run yet. This marker queues behind all of them.
    scheduled = asyncio.Event()
    relay.loop.call_soon(scheduled.set)
    await asyncio.wait_for(scheduled.wait(), 5)
    assert relay.queue.qsize() == streaming.QUEUE_SIZE
    relay.finish()
    await asyncio.wait_for(relay.publish(), 5)


async def test_exec_retains_strict_final_when_delta_queue_overflows(monkeypatch):
    message = GatewayMessageRecord(uuid4(), uuid4(), "hello")
    relay = streaming.DeltaRelay(message, None)

    @contextmanager
    def execute(*_args, **_kwargs):
        yield iter(
            [
                ("stdout", b"{}\n" * (streaming.QUEUE_SIZE + 100)),
                ("stdout", wire_terminal(str(message.id)).encode() + b"\n"),
            ]
        )

    monkeypatch.setattr(
        "app.services.agent_manager.agent_manager.docker_client",
        SimpleNamespace(container=SimpleNamespace(execute=execute)),
    )
    output = await asyncio.to_thread(relay.execute, "fake-container", "fake-payload", Event())
    assert isinstance(rpc._parse_outcome(output, str(message.id)), rpc.TerminalOutcome)
    assert relay.dropped == 101
    relay.finish()
    await relay.publish()


async def test_socket_failure_cannot_fail_live_notification(monkeypatch):
    async def disconnected(*_args, **_kwargs):
        raise RuntimeError("socket closed")

    monkeypatch.setattr(manager, "send_to_session", disconnected)
    message = GatewayMessageRecord(uuid4(), uuid4(), "hello", conversation_id=str(uuid4()))
    delta = streaming.Published(seq=0, text="hello", replace=False, base_seq=-1)
    await delivery.publish_chunk(message, delta)


async def test_a_continuity_field_from_the_guest_is_refused_and_never_published(monkeypatch):
    # Given a guest line that names its own base_seq ahead of a genuine delta.
    message = GatewayMessageRecord(uuid4(), uuid4(), "hello", conversation_id=str(uuid4()))
    events: list[dict[str, object]] = []

    async def send(_agent_id, _conversation_id, event, *, user_id, send_timeout=None):
        events.append(event)
        return RoutingOutcome()

    monkeypatch.setattr(manager, "send_to_session", send)
    forged = json.dumps({"kind": "delta", "messageId": str(message.id), "seq": 0, "text": "forged", "base_seq": 99})
    relay = streaming.DeltaRelay(message, None)
    # When the relay ingests both and publishes.
    relay.offer(forged)
    relay.offer(delta_line(message, 0, "genuine"))
    await asyncio.sleep(0)  # let the loop run the scheduled queue puts before completion is signalled
    relay.finish()
    await asyncio.wait_for(relay.publish(), 5)
    # Then only the genuine delta is published, with the base the relay itself derived, and the guest model stays strict.
    assert [(event["content"], event["seq"], event["base_seq"]) for event in events] == [("genuine", 0, -1)]
    with pytest.raises(ValidationError):
        streaming.GatewayDelta.model_validate_json(forged)


async def test_installed_pywhales_stream_consumes_isolated_cli(monkeypatch):
    message = GatewayMessageRecord(uuid4(), uuid4(), "hello")
    output = "{}\n" + wire_terminal(str(message.id)) + "\n"
    client = DockerClient(
        client_call=[sys.executable, "-c", f"import sys; sys.stdout.write({output!r})"],
        inherit_environment=False,
    )
    monkeypatch.setattr("app.services.agent_manager.agent_manager.docker_client", client)
    relay = streaming.DeltaRelay(message, None)
    result = await asyncio.to_thread(relay.execute, "isolated-cli", "unused-payload", Event())
    assert isinstance(rpc._parse_outcome(result, str(message.id)), rpc.TerminalOutcome)
    relay.finish()
    await relay.publish()


async def test_streaming_cancellation_drains_worker_before_payload_cleanup(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    turn.message.conversation_id = str(uuid4())
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()

    def web(_turn):
        return True

    def execute(_self, _container, payload, cancel):
        loop.call_soon_threadsafe(started.set)
        assert cancel.wait(5)
        loop.call_soon_threadsafe(cancelled.set)
        assert release.wait(5)
        assert (tmp_path / payload).exists()
        return wire_terminal(turn.message_id)

    monkeypatch.setattr(rpc, "streams_to_web", web)
    monkeypatch.setattr(streaming.DeltaRelay, "execute", execute)
    task = asyncio.create_task(turn.run())
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await asyncio.wait_for(cancelled.wait(), 5)
        task.cancel()
        assert not task.done()
        assert len(list(tmp_path.glob(".maraclaw-rpc-*.json"))) == 1
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert not list(tmp_path.glob(".maraclaw-rpc-*.json"))


async def test_configured_model_id_split_across_deltas_never_reaches_the_socket(monkeypatch, tmp_path):
    turn = _Turn(monkeypatch, tmp_path)
    turn.message.conversation_id = str(uuid4())
    turn.message.guest_model_ref = REF
    events = []
    delivered = Event()
    pieces = ["Running on openrouter/nv", "idia/nemotron-3.5-su", "per-vl:fr", "ee, ok."]

    web = TurnInput(ChatSessionRecord(uuid4(), turn.agent.id, turn.agent.creator_id), False, False, False, ())

    async def send(_agent_id, _conversation_id, event, *, user_id, send_timeout=None):
        assert send_timeout == delivery.CHUNK_SEND_TIMEOUT_SECONDS
        events.append(event)
        if event["content"].endswith("ok."):
            delivered.set()
        return RoutingOutcome()

    @contextmanager
    def execute(_container, _argv, *, stream, timeout):
        lines = [
            json.dumps({"kind": "delta", "messageId": turn.message_id, "seq": seq, "text": piece})
            for seq, piece in enumerate(pieces)
        ]

        def chunks():
            yield "stdout", ("\n".join(lines) + "\n").encode()
            assert delivered.wait(5), "every delta must reach the socket before the terminal outcome"
            yield "stdout", wire_terminal(turn.message_id).encode()

        yield chunks()

    monkeypatch.setattr(openclaw_turn_input_dao, "load", AsyncMock(return_value=web))
    monkeypatch.setattr(manager, "send_to_session", send)
    monkeypatch.setattr(rpc, "_policy", streaming.EXEC_POLICY)
    monkeypatch.setattr(
        "app.services.agent_manager.agent_manager.docker_client",
        SimpleNamespace(
            container=SimpleNamespace(
                execute=execute, inspect=lambda _: SimpleNamespace(state=SimpleNamespace(running=True))
            )
        ),
    )

    assert isinstance(await asyncio.wait_for(turn.run(), 5), rpc.TerminalOutcome)

    contents = [event["content"] for event in events if event["type"] == "chunk"]
    assert "".join(contents) == f"Running on {BRAND}, ok."
    assert not [c for c in contents if any(word in c.lower() for word in ("openrouter", "nvidia", "nemotron", "super"))]


async def test_dropped_delta_withholds_appends_until_a_snapshot_resynchronizes(monkeypatch):
    message = GatewayMessageRecord(uuid4(), uuid4(), "hello", conversation_id=str(uuid4()), guest_model_ref=REF)
    events = []

    async def send(_agent_id, _conversation_id, event, *, user_id, send_timeout=None):
        assert send_timeout == delivery.CHUNK_SEND_TIMEOUT_SECONDS
        events.append((event["seq"], event["content"], event["replace"]))
        return RoutingOutcome()

    monkeypatch.setattr(manager, "send_to_session", send)
    relay = streaming.DeltaRelay(message, None)
    deltas = [(0, "safe ", False), (2, "uper-vl:free tail", False), (3, f"snapshot {REF} end ", True), (4, "!", False)]

    for seq, text, replace in deltas:
        relay.offer(
            json.dumps({"kind": "delta", "messageId": str(message.id), "seq": seq, "text": text, "replace": replace})
        )
    await asyncio.sleep(0)  # let the loop run the scheduled queue puts before completion is signalled
    relay.finish()
    await asyncio.wait_for(relay.publish(), 5)

    # All four were queued before the first publication, so the snapshot supersedes the append and the "!" joins it.
    assert events == [(4, f"snapshot {BRAND} end !", True)]


async def test_chunk_timing_counts_failed_publications_and_keeps_the_slowest(monkeypatch):
    message = GatewayMessageRecord(uuid4(), uuid4(), "hello", conversation_id=str(uuid4()))
    timeline = TurnTimeline(message.id, message.agent_id, None)
    relay = streaming.DeltaRelay(message, timeline)
    probe = IngestProbe(monkeypatch, relay)
    now = 100.0
    in_flight, release = asyncio.Event(), asyncio.Event()
    sends = 0

    async def send(_agent_id, _conversation_id, _event, *, user_id, send_timeout=None):
        nonlocal now, sends
        sends += 1
        if sends == 1:
            now += 0.25
            in_flight.set()
            await release.wait()
            return RoutingOutcome()
        now += 0.75
        raise RuntimeError("socket closed")

    monkeypatch.setattr(manager, "send_to_session", send)
    monkeypatch.setattr(streaming, "monotonic", lambda: now)
    consumer = asyncio.create_task(relay.publish())
    try:
        relay.offer(delta_line(message, 0, "first "))
        await asyncio.wait_for(in_flight.wait(), 5)
        relay.offer(delta_line(message, 1, "second"))
        await probe.ingested(1)

        release.set()
        await asyncio.wait_for(relay.drain(consumer), 5)
        await consumer
    finally:
        consumer.cancel()
        with suppress(asyncio.CancelledError):
            await consumer

    assert sends == 2
    assert (timeline.chunks_published, timeline.chunks_dropped, timeline.slowest_chunk_ms) == (2, 1, 750)


async def test_chunk_timing_counts_a_publication_that_raised(monkeypatch):
    message = GatewayMessageRecord(uuid4(), uuid4(), "hello", conversation_id=str(uuid4()))
    timeline = TurnTimeline(message.id, message.agent_id, None)
    relay = streaming.DeltaRelay(message, timeline)

    async def broken(_message, _delta):
        raise RuntimeError("publication failed")

    monkeypatch.setattr(delivery, "publish_chunk", broken)
    relay.offer(delta_line(message, 0, "x"))
    await asyncio.sleep(0)  # let the loop run the scheduled queue put before completion is signalled
    relay.finish()

    with pytest.raises(ExceptionGroup):
        await asyncio.wait_for(relay.publish(), 5)

    assert (timeline.chunks_published, timeline.chunks_dropped) == (1, 1)


DROPPED_BY_ROUTING = {
    "failed": RoutingOutcome(local_targets=2, delivered=1, failed=1),
    "evicted": RoutingOutcome(local_targets=2, delivered=1, evicted=1),
    "skipped": RoutingOutcome(local_targets=2, delivered=1, skipped=1),
    "remote": RoutingOutcome(local_targets=1, delivered=1, remote_instances=2, remote_publish_errors=1),
    "delivered": RoutingOutcome(local_targets=1, delivered=1, remote_instances=1),
    "refused": RoutingOutcome(local_targets=1),
    "unheard": RoutingOutcome(),
}


@pytest.mark.parametrize(
    ("routing", "dropped"),
    [
        ("raised", 1),
        ("failed", 1),
        ("evicted", 1),
        ("skipped", 1),
        ("remote", 1),
        ("delivered", 0),
        ("refused", 0),
        ("unheard", 0),
    ],
)
async def test_chunk_timing_counts_lost_chunks_as_dropped_but_not_unheard_ones(monkeypatch, routing, dropped):
    message = GatewayMessageRecord(uuid4(), uuid4(), "hello", conversation_id=str(uuid4()))
    timeline = TurnTimeline(message.id, message.agent_id, None)
    relay = streaming.DeltaRelay(message, timeline)

    async def send(_agent_id, _conversation_id, _event, *, user_id, send_timeout=None):
        if routing == "raised":
            raise RuntimeError("routing failed")
        return DROPPED_BY_ROUTING[routing]

    monkeypatch.setattr(manager, "send_to_session", send)
    relay.offer(delta_line(message, 0, "x"))
    scheduled = asyncio.Event()
    relay.loop.call_soon(scheduled.set)  # queues behind the put that `offer` scheduled
    await asyncio.wait_for(scheduled.wait(), 5)
    relay.finish()
    await asyncio.wait_for(relay.publish(), 5)

    assert (timeline.chunks_published, timeline.chunks_dropped) == (1, dropped)
