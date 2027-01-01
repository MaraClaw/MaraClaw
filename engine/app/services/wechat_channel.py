"""WeChat iLink Bot long-poll manager and client helpers."""

from __future__ import annotations

import asyncio
import base64
import os
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from random import random as system_random
from typing import TYPE_CHECKING, Final
from weakref import WeakValueDictionary

import httpx

from app.core.domain.channels import ChannelType
from app.core.json_types import (
    JsonObject,
    json_as_str,
    json_as_str_or,
    json_object_from,
    json_object_from_response,
)
from app.core.logging import logger
from app.core.security import header_safe_key
from app.dao.channel_config_dao import channel_config_dao
from app.records.wechat_poll import WECHAT_CONTEXT_CACHE_KEY, WeChatPollState, WeChatRejectionReason
from app.runtime.tasks import jittered_backoff
from app.services.agent_tool_exec.delivery_target import ensure_lease_held
from app.services.service_contracts import WeChatContextEntry

if TYPE_CHECKING:
    from app.services.wechat_message_processor import WeChatMessageItem

WECHAT_ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
WECHAT_CHANNEL_VERSION = "1.0.0"
WECHAT_TEXT_LIMIT = 2000
WECHAT_CONTEXT_CACHE_LIMIT = 100
POLL_RETRY_BASE_SECONDS: Final = 2.0
POLL_RETRY_CAP_SECONDS: Final = 30.0
_random_source: Callable[[], float] = system_random


class WeChatSessionExpiredError(RuntimeError):
    """Raised when the remote iLink session has expired."""


class WeChatPollRefusedError(RuntimeError):
    """iLink refused a poll. The text holds the codes of its answer, never the answer's own text."""


class WeChatLoginChangedError(RuntimeError):
    """Raised when a relink or a deletion replaced the login a poll was started under."""


def random_wechat_uin() -> str:
    """Generate X-WECHAT-UIN according to the protocol spec."""
    value = int.from_bytes(os.urandom(4), "big", signed=False)
    return base64.b64encode(str(value).encode("utf-8")).decode("utf-8")


def build_wechat_headers(token: str, route_tag: str | None = None) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "Authorization": f"Bearer {header_safe_key(token)}",
        "X-WECHAT-UIN": random_wechat_uin(),
    }
    if route_tag not in (None, ""):
        headers["SKRouteTag"] = route_tag
    return headers


def split_wechat_text(text: str, limit: int = WECHAT_TEXT_LIMIT) -> list[str]:
    """Split text conservatively following the protocol's 2000-char guidance."""
    remaining = text or ""
    chunks: list[str] = []
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        segment = remaining[:limit]
        cut = max(segment.rfind("\n\n"), segment.rfind("\n"), segment.rfind(" "))
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return chunks or [""]


async def send_wechat_text_message(
    *,
    token: str,
    base_url: str,
    to_user_id: str,
    context_token: str,
    text: str,
    route_tag: str | None = None,
    strict: bool = False,
) -> None:
    """Send one or more WeChat iLink text messages."""
    async with httpx.AsyncClient(timeout=20) as client:
        for chunk in split_wechat_text(text):
            await ensure_lease_held()
            resp = await client.post(
                f"{base_url.rstrip('/')}/ilink/bot/sendmessage",
                headers=build_wechat_headers(token, route_tag=route_tag),
                json={
                    "msg": {
                        "from_user_id": "",
                        "to_user_id": to_user_id,
                        "client_id": f"maraclaw-wechat:{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}",
                        "message_type": 2,
                        "message_state": 2,
                        "context_token": context_token,
                        "item_list": [
                            {
                                "type": 1,
                                "text_item": {
                                    "text": chunk,
                                },
                            }
                        ],
                    },
                    "base_info": {
                        "channel_version": WECHAT_CHANNEL_VERSION,
                    },
                },
            )
            if strict:
                _ = resp.raise_for_status()
            data = json_object_from_response(resp)
            if strict and (
                not any(key in data for key in ("ret", "errcode"))
                or any(data[key] != 0 for key in ("ret", "errcode") if key in data)
            ):
                raise RuntimeError("WeChat did not acknowledge the message")
            if resp.status_code >= 400:
                raise RuntimeError(f"WeChat sendmessage failed: {resp.text[:300]}")
            ret = data.get("ret", 0)
            errcode = data.get("errcode", 0)
            if ret not in (0, None) or errcode not in (0, None):
                raise RuntimeError(
                    json_as_str(data.get("errmsg")) or f"WeChat sendmessage failed: ret={ret}, errcode={errcode}"
                )


def update_wechat_context_cache(
    extra_config: Mapping[str, object] | None,
    *,
    from_user_id: str,
    context_token: str,
    conv_id: str,
) -> JsonObject:
    extra = json_object_from(extra_config)
    cache = json_object_from(extra.get(WECHAT_CONTEXT_CACHE_KEY))
    entry: WeChatContextEntry = {
        "context_token": context_token,
        "conv_id": conv_id,
        "updated_at": datetime.now(UTC).isoformat(),
    }
    cache[from_user_id] = {**entry}
    if len(cache) > WECHAT_CONTEXT_CACHE_LIMIT:
        ordered = sorted(
            cache.items(),
            key=lambda item: json_as_str_or(json_object_from(item[1]).get("updated_at")),
            reverse=True,
        )
        cache = json_object_from(dict(ordered[:WECHAT_CONTEXT_CACHE_LIMIT]))
    extra[WECHAT_CONTEXT_CACHE_KEY] = cache
    return extra


def get_wechat_context_entry(
    extra_config: Mapping[str, object] | None,
    *,
    from_user_id: str,
) -> JsonObject | None:
    cache = json_object_from(json_object_from(extra_config).get(WECHAT_CONTEXT_CACHE_KEY))
    entry = cache.get(from_user_id)
    return entry if isinstance(entry, dict) else None


async def remember_wechat_context(
    *,
    poll: WeChatPollState,
    from_user_id: str,
    context_token: str,
    conv_id: str,
) -> None:
    """Store where to reply to a sender, in a write fenced on the login the poll runs under.

    Raises ``WeChatLoginChangedError`` once a relink or a deletion has replaced that login.
    """

    def add_sender(cache: JsonObject) -> JsonObject:
        extra = update_wechat_context_cache(
            {WECHAT_CONTEXT_CACHE_KEY: cache},
            from_user_id=from_user_id,
            context_token=context_token,
            conv_id=conv_id,
        )
        return json_object_from(extra[WECHAT_CONTEXT_CACHE_KEY])

    entry = json_object_from(add_sender({})[from_user_id])
    if await channel_config_dao.merge_context(
        poll, from_user_id=from_user_id, entry=entry, limit=WECHAT_CONTEXT_CACHE_LIMIT
    ):
        return
    if not await channel_config_dao.rewrite_context(poll, edit=add_sender):
        raise WeChatLoginChangedError


async def reject_wechat_message(poll: WeChatPollState, *, event_key: str, reason: WeChatRejectionReason) -> None:
    """Make durable that a message of ``poll``'s page can never be accepted, so the page can settle.

    Raises ``WeChatLoginChangedError`` once a relink or a deletion has replaced that login.
    """
    if not await channel_config_dao.reject_message(poll, event_key=event_key, reason=reason):
        raise WeChatLoginChangedError


async def is_wechat_rejection_replay(poll: WeChatPollState, *, event_key: str) -> bool:
    """Whether ``poll``'s login already made this message's rejection durable, so its page is being replayed."""
    return await channel_config_dao.is_message_rejected(poll, event_key=event_key)


def _extract_wechat_text(item_list: list[WeChatMessageItem] | None) -> str:
    parts: list[str] = []
    for item in item_list or []:
        if item["type"] == 1:
            text_item = item.get("text_item")
            text = text_item["text"].strip() if text_item else ""
            if text:
                parts.append(text)
    return "\n".join(parts).strip()


class WeChatPollManager:
    """Manage WeChat iLink long-poll workers per agent."""

    def __init__(self) -> None:
        self._tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._connected: dict[uuid.UUID, bool] = {}
        # The row each running poller last read: what its health write on stop is fenced on.
        self._polls: dict[uuid.UUID, WeChatPollState] = {}
        # One client for every account's long poll, built on first use on the running loop: the manager outlives them.
        self._http: tuple[asyncio.AbstractEventLoop, httpx.AsyncClient] | None = None
        self._lifecycle_locks: WeakValueDictionary[uuid.UUID, asyncio.Lock] = WeakValueDictionary()
        # Replaced by every open(): a start, stop or reconcile that outlives its lifespan does nothing once it gets a
        # lock, and what a stop's cleanup may still touch is fenced on it.
        self._lifespan: object = object()
        self._closing: bool = False

    def open(self) -> None:
        """Admit poller starts again; the connector runtime opens every manager when it starts.

        Each lifespan gets its own lifecycle locks, so a stop an earlier one abandoned never blocks this one.
        """
        self._lifecycle_locks = WeakValueDictionary()
        self._lifespan = object()
        self._closing = False

    def close(self) -> None:
        """Refuse poller starts from now on; draining closes before any cleanup awaits."""
        self._closing = True

    async def start_client(self, agent_id: uuid.UUID, stop_existing: bool = True) -> None:
        # A start or stop still queued on a lock when the manager reopened is a no-op: the new pass applies the row.
        lifespan = self._lifespan
        async with self._lifecycle_locks.setdefault(agent_id, asyncio.Lock()):
            if lifespan is self._lifespan:
                await self._start_client(agent_id, stop_existing)

    async def _start_client(self, agent_id: uuid.UUID, stop_existing: bool) -> None:
        lifespan = self._lifespan
        if stop_existing:
            await self._stop_client(agent_id)
        if lifespan is not self._lifespan:
            return
        if self._closing:
            logger.info(f"[WeChat] Manager is closing; not starting a poller for agent {agent_id}")
            return
        task = asyncio.create_task(self._run_client(agent_id), name=f"wechat-poll-{str(agent_id)[:8]}")
        self._tasks[agent_id] = task
        self._connected[agent_id] = False

    async def stop_client(self, agent_id: uuid.UUID) -> None:
        lifespan = self._lifespan
        async with self._lifecycle_locks.setdefault(agent_id, asyncio.Lock()):
            if lifespan is self._lifespan:
                await self._stop_client(agent_id)

    async def _stop_client(self, agent_id: uuid.UUID) -> None:
        lifespan = self._lifespan
        task = self._tasks.pop(agent_id, None)
        poll = self._polls.pop(agent_id, None)
        if task:
            _ = task.cancel()
            _ = await asyncio.wait({task})
            if not task.cancelled():
                task.result()
        if lifespan is not self._lifespan:
            # The manager reopened while this stop waited: the new lifespan's poller owns the agent's health now.
            return
        self._connected[agent_id] = False
        if poll is not None:
            await self._set_connected(poll, False)

    async def stop_all(self) -> None:
        self.close()
        lifespan = self._lifespan
        # Let go of the client before anything awaits: a step the runtime abandons must not leave it to a later lifespan.
        detached = [self._http]
        self._http = None
        try:
            results = await asyncio.gather(
                *(self.stop_client(agent_id) for agent_id in tuple(self._tasks)),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    logger.warning("[WeChat] Client cleanup failed: {}", result)
            if lifespan is self._lifespan:
                self._connected.clear()
                self._polls.clear()
        finally:
            # A poller not yet cancelled may have built a client while the others stopped. A client of another loop is
            # dropped unclosed, as ``_client`` does: its pool died with that loop. A stop that outlived its lifespan
            # leaves alone whatever a reopened manager built since.
            if lifespan is self._lifespan:
                detached.append(self._http)
                self._http = None
            running = asyncio.get_running_loop()
            closing = [held[1].aclose() for held in detached if held is not None and held[0] is running]
            await asyncio.shield(asyncio.gather(*closing))

    async def reconcile_clients(self) -> None:
        lifespan = self._lifespan
        configured_agent_ids: set[uuid.UUID] = set()
        configs = await channel_config_dao.list_configured(ChannelType.WECHAT)
        for cfg in configs:
            token = json_as_str_or(json_object_from(cfg.extra_config).get("bot_token")).strip()
            if token:
                configured_agent_ids.add(cfg.agent_id)

        for agent_id in configured_agent_ids:
            async with self._lifecycle_locks.setdefault(agent_id, asyncio.Lock()):
                if lifespan is not self._lifespan:
                    return
                task = self._tasks.get(agent_id)
                if task is None or task.done():
                    await self._start_client(agent_id, stop_existing=True)

        for agent_id in list(self._tasks):
            if lifespan is not self._lifespan:
                return
            if agent_id not in configured_agent_ids:
                await self.stop_client(agent_id)

    async def _run_client(self, agent_id: uuid.UUID) -> None:
        from app.services.wechat_message_processor import process_wechat_message

        lifespan = self._lifespan
        failures = 0
        poll: WeChatPollState | None = None
        try:
            while True:
                poll = await channel_config_dao.poll_state(agent_id)
                if poll is None:
                    logger.info(f"[WeChat] Channel config missing for agent {agent_id}, stopping poller")
                    return
                self._polls[agent_id] = poll
                connected = poll.is_connected

                if not poll.token:
                    logger.info(f"[WeChat] No bot token for agent {agent_id}, stopping poller")
                    await self._set_connected(poll, False)
                    return

                try:
                    data = await self._fetch_updates(
                        token=poll.token,
                        base_url=poll.base_url or WECHAT_ILINK_BASE_URL,
                        cursor=poll.cursor,
                        route_tag=poll.route_tag,
                    )
                    self._connected[agent_id] = True
                    if not connected:
                        await self._set_connected(poll, True)
                        connected = True
                    if poll.session_expired and not await channel_config_dao.record_poll(poll, session_expired=False):
                        raise WeChatLoginChangedError

                    new_cursor = json_as_str_or(data.get("get_updates_buf"))
                    msgs = data.get("msgs")
                    if isinstance(msgs, list):
                        for msg in msgs:
                            await process_wechat_message(agent_id, msg, poll)
                    if (
                        new_cursor
                        and new_cursor != poll.cursor
                        and not await channel_config_dao.record_poll(poll, cursor=new_cursor)
                    ):
                        raise WeChatLoginChangedError
                    failures = 0
                except WeChatLoginChangedError:
                    logger.info(f"[WeChat] Login changed for agent {agent_id}, dropping the page of the old login")
                except WeChatSessionExpiredError:
                    logger.warning(f"[WeChat] Session expired for agent {agent_id}")
                    if connected:
                        await self._set_connected(poll, False)
                    if (poll.session_expired and not poll.cursor) or await channel_config_dao.record_poll(
                        poll, cursor="", session_expired=True
                    ):
                        return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._connected[agent_id] = False
                    if connected:
                        await self._set_connected(poll, False)
                    detail = str(exc) if isinstance(exc, WeChatPollRefusedError) else type(exc).__name__
                    logger.error(f"[WeChat] Poll error for agent {agent_id}: {detail}")
                    await asyncio.sleep(
                        jittered_backoff(
                            failures,
                            base_seconds=POLL_RETRY_BASE_SECONDS,
                            cap_seconds=POLL_RETRY_CAP_SECONDS,
                            random=_random_source,
                        )
                    )
                    failures += 1
        except asyncio.CancelledError:
            # A cancellation that ends after the manager reopened leaves the health to the new lifespan's poller.
            if poll is not None and lifespan is self._lifespan:
                await self._set_connected(poll, False)
            raise

    def _client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._http is None or self._http[0] is not loop:
            # A client of another loop is dropped unclosed: its pool died with that loop and cannot be awaited here.
            # Every account holds one long poll open at a time, so the pool must not cap them.
            self._http = (loop, httpx.AsyncClient(timeout=40, limits=httpx.Limits(max_connections=None)))
        return self._http[1]

    async def _fetch_updates(self, *, token: str, base_url: str, cursor: str, route_tag: str | None) -> JsonObject:
        resp = await self._client().post(
            f"{base_url.rstrip('/')}/ilink/bot/getupdates",
            headers=build_wechat_headers(token, route_tag=route_tag),
            json={
                "get_updates_buf": cursor,
                "base_info": {
                    "channel_version": WECHAT_CHANNEL_VERSION,
                },
            },
        )
        data = json_object_from_response(resp)
        if resp.status_code >= 400:
            raise WeChatPollRefusedError(f"HTTP {resp.status_code}")
        ret = data.get("ret", 0)
        errcode = data.get("errcode", 0)
        if ret == -14 or errcode == -14:
            raise WeChatSessionExpiredError(json_as_str(data.get("errmsg")) or "session expired")
        if ret not in (0, None) or errcode not in (0, None):
            raise WeChatPollRefusedError(f"ret={ret}, errcode={errcode}")
        return data

    async def _set_connected(self, poll: WeChatPollState, connected: bool) -> None:
        await channel_config_dao.set_connected(
            poll.config_id, connected=connected, login_generation=poll.login_generation
        )


wechat_poll_manager = WeChatPollManager()
