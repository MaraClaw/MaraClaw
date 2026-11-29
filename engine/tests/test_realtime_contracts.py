import asyncio
import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import override
from unittest.mock import AsyncMock, MagicMock, Mock, call

import pytest
from fastapi import WebSocket
from starlette.types import Message

from app.api import websocket
from app.core.json_types import json_loads_object, object_attr
from app.services.realtime_runtime import router
from app.services.realtime_runtime.chat_authorization import DeliveryVerdict
from app.services.realtime_runtime.contracts import LocalDeliverer, RoutingOutcome, encode_session_member
from app.services.realtime_runtime.fanout import LOCAL_FANOUT_CONCURRENCY
from loop_clock_fixtures import SETTLE_TURNS, freeze_loop_clock


@pytest.mark.parametrize("encoding", ["mapping", "text", "bytes", "bytearray"])
@pytest.mark.parametrize("routing", [{}, {"session_id": None, "user_id": None}, {"session_id": "", "user_id": ""}])
async def test_delivery_preserves_optional_routing_and_dynamic_messages(
    encoding: str, routing: dict[str, object]
) -> None:
    message = {"type": "custom", "nested": {"items": [1, None, False]}, "extra": "value"}
    envelope = {"agent_id": "agent-not-a-uuid", "message": message, **routing, "future": [1, 2]}
    text = json.dumps(envelope)
    formats: dict[str, object] = {
        "mapping": envelope,
        "text": text,
        "bytes": text.encode(),
        "bytearray": bytearray(text.encode()),
    }
    delivered: list[dict[str, object]] = []

    async def deliver(
        *, agent_id: str, payload: dict[str, object], session_id: str | None, user_id: str | None
    ) -> None:
        delivered.append({"agent_id": agent_id, "payload": payload, "session_id": session_id, "user_id": user_id})

    callback: LocalDeliverer = deliver
    await router.RealtimeRouter._deliver_message(formats[encoding], callback)

    assert delivered == [
        {
            "agent_id": "agent-not-a-uuid",
            "payload": message,
            "session_id": routing.get("session_id"),
            "user_id": routing.get("user_id"),
        }
    ]


@pytest.mark.parametrize(
    "envelope",
    [
        {"agent_id": 7, "message": {"type": "custom"}},
        {"agent_id": None, "message": [1, 2], "session_id": False},
        {"agent_id": "agent", "message": None, "user_id": 9},
        {"agent_id": "agent", "message": "scalar", "origin_instance_id": ["ignored"]},
    ],
)
async def test_delivery_keeps_legacy_field_value_acceptance(envelope: dict[str, object]) -> None:
    delivered: list[dict[str, object]] = []

    async def deliver(**kwargs: object) -> None:
        delivered.append(kwargs)

    await router.RealtimeRouter._deliver_message(envelope, deliver)

    assert delivered == [
        {
            "agent_id": envelope["agent_id"],
            "payload": envelope["message"],
            "session_id": envelope.get("session_id"),
            "user_id": envelope.get("user_id"),
        }
    ]


@pytest.mark.parametrize(
    ("raw", "error_type"),
    [
        (b"{", json.JSONDecodeError),
        (b"\xff", UnicodeDecodeError),
        ("[]", KeyError),
        ("null", KeyError),
        ([], KeyError),
        ({}, KeyError),
        ({"agent_id": "agent"}, KeyError),
        ({"message": {}}, KeyError),
        ({"agent_id": "agent", "message": {}, "extra": object()}, KeyError),
    ],
)
async def test_malformed_delivery_is_logged_without_invoking_callback(
    monkeypatch: pytest.MonkeyPatch, raw: object, error_type: type[Exception]
) -> None:
    errors: list[Exception] = []

    def warning(_template: str, error: Exception) -> None:
        errors.append(error)

    deliver = AsyncMock()
    monkeypatch.setattr(router.logger, "warning", warning)

    await router.RealtimeRouter._deliver_message(raw, deliver)

    deliver.assert_not_awaited()
    assert len(errors) == 1
    assert isinstance(errors[0], error_type)


async def test_callback_failure_remains_contained(monkeypatch: pytest.MonkeyPatch) -> None:
    warning = Mock()
    deliver = AsyncMock(side_effect=RuntimeError("callback failed"))
    monkeypatch.setattr(router.logger, "warning", warning)

    await router.RealtimeRouter._deliver_message({"agent_id": "agent", "message": {}}, deliver)

    deliver.assert_awaited_once_with(agent_id="agent", payload={}, session_id=None, user_id=None)
    warning.assert_called_once()


async def test_presence_preserves_partial_hashes_empty_strings_and_stale_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hashes: dict[str, dict[str | bytes, str | bytes]] = {
        "realtime:ws:conn:partial": {
            b"instance_id": b"remote",
            b"session_id": b"",
            b"user_id": b"",
            b"future": b"kept",
        },
        "realtime:ws:conn:session": {"session_id": " session "},
        "realtime:ws:conn:stale": {},
    }
    remove = AsyncMock()
    read = Mock()
    pipe = MagicMock()
    pipe.hgetall = read
    pipe.__aenter__ = AsyncMock(return_value=pipe)
    pipe.__aexit__ = AsyncMock(return_value=False)
    pipe.execute = AsyncMock(side_effect=lambda: [hashes[queued.args[0]] for queued in read.call_args_list])
    store = SimpleNamespace(
        smembers=AsyncMock(return_value={b"partial", "session", "stale"}),
        pipeline=Mock(return_value=pipe),
        srem=remove,
    )
    monkeypatch.setattr(router, "get_redis", AsyncMock(return_value=store))
    instance = router.RealtimeRouter()

    records = await instance._list_presence("agent")

    assert {tuple(sorted(record.items())) for record in records} == {
        (("future", "kept"), ("instance_id", "remote"), ("session_id", ""), ("user_id", "")),
        (("session_id", " session "),),
    }
    remove.assert_awaited_once_with("realtime:ws:agent:agent", "stale")
    store.pipeline.assert_called_once()
    assert read.call_count == 3


@pytest.mark.parametrize(("session_id", "user_id"), [(None, None), ("", ""), ("session", "user")])
async def test_registration_writes_string_presence_with_existing_ttl(
    monkeypatch: pytest.MonkeyPatch, session_id: str | None, user_id: str | None
) -> None:
    socket = WebSocket({"type": "websocket", "headers": []}, AsyncMock(), AsyncMock())
    pipe = MagicMock()
    write_hash = Mock()
    expire = Mock()
    pipe.hset = write_hash
    pipe.expire = expire
    pipe.__aenter__ = AsyncMock(return_value=pipe)
    pipe.__aexit__ = AsyncMock(return_value=False)
    pipe.execute = AsyncMock(return_value=[1])  # the last result counts the user's live sockets: this one
    add_member = Mock()
    pipe.zadd = add_member
    store = SimpleNamespace(pipeline=Mock(return_value=pipe))
    monkeypatch.setattr(router, "get_redis", AsyncMock(return_value=store))
    monkeypatch.setattr(router, "_wall_clock", lambda: 1000.0)
    instance = router.RealtimeRouter()
    instance.instance_id = "replica"

    connection_id = await instance.register_connection(
        agent_id="agent", websocket=socket, session_id=session_id, user_id=user_id
    )

    connection_key = f"realtime:ws:conn:{connection_id}"
    write_hash.assert_has_calls(
        [
            call(connection_key, "agent_id", "agent"),
            call(connection_key, "session_id", session_id or ""),
            call(connection_key, "user_id", user_id or ""),
            call(connection_key, "instance_id", "replica"),
        ]
    )
    assert write_hash.call_count == 4
    session_key = f"realtime:ws:session:agent:{session_id or ''}"
    expire.assert_has_calls([call(connection_key, 180), call("realtime:ws:agent:agent", 180), call(session_key, 180)])
    # The session index holds the connection until the same TTL after this write, as its own score.
    member = encode_session_member(
        connection_id,
        {"agent_id": "agent", "session_id": session_id or "", "user_id": user_id or "", "instance_id": "replica"},
    )
    session_entry = call(session_key, {member: 1180.0})
    if user_id is not None and user_id != "":
        # The user index holds the connection under its own expiry too, so a dead process stops counting.
        user_key = f"realtime:ws:user:{user_id}"
        assert add_member.call_args_list == [session_entry, call(user_key, {connection_id: 1180.0})]
        expire.assert_has_calls([call(user_key, 180)])
    else:
        assert add_member.call_args_list == [session_entry]
    assert object_attr(socket.state, "realtime_connection_id") == connection_id


async def test_routing_is_local_first_and_publishes_once_per_matching_remote(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    published: list[tuple[str, str]] = []
    frames: list[Message] = []

    async def receive() -> Message:
        return {"type": "websocket.connect"}

    async def send(frame: Message) -> None:
        if frame["type"] == "websocket.send":
            events.append("local")
            frames.append(frame)

    socket = WebSocket({"type": "websocket", "headers": []}, receive, send)
    await socket.accept()
    instance = router.RealtimeRouter()
    instance.instance_id = "local"

    async def authorize(
        _socket: WebSocket, _agent: str, _session: str | None, acl_version: str | None = None, *, wait_seconds: float
    ) -> DeliveryVerdict:
        assert acl_version is None  # an ordinary session reads no ACL version
        assert wait_seconds == router.DEFAULT_AUTHORIZATION_WAIT_SECONDS
        events.append("authorize")
        return DeliveryVerdict.ALLOWED

    async def presence(_agent: str, _session: str, _user: str | None, _with_acl_version: bool) -> router.PresenceLookup:
        events.append("presence")
        return router.PresenceLookup({"remote": 2})

    async def publish(channel: str, payload: str) -> int:
        events.append("publish")
        published.append((channel, payload))
        return 1

    monkeypatch.setattr(router, "authorize_chat_delivery", authorize)
    monkeypatch.setattr(instance, "_session_lookup", presence)
    monkeypatch.setattr(router, "get_redis", AsyncMock(return_value=SimpleNamespace(publish=publish)))
    message: dict[str, object] = {"type": "custom", "data": [None, {"nested": True}]}

    await instance.route_message(
        agent_id="agent",
        message=message,
        local_connections=[(socket, "session", "user"), (socket, "other", "user")],
        session_id="session",
        user_id="user",
    )

    # Presence runs alongside the local send; remote publication waits for both.
    assert sorted(events) == ["authorize", "local", "presence", "publish"]
    assert events.index("authorize") < events.index("local") < events.index("publish")
    assert events.index("presence") < events.index("publish")
    assert len(frames) == 1
    assert [(channel, json_loads_object(payload)) for channel, payload in published] == [
        (
            "realtime:ws:instance:remote",
            {
                "agent_id": "agent",
                "message": message,
                "session_id": "session",
                "user_id": "user",
                "origin_instance_id": "local",
            },
        )
    ]


class Peer:
    """An accepted socket that records its frames; ``stalled`` never completes a text send, ``stall_close`` a close."""

    def __init__(self, *, stalled: bool = False, stall_close: bool = False) -> None:
        self.frames: list[Message] = []
        self.closes: list[int] = []
        self.close_cancelled = False
        self.stalled = stalled
        self.stall_close = stall_close
        self.socket = WebSocket({"type": "websocket", "headers": []}, self._receive, self._send)

    async def _receive(self) -> Message:
        return {"type": "websocket.connect"}

    async def _send(self, frame: Message) -> None:
        if frame["type"] == "websocket.send" and self.stalled:
            await asyncio.Event().wait()
        if frame["type"] == "websocket.close":
            self.closes.append(frame["code"])
            if self.stall_close:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.close_cancelled = True
                    raise
        self.frames.append(frame)

    async def accepted(self) -> WebSocket:
        await self.socket.accept()
        self.frames.clear()
        return self.socket


class Observer:
    """A ``SendObserver`` that records what the router hands back and evicts on the first timeout."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, WebSocket]] = []
        self.evicted: list[WebSocket] = []
        self.refusals: list[tuple[WebSocket, int]] = []

    def is_live(self, websocket: WebSocket) -> bool:
        self.calls.append(("is_live", websocket))
        return websocket not in self.evicted

    def sent(self, websocket: WebSocket) -> None:
        self.calls.append(("sent", websocket))

    def timed_out(self, agent_id: str, websocket: WebSocket) -> bool:
        assert agent_id == "agent"
        self.calls.append(("timed_out", websocket))
        self.evicted.append(websocket)
        return True

    def refused(self, agent_id: str, websocket: WebSocket, close_code: int) -> None:
        assert agent_id == "agent"
        self.calls.append(("refused", websocket))
        self.refusals.append((websocket, close_code))


async def test_routing_returns_its_outcome_counts_remote_publish_errors_and_keeps_no_socket_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy, stalled, revoked = (
        await Peer().accepted(),
        await Peer(stalled=True).accepted(),
        await Peer().accepted(),
    )
    instance = router.RealtimeRouter()
    instance.instance_id = "local"
    published: list[str] = []
    warnings: list[str] = []

    async def authorize(
        socket: WebSocket, _agent: str, _session: str | None, acl_version: str | None = None, *, wait_seconds: float
    ) -> DeliveryVerdict:
        return DeliveryVerdict.FORBIDDEN if socket is revoked else DeliveryVerdict.ALLOWED

    async def presence(_agent: str, _session: str, _user: str | None, _with_acl_version: bool) -> router.PresenceLookup:
        return router.PresenceLookup({"up": 1, "down": 1})

    async def publish(channel: str, _payload: str) -> int:
        published.append(channel)
        if channel.endswith(":down"):
            raise ConnectionError("instance channel unavailable")
        return 1

    monkeypatch.setattr(router, "authorize_chat_delivery", authorize)
    monkeypatch.setattr(instance, "_session_lookup", presence)
    monkeypatch.setattr(router, "get_redis", AsyncMock(return_value=SimpleNamespace(publish=publish)))
    monkeypatch.setattr(router, "logger", SimpleNamespace(debug=lambda _message: None, warning=warnings.append))
    observer = Observer()
    state_before = dict(vars(instance))

    outcome = await asyncio.wait_for(
        instance.route_message(
            agent_id="agent",
            message={"type": "chunk", "seq": 0},
            local_connections=[(socket, "session", "user") for socket in (healthy, stalled, revoked)],
            session_id="session",
            send_timeout=0.0,
            observer=observer,
        ),
        5,
    )

    assert outcome == RoutingOutcome(
        local_targets=3, delivered=1, failed=1, evicted=1, remote_instances=2, remote_publish_errors=1
    )
    assert outcome.dropped
    assert outcome.retryable_drop
    assert sorted(published) == ["realtime:ws:instance:down", "realtime:ws:instance:up"]
    assert any("ConnectionError" in warning for warning in warnings)
    # The stalled socket went back to its owner; the router remembers nothing about any socket.
    assert sorted(name for name, socket in observer.calls if socket is stalled) == ["is_live", "timed_out"]
    assert sorted(name for name, socket in observer.calls if socket is healthy) == ["is_live", "sent"]
    # A revoked socket counts nowhere in the outcome; only its owner hears of it.
    assert [name for name, socket in observer.calls if socket is revoked] == ["refused"]
    assert vars(instance) == state_before


async def test_a_skipped_socket_counts_as_dropped_and_a_revoked_one_goes_back_to_its_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    viewers = {
        DeliveryVerdict.ALLOWED: await Peer().accepted(),
        DeliveryVerdict.SKIPPED: await Peer().accepted(),
        DeliveryVerdict.UNAUTHENTICATED: await Peer().accepted(),
        DeliveryVerdict.FORBIDDEN: await Peer().accepted(),
    }
    verdicts = {socket: verdict for verdict, socket in viewers.items()}
    waits: list[float] = []
    instance = router.RealtimeRouter()
    instance.instance_id = "local"

    async def authorize(
        socket: WebSocket, _agent: str, _session: str | None, acl_version: str | None = None, *, wait_seconds: float
    ) -> DeliveryVerdict:
        waits.append(wait_seconds)
        return verdicts[socket]

    async def presence(_agent: str, _session: str, _user: str | None, _with_acl_version: bool) -> router.PresenceLookup:
        return router.PresenceLookup({})

    monkeypatch.setattr(router, "authorize_chat_delivery", authorize)
    monkeypatch.setattr(instance, "_session_lookup", presence)
    observer = Observer()

    outcome = await instance.route_message(
        agent_id="agent",
        message={"type": "chunk", "seq": 0},
        local_connections=[(socket, "session", "user") for socket in viewers.values()],
        session_id="session",
        observer=observer,
    )

    assert outcome == RoutingOutcome(local_targets=4, delivered=1, skipped=1)
    assert outcome.dropped
    assert outcome.retryable_drop
    assert waits == [router.CHUNK_AUTHORIZATION_WAIT_SECONDS] * 4
    # The router closes nothing itself: each revoked socket goes to its owner once, with the code of its verdict.
    assert sorted(observer.refusals, key=lambda refusal: refusal[1]) == [
        (viewers[DeliveryVerdict.UNAUTHENTICATED], 4001),
        (viewers[DeliveryVerdict.FORBIDDEN], 4003),
    ]
    assert not [name for name, socket in observer.calls if socket is viewers[DeliveryVerdict.SKIPPED]]


@pytest.mark.parametrize("listener", ["none", "revoked"])
async def test_an_event_nobody_may_receive_is_not_dropped(monkeypatch: pytest.MonkeyPatch, listener: str) -> None:
    instance = router.RealtimeRouter()
    instance.instance_id = "local"
    socket = await Peer().accepted()

    async def refuse(
        _socket: WebSocket, _agent: str, _session: str | None, acl_version: str | None = None, *, wait_seconds: float
    ) -> DeliveryVerdict:
        return DeliveryVerdict.FORBIDDEN

    async def presence(_agent: str, _session: str, _user: str | None, _with_acl_version: bool) -> router.PresenceLookup:
        return router.PresenceLookup({})

    monkeypatch.setattr(router, "authorize_chat_delivery", refuse)
    monkeypatch.setattr(instance, "_session_lookup", presence)

    outcome = await instance.route_message(
        agent_id="agent",
        message={"type": "chunk", "seq": 0},
        local_connections=[] if listener == "none" else [(socket, "session", "user")],
        session_id="session",
        observer=Observer(),
    )

    assert outcome == RoutingOutcome(local_targets=0 if listener == "none" else 1)
    assert not outcome.dropped
    assert not outcome.retryable_drop


async def test_eviction_closes_once_with_its_own_code_in_a_bounded_task_the_manager_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(websocket, "EVICTION_CLOSE_TIMEOUT_SECONDS", 0.0)  # expires at the close's first suspension
    threshold = websocket.STALLED_SEND_EVICTION_THRESHOLD
    manager = websocket.ConnectionManager()
    peer = Peer(stall_close=True)
    socket = await peer.accepted()
    manager.active_connections["agent"] = [(socket, "session", "user")]

    evictions = [manager.timed_out("agent", socket) for _ in range(threshold)]

    assert evictions == [False] * (threshold - 1) + [True]
    assert not manager.is_live(socket)
    assert manager.active_connections["agent"] == []
    (task,) = manager._eviction_tasks
    assert not task.done()
    await asyncio.wait_for(manager.drain_evictions(), 5)
    assert task.done()
    assert not manager._eviction_tasks
    assert peer.closes == [websocket.EVICTION_CLOSE_CODE]
    assert peer.closes[0] not in (websocket.RESUBSCRIBE_CLOSE_CODE, 4001, 4003)
    assert peer.close_cancelled
    assert manager.timed_out("agent", socket) is False
    assert not manager._eviction_tasks


async def test_resubscribe_still_closes_every_listed_socket_with_1012_and_not_the_evicted_one() -> None:
    manager = websocket.ConnectionManager()
    live, evicted = Peer(), Peer()
    manager.active_connections["agent"] = [
        (await live.accepted(), "session", "user"),
        (await evicted.accepted(), "session", "user"),
    ]
    for _ in range(websocket.STALLED_SEND_EVICTION_THRESHOLD):
        _ = manager.timed_out("agent", evicted.socket)

    await asyncio.wait_for(manager.close_local_connections(), 5)
    await asyncio.wait_for(manager.drain_evictions(), 5)

    assert live.closes == [websocket.RESUBSCRIBE_CLOSE_CODE] == [1012]
    assert evicted.closes == [websocket.EVICTION_CLOSE_CODE]


async def test_a_subscriber_gap_withdraws_every_local_socket_before_any_close_finishes() -> None:
    # Given more sockets than one fan-out batch holds, spread over two agents, whose closes are held open.
    gate, all_closing = asyncio.Event(), asyncio.Event()
    in_flight = 0

    class Holding(Peer):
        @override
        async def _send(self, frame: Message) -> None:
            nonlocal in_flight
            if frame["type"] != "websocket.close":
                await super()._send(frame)
                return
            in_flight += 1
            if in_flight == len(peers):
                all_closing.set()
            await gate.wait()
            await super()._send(frame)

    manager = websocket.ConnectionManager()
    peers = [Holding() for _ in range(2 * (LOCAL_FANOUT_CONCURRENCY + 3))]
    for index, peer in enumerate(peers):
        manager.active_connections.setdefault(f"agent-{index % 2}", []).append(
            (await peer.accepted(), "session", "user")
        )

    # When the subscription is re-established, the hook the subscriber awaits returns with every close still held.
    await asyncio.wait_for(manager.close_local_connections(), 5)

    # Then no socket is listed or live, each close runs in a task the manager holds, and none waits for another.
    assert manager.active_connections == {"agent-0": [], "agent-1": []}
    assert not any(manager.is_live(peer.socket) for peer in peers)
    assert len(manager._eviction_tasks) == len(peers)
    await asyncio.wait_for(all_closing.wait(), 5)
    gate.set()
    await asyncio.wait_for(manager.drain_evictions(), 5)
    assert [peer.closes for peer in peers] == [[websocket.RESUBSCRIBE_CLOSE_CODE]] * len(peers)


async def test_a_stalled_resubscribe_close_holds_no_other_close_and_is_cancelled_by_a_drain_that_ran_out_of_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a client that never acknowledges its close, beside a healthy one, under a bound the test never reaches.
    monkeypatch.setattr(websocket, "EVICTION_CLOSE_TIMEOUT_SECONDS", 3600.0)
    stalled, healthy = Peer(stall_close=True), Peer()
    manager = websocket.ConnectionManager()
    manager.active_connections["agent"] = [
        (await stalled.accepted(), "session", "user"),
        (await healthy.accepted(), "session", "user"),
    ]

    # When the subscription is re-established.
    await manager.close_local_connections()

    # Then the healthy client is closed while the stalled one is still being closed.
    closing = set(manager._eviction_tasks)
    _, pending = await asyncio.wait(closing, timeout=5, return_when=asyncio.FIRST_COMPLETED)
    (stalled_task,) = pending
    assert healthy.closes == [websocket.RESUBSCRIBE_CLOSE_CODE]
    assert not stalled.close_cancelled

    # And a drain without grace cancels what is left and joins it before returning.
    await asyncio.wait_for(manager.drain_evictions(0.0), 5)
    assert stalled_task.cancelled()
    assert stalled.close_cancelled
    assert not manager._eviction_tasks


async def test_a_drain_that_ran_out_of_grace_also_cancels_work_withdrawn_after_it_began(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a drain waiting on one stalled close, on a loop clock the test moves, and a second socket withdrawn after
    # the drain took its snapshot.
    clock = freeze_loop_clock(monkeypatch)
    monkeypatch.setattr(websocket, "EVICTION_CLOSE_TIMEOUT_SECONDS", 3600.0)
    first, second = Peer(stall_close=True), Peer(stall_close=True)
    manager = websocket.ConnectionManager()
    manager.active_connections["agent"] = [(await first.accepted(), "session", "user")]
    manager.active_connections["other"] = [(await second.accepted(), "session", "user")]
    manager.refused("agent", first.socket, 4003)
    draining = asyncio.create_task(manager.drain_evictions(30.0))
    for _ in range(SETTLE_TURNS):
        await asyncio.sleep(0)
    manager.refused("other", second.socket, 4003)

    # When the grace passes.
    await clock.advance(30.0)
    await asyncio.wait_for(draining, 5)

    # Then both closes were cancelled and joined, not just the one the drain was waiting on.
    assert first.close_cancelled
    assert second.close_cancelled
    assert not manager._eviction_tasks


async def test_a_resubscribe_close_that_hits_its_bound_is_reported_and_the_socket_stays_withdrawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(websocket, "EVICTION_CLOSE_TIMEOUT_SECONDS", 0.0)  # expires at the close's first suspension
    report = Mock()
    monkeypatch.setattr(websocket, "report_exception", report)
    stalled = Peer(stall_close=True)
    manager = websocket.ConnectionManager()
    manager.active_connections["agent"] = [(await stalled.accepted(), "session", "user")]

    await manager.close_local_connections()
    await asyncio.wait_for(manager.drain_evictions(), 5)

    assert stalled.closes == [websocket.RESUBSCRIBE_CLOSE_CODE]
    assert stalled.close_cancelled
    assert not manager.is_live(stalled.socket)
    report.assert_called_once()
    assert isinstance(report.call_args.args[0], TimeoutError)
    assert report.call_args.kwargs == {"source": "websocket", "operation": "resubscribe-close"}


class Failing(Peer):
    """A peer whose text sends raise, as a socket whose transport broke does."""

    @override
    async def _send(self, frame: Message) -> None:
        if frame["type"] == "websocket.send":
            raise ConnectionResetError("transport broke")
        await super()._send(frame)


@pytest.mark.parametrize(
    ("sockets", "expected", "retryable"),
    [
        (("stalled",), RoutingOutcome(local_targets=1, failed=1, evicted=1), False),
        (("stale",), RoutingOutcome(local_targets=1, evicted=1, evicted_before_send=1), False),
        (("failing",), RoutingOutcome(local_targets=1, failed=1), True),
        (
            ("failing", "stale"),
            RoutingOutcome(local_targets=2, failed=1, evicted=1, evicted_before_send=1),
            True,
        ),
        (
            ("stalled", "stale"),
            RoutingOutcome(local_targets=2, failed=1, evicted=2, evicted_before_send=1),
            False,
        ),
    ],
    ids=[
        "timeout-eviction-alone",
        "stale-snapshot-alone",
        "failed-send-alone",
        "failed-send-beside-stale",
        "timeout-eviction-beside-stale",
    ],
)
async def test_only_a_send_failure_on_a_socket_the_delivery_did_not_withdraw_is_a_retryable_drop(
    monkeypatch: pytest.MonkeyPatch, sockets: tuple[str, ...], expected: RoutingOutcome, retryable: bool
) -> None:
    # Given listeners that stall, fail their send or were already evicted in the delivery's snapshot.
    makers: dict[str, Callable[[], Peer]] = {"stalled": lambda: Peer(stalled=True), "failing": Failing, "stale": Peer}
    listeners = {name: await makers[name]().accepted() for name in sockets}
    instance = router.RealtimeRouter()
    instance.instance_id = "local"
    observer = Observer()
    observer.evicted.extend(listener for name, listener in listeners.items() if name == "stale")

    async def allow(
        _socket: WebSocket, _agent: str, _session: str | None, acl_version: str | None = None, *, wait_seconds: float
    ) -> DeliveryVerdict:
        return DeliveryVerdict.ALLOWED

    async def presence(_agent: str, _session: str, _user: str | None, _with_acl_version: bool) -> router.PresenceLookup:
        return router.PresenceLookup({})

    monkeypatch.setattr(router, "authorize_chat_delivery", allow)
    monkeypatch.setattr(instance, "_session_lookup", presence)

    # When one event is routed to them.
    outcome = await asyncio.wait_for(
        instance.route_message(
            agent_id="agent",
            message={"type": "chunk", "seq": 0},
            local_connections=[(listener, "session", "user") for listener in listeners.values()],
            session_id="session",
            send_timeout=0.0,
            observer=observer,
        ),
        5,
    )

    # Then a socket withdrawn here or before is gone and needs no retry, while a failed send on a live one may succeed.
    assert outcome == expected
    assert outcome.dropped
    assert outcome.retryable_drop is retryable
