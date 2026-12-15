"""The execution must still own its recipient when a provider request leaves the engine."""

from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from tests.channel_wire_fixtures import LeaseLostError, Wire, configure_offline_providers, reply

from app.records.channel_config import ChannelConfigRecord
from app.services import feishu_service
from app.services.agent_tool_exec import channel_provider_chat as chat


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> ChannelConfigRecord:
    configure_offline_providers(monkeypatch)
    configured = ChannelConfigRecord(
        id=uuid4(),
        agent_id=uuid4(),
        app_id="robot",
        app_secret="secret",
        extra_config={"service_url": "https://smba.trafficmanager.net/amer/", "wecom_agent_id": "7"},
    )
    monkeypatch.setattr(chat.channel_config_dao, "get_configured_for_agent", AsyncMock(return_value=configured))
    return configured


async def test_feishu_loses_lease_during_token_exchange(monkeypatch: pytest.MonkeyPatch, config: ChannelConfigRecord):
    wire = Wire(monkeypatch, {"messages": reply(200, {"code": 0})})

    def token(_request: httpx.Request) -> httpx.Response:
        wire.lose_lease()
        return httpx.Response(200, json={"app_access_token": "token", "expire": 7200})

    wire.routes["internal"] = token
    with wire.fenced(uuid4()), pytest.raises(LeaseLostError):
        await feishu_service.feishu_service.send_message(config.app_id, config.app_secret, "ou_1", "text", "hello")
    assert wire.events == ["internal", "lease"]
