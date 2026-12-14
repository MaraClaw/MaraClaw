"""A Discord webhook world on real PostgreSQL: a linked sender, a webhook channel and controlled Discord hosts."""

import json
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from nacl.signing import SigningKey
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from tests.channel_media_fixtures import REAL_CLIENT
from tests.channel_submission_fixtures import ChannelDatabase
from tests.discord_intake_fakes import snowflake
from tests.im_webhook_fixtures import webhook_client

from app.api import discord_bot
from app.dao import channel_config_dao
from app.db import session as db_session
from app.db.session import transaction
from app.services.channels import discord_media
from app.services.channels.submissions import ChannelEvent
from app.services.storage_runtime import agent_files
from app.services.storage_runtime.local import LocalStorageBackend

SENDER = "730000000000000001"
CHANNEL = "740000000000000002"
APPLICATION = "750000000000000003"
TOKEN = "interaction-canary"


class Crash(BaseException):
    """Stands in for the engine process dying at the patched point: no ``except Exception`` handles it."""


class Pool:
    """The process pool as connection_ctx uses it, over two real connections, counting checkouts."""

    def __init__(self, connections: list[AsyncConnection[DictRow]]) -> None:
        self.free = list(connections)
        self.in_use = 0

    @asynccontextmanager
    async def connection(self) -> AsyncGenerator[AsyncConnection[DictRow]]:
        assert self.free, "every pool connection is already checked out"
        raw = self.free.pop()
        self.in_use += 1
        try:
            yield raw
        finally:
            self.free.append(raw)
            self.in_use -= 1


def ok_file() -> httpx.Response:
    return httpx.Response(200, content=b"office")


@dataclass
class DiscordHost:
    """discord.com and its CDN as the engine reaches them: callbacks answered in order (204 once they run out)."""

    callbacks: list[httpx.Response | Exception] = field(default_factory=list)
    files: dict[str, Callable[[], httpx.Response]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    on_callback: Callable[[], Awaitable[None]] | None = None

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host != "discord.com":
            return self.files.get(request.url.path, ok_file)()
        if self.on_callback is not None:
            await self.on_callback()
        answer = self.callbacks.pop(0) if self.callbacks else httpx.Response(204)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def callback_count(self) -> int:
        return sum(request.url.host == "discord.com" for request in self.requests)

    def downloads(self) -> list[str]:
        return [request.url.path for request in self.requests if request.url.host != "discord.com"]


@dataclass
class DiscordWorld:
    fixture: ChannelDatabase
    config_id: UUID
    signing: SigningKey
    host: DiscordHost
    storage: LocalStorageBackend
    pool: Pool
    intakes_at_callback: list[int] = field(default_factory=list)

    @property
    def agent_id(self) -> UUID:
        return self.fixture.db.agent.id

    def attachment(self, name: str, index: int = 11, *, expires: datetime | None = None) -> dict[str, object]:
        until = expires or datetime.now(UTC) + timedelta(hours=24)
        url = f"https://cdn.discordapp.com/attachments/{CHANNEL}/{index}/{name}?ex={int(until.timestamp()):x}&hm=canary"
        return {"id": str(index), "filename": name, "url": url, "size": 6}

    def path(self, attachment: dict[str, object]) -> str:
        return httpx.URL(str(attachment["url"])).path

    def interaction(
        self, attachments: list[dict[str, object]], *, text: str = "Please inspect", interaction_id: str | None = None
    ) -> bytes:
        options: list[dict[str, object]] = [{"name": "message", "type": 3, "value": text}]
        options += [{"name": "attachment", "type": 11, "value": str(item["id"])} for item in attachments]
        body = {
            "type": 2,
            "id": interaction_id or snowflake(),
            "application_id": APPLICATION,
            "token": TOKEN,
            "channel_id": CHANNEL,
            "user": {"id": SENDER},
            "data": {
                "name": "ask",
                "options": options,
                "resolved": {"attachments": {str(item["id"]): item for item in attachments}},
            },
        }
        return json.dumps(body).encode()

    def event(self, body: bytes) -> ChannelEvent:
        """The native event the webhook builds for ``body``, stated independently of the code under test."""
        native = json.loads(body)
        options = native["data"]["options"]
        return ChannelEvent(
            config_id=self.config_id,
            agent_id=self.agent_id,
            provider="discord",
            event_key=json.dumps([APPLICATION, CHANNEL, native["id"]], separators=(",", ":")),
            sender_id=SENDER,
            conversation_id=f"discord_{CHANNEL}",
            text=options[0]["value"],
            kind="application_command",
            media_ids=tuple(option["value"] for option in options[1:]),
        )

    async def post(self, body: bytes) -> httpx.Response:
        headers = {
            "x-signature-timestamp": "123",
            "x-signature-ed25519": self.signing.sign(b"123" + body).signature.hex(),
        }
        async with webhook_client(discord_bot.router) as client:
            return await client.post(f"/api/channel/discord/{self.agent_id}/webhook", content=body, headers=headers)

    async def committed(self, query: str, params: dict[str, object] | None = None) -> list[dict[str, object]]:
        """Rows as another session sees them: only what has committed."""
        async with transaction(self.fixture.db.second):
            return await self.fixture.db.second.fetchall(query, params)

    async def snapshot_intakes(self) -> None:
        rows = await self.committed("SELECT count(*) AS n FROM discord_interaction_intakes")
        self.intakes_at_callback.append(int(str(rows[0]["n"])))

    async def intake(self) -> dict[str, object]:
        rows = await self.committed(
            "SELECT phase, reason, attempts, jsonb_array_length(media) AS confirmed, interaction_token IS NOT NULL AS token_kept, "
            "event IS NOT NULL AS event_kept, claim_token IS NOT NULL AS claimed, "
            "available_at <= now() AS due FROM discord_interaction_intakes"
        )
        assert len(rows) == 1
        return rows[0]

    async def counts(self) -> dict[str, object]:
        rows = await self.committed(
            "SELECT (SELECT count(*) FROM channel_event_receipts) AS receipts, "
            "(SELECT count(*) FROM chat_messages) AS messages, "
            "(SELECT count(*) FROM discord_interaction_intakes) AS intakes"
        )
        return rows[0]

    async def transcript(self) -> list[str]:
        rows = await self.committed("SELECT content FROM chat_messages ORDER BY created_at, id")
        return [str(row["content"]) for row in rows]

    async def change(self, statement: str, params: dict[str, object] | None = None) -> None:
        """Move the intake rows as time or another process would (lapse a lease, make a retry due)."""
        async with transaction(self.fixture.db.second):
            await self.fixture.db.second.execute(statement, params)


@pytest.fixture
async def discord_world(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[DiscordWorld]:
    fixture = channel_db
    signing, provider_id, config_id = SigningKey.generate(), uuid4(), uuid4()
    async with transaction(fixture.db.first):
        await fixture.db.first.execute(
            "INSERT INTO identity_providers (id, provider_type, name, tenant_id) "
            "VALUES (%(id)s, 'discord', 'Discord QA', %(tenant)s)",
            {"id": provider_id, "tenant": fixture.tenant_id},
        )
        await fixture.db.first.execute(
            "INSERT INTO org_members (id, external_id, provider_id, name, title, status, tenant_id, user_id) "
            "VALUES (%(id)s, %(external)s, %(provider)s, 'Actual sender', '', 'active', %(tenant)s, %(user)s)",
            {
                "id": uuid4(),
                "external": SENDER,
                "provider": provider_id,
                "tenant": fixture.tenant_id,
                "user": fixture.sender_id,
            },
        )
        _ = await channel_config_dao.create(
            obj_in={
                "id": config_id,
                "agent_id": fixture.db.agent.id,
                "channel_type": "discord",
                "app_id": APPLICATION,
                "app_secret": "bot-token-canary",
                "encrypt_key": signing.verify_key.encode().hex(),
                "extra_config": {"connection_mode": "webhook"},
                "is_configured": True,
            }
        )
    host, storage = DiscordHost(), LocalStorageBackend(str(tmp_path))
    async with (
        await AsyncConnection[DictRow].connect(fixture.db.conninfo, row_factory=dict_row) as left,
        await AsyncConnection[DictRow].connect(fixture.db.conninfo, row_factory=dict_row) as right,
    ):
        pool = Pool([left, right])
        monkeypatch.setattr(db_session, "get_pool", lambda: pool)
        monkeypatch.setattr(
            discord_media,
            "public_http_client",
            lambda **_kwargs: REAL_CLIENT(transport=httpx.MockTransport(host.handle), follow_redirects=False),
        )
        monkeypatch.setattr(agent_files, "get_storage_backend", lambda: storage)
        yield DiscordWorld(fixture, config_id, signing, host, storage, pool)
        assert pool.in_use == 0


LAPSE = "UPDATE discord_interaction_intakes SET lease_expires_at = now() - interval '1 second' WHERE claim_token IS NOT NULL"
DUE = "UPDATE discord_interaction_intakes SET available_at = now()"


def accepted(*refs: str, text: str = "Please inspect") -> list[str]:
    return ["\n".join([text, *refs])]
