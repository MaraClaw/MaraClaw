"""The execution must still own its recipient when a provider request leaves the engine."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from tests.channel_wire_fixtures import LeaseLostError, Wire, configure_offline_providers, failing, reply

from app.api import teams
from app.records.channel_config import ChannelConfigRecord
from app.records.org import OrgMemberRecord
from app.records.outbound_plan import OutboundChunk, OutboundProvider, OutboundTarget
from app.services import feishu_service, wechat_channel
from app.services.agent_tool_exec import channel_provider_chat as chat, channel_provider_im as im
from app.services.agent_tool_exec.feishu_message import _send_feishu_message
from app.services.channels import google_chat, outbound_transport
from app.services.channels.outbound_plan import ConfiguredOutbound
from app.services.okr_outreach_effects import ResultKind, classify_result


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


@pytest.mark.parametrize(
    ("token_ok", "status", "code", "expected"),
    [
        (False, 200, 0, ResultKind.FAILED),
        (True, 503, 0, ResultKind.UNCERTAIN),
        (True, 503, 123, ResultKind.UNCERTAIN),
        (True, 200, False, ResultKind.UNCERTAIN),
        (True, 200, 123, ResultKind.FAILED),
        (True, 200, 0, ResultKind.CONFIRMED),
    ],
)
async def test_feishu_retries_only_a_known_refusal(
    monkeypatch: pytest.MonkeyPatch,
    config: ChannelConfigRecord,
    token_ok: bool,
    status: int,
    code: int,
    expected: ResultKind,
):
    monkeypatch.setattr(chat.channel_config_dao, "get_for_agent", AsyncMock(return_value=config))
    monkeypatch.setattr("app.services.agent_tool_exec.feishu_message._save_outgoing_to_feishu_session", AsyncMock())
    token: dict[str, object] = {"app_access_token": "token", "expire": 7200} if token_ok else {"code": 999}
    wire = Wire(monkeypatch, {"internal": reply(200, token), "messages": reply(status, {"code": code})})
    member = OrgMemberRecord(id=uuid4(), name="Alex", external_id="ou_1")
    with wire.fenced(member.id):
        result = await _send_feishu_message(
            config.agent_id, {"member_name": "Alex", "message": "check in"}, member=member
        )
    assert wire.count("messages") == int(token_ok)
    assert classify_result("send_channel_message", result).kind == expected


async def test_feishu_token_timeout_is_safe_to_retry(monkeypatch: pytest.MonkeyPatch, config: ChannelConfigRecord):
    monkeypatch.setattr(chat.channel_config_dao, "get_for_agent", AsyncMock(return_value=config))
    member = OrgMemberRecord(id=uuid4(), name="Alex", external_id="ou_1")
    wire = Wire(monkeypatch, {"internal": failing(httpx.ReadTimeout)})
    with wire.fenced(member.id):
        result = await _send_feishu_message(
            config.agent_id, {"member_name": "Alex", "message": "check in"}, member=member
        )
    assert wire.count("messages") == 0
    assert classify_result("send_channel_message", result).kind == ResultKind.FAILED


@pytest.mark.parametrize("expired", [True, False])
async def test_wecom_posts_to_the_configured_agent_only_while_leased(
    monkeypatch: pytest.MonkeyPatch, config: ChannelConfigRecord, expired: bool
):
    wire = Wire(monkeypatch, {"send": reply(200, {"errcode": 0})})

    def token(_request: httpx.Request) -> httpx.Response:
        if expired:
            wire.lose_lease()
        return httpx.Response(200, json={"errcode": 0, "access_token": "token", "expires_in": 7200})

    wire.routes["gettoken"] = token
    member = OrgMemberRecord(id=uuid4(), external_id="alex", name="Alex")
    with wire.fenced(member.id):
        result = await im._send_wecom_message(config.agent_id, "Alex", "hello", member)
    assert wire.events == (["gettoken", "lease"] if expired else ["gettoken", "lease", "send"])
    assert result.startswith("✅") is not expired


async def test_teams_renews_token_but_cannot_post_again_after_lease_loss(
    monkeypatch: pytest.MonkeyPatch, config: ChannelConfigRecord
):
    wire = Wire(monkeypatch, {"activities": reply(401, {})})

    async def renew(*_args: object) -> None:
        wire.lose_lease()

    monkeypatch.setattr(teams, "_get_teams_access_token", AsyncMock(side_effect=["old", "new"]))
    monkeypatch.setattr(teams, "_drop_rejected_teams_token", renew)
    with wire.fenced(uuid4()), pytest.raises(LeaseLostError):
        await teams._send_teams_message(config, "room", {"text": "check in"})
    assert wire.events == ["lease", "activities", "lease"]


async def test_google_renews_token_but_cannot_post_again_after_lease_loss(monkeypatch: pytest.MonkeyPatch):
    wire = Wire(monkeypatch, {"messages": reply(401, {})})

    async def renew(*_args: object) -> str:
        wire.lose_lease()
        return "new"

    monkeypatch.setattr(google_chat, "renew_rejected_service_account_token", renew)
    async with httpx.AsyncClient() as client:
        with wire.fenced(uuid4()), pytest.raises(LeaseLostError):
            await google_chat.post_chat_message(client, {}, "spaces/R", token="old", params={}, payload={"text": "ok"})
    assert wire.events == ["lease", "messages", "lease"]


async def test_a_reminder_cannot_use_another_members_google_chat_space(
    monkeypatch: pytest.MonkeyPatch, config: ChannelConfigRecord
):
    member = OrgMemberRecord(id=uuid4(), name="Alex", user_id=uuid4())
    monkeypatch.setattr(chat.agent_dao, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(chat, "linked_platform_user", AsyncMock(return_value=SimpleNamespace(id=member.user_id)))
    monkeypatch.setattr(chat.chat_session_dao, "list_for_user", AsyncMock(return_value=[]))
    other = SimpleNamespace(is_group=False, external_conv_id="google_chat_spaces/OTHER")
    monkeypatch.setattr(chat.chat_session_dao, "list_for_agent_channel", AsyncMock(return_value=[other]))
    post = AsyncMock()
    monkeypatch.setattr(google_chat, "send_google_chat_message", post)
    with Wire(monkeypatch, {}).fenced(member.id):
        result = await chat._send_google_chat_message(config.agent_id, "Alex", "hello", member)
    post.assert_not_awaited()
    assert result.startswith("❌")


async def test_wechat_does_not_post_the_rest_after_losing_the_lease(monkeypatch: pytest.MonkeyPatch):
    wire = Wire(monkeypatch, {})

    def send(_request: httpx.Request) -> httpx.Response:
        wire.lose_lease()
        return httpx.Response(200, json={"ret": 0})

    wire.routes["sendmessage"] = send
    with wire.fenced(uuid4()), pytest.raises(LeaseLostError):
        await wechat_channel.send_wechat_text_message(
            token="test", base_url="https://example.test", to_user_id="a", context_token="c", text="a" * 2001
        )
    assert wire.events == ["lease", "sendmessage", "lease"]


async def test_whatsapp_checks_lease_after_reply_window_lookup(
    monkeypatch: pytest.MonkeyPatch, config: ChannelConfigRecord
):
    wire = Wire(monkeypatch, {"messages": reply(200, {"messages": [{"id": "ok"}]})})
    monkeypatch.setattr(outbound_transport, "outbound_client", httpx.AsyncClient)

    async def window(*_args: object) -> None:
        wire.lose_lease()

    monkeypatch.setattr(outbound_transport, "require_reply_window", window)
    target = OutboundTarget(provider=OutboundProvider.WHATSAPP, config_id=config.id, account=(), destination="1")
    with wire.fenced(uuid4()), pytest.raises(LeaseLostError):
        await outbound_transport.send_chunk(ConfiguredOutbound(target, config), OutboundChunk(text="ok", key=uuid4()))
    assert wire.events == ["lease"]


@pytest.mark.parametrize("response", [{}, {"errcode": 0, "invaliduser": "alex"}])
async def test_wecom_does_not_credit_a_missing_or_excluded_recipient(
    monkeypatch: pytest.MonkeyPatch, config: ChannelConfigRecord, response: dict[str, object]
):
    wire = Wire(
        monkeypatch,
        {
            "gettoken": reply(200, {"errcode": 0, "access_token": "token", "expires_in": 7200}),
            "send": reply(200, response),
        },
    )
    member = OrgMemberRecord(id=uuid4(), external_id="alex", name="Alex")
    with wire.fenced(member.id):
        result = await im._send_wecom_message(config.agent_id, "Alex", "hello", member)
    assert wire.count("send") == 1
    assert not result.startswith("✅")
    if not response:
        assert "message error:" in result


@pytest.mark.parametrize("channel", ["microsoft_teams", "google_chat", "wechat"])
async def test_a_leased_send_needs_the_providers_acknowledgement(
    monkeypatch: pytest.MonkeyPatch, config: ChannelConfigRecord, channel: str
):
    member = OrgMemberRecord(id=uuid4(), name="Alex", external_id="alex", user_id=uuid4())
    monkeypatch.setattr(chat.agent_dao, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(chat, "linked_platform_user", AsyncMock(return_value=SimpleNamespace(id=member.user_id)))
    session = SimpleNamespace(
        id=uuid4(), source_channel=channel, external_conv_id="google_chat_spaces/R", is_group=False
    )
    monkeypatch.setattr(chat.chat_session_dao, "list_for_user", AsyncMock(return_value=[session]))
    monkeypatch.setattr(chat.chat_session_dao, "update", AsyncMock())
    monkeypatch.setattr(chat.chat_message_dao, "insert_message", AsyncMock())
    monkeypatch.setattr(teams, "_get_teams_access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(google_chat, "_service_account_info", lambda _: {"client_email": "test"})
    monkeypatch.setattr(google_chat, "_service_account_access_token", AsyncMock(return_value="token"))
    config.extra_config["bot_token"] = "token"
    monkeypatch.setattr(wechat_channel, "get_wechat_context_entry", lambda *_a, **_kw: {"context_token": "token"})
    wire = Wire(monkeypatch, {name: reply(200, {}) for name in ("activities", "messages", "sendmessage")})
    send = {
        "microsoft_teams": chat._send_teams_channel_message,
        "google_chat": chat._send_google_chat_message,
        "wechat": chat._send_wechat_channel_message,
    }[channel]
    with wire.fenced(member.id):
        result = await send(config.agent_id, "Alex", "hello", member)
    assert len([event for event in wire.events if event != "lease"]) == 1
    assert "message error:" in result
