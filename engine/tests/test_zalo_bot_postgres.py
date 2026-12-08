"""Exercise Bot Platform setup, admission and delivery through real engine boundaries."""

import json
import shlex
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import anyio
import httpx
import pytest
from fastapi import Request
from tests.channel_submission_fixtures import ChannelDatabase, channel_db, receipt_db
from tests.test_channel_event_receipts_postgres import counts

from app.config import get_settings
from app.core.domain.channels import ChannelType
from app.core.json_types import JsonObject, json_object_from
from app.core.security import get_current_user
from app.dao import channel_config_dao
from app.dao.gateway_report_delivery_dao import gateway_report_delivery_dao
from app.db import session as db_session
from app.db.session import get_connection, transaction
from app.db.types import as_jsonb
from app.main import app
from app.records.user import UserRecord
from app.services.channels import zalo_bot_setup
from app.services.gateway_report_relay import deliver_claim

__all__ = ["channel_db", "receipt_db"]

_TOKEN = "synthetic-zalo-token"
_REPLACEMENT_TOKEN = "synthetic-replacement-token"
_OUTAGE_TOKEN = "synthetic-outage-token"
_QUOTA_TOKEN = "synthetic-quota-token"
_SECRET = "synthetic-hook-secret"
_HEADERS = {"X-Bot-Api-Secret-Token": _SECRET}
_ACCOUNT = "bot.primary"
_CHAT = "chat.target-42"
_SENDER = "user.15550001"
_PROVIDER = """
const { appendFileSync } = require("node:fs");
const { createRequire } = require("node:module");
const { getLanguage } = createRequire(process.argv[1])("../vendor/zalo-bot-js/src/index.js");
globalThis.fetch = async (input, options) => {
  const url = new URL(input);
  const match = /^\\/bot(synthetic-(?:zalo|replacement|outage|quota)-token)\\/(getMe|sendMessage)$/.exec(url.pathname);
  if (url.origin !== "https://bot-api.zaloplatforms.com" || !match || options.method !== "POST") {
    return Response.json({ ok: false, error_code: 401 }, { status: 401 });
  }
  appendFileSync(LOG_PATH, JSON.stringify({
    method: match[2], body: JSON.parse(options.body), language: getLanguage(),
    leaked: Boolean(process.env.MARACLAW_ZALO_TEST_CANARY ||
      process.argv.join(" ").includes(match[1]) ||
      Object.values(process.env).includes(match[1]))
  }) + "\\n");
  if (match[1] === "synthetic-outage-token") {
    return Response.json({ ok: false, error_code: 403, description: `failure: ${match[1]}` }, { status: 403 });
  }
  if (match[1] === "synthetic-quota-token" && match[2] === "sendMessage") {
    return Response.json({ ok: false, error_code: 429, description: `failure: ${match[1]}` }, { status: 429 });
  }
  const account = match[1] === "synthetic-replacement-token" ? "bot.replacement" : "bot.primary";
  const result = match[2] === "getMe" ? { id: account } : { message_id: "reply.1" };
  return Response.json({ ok: true, result });
};
"""


@pytest.fixture
def wire_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    node = shutil.which("node")
    assert node is not None
    root = tmp_path / "node-wire"
    root.mkdir()
    log = root / "calls.jsonl"
    preload = root / "provider.cjs"
    preload.write_text(_PROVIDER.replace("LOG_PATH", json.dumps(str(log))))
    wrapper = root / "node"
    wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(node)} --require {shlex.quote(str(preload))} "$@"\n')
    wrapper.chmod(0o700)
    monkeypatch.setenv("PATH", str(root), prepend=":")
    monkeypatch.setenv("MARACLAW_ZALO_TEST_CANARY", "host-only-value")
    monkeypatch.delenv("ZALO_BOT_LANG", raising=False)
    return log


@dataclass(frozen=True, slots=True)
class _BotApi:
    fixture: ChannelDatabase
    client: httpx.AsyncClient

    @property
    def path(self) -> str:
        return f"/api/agents/{self.fixture.db.agent.id}/zalo_bot-channel"

    @property
    def links(self) -> str:
        return f"/api/agents/{self.fixture.db.agent.id}/channel-links/zalo_bot"


@pytest.fixture
async def bot_api(
    channel_db: ChannelDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_BotApi]:
    db = channel_db.db

    class Pool:
        @asynccontextmanager
        async def connection(self):
            yield db.first.raw

    def actor(request: Request) -> UserRecord:
        if request.headers.get("X-Bot-QA-Actor") == "member":
            return UserRecord(id=channel_db.sender_id, tenant_id=channel_db.tenant_id)
        return db.user

    monkeypatch.setattr(db_session, "get_pool", Pool)
    monkeypatch.setattr(get_settings(), "PUBLIC_BASE_URL", "https://engine.example")
    monkeypatch.setattr(get_settings(), "AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, actor)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield _BotApi(channel_db, client)


def _message(identifier: str, text: str) -> JsonObject:
    return {
        "event_name": "message.text.received",
        "message": {
            "message_id": identifier,
            "date": 1749538250568,
            "message_type": "CHAT_TEXT",
            "from": {"id": _SENDER, "is_bot": False},
            "chat": {"id": _CHAT, "chat_type": "PRIVATE"},
            "text": text,
        },
    }


async def _link(bot: _BotApi, hook: str, *, actor: str = "member") -> None:
    actor_headers = {"X-Bot-QA-Actor": actor}
    issued = await bot.client.post(bot.links + "/code", headers=actor_headers)
    assert issued.status_code == 200, issued.text
    code = issued.json()["code"]
    linked = await bot.client.post(hook, json=_message(f"link.{actor}", f"/link {code}"), headers=_HEADERS)
    assert linked.status_code == 200, linked.text
    status = await bot.client.get(bot.links, headers=actor_headers)
    assert status.json()["linked"] is True


async def _relay_one(bot: _BotApi, text: str) -> str | None:
    db = bot.fixture.db.first
    async with transaction(db):
        await db.execute(
            "UPDATE gateway_messages SET status = 'completed', result = %(text)s, completed_at = now() "
            "WHERE id = (SELECT id FROM gateway_messages WHERE status = 'pending' ORDER BY created_at, id LIMIT 1)",
            {"text": text},
        )
        (claim,) = await gateway_report_delivery_dao.claim_batch(limit=1, lease_seconds=60, now=datetime.now(UTC))
    assert claim.provider_key == "zalo_bot"
    await deliver_claim(claim)
    stored = await gateway_report_delivery_dao.get(claim.id)
    assert stored is not None
    if stored.delivered_at is not None:
        assert stored.next_chunk == 1
        assert stored.im_plan is not None
        assert stored.im_plan.target.provider.value == "zalo_bot"
        assert stored.im_plan.target.destination == _CHAT
        assert _TOKEN not in stored.im_plan.model_dump_json()
        return None
    assert stored.terminal_at is not None
    return stored.failure_detail or stored.terminal_reason


async def _provider_calls(log: Path) -> list[JsonObject]:
    return [json_object_from(json.loads(line)) for line in (await anyio.Path(log).read_text()).splitlines()]


@pytest.mark.parametrize("legacy_plan", [False, True])
async def test_linked_private_text_delivers_once_and_unlink_revokes_queued_reply(
    bot_api: _BotApi, wire_log: Path, legacy_plan: bool
) -> None:
    bot = bot_api
    db = bot.fixture.db
    personal = await channel_config_dao.create(
        obj_in={
            "agent_id": db.agent.id,
            "channel_type": ChannelType.ZALO_PERSONAL,
            "app_id": "123",
            "is_configured": True,
        }
    )
    configured = await bot.client.post(bot.path, json={"bot_token": _TOKEN, "webhook_secret": _SECRET})
    assert configured.status_code == 201, configured.text
    body = configured.json()
    assert (body["channel_type"], body["app_id"], body["app_secret"], body["verification_token"]) == (
        "zalo_bot",
        _ACCOUNT,
        "***",
        "***",
    )
    async with transaction(db.first):
        row = await db.first.fetchone(
            "SELECT app_secret, verification_token FROM channel_configs WHERE id = %(id)s", {"id": body["id"]}
        )
    assert row is not None
    assert _TOKEN not in str(row["app_secret"])
    assert _SECRET not in str(row["verification_token"])
    assert await channel_config_dao.get(personal.id) == personal
    hook = f"/api/channel/zalo_bot/{body['id']}/bot-{_ACCOUNT}/webhook"
    legacy_hook = hook.replace("/zalo_bot/", "/zalo-bot/")
    assert (await bot.client.get(bot.path + "/webhook-url")).json() == {"webhook_url": f"https://engine.example{hook}"}
    assert (await bot.client.post(hook, json={}, headers=_HEADERS)).status_code == 200
    assert (await bot.client.post(hook, content=b"not-json")).status_code == 401
    assert (await bot.client.post(legacy_hook, content=b"not-json")).status_code == 401
    assert (await bot.client.post(hook, json=_message("unlinked", "Hello"), headers=_HEADERS)).status_code == 200
    assert (await counts(bot.fixture))["enqueued"] == 0

    await _link(bot, hook)
    group = _message("group.1", "Ignore a linked group sender")
    group["message"] = {**json_object_from(group["message"]), "chat": {"id": _CHAT, "chat_type": "GROUP"}}
    assert (await bot.client.post(hook, json=group, headers=_HEADERS)).status_code == 200
    incomplete = _message("missing-sender", "Malformed linked update")
    fields = json_object_from(incomplete["message"])
    del fields["from"]
    incomplete["message"] = fields
    assert (await bot.client.post(hook, json=incomplete, headers=_HEADERS)).status_code == 400
    for delivery_hook in (legacy_hook, hook):
        accepted = await bot.client.post(delivery_hook, json=_message("text.1", "Xin chào"), headers=_HEADERS)
        assert accepted.status_code == 200, accepted.text
    state = await counts(bot.fixture)
    assert (state["receipts"], state["charged"], state["enqueued"], state["intents"]) == (2, 1, 1, 1)
    if legacy_plan:
        async with transaction(db.first):
            await db.first.execute(
                "UPDATE gateway_report_deliveries SET im_plan = %(plan)s",
                {
                    "plan": as_jsonb(
                        {
                            "version": 1,
                            "target": {
                                "provider": "zalo-bot",
                                "config_id": body["id"],
                                "account": [_ACCOUNT],
                                "destination": _CHAT,
                            },
                            "chunks": [{"key": str(uuid4()), "text": "Chào bạn"}],
                        }
                    )
                },
            )
    assert await _relay_one(bot, "Chào bạn") is None

    assert (
        await bot.client.post(hook, json=_message("text.2", "Another question"), headers=_HEADERS)
    ).status_code == 200
    assert (await bot.client.delete(bot.links, headers={"X-Bot-QA-Actor": "member"})).status_code == 204
    assert await _relay_one(bot, "This must not be sent") == "zalo_bot: sender_binding_revoked"
    assert await _provider_calls(wire_log) == [
        {"method": "getMe", "body": {}, "language": "vi", "leaked": False},
        {"method": "sendMessage", "body": {"chat_id": _CHAT, "text": "Chào bạn"}, "language": "vi", "leaked": False},
    ]


async def test_config_validation_and_other_config_paths_cannot_install_bot_credentials(
    bot_api: _BotApi, wire_log: Path
) -> None:
    bot = bot_api
    member = {"X-Bot-QA-Actor": "member"}
    payload = {"bot_token": _TOKEN, "webhook_secret": _SECRET}
    denied = await bot.client.post(bot.path, json=payload, headers=member)
    assert denied.status_code == 403

    invalid = await bot.client.post(bot.path, json={**payload, "extra_credential": "secret-canary"})
    assert invalid.status_code == 422
    assert not any(secret in invalid.text for secret in (_TOKEN, _SECRET, "secret-canary"))
    rejected = await bot.client.post(bot.path, json={**payload, "bot_token": "provider-rejected-token"})
    assert rejected.status_code == 422
    assert "provider-rejected-token" not in rejected.text
    base = "/api/agents/" + str(bot.fixture.db.agent.id)
    feishu = await bot.client.post(
        base + "/channel",
        json={
            "channel_type": "zalo_bot",
            "app_id": "wrong",
            "app_secret": _TOKEN,
            "verification_token": _SECRET,
        },
    )
    assert feishu.status_code == 422
    category = await bot.client.post(base + "/category-config/zalo_bot", json={"config": {"api_key": _TOKEN}})
    assert category.status_code == 404
    assert (
        await channel_config_dao.get_for_agent(agent_id=bot.fixture.db.agent.id, channel_type=ChannelType.ZALO_BOT)
        is None
    )
    assert not await anyio.Path(wire_log).exists()


async def test_zalo_service_outage_does_not_reject_the_bot_token(bot_api: _BotApi, wire_log: Path) -> None:
    response = await bot_api.client.post(bot_api.path, json={"bot_token": _OUTAGE_TOKEN, "webhook_secret": _SECRET})

    assert response.status_code == 502
    assert _OUTAGE_TOKEN not in response.text
    assert [call["method"] for call in await _provider_calls(wire_log)] == ["getMe"]
    assert (
        await channel_config_dao.get_for_agent(agent_id=bot_api.fixture.db.agent.id, channel_type=ChannelType.ZALO_BOT)
        is None
    )


async def test_zalo_monthly_quota_exhaustion_ends_the_pending_reply(bot_api: _BotApi, wire_log: Path) -> None:
    configured = await bot_api.client.post(bot_api.path, json={"bot_token": _QUOTA_TOKEN, "webhook_secret": _SECRET})
    assert configured.status_code == 201, configured.text
    hook = f"/api/channel/zalo_bot/{configured.json()['id']}/bot-{_ACCOUNT}/webhook"
    await _link(bot_api, hook)
    accepted = await bot_api.client.post(hook, json=_message("quota", "A linked member"), headers=_HEADERS)
    assert accepted.status_code == 200, accepted.text

    assert await _relay_one(bot_api, "Reply") == "zalo_bot: quota_exhausted"
    assert [call["method"] for call in await _provider_calls(wire_log)] == ["getMe", "sendMessage"]


async def test_relinked_chat_cannot_receive_previous_members_pending_reply(bot_api: _BotApi, wire_log: Path) -> None:
    configured = await bot_api.client.post(bot_api.path, json={"bot_token": _TOKEN, "webhook_secret": _SECRET})
    assert configured.status_code == 201, configured.text
    hook = f"/api/channel/zalo_bot/{configured.json()['id']}/bot-{_ACCOUNT}/webhook"
    await _link(bot_api, hook)
    assert (await bot_api.client.post(hook, json=_message("old", "Old member"), headers=_HEADERS)).status_code == 200
    assert (await bot_api.client.delete(bot_api.links, headers={"X-Bot-QA-Actor": "member"})).status_code == 204

    await _link(bot_api, hook, actor="creator")
    assert (await bot_api.client.post(hook, json=_message("new", "New member"), headers=_HEADERS)).status_code == 200

    assert await _relay_one(bot_api, "Private response for the old member") == "destination_relationship_changed"
    calls = await _provider_calls(wire_log)
    assert [call["method"] for call in calls] == ["getMe"]


async def test_replacement_bot_refuses_old_webhook_even_when_the_secret_is_unchanged(
    bot_api: _BotApi, wire_log: Path
) -> None:
    configured = await bot_api.client.post(bot_api.path, json={"bot_token": _TOKEN, "webhook_secret": _SECRET})
    assert configured.status_code == 201, configured.text
    config_id = configured.json()["id"]
    old_hook = f"/api/channel/zalo_bot/{config_id}/bot-{_ACCOUNT}/webhook"
    await _link(bot_api, old_hook)

    replaced = await bot_api.client.post(
        bot_api.path, json={"bot_token": _REPLACEMENT_TOKEN, "webhook_secret": _SECRET}
    )
    assert replaced.status_code == 201, replaced.text
    assert replaced.json()["id"] == config_id
    hook = f"/api/channel/zalo_bot/{config_id}/bot-bot.replacement/webhook"
    assert (await bot_api.client.get(bot_api.path + "/webhook-url")).json() == {
        "webhook_url": f"https://engine.example{hook}"
    }
    assert (await bot_api.client.post(old_hook, json=_message("stale", "Old bot"), headers=_HEADERS)).status_code == 404
    assert (await bot_api.client.post(hook, json={}, headers=_HEADERS)).status_code == 200
    assert not (await bot_api.client.get(bot_api.links, headers={"X-Bot-QA-Actor": "member"})).json()["linked"]
    assert (await counts(bot_api.fixture))["enqueued"] == 0
    assert [call["method"] for call in await _provider_calls(wire_log)] == ["getMe", "getMe"]


async def test_owner_change_during_identity_check_prevents_configuration(
    bot_api: _BotApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = bot_api
    agent_id = bot.fixture.db.agent.id

    async def transfer_during_identify(_token: str) -> str:
        assert get_connection() is None
        async with transaction(bot.fixture.db.second) as db:
            await db.execute(
                "UPDATE agents SET creator_id = %(owner)s WHERE id = %(id)s",
                {"owner": bot.fixture.sender_id, "id": agent_id},
            )
        return _ACCOUNT

    monkeypatch.setattr(zalo_bot_setup, "identify_zalo_bot", transfer_during_identify)
    response = await bot.client.post(bot.path, json={"bot_token": _TOKEN, "webhook_secret": _SECRET})

    assert response.status_code == 403
    assert await channel_config_dao.get_for_agent(agent_id=agent_id, channel_type=ChannelType.ZALO_BOT) is None
