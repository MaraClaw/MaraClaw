from collections.abc import Callable, Sequence
from unittest.mock import ANY, AsyncMock
from uuid import UUID, uuid4

import pytest
from websockets.asyncio.client import connect
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus, SecurityError
from websockets.http11 import Response

from app.core.domain.channels import ChannelType
from app.core.stored_credentials import StoredCredentialError
from app.dao.channel_config_dao import channel_config_dao
from app.records.channel_authority import ChannelStreamAuthority, LoadedChannelStream
from app.records.channel_config import ChannelConfigRecord
from app.services.channels import stream_reconcile
from app.services.channels.stream_reconcile import StreamReconciler


def connection_config(monkeypatch, agent_id, provider, *, app_id="app", credential="secret"):
    config = ChannelConfigRecord(
        id=uuid4(),
        agent_id=agent_id,
        channel_type=ChannelType(provider),
        app_id=app_id,
        app_secret=credential,
        is_configured=True,
        extra_config={
            "connection_mode": "gateway" if provider == "discord" else "websocket",
            "bot_id": "bot",
            "bot_secret": credential,
        },
    )
    monkeypatch.setattr(channel_config_dao, "get", AsyncMock(return_value=config))
    monkeypatch.setattr(channel_config_dao, "get_for_agent", AsyncMock(return_value=config))
    monkeypatch.setattr(channel_config_dao, "set_connected", AsyncMock())
    return config


def authority_of(config: ChannelConfigRecord) -> ChannelStreamAuthority:
    """The stored view of a plaintext test row: its secrets stand in for their sealed bytes."""
    return ChannelStreamAuthority(
        config.id,
        config.agent_id,
        config.channel_type,
        config.is_connected,
        config.app_id,
        config.app_secret,
        {key: config.extra_config.get(key) for key in ("connection_mode", "bot_id", "bot_secret")},
    )


class ConfiguredRows:
    """The projection and the full load of plaintext rows, remembering the ids of every load a pass asked for."""

    def __init__(self, rows: Sequence[ChannelConfigRecord]) -> None:
        self.rows: list[ChannelConfigRecord] = list(rows)
        self.loads: list[list[UUID]] = []

    async def project(self, channel_type: ChannelType) -> list[ChannelStreamAuthority]:
        return [authority_of(row) for row in self.rows if row.is_configured and row.channel_type == channel_type]

    async def load(
        self, ids: Sequence[UUID], channel_type: ChannelType, wanted: Callable[[ChannelStreamAuthority], bool]
    ) -> list[LoadedChannelStream]:
        self.loads.append(list(ids))
        return [
            LoadedChannelStream(authority_of(row), row)
            for row in self.rows
            if row.id in ids and row.is_configured and row.channel_type == channel_type and wanted(authority_of(row))
        ]


def configured_rows(monkeypatch, rows: Sequence[ChannelConfigRecord] = ()) -> ConfiguredRows:
    """Serve ``rows`` to every stream reconciler through the DAO's projection and full load."""
    configured = ConfiguredRows(rows)
    monkeypatch.setattr(channel_config_dao, "list_configured_authority", configured.project)
    monkeypatch.setattr(channel_config_dao, "load_stream_rows", configured.load)
    return configured


async def check_failed_start_backs_off_and_loads_only_when_due(monkeypatch, manager, provider: str) -> None:
    """A start that raises is retried only once its backoff is due, and each try loads the row exactly once."""
    now = [0.0]
    manager._reconciler = StreamReconciler(ChannelType(provider), "[test]", clock=lambda: now[0])
    config = connection_config(monkeypatch, uuid4(), provider)
    configured = configured_rows(monkeypatch, [config])
    start = AsyncMock(side_effect=RuntimeError("sdk refused"))
    monkeypatch.setattr(manager, "_start_client", start)
    await manager.reconcile_clients()
    assert start.await_count == 1
    assert configured.loads == [[config.id]]
    now[0] = stream_reconcile.RETRY_BASE_SECONDS - 1
    await manager.reconcile_clients()
    assert start.await_count == 1
    assert len(configured.loads) == 1
    now[0] = stream_reconcile.RETRY_BASE_SECONDS
    await manager.reconcile_clients()
    assert start.await_count == 2
    assert configured.loads == [[config.id], [config.id]]


async def check_corrupt_row_fails_the_pass_before_any_client_is_touched(monkeypatch, manager, provider: str) -> None:
    """A row that cannot be opened fails the whole pass, so readiness never counts it and no client changes."""
    config = connection_config(monkeypatch, uuid4(), provider)
    _ = configured_rows(monkeypatch, [config])
    load = AsyncMock(side_effect=StoredCredentialError())
    monkeypatch.setattr(channel_config_dao, "load_stream_rows", load)
    start, stop = AsyncMock(), AsyncMock()
    monkeypatch.setattr(manager, "_start_client", start)
    monkeypatch.setattr(manager, "stop_client", stop)
    with pytest.raises(StoredCredentialError):
        await manager.reconcile_clients()
    load.assert_awaited_once_with([config.id], ChannelType(provider), ANY)
    start.assert_not_awaited()
    stop.assert_not_awaited()
    assert manager.tracked_agents() == set()


def refused_redirect(url: str) -> Exception:
    """The WebSocket library's own refusal to follow ``url`` to an address without TLS; its text quotes that address."""
    moved = Response(302, "Found", Headers(Location=url.replace("wss://", "ws://")))
    refusal = connect(url).process_redirect(InvalidStatus(moved))
    assert isinstance(refusal, SecurityError)
    return refusal
