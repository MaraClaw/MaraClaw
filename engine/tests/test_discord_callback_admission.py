import asyncio
from contextlib import asynccontextmanager, nullcontext, suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import anyio
import discord
import httpx
import pytest
from fastapi import HTTPException
from tests.channel_media_fixtures import HANG_GUARD_SECONDS, REAL_CLIENT

from app.services.channels import submissions
from im_token_cache_fakes import captured_app_log
from stream_source_fixtures import configured_rows, connection_config


@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
async def test_actual_sdk_dispatch_bounds_durable_waiters_before_typing_and_restarts_fresh(monkeypatch, outcome):
    from app.services import discord_gateway

    manager, agent_id = discord_gateway.DiscordGatewayManager(), uuid4()
    config = connection_config(monkeypatch, agent_id, "discord", credential="token")
    _ = configured_rows(monkeypatch, [config])
    connected, started, refused, release = (asyncio.Event() for _ in range(4))
    clients, entered, committed, typing, replies = [], [], [], [], []
    reply_release = asyncio.Event()
    deliveries, runners = [], []
    failing = outcome == "failure"

    async def start(client, token, *, reconnect):
        await client._async_setup_hook()
        clients.append(client)
        connected.set()
        await asyncio.Event().wait()

    async def accept(event):
        entered.append(event)
        if len(entered) == 8:
            started.set()
        await release.wait()
        if failing:
            raise RuntimeError("database unavailable")
        committed.append(event)

    @asynccontextmanager
    async def show_typing():
        typing.append(True)
        yield

    async def reply(content, *, mention_author):
        replies.append(content)
        refused.set()
        await reply_release.wait()

    def message(index):
        return SimpleNamespace(
            id=index,
            author=SimpleNamespace(id=1, name="sender"),
            guild=None,
            mentions=[],
            content="hello",
            channel=SimpleNamespace(id=2, typing=show_typing),
            reply=reply,
        )

    monkeypatch.setattr(discord_gateway, "_HAS_DISCORD", True)
    monkeypatch.setattr(discord_gateway, "_get_discord_module", lambda: discord)
    monkeypatch.setattr(discord.Client, "start", start)
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    try:
        await manager.start_client(agent_id, "token")
        await asyncio.wait_for(connected.wait(), 1)
        client = clients[-1]
        runners.append(manager._tasks[agent_id])
        await manager.reconcile_clients()
        assert manager._clients[agent_id] is client
        schedule = client._schedule_event

        def record_schedule(coro, name, *args, **kwargs):
            task = schedule(coro, name, *args, **kwargs)
            deliveries.append(task)
            return task

        monkeypatch.setattr(client, "_schedule_event", record_schedule)
        for index in range(32):
            client.dispatch("message", message(index))
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.wait_for(refused.wait(), 1)
        await asyncio.wait_for(asyncio.gather(*deliveries[9:]), 1)
        assert sum(not task.done() for task in deliveries) == 9
        assert len(entered) == len(typing) == 8
        assert committed == []
        assert all("capacity is full" in content for content in replies)
        assert len(replies) == 1
        reply_release.set()
        await asyncio.wait_for(deliveries[8], 1)
        old_handler = client.on_message
        await client.on_ready()
        if outcome == "cancel":
            await manager.stop_client(agent_id)
        else:
            release.set()
            await asyncio.wait_for(asyncio.gather(*tuple(manager._callbacks[agent_id].tasks)), 1)
        assert len(committed) == (8 if outcome == "success" else 0)
        await manager.stop_client(agent_id)
        assert client.is_closed()
        connected.clear()
        failing = False
        release.set()
        await manager.start_client(agent_id, "token")
        await asyncio.wait_for(connected.wait(), 1)
        with pytest.raises(asyncio.CancelledError):
            await old_handler(message("stale"))
        await clients[-1].on_message(message("fresh"))
        assert len(entered) == len(typing) == 9
    finally:
        reply_release.set()
        release.set()
        await manager.stop_all()
        for runner in runners:
            if not runner.done():
                runner.cancel()
        await asyncio.gather(*runners, return_exceptions=True)
        assert all(client.is_closed() for client in clients)


@pytest.mark.parametrize("mutation", ["secret", "mode", "recreated", "during_processing"])
async def test_connected_gateway_revokes_typing_and_error_replies_before_new_effects(monkeypatch, mutation):
    from app.services import discord_gateway

    manager, agent_id = discord_gateway.DiscordGatewayManager(), uuid4()
    config = connection_config(monkeypatch, agent_id, "discord", credential="token")
    connected = asyncio.Event()
    clients, typing = [], []
    reply = AsyncMock()

    async def start(client, token, *, reconnect):
        await client._async_setup_hook()
        clients.append(client)
        connected.set()
        await asyncio.Event().wait()

    @asynccontextmanager
    async def show_typing():
        typing.append(True)
        yield

    async def interrupted(event):
        config.app_secret = "rotated"
        raise RuntimeError("database interrupted")

    accept = AsyncMock(side_effect=interrupted)
    monkeypatch.setattr(discord_gateway, "_get_discord_module", lambda: discord)
    monkeypatch.setattr(discord.Client, "start", start)
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    try:
        await manager.start_client(agent_id, "token")
        await asyncio.wait_for(connected.wait(), 1)
        match mutation:
            case "secret":
                config.app_secret = "rotated"
            case "mode":
                config.extra_config = {"connection_mode": "webhook"}
            case "recreated":
                config.id = uuid4()
            case "during_processing":
                pass
            case _:
                raise AssertionError(mutation)
        message = SimpleNamespace(
            id=1,
            author=SimpleNamespace(id=1, name="sender"),
            guild=None,
            mentions=[],
            content="hello",
            channel=SimpleNamespace(id=2, typing=show_typing),
            reply=reply,
        )
        with suppress(HTTPException):
            await clients[-1].on_message(message)
        assert typing == ([True] if mutation == "during_processing" else [])
        assert accept.await_count == (1 if mutation == "during_processing" else 0)
        reply.assert_not_awaited()
        assert not manager._tasks[agent_id].done()
    finally:
        await manager.stop_all()
        assert all(client.is_closed() for client in clients)


async def test_a_received_message_is_logged_by_agent_and_length_without_sender_or_text(monkeypatch):
    from app.services import discord_gateway

    # Given a connected gateway and a direct message whose sender and text carry a marker.
    manager, agent_id = discord_gateway.DiscordGatewayManager(), uuid4()
    _ = connection_config(monkeypatch, agent_id, "discord", credential="token")
    connected, clients = asyncio.Event(), []

    async def start(client, token, *, reconnect):
        clients.append(client)
        connected.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(discord_gateway, "_get_discord_module", lambda: discord)
    monkeypatch.setattr(discord.Client, "start", start)
    monkeypatch.setattr(submissions, "accept_channel_event", AsyncMock())
    message = SimpleNamespace(
        id=1,
        author=SimpleNamespace(id=1, name="marker-42"),
        guild=None,
        mentions=[],
        content="text marker-42",
        channel=SimpleNamespace(id=2, typing=nullcontext),
        reply=AsyncMock(),
    )
    try:
        await manager.start_client(agent_id, "token")
        await asyncio.wait_for(connected.wait(), 1)
        # When it is received.
        with captured_app_log() as log:
            await clients[-1].on_message(message)
    finally:
        await manager.stop_all()
    # Then the one line leads to the agent and holds the length alone.
    assert "marker-42" not in "".join(log)
    (line,) = log
    assert f"agent {agent_id}: 14 characters" in line


async def test_a_row_switched_from_gateway_to_webhook_loses_its_gateway_client_on_the_next_pass(monkeypatch):
    from app.services import discord_gateway

    # Given a gateway client started by a connector pass.
    manager, agent_id = discord_gateway.DiscordGatewayManager(), uuid4()
    config = connection_config(monkeypatch, agent_id, "discord", credential="token")
    _ = configured_rows(monkeypatch, [config])
    connected = asyncio.Event()

    async def start(client, token, *, reconnect):
        connected.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(discord_gateway, "_HAS_DISCORD", True)
    monkeypatch.setattr(discord_gateway, "_get_discord_module", lambda: discord)
    monkeypatch.setattr(discord.Client, "start", start)
    try:
        await manager.reconcile_clients()
        await asyncio.wait_for(connected.wait(), 1)
        task = manager._tasks[agent_id]
        # When the saved row switches to webhook mode.
        config.extra_config = {"connection_mode": "webhook"}
        await manager.reconcile_clients()
        # Then the next pass stops the gateway client.
        assert task.done()
        assert manager.tracked_agents() == set()
    finally:
        await manager.stop_all()


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        (httpx.Response(204), "acknowledged"),
        (httpx.Response(400, json={"code": 40060}), "acknowledged"),
        (httpx.Response(400, json={"code": 50035}), "refused"),
        (httpx.Response(404, json={"code": 10062}), "refused"),
        (httpx.Response(429, json={"retry_after": 1}), "refused"),
        (httpx.Response(400, content=b"invalid-json"), "refused"),
        (httpx.Response(503), "lost"),
        (httpx.ReadTimeout("lost"), "lost"),
        (httpx.ConnectError("unreachable"), "lost"),
    ],
)
async def test_a_deferral_tells_acknowledgement_refusal_and_a_lost_answer_apart(monkeypatch, answer, outcome):
    from app.services.channels import discord_media

    requests, clients = [], []

    def handle(request):
        requests.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def client(**kwargs):
        clients.append(kwargs)
        return REAL_CLIENT(transport=httpx.MockTransport(handle))

    monkeypatch.setattr(discord_media, "public_http_client", client)
    assert await discord_media.defer_discord_media("123", "token/with?marks", 2.0) == outcome
    assert clients == [{"timeout": 2, "origin": "https://discord.com"}]
    assert [request.url.raw_path for request in requests] == [
        b"/api/v10/interactions/123/token%2Fwith%3Fmarks/callback"
    ]
    assert requests[0].content == b'{"type":5}'
    assert "authorization" not in requests[0].headers


@pytest.mark.parametrize("window", [0.0, 0.05])
async def test_a_deferral_ends_lost_when_its_window_closes_before_discord_answers(monkeypatch, window):
    from app.services.channels import discord_media

    # Given: discord.com takes the request and never answers
    requests = []

    async def stall(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        with anyio.fail_after(HANG_GUARD_SECONDS):
            await anyio.Event().wait()
        raise AssertionError("discord.com never answers")

    monkeypatch.setattr(
        discord_media, "public_http_client", lambda **_kwargs: REAL_CLIENT(transport=httpx.MockTransport(stall))
    )
    # When / Then: wall time ends it, and a window already spent sends nothing at all
    assert await discord_media.defer_discord_media("123", "token", window) == "lost"
    assert len(requests) == (0 if window == 0 else 1)
