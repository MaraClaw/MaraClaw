from __future__ import annotations

import asyncio
import sys
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from types import ModuleType
from typing import ClassVar

import pytest

from stream_source_fixtures import (
    check_corrupt_row_fails_the_pass_before_any_client_is_touched,
    check_failed_start_backs_off_and_loads_only_when_due,
    configured_rows,
    connection_config,
)

type EventHandler = Callable[..., Awaitable[None]]


@dataclass(frozen=True, slots=True)
class FakeUser:
    name: str
    discriminator: str
    id: int


class FakeIntents:
    def __init__(self) -> None:
        self.message_content = False

    @classmethod
    def default(cls) -> FakeIntents:
        return cls()


class FakeMessage:
    pass


class FakeLoginError(Exception):
    pass


class FakeClient:
    initial_user: ClassVar[FakeUser | None] = None
    instances: ClassVar[list[FakeClient]] = []

    def __init__(self, *, intents: FakeIntents) -> None:
        self.intents = intents
        self.user = self.initial_user
        self.events: list[EventHandler] = []
        self.closed = False
        self.started = asyncio.Event()
        self.token = ""
        self.instances.append(self)

    def event(self, callback: EventHandler) -> EventHandler:
        self.events.append(callback)
        return callback

    async def start(self, token: str, *, reconnect: bool) -> None:
        self.token = token
        self.started.set()
        await asyncio.Event().wait()

    def is_closed(self) -> bool:
        return self.closed

    async def close(self) -> None:
        self.closed = True


class FakeDiscordModule(ModuleType):
    Intents: type[FakeIntents]
    Client: type[FakeClient]
    Message: type[FakeMessage]
    LoginFailure: type[FakeLoginError]

    def __init__(self) -> None:
        super().__init__("discord")
        self.Intents = FakeIntents
        self.Client = FakeClient
        self.Message = FakeMessage
        self.LoginFailure = FakeLoginError


class FakeLogger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def info(self, message: str) -> None:
        self.messages.append(message)


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Import the gateway module against the fake SDK, so the manager sees discord.py installed."""
    FakeClient.instances.clear()
    monkeypatch.setitem(sys.modules, "discord", FakeDiscordModule())

    import app.services

    monkeypatch.delitem(sys.modules, "app.services.discord_gateway", raising=False)
    monkeypatch.delattr(app.services, "discord_gateway", raising=False)

    from app.services import discord_gateway

    return discord_gateway


@pytest.mark.asyncio
async def test_on_ready_handles_absent_and_present_client_users(
    monkeypatch: pytest.MonkeyPatch, gateway: ModuleType
) -> None:
    test_logger = FakeLogger()
    monkeypatch.setattr(gateway, "logger", test_logger)

    absent_agent_id = uuid.uuid4()
    token = "to\nken"  # as a terminal wraps a token when it is copied
    connection_config(monkeypatch, absent_agent_id, "discord", credential=token)
    FakeClient.initial_user = None
    absent_manager = gateway.DiscordGatewayManager()
    await absent_manager.start_client(absent_agent_id, token)
    absent_client = FakeClient.instances[-1]
    assert absent_client.intents.message_content is True
    await absent_client.started.wait()
    assert absent_client.token == "token"
    absent_on_ready = absent_client.events[0]
    absent_log_count = len(test_logger.messages)

    await absent_on_ready()

    assert len(test_logger.messages) == absent_log_count
    absent_task = absent_manager._tasks[absent_agent_id]
    await absent_manager.stop_client(absent_agent_id)
    await absent_task

    present_agent_id = uuid.uuid4()
    connection_config(monkeypatch, present_agent_id, "discord", credential="token")
    FakeClient.initial_user = FakeUser(name="Mara", discriminator="0001", id=42)
    present_manager = gateway.DiscordGatewayManager()
    await present_manager.start_client(present_agent_id, "token")
    present_client = FakeClient.instances[-1]
    await present_client.started.wait()
    present_on_ready = present_client.events[0]
    present_log_count = len(test_logger.messages)

    await present_on_ready()

    assert len(test_logger.messages) == present_log_count + 1
    assert "Mara" not in test_logger.messages[-1]
    assert f"{present_agent_id}: 42" in test_logger.messages[-1]
    present_task = present_manager._tasks[present_agent_id]
    await present_manager.stop_client(present_agent_id)
    await present_task


@pytest.mark.asyncio
async def test_reconcile_keeps_an_unchanged_gateway_and_stops_it_after_a_switch_to_webhook(
    monkeypatch: pytest.MonkeyPatch, gateway: ModuleType
) -> None:
    agent_id = uuid.uuid4()
    config = connection_config(monkeypatch, agent_id, "discord", credential="token")
    configured = configured_rows(monkeypatch, [config])
    manager = gateway.DiscordGatewayManager()

    # A cold manager opens the row once to start its client, and never again while it is unchanged.
    await manager.reconcile_clients()
    client = FakeClient.instances[-1]
    await client.started.wait()
    task = manager._tasks[agent_id]

    await manager.reconcile_clients()

    assert FakeClient.instances == [client]
    assert manager._tasks[agent_id] is task
    assert configured.loads == [[config.id]]

    configured.rows[:] = [replace(config, extra_config={"connection_mode": "webhook"})]
    await manager.reconcile_clients()

    assert client.closed
    assert task.done()
    assert manager.tracked_agents() == set()


@pytest.mark.asyncio
async def test_a_failed_gateway_start_backs_off_and_loads_the_row_only_when_a_retry_is_due(
    monkeypatch: pytest.MonkeyPatch, gateway: ModuleType
) -> None:
    await check_failed_start_backs_off_and_loads_only_when_due(monkeypatch, gateway.DiscordGatewayManager(), "discord")


@pytest.mark.asyncio
async def test_a_corrupt_gateway_row_fails_the_pass_before_any_client_is_touched(
    monkeypatch: pytest.MonkeyPatch, gateway: ModuleType
) -> None:
    await check_corrupt_row_fails_the_pass_before_any_client_is_touched(
        monkeypatch, gateway.DiscordGatewayManager(), "discord"
    )
