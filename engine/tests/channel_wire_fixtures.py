"""A scripted stand-in for the DingTalk and Slack endpoints, with requests and lease checks on one timeline."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest

from app.services.agent_tool_exec import channel_provider_chat, channel_provider_im
from app.services.agent_tool_exec.delivery_target import DeliveryTarget, delivery_target
from im_token_cache_fakes import install_token_cache

type SyncRoute = Callable[[httpx.Request], httpx.Response]
type Route = SyncRoute | Callable[[httpx.Request], Awaitable[httpx.Response]]


class LeaseLostError(Exception):
    pass


class Wire:
    """Answers each endpoint a sender calls from its route; every request and every lease check is logged in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, routes: dict[str, Route]) -> None:
        self.events: list[str] = []
        self.routes = routes
        self.lost = False
        original = httpx.AsyncClient

        async def handle(request: httpx.Request) -> httpx.Response:
            endpoint = request.url.path.rsplit("/", 1)[-1]
            self.events.append(endpoint)
            answer = self.routes[endpoint](request)
            return answer if isinstance(answer, httpx.Response) else await answer

        def client(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
            return original(transport=httpx.MockTransport(handle))

        monkeypatch.setattr(httpx, "AsyncClient", client)

    async def check_lease(self) -> None:
        self.events.append("lease")
        if self.lost:
            raise LeaseLostError("the execution lease is gone")

    def lose_lease(self) -> None:
        self.lost = True

    @contextmanager
    def fenced(self, member_id: UUID) -> Generator[None]:
        with delivery_target.set(DeliveryTarget("member", member_id, self.check_lease)):
            yield

    def count(self, endpoint: str) -> int:
        return self.events.count(endpoint)


def reply(status: int, body: dict[str, object]) -> SyncRoute:
    return lambda _request: httpx.Response(status, json=body)


def failing(error: type[httpx.TransportError]) -> SyncRoute:
    def raise_error(request: httpx.Request) -> httpx.Response:
        raise error("transport failure", request=request)

    return raise_error


DINGTALK_TOKEN = reply(200, {"errcode": 0, "access_token": "token", "expires_in": 7200})
DINGTALK_ACK = reply(200, {"processQueryKey": "query"})
SLACK_OPEN = reply(200, {"ok": True, "channel": {"id": "DEVE"}})
SLACK_POSTED = reply(200, {"ok": True})


def dingtalk(monkeypatch: pytest.MonkeyPatch, **routes: Route) -> Wire:
    return Wire(monkeypatch, {"gettoken": DINGTALK_TOKEN, "batchSend": DINGTALK_ACK, **routes})


def slack(monkeypatch: pytest.MonkeyPatch, **routes: Route) -> Wire:
    return Wire(monkeypatch, {"conversations.open": SLACK_OPEN, "chat.postMessage": SLACK_POSTED, **routes})


def configure_offline_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    """No Redis token cache, a configured DingTalk and Slack channel for every agent, and no history to save."""
    _ = install_token_cache(monkeypatch)
    config = SimpleNamespace(app_id="robot", app_secret="xoxb-secret", extra_config={})
    lookup = AsyncMock(return_value=config)
    monkeypatch.setattr(channel_provider_im.channel_config_dao, "get_configured_for_agent", lookup)
    monkeypatch.setattr(channel_provider_chat.channel_config_dao, "get_configured_for_agent", lookup)
    monkeypatch.setattr(channel_provider_im.channel_provider_common, "_save_channel_message", AsyncMock())
    monkeypatch.setattr(channel_provider_chat, "_save_channel_message", AsyncMock())
