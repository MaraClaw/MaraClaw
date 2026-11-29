"""Redis-backed websocket presence and cross-instance message routing.

Presence API (what proposals building on it can rely on). Every registered connection has four kinds of record, all
expiring ``PRESENCE_TTL_SECONDS`` after the last write, so a process that dies without unregistering leaves nothing
that outlives the TTL:

- ``realtime:ws:conn:{connection_id}``, a hash with the connection's agent, session, user and instance;
- ``realtime:ws:agent:{agent_id}``, a set of the agent's connection ids (read by ``is_user_viewing_session``,
  ``get_active_session_ids`` and agent- or user-wide sends);
- ``realtime:ws:session:{agent_id}:{session_id}``, a sorted set of the session's connections whose members are
  ``encode_session_member`` values and whose score is the entry's own expiry time. A reader ignores entries past
  their expiry, so one connection that is gone cannot be kept alive by its neighbours' refreshes, and one ``ZRANGEBYSCORE``
  answers "who watches this session, on which instance, as which user" without reading a hash per connection;
- ``realtime:ws:user:{user_id}``, a sorted set of the user's connection ids across every agent and instance, scored
  with each entry's own expiry like the session index. ``register_connection`` adds the entry and counts the live ones
  in the same transaction (entries past their expiry are trimmed first), so a connection past
  ``CHAT_SOCKETS_PER_USER`` raises ``UserSocketLimitError`` and leaves no presence behind. A socket that closes, or
  whose process dies, stops counting when its entry expires, at most ``PRESENCE_TTL_SECONDS`` later.

``register_connection``, ``refresh_connection``, ``unregister_connection`` and ``unregister_connection_id`` keep the
four consistent; the expiry times come from the wall clock of the writing process, so instances need clocks within
seconds of each other, a small fraction of the TTL.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, replace
from typing import Protocol, assert_never, cast

from fastapi import WebSocket
from redis.asyncio import Redis
from redis.asyncio.client import Pipeline

from app.config import get_settings
from app.core import access_cache
from app.core.events import get_pubsub_redis, get_redis
from app.core.json_types import int_from_row, json_loads_object, json_object_from
from app.core.logging import logger
from app.runtime.tasks import ReconnectBackoff, cancel_tasks
from app.schemas.chat_wire import ChatEventType
from app.services.realtime_runtime.chat_authorization import (
    DeliveryVerdict,
    authorize_chat_delivery,
    authorizes_deliveries,
    cancel_pending_decisions,
    read_delivery_acl_version,
)
from app.services.realtime_runtime.contracts import (
    LocalDeliverer,
    RealtimeEnvelope,
    RealtimePresence,
    ReceivedEnvelope,
    RoutingOutcome,
    SendObserver,
    encode_session_member,
    presence_adapter,
    session_member_adapter,
)
from app.services.realtime_runtime.fanout import encode_event_text, fan_out
from app.services.realtime_runtime.subscription import AcknowledgedPubSub

settings = get_settings()

PRESENCE_TTL_SECONDS = 180
PRESENCE_REFRESH_SECONDS = 60
PUBSUB_PREFIX = "realtime:ws"
# Per-socket ``send_text`` bounds. Chunks use the publisher's own tighter bound; every other event is bounded by default
# and the terminal events that end a turn wait longer so a slow but healthy client still receives them.
DEFAULT_SEND_TIMEOUT_SECONDS = 5.0
TERMINAL_SEND_TIMEOUT_SECONDS = 15.0
TERMINAL_EVENT_TYPES = frozenset({ChatEventType.DONE, ChatEventType.ERROR})
# Waits between consecutive failed subscribe attempts: jittered doubling from ``RECONNECT_BASE_SECONDS`` up to
# ``RECONNECT_CAP_SECONDS``, starting over once a subscription stayed acknowledged for ``RECONNECT_HEALTHY_SECONDS``.
RECONNECT_BASE_SECONDS = 1.0
RECONNECT_CAP_SECONDS = 30.0
RECONNECT_HEALTHY_SECONDS = 60.0
# How long one delivery waits for a canonical-session authorization decision, counted from the decision's start rather
# than from the event, so a slow decision holds the serial subscriber loop once and the events after it skip at once.
# The decision keeps running past a wait and still fills the socket's cache. These bound a wait, never a send.
CHUNK_AUTHORIZATION_WAIT_SECONDS = 2.0
DEFAULT_AUTHORIZATION_WAIT_SECONDS = 5.0
TERMINAL_AUTHORIZATION_WAIT_SECONDS = 15.0

type ResubscribeHook = Callable[[], Awaitable[object]]

_wall_clock: Callable[[], float] = time.time


class _ReadPubSubMessage(Protocol):
    def __call__(self, *, ignore_subscribe_messages: bool, timeout: float) -> Awaitable[dict[str, object] | None]: ...


def resolve_send_timeout(message: Mapping[str, object]) -> float:
    """Return the ``ws.send_text`` bound for an event that carries no explicit one."""
    return (
        TERMINAL_SEND_TIMEOUT_SECONDS if message.get("type") in TERMINAL_EVENT_TYPES else DEFAULT_SEND_TIMEOUT_SECONDS
    )


def resolve_authorization_wait(message: Mapping[str, object]) -> float:
    """Return how long a delivery of this event waits for a canonical-session decision, counted from its start."""
    event_type = message.get("type")
    if event_type == ChatEventType.CHUNK:
        return CHUNK_AUTHORIZATION_WAIT_SECONDS
    if event_type in TERMINAL_EVENT_TYPES:
        return TERMINAL_AUTHORIZATION_WAIT_SECONDS
    return DEFAULT_AUTHORIZATION_WAIT_SECONDS


@dataclass(frozen=True, slots=True)
class PresenceLookup:
    """What one delivery learned from Redis: the instances (and their socket counts) other than this one that hold a
    target socket, and, for a session-scoped delivery, the agent ACL version read in the same round trip."""

    remote_instances: dict[str, int]
    acl_version: str | None = None


class UserSocketLimitError(Exception):
    """The user already holds the allowed number of live chat sockets, counted from presence across every instance."""


class RealtimeRouter:
    def __init__(self) -> None:
        self.instance_id: str = settings.INSTANCE_ID
        self._subscriber_task: asyncio.Task[None] | None = None
        self._started: bool = False
        self._subscription: AcknowledgedPubSub | None = None
        self._acknowledgments: int = 0
        self._reconnect: ReconnectBackoff = ReconnectBackoff(
            base_seconds=RECONNECT_BASE_SECONDS,
            cap_seconds=RECONNECT_CAP_SECONDS,
            healthy_seconds=RECONNECT_HEALTHY_SECONDS,
        )

    @property
    def ready(self) -> bool:
        return (
            self._started
            and self._subscriber_task is not None
            and not self._subscriber_task.done()
            and self._subscription is not None
            and self._subscription.acknowledged
            and self._subscription.connection is not None
            and bool(self._subscription.connection.is_connected)
        )

    def _connection_key(self, connection_id: str) -> str:
        return f"{PUBSUB_PREFIX}:conn:{connection_id}"

    def _agent_index_key(self, agent_id: str) -> str:
        return f"{PUBSUB_PREFIX}:agent:{agent_id}"

    def _session_index_key(self, agent_id: str, session_id: str) -> str:
        return f"{PUBSUB_PREFIX}:session:{agent_id}:{session_id}"

    def _user_index_key(self, user_id: str) -> str:
        return f"{PUBSUB_PREFIX}:user:{user_id}"

    def _instance_channel(self) -> str:
        return f"{PUBSUB_PREFIX}:instance:{self.instance_id}"

    async def register_connection(
        self,
        *,
        agent_id: str,
        websocket: WebSocket,
        session_id: str | None,
        user_id: str | None,
    ) -> str:
        """Register a socket's presence, or raise ``UserSocketLimitError`` and leave none when its user already holds
        ``CHAT_SOCKETS_PER_USER`` live sockets. Two sockets racing for the last slot may both be refused, never both
        admitted."""
        connection_id = uuid.uuid4().hex
        redis_client: Redis = await get_redis()
        payload: RealtimePresence = {
            "agent_id": agent_id,
            "session_id": session_id or "",
            "user_id": user_id or "",
            "instance_id": self.instance_id,
        }
        async with redis_client.pipeline(transaction=True) as pipe:
            self._queue_presence(pipe, agent_id, connection_id, payload)
            executed = list[object](await pipe.execute())
        if user_id is not None and user_id != "" and int_from_row(executed[-1]) > settings.CHAT_SOCKETS_PER_USER:
            await self.unregister_connection_id(agent_id=agent_id, connection_id=connection_id, presence=payload)
            raise UserSocketLimitError
        websocket.state.realtime_connection_id = connection_id
        websocket.state.realtime_presence = payload
        return connection_id

    def _queue_presence(self, pipe: Pipeline, agent_id: str, connection_id: str, payload: RealtimePresence) -> None:
        connection_key = self._connection_key(connection_id)
        _ = pipe.sadd(self._agent_index_key(agent_id), connection_id)
        for field, value in payload.items():
            _ = pipe.hset(connection_key, field, value)
        _ = pipe.expire(connection_key, PRESENCE_TTL_SECONDS)
        _ = pipe.expire(self._agent_index_key(agent_id), PRESENCE_TTL_SECONDS)
        self._queue_session_presence(pipe, agent_id, connection_id, payload)
        self._queue_user_presence(pipe, connection_id, payload)

    def _queue_session_presence(
        self, pipe: Pipeline, agent_id: str, connection_id: str, payload: RealtimePresence
    ) -> None:
        """Upsert the connection's session-index entry with a fresh expiry and drop the entries already past theirs."""
        index_key = self._session_index_key(agent_id, payload.get("session_id", ""))
        now = _wall_clock()
        _ = pipe.zremrangebyscore(index_key, "-inf", now)
        _ = pipe.zadd(index_key, {encode_session_member(connection_id, payload): now + PRESENCE_TTL_SECONDS})
        _ = pipe.expire(index_key, PRESENCE_TTL_SECONDS)

    def _queue_user_presence(self, pipe: Pipeline, connection_id: str, payload: RealtimePresence) -> None:
        """Upsert the connection's user-index entry like the session one; its last queued command counts the user's
        live entries, which ``register_connection`` reads. Nothing is queued for a socket without a user."""
        user_id = payload.get("user_id", "")
        if not user_id:
            return
        index_key = self._user_index_key(user_id)
        now = _wall_clock()
        _ = pipe.zremrangebyscore(index_key, "-inf", now)
        _ = pipe.zadd(index_key, {connection_id: now + PRESENCE_TTL_SECONDS})
        _ = pipe.expire(index_key, PRESENCE_TTL_SECONDS)
        _ = pipe.zcard(index_key)

    @staticmethod
    def registered(websocket: WebSocket) -> tuple[str, RealtimePresence] | None:
        """The connection id and presence record ``register_connection`` left on the socket, or ``None`` for a socket
        never registered or already withdrawn. ``unregister_connection_id`` needs both."""
        connection_id = getattr(websocket.state, "realtime_connection_id", None)
        payload = getattr(websocket.state, "realtime_presence", None)
        if not isinstance(connection_id, str) or not connection_id or not isinstance(payload, dict):
            return None
        return connection_id, cast("RealtimePresence", payload)

    async def refresh_connection(self, *, agent_id: str, websocket: WebSocket) -> None:
        """Re-apply the presence TTL to a registered connection; no-op when it was never registered.

        If either key already expired (a stalled refresh), the presence is rewritten under the
        same connection id; ``SADD`` keeps the agent index free of duplicate members. The session-index entry is
        upserted on every refresh, so it is rewritten without waiting for the other keys to expire.
        """
        registered = self.registered(websocket)
        if registered is None:
            return
        connection_id, payload = registered
        redis_client: Redis = await get_redis()
        async with redis_client.pipeline(transaction=True) as pipe:
            _ = pipe.expire(self._connection_key(connection_id), PRESENCE_TTL_SECONDS)
            _ = pipe.expire(self._agent_index_key(agent_id), PRESENCE_TTL_SECONDS)
            self._queue_session_presence(pipe, agent_id, connection_id, payload)
            self._queue_user_presence(pipe, connection_id, payload)
            refreshed = list[object](await pipe.execute())[:2]
        if all(refreshed):
            return
        async with redis_client.pipeline(transaction=True) as pipe:
            self._queue_presence(pipe, agent_id, connection_id, payload)
            _ = await pipe.execute()

    async def unregister_connection(self, *, agent_id: str, websocket: WebSocket) -> None:
        registered = self.registered(websocket)
        if registered is None:
            return
        connection_id, payload = registered
        await self.unregister_connection_id(agent_id=agent_id, connection_id=connection_id, presence=payload)

    async def unregister_connection_id(self, *, agent_id: str, connection_id: str, presence: RealtimePresence) -> None:
        """Remove one connection's presence by id, for a socket whose state no longer carries it (an evicted socket).

        ``presence`` is the record ``registered`` returned: it names the session- and user-index entries to remove."""
        redis = await get_redis()
        async with redis.pipeline(transaction=True) as pipe:
            _ = pipe.srem(self._agent_index_key(agent_id), connection_id)
            _ = pipe.delete(self._connection_key(connection_id))
            _ = pipe.zrem(
                self._session_index_key(agent_id, presence.get("session_id", "")),
                encode_session_member(connection_id, presence),
            )
            if user_id := presence.get("user_id", ""):
                _ = pipe.zrem(self._user_index_key(user_id), connection_id)
            _ = await pipe.execute()

    async def is_user_viewing_session(
        self, *, agent_id: str, session_id: str, user_id: str, hidden: Collection[str] = ()
    ) -> bool:
        """``hidden`` connection ids are skipped: presence this instance already withdrew but Redis may still list."""
        for record in await self._list_presence(agent_id, hidden=hidden):
            if record.get("session_id") == session_id and record.get("user_id") == user_id:
                return True
        return False

    async def get_active_session_ids(self, agent_id: str, *, hidden: Collection[str] = ()) -> list[str]:
        seen: set[str] = set()
        for record in await self._list_presence(agent_id, hidden=hidden):
            session_id = (record.get("session_id") or "").strip()
            if session_id:
                seen.add(session_id)
        return list(seen)

    async def route_message(
        self,
        *,
        agent_id: str,
        message: dict[str, object],
        local_connections: list[tuple[WebSocket, str | None, str | None]],
        session_id: str | None = None,
        user_id: str | None = None,
        send_timeout: float | None = None,
        observer: SendObserver | None = None,
    ) -> RoutingOutcome:
        """Deliver locally while the presence lookup runs, then route to remote instances; report what happened.

        Local sockets are served concurrently under ``LOCAL_FANOUT_CONCURRENCY``; the event is serialized once and,
        when a target socket is bound to a canonical session, the ACL version is read once before any socket
        authorizes. A session-scoped delivery asks Redis one question, whose answer is both the remote instances
        watching that session and the ACL version; an agent- or user-wide one lists the agent's presence. ``send_timeout`` bounds only ``ws.send_text``, the one wait a client controls; without one,
        ``resolve_send_timeout`` picks the default or terminal bound. A canonical-session socket waits for its
        authorization decision only until ``resolve_authorization_wait`` after that decision started, and is skipped
        for this event (``skipped``) when the decision is late or fails transiently; the decision itself is never
        cancelled, and neither is the Redis presence lookup: aborting routing skips remote instances.

        ``observer`` owns the sockets: it hears every successful send, every send timeout (so it can evict a socket
        that keeps stalling) and every revoked socket (so it can close it), and a socket it no longer reports live is
        skipped right before its send. The router keeps no socket state of its own.
        """
        targets = [
            (ws, local_session_id)
            for ws, local_session_id, local_user_id in list(local_connections)
            if (session_id is None or local_session_id == session_id) and (user_id is None or local_user_id == user_id)
        ]
        presence = asyncio.create_task(
            self._lookup(agent_id, session_id, user_id, authorizes_deliveries(agent_id, targets)),
            name="realtime-presence",
        )
        try:
            bound = resolve_send_timeout(message) if send_timeout is None else send_timeout
            wait = resolve_authorization_wait(message)
            local = await self._deliver_local(agent_id, message, targets, bound, wait, observer, presence)
            remote_targets = (await presence).remote_instances
        finally:
            if not presence.done():
                _ = presence.cancel()
        if not remote_targets:
            return local

        redis = await get_redis()
        payload: RealtimeEnvelope = {
            "message": message,
            "agent_id": agent_id,
            "session_id": session_id,
            "user_id": user_id,
            "origin_instance_id": self.instance_id,
        }
        envelope = json.dumps(payload)
        publish = cast("Callable[[str, str], Awaitable[int]]", redis.publish)
        publish_tasks = [publish(f"{PUBSUB_PREFIX}:instance:{instance_id}", envelope) for instance_id in remote_targets]
        results = await asyncio.gather(*publish_tasks, return_exceptions=True)
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            logger.warning(
                f"[Realtime] Failed to publish to {len(errors)} of {len(remote_targets)} remote instances "
                f"agent={agent_id}: {type(errors[0]).__name__}"
            )
        logger.debug(
            f"[Realtime] Routed agent={agent_id} local={local.delivered} remote_instances={list(remote_targets.keys())}"
        )
        return replace(local, remote_instances=len(remote_targets), remote_publish_errors=len(errors))

    @staticmethod
    async def _deliver_local(
        agent_id: str,
        message: dict[str, object],
        targets: list[tuple[WebSocket, str | None]],
        send_timeout: float,
        authorization_wait: float,
        observer: SendObserver | None,
        presence: asyncio.Task[PresenceLookup],
    ) -> RoutingOutcome:
        if not targets:
            return RoutingOutcome()
        text = encode_event_text(message)

        async def lookup_acl_version() -> str | None:
            # A failed lookup is reported by the caller; the ACL version is then read on its own, failing open as before.
            try:
                return (await presence).acl_version
            except Exception:
                return None

        acl_version = await read_delivery_acl_version(agent_id, targets, prefetched=lookup_acl_version)
        failed = evicted = evicted_before_send = skipped = 0

        async def deliver(target: tuple[WebSocket, str | None]) -> bool:
            nonlocal failed, evicted, evicted_before_send, skipped
            ws, target_session = target
            try:
                verdict = await authorize_chat_delivery(
                    ws, agent_id, target_session, acl_version=acl_version, wait_seconds=authorization_wait
                )
            except Exception as exc:
                skipped += 1
                logger.warning(f"[Realtime] Failed to authorize local websocket delivery: {exc!r}")
                return False
            if verdict is not DeliveryVerdict.ALLOWED:
                if verdict is DeliveryVerdict.SKIPPED:
                    skipped += 1
                elif verdict.close_code is not None and observer is not None:
                    observer.refused(agent_id, ws, verdict.close_code)
                return False
            # Authorization may have awaited while another delivery evicted this socket from our snapshot.
            if observer is not None and not observer.is_live(ws):
                evicted += 1
                evicted_before_send += 1
                return False
            try:
                async with asyncio.timeout(send_timeout):
                    await ws.send_text(text)
            except TimeoutError:
                failed += 1
                if observer is not None and observer.timed_out(agent_id, ws):
                    evicted += 1
                logger.warning(f"[Realtime] Local websocket send timed out after {send_timeout}s agent={agent_id}")
                return False
            except Exception as exc:
                failed += 1
                logger.warning(f"[Realtime] Failed to send local websocket message: {exc!r}")
                return False
            if observer is not None:
                observer.sent(ws)
            return True

        delivered = await fan_out(targets, deliver)
        return RoutingOutcome(
            local_targets=len(targets),
            delivered=delivered,
            failed=failed,
            evicted=evicted,
            evicted_before_send=evicted_before_send,
            skipped=skipped,
        )

    async def _lookup(
        self, agent_id: str, session_id: str | None, user_id: str | None, with_acl_version: bool
    ) -> PresenceLookup:
        if session_id is None:
            return PresenceLookup(await self._agent_remote_targets(agent_id, user_id))
        return await self._session_lookup(agent_id, session_id, user_id, with_acl_version)

    async def _agent_remote_targets(self, agent_id: str, user_id: str | None) -> dict[str, int]:
        remote_targets: dict[str, int] = {}
        for record in await self._list_presence(agent_id):
            if record.get("instance_id") == self.instance_id:
                continue
            if user_id is not None and record.get("user_id") != user_id:
                continue
            target_instance = record.get("instance_id")
            if target_instance not in (None, ""):
                remote_targets[target_instance] = remote_targets.get(target_instance, 0) + 1
        return remote_targets

    async def _session_lookup(
        self, agent_id: str, session_id: str, user_id: str | None, with_acl_version: bool
    ) -> PresenceLookup:
        """One round trip: the live entries of the session index, and, when a local target authorizes against it and
        the access cache is on, the agent ACL version."""
        redis_client: Redis = await get_redis()
        version_key = access_cache.acl_version_key(agent_id) if with_acl_version else None
        async with redis_client.pipeline(transaction=False) as pipe:
            zrangebyscore = cast("Callable[[str, str, str], object]", pipe.zrangebyscore)
            _ = zrangebyscore(self._session_index_key(agent_id, session_id), f"({_wall_clock()}", "+inf")
            if version_key is not None:
                _ = pipe.get(version_key)
            replies = list[object](await pipe.execute())
        remote_targets: dict[str, int] = {}
        for raw_member in cast("list[str | bytes]", replies[0]):
            _, instance_id, member_user_id = session_member_adapter.validate_json(raw_member, strict=True)
            if instance_id in ("", self.instance_id) or (user_id is not None and member_user_id != user_id):
                continue
            remote_targets[instance_id] = remote_targets.get(instance_id, 0) + 1
        return PresenceLookup(
            remote_targets, None if version_key is None else access_cache.acl_version_token(replies[1])
        )

    async def start(self, deliver_local: LocalDeliverer, on_resubscribe: ResubscribeHook | None = None) -> None:
        """Start the subscriber; ``on_resubscribe`` runs after every subscribe acknowledgment except the first.

        Events published while the subscription was down are gone, so the hook is where local clients are told to
        reconnect and refetch history. It runs inside the serial subscriber loop, ahead of the next event.
        """
        if self._started:
            return
        self._started = True
        self._acknowledgments = 0
        self._reconnect.failures = 0
        self._subscriber_task = asyncio.create_task(
            self._subscriber_loop(deliver_local, on_resubscribe), name="realtime-subscriber"
        )

    async def stop(self) -> None:
        """Stop the subscriber, then cancel and await the canonical-session decisions still running, before the pool
        closes."""
        self._started = False
        if self._subscription is not None:
            self._subscription.acknowledged = False
        if self._subscriber_task:
            task = self._subscriber_task
            if task.done() and not task.cancelled():
                exc = task.exception()
                if exc is not None:
                    logger.warning(f"[Realtime] Subscriber task failed before shutdown: {exc}")
            else:
                await cancel_tasks((task,), label="Realtime subscriber")
            self._subscriber_task = None
        await cancel_pending_decisions()
        self._subscription = None
        self._started = False

    async def _subscriber_loop(self, deliver_local: LocalDeliverer, on_resubscribe: ResubscribeHook | None) -> None:
        redis = await get_pubsub_redis()
        while True:
            pubsub = AcknowledgedPubSub(redis.connection_pool)
            self._subscription = pubsub
            healthy_since: float | None = None
            try:
                await pubsub.subscribe(self._instance_channel())
                while True:
                    get_message = cast("_ReadPubSubMessage", pubsub.get_message)
                    message_raw = await get_message(ignore_subscribe_messages=False, timeout=1.0)
                    # Remember established health before a later Redis read can clear the acknowledgment.
                    if healthy_since is not None and pubsub.acknowledged and self._reconnect.failures:
                        self._reconnect.settle(healthy_since)
                    if message_raw is None or not message_raw:
                        continue
                    message = dict[str, object](message_raw)
                    channel = message.get("channel")
                    if message.get("type") == "subscribe":
                        pubsub.acknowledged = channel in (self._instance_channel(), self._instance_channel().encode())
                        if pubsub.acknowledged:
                            healthy_since = self._reconnect.started()
                            await self._acknowledged(on_resubscribe)
                    elif message.get("type") == "unsubscribe":
                        pubsub.acknowledged = False
                    elif message.get("type") == "message":
                        await self._deliver_message(message.get("data"), deliver_local)
            except Exception as exc:
                logger.warning("[Realtime] Subscription lost: {}", type(exc).__name__)
            finally:
                if not pubsub.acknowledged:
                    healthy_since = None
                pubsub.acknowledged = False
                try:
                    await pubsub.aclose()
                except Exception as exc:
                    logger.warning("[Realtime] Subscription close failed: {}", type(exc).__name__)
            # Every acknowledgment starts a new run. If redis-py cleared it, credit only the health already observed
            # by a successful poll, not time spent without an acknowledgment.
            started_at = self._reconnect.started() if healthy_since is None else healthy_since
            await asyncio.sleep(self._reconnect.next_delay(started_at))

    async def _acknowledged(self, on_resubscribe: ResubscribeHook | None) -> None:
        self._acknowledgments += 1
        if self._acknowledgments == 1 or on_resubscribe is None:
            return
        try:
            await on_resubscribe()
        except Exception as exc:
            logger.warning("[Realtime] Resubscribe hook failed: {}", type(exc).__name__)

    @staticmethod
    async def _deliver_message(payload_raw: object, deliver_local: Callable[..., Awaitable[object]]) -> None:
        """Keep the legacy receive boundary permissive; registration uses LocalDeliverer."""
        try:
            if isinstance(payload_raw, (bytes, bytearray)):
                data = json_loads_object(bytes(payload_raw))
            elif isinstance(payload_raw, str):
                data = json_loads_object(payload_raw)
            else:
                data = json_object_from(payload_raw)
            envelope = ReceivedEnvelope(
                agent_id=data["agent_id"],
                message=data["message"],
                session_id=data.get("session_id"),
                user_id=data.get("user_id"),
            )
            await deliver_local(
                agent_id=envelope.agent_id,
                payload=envelope.message,
                session_id=envelope.session_id,
                user_id=envelope.user_id,
            )
        except Exception as exc:
            logger.warning("[Realtime] Failed to deliver pubsub message: {}", exc)

    async def _list_presence(self, agent_id: str, *, hidden: Collection[str] = ()) -> list[RealtimePresence]:
        redis_client: Redis = await get_redis()
        connection_ids = await redis_client.smembers(self._agent_index_key(agent_id))
        connection_id_texts = [
            text for text in (_redis_text(connection_id) for connection_id in connection_ids) if text not in hidden
        ]
        if not connection_id_texts:
            return []
        async with redis_client.pipeline(transaction=False) as pipe:
            for connection_id_text in connection_id_texts:
                _ = pipe.hgetall(self._connection_key(connection_id_text))
            presence_rows = cast("list[dict[str | bytes, str | bytes]]", await pipe.execute())
        records: list[RealtimePresence] = []
        stale_ids: list[str] = []
        for connection_id_text, presence_raw in zip(connection_id_texts, presence_rows, strict=True):
            if not presence_raw:
                stale_ids.append(connection_id_text)
                continue
            records.append(
                presence_adapter.validate_python(
                    {_redis_text(key): _redis_text(value) for key, value in presence_raw.items()}, strict=True
                )
            )
        if stale_ids:
            _ = await redis_client.srem(self._agent_index_key(agent_id), *stale_ids)
        return records


def _redis_text(value: str | bytes) -> str:
    match value:
        case str():
            return value
        case bytes():
            return value.decode()
        case _:
            assert_never(value)


realtime_router = RealtimeRouter()
