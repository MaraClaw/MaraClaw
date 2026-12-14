"""A WeCom KF account on the real pool: a linked customer, the signed callback, a scripted inbox and media host."""

import base64
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Final
from unittest.mock import AsyncMock
from uuid import uuid4

import anyio
import httpx
import pytest
from psycopg.rows import DictRow

import test_shared_gateway_postgres as shared_fixtures
from app.api import background_tasks, wecom
from app.core import access_cache
from app.core.json_types import JsonObject, json_as_str_or, json_loads_object
from app.dao.channel_config_dao import channel_config_dao
from app.dao.wecom_kf_cursor_dao import WeComKFCursorKey
from app.db.session import get_connection, transaction
from app.records.agent import AgentRecord
from app.records.channel_config import ChannelConfigRecord
from app.services import openclaw_routing, quota_guard
from app.services.channels import submissions, wecom_kf, wecom_kf_worker, wecom_media
from app.services.storage_runtime import facade
from im_webhook_fixtures import webhook_client
from test_chat_submission_postgres import ReceiptDatabase

receipt_database = shared_fixtures.receipt_database
pooled_database = shared_fixtures.pooled_database

CUSTOMER: Final = "customer"
AES_KEY: Final = base64.b64encode(b"k" * 32).decode().rstrip("=")
JPEG: Final = b"\xff\xd8\xff\xe0" + b"\0" * 64


def text(key: str, kf: str = "kf") -> JsonObject:
    return {
        "origin": 3,
        "msgtype": "text",
        "msgid": key,
        "external_userid": CUSTOMER,
        "text": {"content": key},
        "open_kfid": kf,
    }


def image(key: str, kf: str = "kf") -> JsonObject:
    return {
        "origin": 3,
        "msgtype": "image",
        "msgid": key,
        "external_userid": CUSTOMER,
        "image": {"media_id": f"media-{key}"},
        "open_kfid": kf,
    }


def page(cursor: str, *items: JsonObject, more: bool = False) -> JsonObject:
    return {"errcode": 0, "msg_list": list(items), "next_cursor": cursor, "has_more": int(more)}


@dataclass
class Gate:
    """Holds one provider request open: ``entered`` once it arrives, answered once the test sets ``release``."""

    entered: anyio.Event = field(default_factory=anyio.Event)
    release: anyio.Event = field(default_factory=anyio.Event)

    async def hold(self) -> None:
        self.entered.set()
        await self.release.wait()


@dataclass
class KFWorld:
    db: ReceiptDatabase
    config: ChannelConfigRecord
    client: httpx.AsyncClient
    pages: dict[tuple[str, str], JsonObject] = field(default_factory=dict)
    failures: dict[str, httpx.Response] = field(default_factory=dict)
    requests: list[JsonObject] = field(default_factory=list)
    media_requests: list[str] = field(default_factory=list)
    # Whether the caller still held a database connection while it waited on each provider read.
    holding: list[bool] = field(default_factory=list)
    sync_gates: dict[str, Gate] = field(default_factory=dict)
    media_gates: dict[str, Gate] = field(default_factory=dict)
    clock_after_media: dict[str, float] = field(default_factory=dict)
    # Tokenless reads the provider still answers; once they are used up it refuses each further one with ``refusal()``.
    refusal: Callable[[], httpx.Response] | None = None
    allowance: int = 0
    now: float = 0.0

    def key(self, open_kfid: str = "kf", corp_id: str = "corp") -> WeComKFCursorKey:
        return WeComKFCursorKey(self.config.id, corp_id, open_kfid)

    async def sync(self, request: httpx.Request) -> httpx.Response:
        body = json_loads_object(request.content)
        self.requests.append(body)
        self.holding.append(get_connection() is not None)
        kf, cursor = json_as_str_or(body.get("open_kfid")), json_as_str_or(body.get("cursor"))
        if (gate := self.sync_gates.pop(cursor, None)) is not None:
            await gate.hold()
        if self.refusal is not None and "token" not in body:
            if not self.allowance:
                return self.refusal()
            self.allowance -= 1
        if (failure := self.failures.get(kf)) is not None:
            return failure
        return httpx.Response(200, json=self.pages[(kf, cursor)])

    async def media(self, request: httpx.Request) -> httpx.Response:
        media_id = request.url.params["media_id"]
        self.media_requests.append(media_id)
        if (gate := self.media_gates.pop(media_id, None)) is not None:
            await gate.hold()
        self.now = self.clock_after_media.pop(media_id, self.now)
        return httpx.Response(200, content=JPEG, headers={"Content-Type": "image/jpeg"})

    async def callback(self, notice: str = "opaque") -> httpx.Response:
        """Deliver a signed ``kf_msg_or_event`` callback carrying the sync token ``notice``."""
        xml = (
            "<xml><MsgType>event</MsgType><Event>kf_msg_or_event</Event>"
            f"<Token>{notice}</Token><OpenKfId>kf</OpenKfId></xml>"
        )
        cipher = wecom._encrypt_msg(AES_KEY, xml, "corp")
        signature = wecom._verify_signature("verify", "1", "2", cipher)
        return await self.client.post(
            f"/api/channel/wecom/{self.config.agent_id}/webhook",
            params={"msg_signature": signature, "timestamp": "1", "nonce": "2"},
            content=f"<xml><Encrypt>{cipher}</Encrypt></xml>",
        )

    async def rows(self, statement: str, **params: object) -> list[DictRow]:
        async with transaction(self.db.first):
            return await self.db.first.fetchall(statement, {"config": self.config.id, **params})

    async def sql(self, statement: str) -> None:
        async with transaction(self.db.first):
            await self.db.first.execute(statement, {"config": self.config.id})

    async def accepted(self) -> list[str]:
        rows = await self.rows("SELECT event_key FROM channel_event_receipts WHERE config_id = %(config)s")
        return sorted(json.loads(str(row["event_key"]))[2] for row in rows)

    async def cursor(self, open_kfid: str = "kf") -> str | None:
        rows = await self.rows(
            "SELECT cursor FROM wecom_kf_cursors WHERE channel_config_id = %(config)s AND open_kfid = %(kf)s",
            kf=open_kfid,
        )
        return str(rows[0]["cursor"]) if rows else None

    async def backlog(self) -> list[DictRow]:
        return await self.rows(
            "SELECT open_kfid, corp_id, wake, attempts, claim_token, "
            "EXTRACT(EPOCH FROM due_at - statement_timestamp())::float AS due_in, "
            "EXTRACT(EPOCH FROM throttled_until - statement_timestamp())::float AS throttled_for "
            "FROM wecom_kf_backlog WHERE channel_config_id = %(config)s ORDER BY open_kfid"
        )


@pytest.fixture
async def kf_world(
    pooled_database: ReceiptDatabase, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[KFWorld]:
    db = pooled_database
    tenant, provider, sender = uuid4(), uuid4(), uuid4()
    async with transaction(db.first):
        params = {
            "tenant": tenant,
            "provider": provider,
            "sender": sender,
            "agent": db.agent.id,
            "member": uuid4(),
            "customer": CUSTOMER,
        }
        for statement in (
            "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'KF QA', 'kf-qa', 'ultra')",
            (
                "INSERT INTO identity_providers (id, provider_type, name, tenant_id) "
                "VALUES (%(provider)s, 'wecom', 'KF QA', %(tenant)s)"
            ),
            "UPDATE users SET tenant_id = %(tenant)s",
            (
                "INSERT INTO users (id, display_name, tenant_id, quota_message_limit) "
                "VALUES (%(sender)s, 'Customer', %(tenant)s, 100)"
            ),
            "UPDATE agents SET tenant_id = %(tenant)s, access_mode = 'company' WHERE id = %(agent)s",
            (
                "INSERT INTO org_members (id, external_id, provider_id, name, title, status, tenant_id, user_id) "
                "VALUES (%(member)s, %(customer)s, %(provider)s, 'Customer', '', 'active', %(tenant)s, %(sender)s)"
            ),
        ):
            await db.first.execute(statement, params)
        config = await channel_config_dao.create(
            obj_in={
                "agent_id": db.agent.id,
                "channel_type": "wecom",
                "app_id": "corp",
                "app_secret": "secret",
                "encrypt_key": AES_KEY,
                "verification_token": "verify",
                "is_configured": True,
                "is_connected": False,
                "extra_config": {"connection_mode": "webhook"},
            }
        )

    async def prepare(*, agent: AgentRecord, content: str) -> openclaw_routing.PreparedOpenClawMessage:
        return openclaw_routing.PreparedOpenClawMessage(agent, content, "primary", None, "kf-qa")

    monkeypatch.setattr(submissions, "prepare_shared_openclaw_message", prepare)
    monkeypatch.setattr(submissions, "_take_claim", AsyncMock(return_value=None))
    monkeypatch.setattr(access_cache, "read_acl_version", AsyncMock(return_value=0))
    monkeypatch.setattr(quota_guard, "tier_for_tenant", AsyncMock(return_value=None))
    monkeypatch.setattr(background_tasks, "schedule_background_task", lambda coroutine, _description: coroutine.close())
    monkeypatch.setattr(facade, "_storage_backend", None)
    monkeypatch.setattr(
        facade,
        "get_settings",
        lambda: SimpleNamespace(STORAGE_BACKEND="local", STORAGE_LOCAL_ROOT=str(tmp_path), AGENT_DATA_DIR="unused"),
    )
    token = AsyncMock(return_value={"access_token": "provider"})
    monkeypatch.setattr(wecom_kf, "get_wecom_access_token", token)
    monkeypatch.setattr(wecom_media, "get_wecom_access_token", token)
    original = httpx.AsyncClient
    async with webhook_client(wecom.router) as client:
        world = KFWorld(db, config, client)
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(world.sync), **kw)
        )
        monkeypatch.setattr(
            wecom_media, "public_http_client", lambda **_: original(transport=httpx.MockTransport(world.media))
        )
        monkeypatch.setattr(wecom, "monotonic", lambda: world.now)
        monkeypatch.setattr(wecom_kf_worker, "monotonic", lambda: world.now)
        yield world
