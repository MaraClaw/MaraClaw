"""A DingTalk stream world on real PostgreSQL: a linked sender, a stream channel and a controlled DingTalk host."""

import json
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from tests.channel_media_fixtures import REAL_CLIENT
from tests.channel_submission_fixtures import ChannelDatabase
from tests.discord_intake_fixtures import Crash, Pool

from app.dao import channel_config_dao
from app.db import session as db_session
from app.db.session import transaction
from app.services.channels import dingtalk_downloads, dingtalk_intake, dingtalk_media
from app.services.channels.dingtalk_message import describe, parse_dingtalk_message
from app.services.channels.stream_source import desired_stream_source
from app.services.channels.submissions import ChannelEvent
from app.services.storage_runtime import agent_files
from app.services.storage_runtime.local import LocalStorageBackend

__all__ = ["Crash", "DingTalkWorld", "dingtalk_world"]

STAFF = "staff-1"
CHAT = "chat-id"
APP_KEY = "ding-app"
SECRET = "ding-secret-canary"
LAPSE = "UPDATE dingtalk_media_intakes SET lease_expires_at = now() - interval '1 second' WHERE claim_token IS NOT NULL"
DUE = "UPDATE dingtalk_media_intakes SET available_at = now()"


def ok_file() -> httpx.Response:
    return httpx.Response(200, content=b"file bytes")


@dataclass
class DingTalkHost:
    """api.dingtalk.com's download-URL lookup and the temporary file URLs it hands out, answered by download code."""

    files: dict[str, Callable[[], httpx.Response]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "POST":
            code = json.loads(request.content)["downloadCode"]
            return httpx.Response(200, json={"downloadUrl": f"https://files.invalid/{code}"})
        return self.files.get(request.url.path.lstrip("/"), ok_file)()

    def lookups(self) -> list[str]:
        return [json.loads(r.content)["downloadCode"] for r in self.requests if r.method == "POST"]

    def downloads(self) -> list[str]:
        return [r.url.path.lstrip("/") for r in self.requests if r.method == "GET"]


@dataclass(frozen=True, slots=True)
class Delivery:
    """One SDK message as the callback parses it, and the native event the stream builds for it, stated independently."""

    raw: dict[str, object]
    event: ChannelEvent


@dataclass
class DingTalkWorld:
    fixture: ChannelDatabase
    config_id: UUID
    host: DingTalkHost
    storage: LocalStorageBackend
    pool: Pool
    token: AsyncMock

    @property
    def agent_id(self) -> UUID:
        return self.fixture.db.agent.id

    async def delivery(
        self, kind: str, msg_id: str, content: Mapping[str, object], *, text: str = "", media: tuple[str, ...] = ()
    ) -> Delivery:
        raw: dict[str, object] = {"msgtype": kind, "msgId": msg_id, "content": content}
        config = await channel_config_dao.get(self.config_id)
        assert config is not None
        event = ChannelEvent(
            config_id=self.config_id,
            agent_id=self.agent_id,
            provider="dingtalk",
            event_key=json.dumps([APP_KEY, CHAT, msg_id], separators=(",", ":")),
            sender_id=STAFF,
            conversation_id=f"dingtalk_p2p_{STAFF}",
            text=text,
            kind=kind,
            media_ids=media,
            stream_source=desired_stream_source(config),
        )
        return Delivery(raw, event)

    async def file(self, msg_id: str = "native-1", name: str = "report.docx", code: str = "code-1") -> Delivery:
        return await self.delivery("file", msg_id, {"downloadCode": code, "fileName": name}, media=(code,))

    async def admit(self, delivery: Delivery) -> None:
        """What the SDK callback does before it acknowledges."""
        await dingtalk_intake.admit_dingtalk_media(delivery.event, describe(parse_dingtalk_message(delivery.raw)))

    async def committed(self, query: str, params: dict[str, object] | None = None) -> list[dict[str, object]]:
        """Rows as another session sees them: only what has committed."""
        async with transaction(self.fixture.db.second):
            return await self.fixture.db.second.fetchall(query, params)

    async def intake(self) -> dict[str, object]:
        rows = await self.committed(
            "SELECT phase, reason, attempts, jsonb_array_length(media) AS confirmed, event IS NOT NULL AS event_kept, "
            "claim_token IS NOT NULL AS claimed, available_at <= now() AS due FROM dingtalk_media_intakes"
        )
        assert len(rows) == 1
        return rows[0]

    async def counts(self) -> dict[str, object]:
        rows = await self.committed(
            "SELECT (SELECT count(*) FROM channel_event_receipts) AS receipts, "
            "(SELECT count(*) FROM chat_messages) AS messages, "
            "(SELECT count(*) FROM dingtalk_media_intakes) AS intakes"
        )
        return rows[0]

    async def transcript(self) -> list[str]:
        rows = await self.committed("SELECT content FROM chat_messages ORDER BY created_at, id")
        return [str(row["content"]) for row in rows]

    async def uploads(self) -> list[str]:
        entries = await self.storage.list_dir(f"{self.agent_id}/workspace/uploads")
        return sorted(entry.name for entry in entries)

    async def change(self, statement: str, params: dict[str, object] | None = None) -> None:
        """Move the intake rows as time or another process would (lapse a lease, make a retry due)."""
        async with transaction(self.fixture.db.second):
            await self.fixture.db.second.execute(statement, params)


@pytest.fixture
async def dingtalk_world(
    channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[DingTalkWorld]:
    fixture = channel_db
    provider_id, config_id = uuid4(), uuid4()
    async with transaction(fixture.db.first):
        await fixture.db.first.execute(
            "INSERT INTO identity_providers (id, provider_type, name, tenant_id) "
            "VALUES (%(id)s, 'dingtalk', 'DingTalk QA', %(tenant)s)",
            {"id": provider_id, "tenant": fixture.tenant_id},
        )
        await fixture.db.first.execute(
            "INSERT INTO org_members (id, external_id, provider_id, name, title, status, tenant_id, user_id) "
            "VALUES (%(id)s, %(external)s, %(provider)s, 'Actual sender', '', 'active', %(tenant)s, %(user)s)",
            {
                "id": uuid4(),
                "external": STAFF,
                "provider": provider_id,
                "tenant": fixture.tenant_id,
                "user": fixture.sender_id,
            },
        )
        _ = await channel_config_dao.create(
            obj_in={
                "id": config_id,
                "agent_id": fixture.db.agent.id,
                "channel_type": "dingtalk",
                "app_id": APP_KEY,
                "app_secret": SECRET,
                "extra_config": {"connection_mode": "websocket"},
                "is_configured": True,
            }
        )
    host, storage, token = DingTalkHost(), LocalStorageBackend(str(tmp_path)), AsyncMock(return_value="access-token")
    async with (
        await AsyncConnection[DictRow].connect(fixture.db.conninfo, row_factory=dict_row) as left,
        await AsyncConnection[DictRow].connect(fixture.db.conninfo, row_factory=dict_row) as right,
    ):
        pool = Pool([left, right])
        monkeypatch.setattr(db_session, "get_pool", lambda: pool)
        monkeypatch.setattr(
            dingtalk_downloads,
            "public_http_client",
            lambda **_kwargs: REAL_CLIENT(transport=httpx.MockTransport(host.handle)),
        )
        monkeypatch.setattr(agent_files, "get_storage_backend", lambda: storage)
        monkeypatch.setattr(dingtalk_media, "get_storage_backend", lambda: storage)
        monkeypatch.setattr(dingtalk_media.dingtalk_token_manager, "get_token", token)
        yield DingTalkWorld(fixture, config_id, host, storage, pool, token)
        assert pool.in_use == 0


def accepted_file(stored: str, original: str) -> list[str]:
    """The transcript of an accepted file message: its saved path first, then the file marker."""
    return [f"[file:workspace/uploads/{stored}]\n[file:{original}]"]
