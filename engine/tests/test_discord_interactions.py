import json
import time
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from httpx import Response
from nacl.signing import SigningKey
from tests.channel_media_fixtures import REAL_CLIENT
from tests.im_webhook_fixtures import AGENT_ID, channel_config, webhook_client

from app.api import discord_bot
from app.dao.discord_intake_dao import discord_intake_dao
from app.db.errors import DbError
from app.services.channels import discord_media, submissions


@pytest.mark.parametrize("interaction_type", [1, 2])
@pytest.mark.parametrize(
    "failure",
    [
        None,
        "missing",
        "forged",
        "malformed",
        "missing_timestamp",
        "legacy",
        "invalid_key",
        "invalid_json",
        "modified_body",
    ],
)
async def test_discord_verifies_ping_and_commands_before_side_effects(monkeypatch, interaction_type, failure):
    signing_key = SigningKey.generate()
    config = channel_config("discord")
    config.encrypt_key = signing_key.verify_key.encode().hex()
    body = json.dumps(
        {
            "type": interaction_type,
            "id": "interaction-1",
            "channel_id": "channel-1",
            "guild_id": "guild-1",
            "member": {"user": {"id": "sender-1"}},
            "data": {"name": "ask", "options": [{"name": "message", "value": "private-message"}]},
        }
    ).encode()
    if failure == "invalid_json":
        body = b"\xffinvalid-json"
    headers = {"x-signature-timestamp": "123", "x-signature-ed25519": signing_key.sign(b"123" + body).signature.hex()}
    if failure == "missing":
        headers = {}
    if failure == "forged":
        headers["x-signature-ed25519"] = SigningKey.generate().sign(b"123" + body).signature.hex()
    if failure == "malformed":
        headers["x-signature-ed25519"] = "zz" * 64
    if failure == "missing_timestamp":
        headers.pop("x-signature-timestamp")
    if failure == "legacy":
        config.encrypt_key = None
    if failure == "invalid_key":
        config.encrypt_key = "ff"
    if failure == "modified_body":
        body += b" "
    accept = AsyncMock(return_value=submissions.AcceptedChannelEvent(replayed=False))
    acceptance_at_response: list[int] = []

    async def observe_response(_response: Response) -> None:
        acceptance_at_response.append(accept.await_count)

    update, logs = AsyncMock(), Mock()
    monkeypatch.setattr(discord_bot.channel_config_dao, "get_for_agent", AsyncMock(return_value=config))
    monkeypatch.setattr(discord_bot.channel_config_dao, "update", update)
    monkeypatch.setattr(discord_bot, "logger", logs)
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    async with webhook_client(discord_bot.router) as client:
        client.event_hooks["response"].append(observe_response)
        response = await client.post(f"/api/channel/discord/{AGENT_ID}/webhook", content=body, headers=headers)
    if failure is None:
        assert response.status_code == 200
        assert response.json()["type"] == (1 if interaction_type == 1 else 5)
    else:
        assert response.status_code == 401
    if failure is None and interaction_type == 2:
        accept.assert_awaited_once_with(
            submissions.ChannelEvent(
                config_id=config.id,
                agent_id=AGENT_ID,
                provider="discord",
                event_key=json.dumps([config.app_id, "channel-1", "interaction-1"], separators=(",", ":")),
                sender_id="sender-1",
                conversation_id="discord_channel-1",
                text="private-message",
                kind="application_command",
                is_group=True,
            )
        )
        assert acceptance_at_response == [1]
    else:
        accept.assert_not_called()
        assert acceptance_at_response == [0]
    update.assert_not_called()
    assert not logs.mock_calls


@pytest.mark.parametrize("configured", [False, True])
async def test_discord_interactions_are_absent_for_gateway_and_missing_rows(monkeypatch, configured):
    config = channel_config("discord") if configured else None
    if config:
        config.extra_config = {"connection_mode": "gateway"}
    monkeypatch.setattr(discord_bot.channel_config_dao, "get_for_agent", AsyncMock(return_value=config))
    async with webhook_client(discord_bot.router) as client:
        response = await client.post(f"/api/channel/discord/{AGENT_ID}/webhook", json={"type": 1})
    assert response.status_code == 404


def _signed(signing_key: SigningKey, payload: dict[str, object]) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(payload).encode()
    return body, {"x-signature-timestamp": "1", "x-signature-ed25519": signing_key.sign(b"1" + body).signature.hex()}


def _forbid_discord_requests(monkeypatch) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(204)

    monkeypatch.setattr(
        discord_media, "public_http_client", lambda **_kwargs: REAL_CLIENT(transport=httpx.MockTransport(handle))
    )
    return requests


async def test_text_commands_bypass_the_attachment_intake(monkeypatch):
    signing_key = SigningKey.generate()
    config = channel_config("discord")
    config.encrypt_key = signing_key.verify_key.encode().hex()
    payload: dict[str, object] = {"type": 2, "id": "1", "token": "t", "channel_id": "c", "user": {"id": "u"}}
    payload["data"] = {"name": "ask", "options": [{"name": "message", "type": 3, "value": "hello"}]}
    body, headers = _signed(signing_key, payload)
    accept, record = AsyncMock(return_value=submissions.AcceptedChannelEvent(replayed=False)), AsyncMock()
    requests = _forbid_discord_requests(monkeypatch)
    monkeypatch.setattr(discord_bot.channel_config_dao, "get_for_agent", AsyncMock(return_value=config))
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    monkeypatch.setattr(discord_intake_dao, "record", record)
    async with webhook_client(discord_bot.router) as client:
        response = await client.post(f"/api/channel/discord/{AGENT_ID}/webhook", content=body, headers=headers)
    assert response.json() == {"type": 5}
    accept.assert_awaited_once()
    record.assert_not_awaited()
    assert requests == []


async def test_a_failed_durable_write_never_defers_an_attachment_command(monkeypatch):
    signing_key = SigningKey.generate()
    config = channel_config("discord")
    config.encrypt_key = signing_key.verify_key.encode().hex()
    url = "https://cdn.discordapp.com/attachments/7/8/report.docx?ex=ffffffff&hm=sig"
    payload: dict[str, object] = {"type": 2, "id": str(int(time.time() * 1000 - 1420070400000) << 22)}
    payload.update({"token": "t", "channel_id": "7"})
    payload["user"] = {"id": "u"}
    payload["data"] = {
        "name": "ask",
        "options": [{"name": "attachment", "type": 11, "value": "8"}],
        "resolved": {"attachments": {"8": {"id": "8", "filename": "report.docx", "url": url, "size": 6}}},
    }
    body, headers = _signed(signing_key, payload)
    requests = _forbid_discord_requests(monkeypatch)
    monkeypatch.setattr(discord_bot.channel_config_dao, "get_for_agent", AsyncMock(return_value=config))
    monkeypatch.setattr(submissions, "is_channel_event_replay", AsyncMock(return_value=False))
    monkeypatch.setattr(discord_intake_dao, "record", AsyncMock(side_effect=DbError("database unavailable")))
    with pytest.raises(DbError):
        async with webhook_client(discord_bot.router) as client:
            _ = await client.post(f"/api/channel/discord/{AGENT_ID}/webhook", content=body, headers=headers)
    assert requests == []
