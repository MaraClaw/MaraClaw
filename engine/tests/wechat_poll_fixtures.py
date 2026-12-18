"""A scripted iLink wire and a sealed WeChat channel row on real PostgreSQL for the long-poll tests.

The wire holds every ``getupdates`` request open until the test answers or fails it, so a poll can be suspended across
a relink or a delete without sleeping. ``install_wire`` replaces ``httpx.AsyncClient`` with a subclass that routes
through the wire and records each construction, which is what shows whether a caller reuses its client.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
import pytest

from app.api import background_tasks
from app.core.domain.channels import ChannelType
from app.core.json_types import JsonObject, json_loads_object
from app.core.stored_credentials import CredentialContext
from app.dao import channel_credentials as credentials
from app.dao.channel_config_dao import channel_config_dao
from app.db.connection import DbConnection
from app.records.agent import AgentRecord
from app.records.channel_config import ChannelConfigRecord
from app.records.wechat_poll import WeChatPollState
from app.services import openclaw_routing, wechat_channel
from app.services.channels import submissions
from app.services.openclaw_routing import PreparedOpenClawMessage
from test_openclaw_update_postgres import agent, member, tenant

type PollOutcome = JsonObject | Exception


@dataclass(eq=False)
class HeldPoll:
    """One ``getupdates`` request, parked until the test settles it."""

    request: httpx.Request
    outcome: asyncio.Future[PollOutcome] = field(default_factory=lambda: asyncio.get_running_loop().create_future())

    @property
    def body(self) -> JsonObject:
        return json_loads_object(self.request.content)

    @property
    def token(self) -> str:
        return self.request.headers["Authorization"].removeprefix("Bearer ")

    @property
    def cursor(self) -> str:
        return str(self.body["get_updates_buf"])

    def answer(self, payload: JsonObject) -> None:
        self.outcome.set_result(payload)

    def fail(self, error: Exception) -> None:
        self.outcome.set_result(error)


class ILinkWire:
    def __init__(self) -> None:
        self.polls: asyncio.Queue[HeldPoll] = asyncio.Queue()
        self.qr_status: JsonObject = {
            "status": "confirmed",
            "bot_token": "new-token",
            "ilink_bot_id": "bot-2",
            "ilink_user_id": "owner-2",
            "baseurl": "https://ilink.test",
        }

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/get_qrcode_status"):
            return httpx.Response(200, json=self.qr_status)
        held = HeldPoll(request)
        self.polls.put_nowait(held)
        outcome = await held.outcome
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(200, json=outcome)

    async def next_poll(self) -> HeldPoll:
        return await asyncio.wait_for(self.polls.get(), 10)


class WireClient(httpx.AsyncClient):
    requested_timeout: float
    requested_limits: httpx.Limits | None


def install_wire(monkeypatch: pytest.MonkeyPatch, wire: ILinkWire) -> list[WireClient]:
    """Route every ``httpx.AsyncClient`` built from now on through the wire; the list holds each one built."""
    clients: list[WireClient] = []

    class Installed(WireClient):
        def __init__(self, *, timeout: float = 5.0, limits: httpx.Limits | None = None) -> None:
            transport = httpx.MockTransport(wire.handler)
            if limits is None:
                super().__init__(timeout=timeout, transport=transport)
            else:
                super().__init__(timeout=timeout, limits=limits, transport=transport)
            self.requested_timeout = timeout
            self.requested_limits = limits
            clients.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", Installed)
    return clients


def count_opened_credentials(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """The stored path of every sealed value opened while channel rows are read."""
    opened: list[tuple[str, ...]] = []
    open_credential = credentials.open_credential

    def counting(value: str, context: CredentialContext) -> str:
        opened.append(context.field)
        return open_credential(value, context)

    monkeypatch.setattr(credentials, "open_credential", counting)
    return opened


def wechat_poll(
    *,
    config_id: UUID | None = None,
    agent_id: UUID | None = None,
    app_id: str | None = "bot-app",
    is_connected: bool = False,
    login_generation: str = "g1",
    credential: str = "token",
    base_url: str | None = None,
    route_tag: str | None = None,
    cursor: str = "",
    session_expired: bool = False,
) -> WeChatPollState:
    """A poll state without a database: what a long poll read from a login."""
    return WeChatPollState(
        config_id=config_id or uuid4(),
        agent_id=agent_id or uuid4(),
        app_id=app_id,
        is_connected=is_connected,
        login_generation=login_generation,
        token=credential,
        base_url=base_url,
        route_tag=route_tag,
        cursor=cursor,
        session_expired=session_expired,
    )


def wechat_text(message_id: str, sender: str, *, reply_context: str = "context-token") -> JsonObject:
    return {
        "message_id": message_id,
        "from_user_id": sender,
        "session_id": f"chat-{sender}",
        "context_token": reply_context,
        "item_list": [{"type": 1, "text_item": {"text": "Please check."}}],
    }


def wechat_image(message_id: str, sender: str) -> JsonObject:
    """A caption with one image whose CDN descriptor needs no key, so its parse never fails."""
    return {
        **wechat_text(message_id, sender),
        "item_list": [
            {"type": 1, "text_item": {"text": "Please check."}},
            {"type": 2, "image_item": {"media": {"encrypt_query_param": "signed"}}},
        ],
    }


CORRUPT_IMAGE_KEY = "not-a-key-SECRET"
CORRUPT_IMAGE_QUERY = "signed+query/secret"
CORRUPT_IMAGE_CAPTION = "Private caption."


def wechat_corrupt_image(message_id: str, sender: str, *, reply_context: str = "context-token") -> JsonObject:
    """A caption with one image whose key can never decrypt anything: a permanently malformed message."""
    return {
        **wechat_text(message_id, sender, reply_context=reply_context),
        "item_list": [
            {"type": 1, "text_item": {"text": CORRUPT_IMAGE_CAPTION}},
            {
                "type": 2,
                "image_item": {"aeskey": CORRUPT_IMAGE_KEY, "media": {"encrypt_query_param": CORRUPT_IMAGE_QUERY}},
            },
        ],
    }


def record_retry_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Make every retry wait return at once, and list the delays that were asked for."""
    original_sleep = asyncio.sleep
    delays: list[float] = []

    async def advance_without_waiting(seconds: float) -> None:
        delays.append(seconds)
        await original_sleep(0)

    monkeypatch.setattr(wechat_channel.asyncio, "sleep", advance_without_waiting)
    return delays


def context_entries(count: int, *, prefix: str = "friend") -> JsonObject:
    """The stored shape of a context cache: one entry per sender, the senders in order of age."""
    return {
        f"{prefix}-{index}": {
            "context_token": f"ctx-{index}",
            "conv_id": f"wechat_chat-{index}",
            "updated_at": datetime(2026, 1, 1, tzinfo=UTC).replace(second=index % 60, minute=index // 60).isoformat(),
        }
        for index in range(count)
    }


async def new_agent(db: DbConnection) -> UUID:
    company = await tenant(db)
    return await agent(db, company, await member(db, company))


async def link_wechat_sender(db: DbConnection, agent_id: UUID, external_id: str) -> None:
    """Link a WeChat sender id to the agent's creator, who manages the agent, through its company's WeChat provider."""
    owner = await db.fetchone("SELECT tenant_id, creator_id FROM agents WHERE id = %(id)s", {"id": agent_id})
    assert owner is not None
    provider_id = uuid4()
    await db.execute(
        "INSERT INTO identity_providers (id, provider_type, name, tenant_id) VALUES (%(id)s, 'wechat', 'WeChat', %(tenant)s)",
        {"id": provider_id, "tenant": owner["tenant_id"]},
    )
    await db.execute(
        "INSERT INTO org_members (id, external_id, provider_id, name, title, status, tenant_id, user_id) "
        "VALUES (%(id)s, %(external)s, %(provider)s, 'Friend', '', 'active', %(tenant)s, %(user)s)",
        {
            "id": uuid4(),
            "external": external_id,
            "provider": provider_id,
            "tenant": owner["tenant_id"],
            "user": owner["creator_id"],
        },
    )


def stub_agent_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take the model and the guest out of an accepted turn; everything the acceptance stores stays real."""

    async def prepare(*, agent: AgentRecord, content: str) -> PreparedOpenClawMessage:
        return PreparedOpenClawMessage(agent, content, "primary", None, "wechat-qa")

    monkeypatch.setattr(submissions, "prepare_shared_openclaw_message", prepare)
    monkeypatch.setattr(openclaw_routing, "_schedule_inbox_wake", lambda *_args: None)
    monkeypatch.setattr(background_tasks, "schedule_background_task", lambda coroutine, _description: coroutine.close())


async def seed_wechat_channel(
    agent_id: UUID,
    *,
    credential: str = "old-token",
    cursor: str = "c1",
    connected: bool = True,
    generation: str = "g1",
    context: JsonObject | None = None,
) -> ChannelConfigRecord:
    extra: JsonObject = {
        "bot_token": credential,
        "baseurl": "https://ilink.test",
        "get_updates_buf": cursor,
        "session_expired": False,
    }
    if context is not None:
        extra["recent_context_tokens"] = context
    return await channel_config_dao.create(
        obj_in={
            "agent_id": agent_id,
            "channel_type": ChannelType.WECHAT.value,
            "app_id": "bot-1",
            "app_secret": credential,
            "extra_config": extra,
            "is_configured": True,
            "is_connected": connected,
            "login_generation": generation,
        }
    )


async def stored_channel(agent_id: UUID) -> ChannelConfigRecord | None:
    return await channel_config_dao.get_for_agent(agent_id=agent_id, channel_type=ChannelType.WECHAT)
