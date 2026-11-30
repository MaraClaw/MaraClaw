import asyncio
import inspect
import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import override
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocket
from redis.asyncio import ConnectionPool, Redis
from redis.asyncio.connection import Connection
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.types import Message
from tests.realtime_pipeline_fixtures import PresencePipeline

from app.api import websocket
from app.core import events
from app.runtime.tasks import ReconnectBackoff
from app.services.realtime_runtime import router
from app.services.realtime_runtime.contracts import encode_session_member


class MemoryConnection(Connection):
    def __init__(self) -> None:
        super().__init__(retry=Retry(NoBackoff(), 1))
        self.connected = False
        self.messages: asyncio.Queue[object] = asyncio.Queue()
        self.commands: asyncio.Queue[tuple[object, ...]] = asyncio.Queue()
        self.reconnecting = asyncio.Event()
        self.allow_connect = asyncio.Event()
        self.allow_connect.set()

    @property
    @override
    def is_connected(self) -> bool:
        return self.connected

    @override
    async def connect(self) -> None:
        if self.connected:
            return
        self.reconnecting.set()
        await self.allow_connect.wait()
        self.connected = True
        for reference in self._connect_callbacks:
            callback = reference()
            if callback:
                result = callback(self)
                if inspect.isawaitable(result):
                    await result

    @override
    async def disconnect(
        self,
        nowait: bool = False,
        error: Exception | None = None,
        failure_count: int | None = None,
        health_check_failed: bool = False,
    ) -> None:
        self.connected = False

    @override
    async def can_read_destructive(self) -> bool:
        return False

    @override
    async def can_read(self) -> bool:
        return False

    @override
    async def send_command(self, *args: object, **_kwargs: object) -> None:
        await self.commands.put(args)

    @override
    async def read_response(self, *args: object, **kwargs: object) -> object:
        response = await self.messages.get()
        if isinstance(response, BaseException):
            raise response
        return response


async def next_command(connection: MemoryConnection) -> tuple[object, ...]:
    return await asyncio.wait_for(connection.commands.get(), 1)


async def settled_ack(connection: MemoryConnection, channel: str) -> None:
    await connection.messages.put([b"subscribe", channel.encode(), 1])
    await connection.messages.put([b"message", channel.encode(), json.dumps({"agent_id": "barrier", "message": {}})])


@pytest.mark.asyncio
async def test_subscription_cleanup_failure_still_retries_and_delivers(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = ConnectionPool()
    connection = MemoryConnection()
    monkeypatch.setattr(pool, "make_connection", lambda: connection)
    redis = Redis(connection_pool=pool)
    instance = router.RealtimeRouter()
    instance._reconnect.random = lambda: 0.0  # the first delay is then exactly the base
    retrying, resume, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    close = router.AcknowledgedPubSub.aclose
    closed: list[router.AcknowledgedPubSub] = []

    async def existing() -> Redis:
        return redis

    async def failing_close(pubsub: router.AcknowledgedPubSub) -> None:
        await close(pubsub)
        closed.append(pubsub)
        if len(closed) == 1:
            raise RedisConnectionError("close failed")

    async def sleep(seconds: float) -> None:
        assert seconds == 1.0
        retrying.set()
        await resume.wait()

    async def deliver(**_kwargs: object) -> None:
        delivered.set()

    monkeypatch.setattr(router, "get_pubsub_redis", existing)
    monkeypatch.setattr(router.AcknowledgedPubSub, "aclose", failing_close)
    monkeypatch.setattr(router.asyncio, "sleep", sleep)
    try:
        await instance.start(deliver)
        assert (await next_command(connection))[0] == "SUBSCRIBE"
        await settled_ack(connection, instance._instance_channel())
        await asyncio.wait_for(delivered.wait(), 1)
        first_subscription = instance._subscription
        delivered.clear()
        await connection.messages.put(RuntimeError("subscription lost"))
        await asyncio.wait_for(retrying.wait(), 1)
        assert first_subscription is not None
        assert not first_subscription.acknowledged
        assert not instance.ready
        resume.set()
        assert (await next_command(connection))[0] == "SUBSCRIBE"
        await settled_ack(connection, instance._instance_channel())
        await asyncio.wait_for(delivered.wait(), 1)
        assert instance.ready
        assert instance._subscription is not first_subscription
    finally:
        await instance.stop()
        await redis.aclose()
        await pool.aclose()
    assert len(closed) == 2


async def test_ack_loss_transparent_retry_reack_and_repeated_start(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = ConnectionPool()
    connection = MemoryConnection()
    monkeypatch.setattr(pool, "make_connection", lambda: connection)
    redis = Redis(connection_pool=pool)

    async def existing() -> Redis:
        return redis

    monkeypatch.setattr(router, "get_pubsub_redis", existing)
    instance = router.RealtimeRouter()
    delivered = asyncio.Event()

    async def deliver(**_kwargs: object) -> None:
        delivered.set()

    try:
        for _ in range(2):
            delivered.clear()
            await instance.start(deliver)
            assert not instance.ready
            assert (await next_command(connection))[0] == "SUBSCRIBE"
            assert not instance.ready
            await settled_ack(connection, instance._instance_channel())
            await asyncio.wait_for(delivered.wait(), 1)
            assert instance.ready
            delivered.clear()
            connection.reconnecting.clear()
            connection.allow_connect.clear()
            await connection.messages.put(RedisConnectionError("synthetic link loss"))
            await asyncio.wait_for(connection.reconnecting.wait(), 1)
            assert not instance.ready
            connection.allow_connect.set()
            assert (await next_command(connection))[0] == "SUBSCRIBE"
            assert not instance.ready
            await settled_ack(connection, instance._instance_channel())
            await asyncio.wait_for(delivered.wait(), 1)
            assert instance.ready
            await instance.stop()
            assert not instance.ready
            assert not instance._subscriber_task
    finally:
        await instance.stop()
        await redis.aclose()
        await pool.aclose()


async def test_distinct_replicas_route_presence_to_remote_channel_only(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = router.RealtimeRouter(), router.RealtimeRouter()
    first.instance_id, second.instance_id = "replica-a", "replica-b"
    delivered: list[dict[str, object]] = []
    remote: list[tuple[str, str]] = []
    pool = ConnectionPool()
    connection = MemoryConnection()
    monkeypatch.setattr(pool, "make_connection", lambda: connection)
    received = asyncio.Event()

    class Store:
        connection_pool = pool

        async def smembers(self, _key: str) -> set[str]:
            return {"a", "b"}

        async def hgetall(self, key: str) -> dict[str, str]:
            identity = "replica-a" if key.endswith(":a") else "replica-b"
            return {"instance_id": identity, "session_id": "session", "user_id": "user"}

        async def zrangebyscore(self, _key: str, _minimum: str, _maximum: str) -> list[str]:
            return [
                encode_session_member(identity, {"instance_id": identity, "user_id": "user"})
                for identity in ("replica-a", "replica-b")
            ]

        async def get(self, _key: str) -> str | None:
            return None

        def pipeline(self, transaction: bool = True) -> PresencePipeline:
            _ = transaction
            return PresencePipeline(self)

        async def publish(self, channel: str, payload: str) -> int:
            remote.append((channel, payload))
            if channel == second._instance_channel():
                await connection.messages.put([b"message", channel.encode(), payload])
            return 1

    async def existing() -> Store:
        return Store()

    async def deliver(**kwargs: object) -> None:
        delivered.append(kwargs)
        received.set()

    monkeypatch.setattr(router, "get_pubsub_redis", existing)
    monkeypatch.setattr(router, "get_redis", existing)
    assert first._instance_channel() != second._instance_channel()
    assert {record.get("instance_id") for record in await first._list_presence("agent")} == {"replica-a", "replica-b"}
    await second.start(deliver)
    try:
        assert (await next_command(connection))[0] == "SUBSCRIBE"
        await settled_ack(connection, second._instance_channel())
        await asyncio.wait_for(received.wait(), 1)
        assert second.ready
        delivered.clear()
        received.clear()
        await first.route_message(
            agent_id="agent", message={"text": "hello"}, local_connections=[], session_id="session", user_id="user"
        )
        await asyncio.wait_for(received.wait(), 1)
    finally:
        await second.stop()
        await pool.aclose()
    assert [channel for channel, _payload in remote] == [second._instance_channel()]
    assert delivered == [
        {"agent_id": "agent", "payload": {"text": "hello"}, "session_id": "session", "user_id": "user"}
    ]


async def reconnect_and_reack(connection: MemoryConnection, instance: router.RealtimeRouter) -> None:
    connection.reconnecting.clear()
    connection.allow_connect.clear()
    await connection.messages.put(RedisConnectionError("synthetic link loss"))
    await asyncio.wait_for(connection.reconnecting.wait(), 1)
    connection.allow_connect.set()
    assert (await next_command(connection))[0] == "SUBSCRIBE"
    await settled_ack(connection, instance._instance_channel())


async def test_resubscribe_hook_skips_the_first_acknowledgment_and_runs_serially_before_the_next_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = ConnectionPool()
    connection = MemoryConnection()
    monkeypatch.setattr(pool, "make_connection", lambda: connection)
    redis = Redis(connection_pool=pool)

    async def existing() -> Redis:
        return redis

    monkeypatch.setattr(router, "get_pubsub_redis", existing)
    instance = router.RealtimeRouter()
    order: list[str] = []
    delivered = asyncio.Event()

    async def deliver(**_kwargs: object) -> None:
        order.append("deliver")
        delivered.set()

    async def hook() -> None:
        order.append("hook-start")
        await asyncio.sleep(0)
        order.append("hook-end")

    try:
        await instance.start(deliver, hook)
        assert (await next_command(connection))[0] == "SUBSCRIBE"
        await settled_ack(connection, instance._instance_channel())
        await asyncio.wait_for(delivered.wait(), 1)
        assert order == ["deliver"]

        delivered.clear()
        await reconnect_and_reack(connection, instance)
        await asyncio.wait_for(delivered.wait(), 1)
        assert order == ["deliver", "hook-start", "hook-end", "deliver"]

        await instance.stop()
        delivered.clear()
        await instance.start(deliver, hook)
        assert (await next_command(connection))[0] == "SUBSCRIBE"
        await settled_ack(connection, instance._instance_channel())
        await asyncio.wait_for(delivered.wait(), 1)
        assert order.count("hook-start") == 1  # a restarted router treats its first acknowledgment as the first
    finally:
        await instance.stop()
        await redis.aclose()
        await pool.aclose()


async def test_failing_resubscribe_hook_does_not_drop_the_subscription(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = ConnectionPool()
    connection = MemoryConnection()
    monkeypatch.setattr(pool, "make_connection", lambda: connection)
    redis = Redis(connection_pool=pool)

    async def existing() -> Redis:
        return redis

    monkeypatch.setattr(router, "get_pubsub_redis", existing)
    instance = router.RealtimeRouter()
    delivered = asyncio.Event()
    hooked = asyncio.Event()

    async def deliver(**_kwargs: object) -> None:
        delivered.set()

    async def hook() -> None:
        hooked.set()
        raise RuntimeError("close failed")

    try:
        await instance.start(deliver, hook)
        assert (await next_command(connection))[0] == "SUBSCRIBE"
        await settled_ack(connection, instance._instance_channel())
        await asyncio.wait_for(delivered.wait(), 1)
        delivered.clear()
        await reconnect_and_reack(connection, instance)
        await asyncio.wait_for(delivered.wait(), 1)
        assert hooked.is_set()
        assert instance.ready
    finally:
        await instance.stop()
        await redis.aclose()
        await pool.aclose()


async def test_an_exhausted_command_pool_keeps_the_subscriber_ready_and_the_redis_probe_reachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a subscriber on its own pool and a command pool whose every connection is in use.
    subscriber_pool = ConnectionPool()
    connection = MemoryConnection()
    monkeypatch.setattr(subscriber_pool, "make_connection", lambda: connection)
    subscriber = Redis(connection_pool=subscriber_pool)
    monkeypatch.setattr(events._CommandPool, "ensure_connection", AsyncMock())
    command_pool = events._CommandPool(max_connections=1, timeout=0.0)
    held = await command_pool.get_connection()
    command = Redis(connection_pool=command_pool)
    delivered = asyncio.Event()

    async def existing() -> Redis:
        return subscriber

    async def deliver(**_kwargs: object) -> None:
        delivered.set()

    monkeypatch.setattr(router, "get_pubsub_redis", existing)
    monkeypatch.setattr(events, "_redis_client", command)
    instance = router.RealtimeRouter()
    try:
        await instance.start(deliver)
        assert (await next_command(connection))[0] == "SUBSCRIBE"
        await settled_ack(connection, instance._instance_channel())
        await asyncio.wait_for(delivered.wait(), 1)

        # When a command waits for a connection that never frees up.
        with pytest.raises(events.RedisPoolOverloadError):
            _ = await command.ping()

        # Then the busy pool is not mistaken for an outage: the subscription is still ready and the probe passes.
        assert instance.ready
        assert await events.ping_redis()
    finally:
        await instance.stop()
        await command_pool.release(held)
        await command_pool.disconnect()
        await subscriber.aclose()
        await subscriber_pool.aclose()


@dataclass(frozen=True)
class Attempt:
    """One subscribe attempt of the scripted pub/sub: refused outright, or acknowledged and then lost after
    `lifetime` seconds of the fake clock (`None`: acknowledged and never lost).

    With `dropped_for` the link drops instead of failing the attempt, as redis-py's transparent reconnect does, and
    stays without an acknowledgment for that long; the attempt then fails, or, with `reacked_for`, is acknowledged again
    and lives that long first. `polled_after` inserts one healthy, empty poll before the drop."""

    refused: bool = False
    lifetime: float | None = 0.0
    dropped_for: float | None = None
    reacked_for: float | None = None
    polled_after: float | None = None


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class ScriptedPubSub:
    """Stands in for `AcknowledgedPubSub`: plays one `Attempt` and raises the way a lost link does."""

    def __init__(self, attempt: Attempt, clock: FakeClock, settled: asyncio.Event) -> None:
        self.attempt = attempt
        self.clock = clock
        self.settled = settled
        self.acknowledged = False
        self._channel = b""
        self._reads = 0

    async def subscribe(self, channel: str) -> None:
        if self.attempt.refused:
            raise RedisConnectionError("subscribe refused")
        self._channel = channel.encode()

    async def get_message(self, **_options: object) -> dict[str, object] | None:
        self._reads += 1
        acknowledgment: dict[str, object] = {"type": "subscribe", "channel": self._channel}
        if self._reads == 1:
            return acknowledgment
        polled_after = self.attempt.polled_after
        if self._reads == 2 and polled_after is not None:
            self.clock.now += polled_after
            return None
        if self._reads == (2 if polled_after is None else 3):
            if self.attempt.lifetime is None:
                self.settled.set()
                await asyncio.Event().wait()
            else:
                self.clock.now += self.attempt.lifetime
            if self.attempt.dropped_for is not None:
                self.acknowledged = False  # what redis-py's reconnect boundary does to ``AcknowledgedPubSub``
                self.clock.now += self.attempt.dropped_for
                if self.attempt.reacked_for is not None:
                    return acknowledgment
        else:
            self.clock.now += self.attempt.reacked_for or 0.0
        raise RedisConnectionError("subscription lost")

    async def aclose(self) -> None:
        return None


async def reconnect_delays(monkeypatch: pytest.MonkeyPatch, attempts: list[Attempt]) -> list[float]:
    """Run a subscriber through `attempts`, on a fake monotonic clock and with the lowest jitter, and return the delay
    it waited after each one, up to the last, which stays up."""
    clock, settled = FakeClock(), asyncio.Event()
    script = iter(attempts)
    delays: list[float] = []
    yield_to_loop = asyncio.sleep

    async def sleep(seconds: float) -> None:
        delays.append(seconds)
        await yield_to_loop(0)

    async def existing() -> SimpleNamespace:
        return SimpleNamespace(connection_pool=None)

    instance = router.RealtimeRouter()
    instance._reconnect = ReconnectBackoff(
        base_seconds=router.RECONNECT_BASE_SECONDS,
        cap_seconds=router.RECONNECT_CAP_SECONDS,
        healthy_seconds=router.RECONNECT_HEALTHY_SECONDS,
        random=lambda: 0.0,
        clock=clock,
    )
    monkeypatch.setattr(router, "get_pubsub_redis", existing)
    monkeypatch.setattr(router, "AcknowledgedPubSub", lambda _pool: ScriptedPubSub(next(script), clock, settled))
    monkeypatch.setattr(router.asyncio, "sleep", sleep)
    try:
        await instance.start(AsyncMock())
        await asyncio.wait_for(settled.wait(), 5)
    finally:
        await instance.stop()
    return delays


async def test_reconnect_delays_escalate_while_attempts_fail_and_start_over_after_a_healthy_subscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given attempts that are refused, lost the moment they are acknowledged, or live past the healthy threshold.
    attempts = [
        Attempt(refused=True),
        Attempt(lifetime=0.0),
        Attempt(refused=True),
        Attempt(lifetime=router.RECONNECT_HEALTHY_SECONDS),
        Attempt(refused=True),
        Attempt(lifetime=None),
    ]

    # When the subscription is lost over and over until one attempt stays up.
    delays = await reconnect_delays(monkeypatch, attempts)

    # Then the wait doubles while attempts fail, an acknowledged attempt that dies at once does not reset it, and one
    # that stayed healthy makes the next failure wait the base again.
    assert delays == [1.0, 2.0, 4.0, 1.0, 2.0]


async def test_a_transparent_reconnect_inside_one_subscription_credits_neither_the_run_before_it_nor_time_unacknowledged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given two refused attempts, then subscriptions that outlive the healthy threshold only before their link drops
    # or while it is down, and one that is acknowledged again and then stays up past the threshold.
    healthy = router.RECONNECT_HEALTHY_SECONDS
    attempts = [
        Attempt(refused=True),
        Attempt(refused=True),
        Attempt(lifetime=healthy, dropped_for=0.0, reacked_for=0.0),
        Attempt(lifetime=0.0, dropped_for=healthy),
        Attempt(lifetime=0.0, dropped_for=0.0, reacked_for=healthy),
        Attempt(lifetime=None),
    ]

    # When each is lost.
    delays = await reconnect_delays(monkeypatch, attempts)

    # Then a healthy run before the gap, then a re-acknowledgment that dies at once, still escalates; so does a link
    # that stayed down for the whole threshold; and only the run since the latest acknowledgment earns the reset.
    assert delays == [1.0, 2.0, 4.0, 8.0, 1.0]


async def test_a_healthy_poll_resets_backoff_before_redis_clears_the_ack_on_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delays = await reconnect_delays(
        monkeypatch,
        [
            Attempt(refused=True),
            Attempt(refused=True),
            Attempt(polled_after=router.RECONNECT_HEALTHY_SECONDS, dropped_for=0.0),
            Attempt(lifetime=None),
        ],
    )
    assert delays == [1.0, 2.0, 1.0]


async def test_the_resubscribe_hook_withdraws_every_socket_and_the_next_event_is_handled_while_their_closes_pend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a listed socket whose close is held open, and a subscription that was lost once.
    pool = ConnectionPool()
    connection = MemoryConnection()
    monkeypatch.setattr(pool, "make_connection", lambda: connection)
    redis = Redis(connection_pool=pool)
    gate = asyncio.Event()
    closes: list[int] = []

    async def existing() -> Redis:
        return redis

    async def receive() -> Message:
        return {"type": "websocket.connect"}

    async def send(message: Message) -> None:
        if message["type"] == "websocket.close":
            closes.append(message["code"])
            await gate.wait()

    socket = WebSocket({"type": "websocket", "headers": []}, receive, send)
    await socket.accept()
    manager = websocket.ConnectionManager()
    manager.active_connections["agent"] = [(socket, "session", "user")]
    delivered: list[tuple[bool, list[tuple[WebSocket, str | None, str | None]], bool]] = []
    handled = asyncio.Event()

    async def deliver(**_kwargs: object) -> None:
        delivered.append((manager.is_live(socket), list(manager.active_connections["agent"]), gate.is_set()))
        handled.set()

    monkeypatch.setattr(router, "get_pubsub_redis", existing)
    instance = router.RealtimeRouter()
    try:
        await instance.start(deliver, manager.close_local_connections)
        assert (await next_command(connection))[0] == "SUBSCRIBE"
        await settled_ack(connection, instance._instance_channel())
        await asyncio.wait_for(handled.wait(), 1)
        handled.clear()

        # When the subscription is re-established and the event right behind its acknowledgment arrives.
        await reconnect_and_reack(connection, instance)
        await asyncio.wait_for(handled.wait(), 1)

        # Then the hook had withdrawn the socket before that event was delivered, whose handling did not wait for the
        # close; the close still ends up delivered with the resubscribe code.
        assert delivered == [(True, [(socket, "session", "user")], False), (False, [], False)]
        gate.set()
        await asyncio.wait_for(manager.drain_evictions(), 1)
        assert closes == [websocket.RESUBSCRIBE_CLOSE_CODE]
    finally:
        gate.set()
        await instance.stop()
        await redis.aclose()
        await pool.aclose()
