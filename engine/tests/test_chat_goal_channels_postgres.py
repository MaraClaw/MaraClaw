"""A ``/goal`` command typed in a provider chat is consumed by ``accept_channel_event`` and answered through the relay."""

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from tests.channel_media_fixtures import ClaimStore, claim_store
from tests.channel_submission_fixtures import ChannelDatabase, channel_db, receipt_db
from tests.im_token_cache_fakes import captured_app_log
from tests.personal_burst_fixtures import LinkedBurst, linked, rows, scalar, submit

from app.api import telegram
from app.core.domain.channels import ChannelType
from app.core.domain.gateway import GatewayMessageStatus
from app.core.security import load_user_principal
from app.dao import channel_config_dao
from app.db import session as db_session
from app.db.session import get_connection, transaction
from app.records.agent import AgentRecord
from app.records.channel_config import ChannelConfigRecord
from app.records.channel_media import StoredFile
from app.records.chat import ChatSessionRecord
from app.records.chat_attachment import ChatAttachment
from app.records.gateway_message import CHAT_REPLY_ROUTING_REASON
from app.records.outbound_plan import OutboundChunk, OutboundProvider
from app.records.task import TaskClaim
from app.records.user import UserRecord
from app.records.whatsapp_personal import PersonalSource
from app.records.zalo_personal import ZaloSource
from app.schemas.telegram import TelegramMessage
from app.services import chat_goal, chat_goal_worker, gateway_report_relay as relay
from app.services.channels import personal_burst_gateway, sender_links, submissions, telegram_media
from app.services.channels.outbound_identity import OutboundPreflight
from app.services.channels.outbound_plan import ConfiguredOutbound
from app.services.channels.personal_burst_outcome import PersonalAccepted, PersonalReplayed
from app.services.channels.submissions import AcceptedChannelEvent, ChannelEvent, accept_channel_event
from app.services.chat_goal_command import GoalCommandKind

__all__ = ["channel_db", "claim_store", "linked", "receipt_db"]

_COMMAND = "/goal build the report"
_NOTHING = {"tasks": 0, "turns": 0, "replies": 0, "messages": 0, "intents": 0, "charged": 0}
_ACKNOWLEDGED = {**_NOTHING, "tasks": 1, "replies": 1, "intents": 1}
_PLAIN = ChannelEvent(
    config_id=uuid4(),
    agent_id=uuid4(),
    provider="telegram",
    event_key="1",
    sender_id="15550001",
    conversation_id="telegram_15550001",
    text=_COMMAND,
)
_STORED = StoredFile(
    storage_key=f"{uuid4()}/workspace/uploads/zalo/a.png",
    path="workspace/uploads/zalo/a.png",
    name="a.png",
    size=1,
    sha256="0" * 64,
    kind="image",
)
_SOURCE = (uuid4(), uuid4(), uuid4(), uuid4(), "account", "message")


@dataclass(slots=True)
class World:
    """The seams around a real PostgreSQL database: scheduled goal runs and the provider the relay would call."""

    fixture: ChannelDatabase
    scheduled_in_transaction: list[bool]
    sent: list[tuple[OutboundProvider, str, str]]


@dataclass(frozen=True, slots=True)
class Seat:
    """One provider chat the sender types in: ``say`` delivers one native event to ``accept_channel_event``."""

    provider: OutboundProvider
    conversation: str
    destination: str
    group: bool
    prefix: str
    say: Callable[[int, str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class TelegramChat:
    world: World
    hook: str
    client: httpx.AsyncClient

    async def post(self, number: int, **fields: object) -> httpx.Response:
        message = {
            "message_id": number,
            "chat": {"id": 15550001, "type": "private"},
            "from": {"id": 15550001, "is_bot": False},
            **fields,
        }
        return await self.client.post(
            self.hook,
            json={"update_id": number, "message": message},
            headers={"X-Telegram-Bot-Api-Secret-Token": "hook-secret"},
        )

    async def say(self, number: int, text: str) -> httpx.Response:
        return await self.post(number, text=text)

    async def link(self) -> None:
        sender = self.world.fixture.sender_id
        code = await sender_links.issue_link_code(
            self.world.fixture.event.agent_id, "telegram", await load_user_principal(sender, fresh=True)
        )
        linked = await self.say(900, f"/link {code.code}")
        assert linked.status_code == 200
        assert linked.json()["method"] == "sendMessage"

    def seat(self) -> Seat:
        async def say(number: int, text: str) -> None:
            assert (await self.say(number, text)).status_code == 200

        return Seat(OutboundProvider.TELEGRAM, "telegram_15550001", "15550001", False, "", say)


@pytest.fixture
async def world(channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch) -> World:
    fixture = channel_db
    seen = World(fixture, [], [])

    class Pool:
        @asynccontextmanager
        async def connection(self):
            yield fixture.db.first.raw

    async def nothing() -> None:
        return None

    def execute_task(_task_id: UUID, _agent_id: UUID, _claim: TaskClaim) -> Coroutine[object, object, None]:
        return nothing()

    def schedule(work: Coroutine[object, object, None], _description: str) -> None:
        seen.scheduled_in_transaction.append(get_connection() is not None)
        work.close()

    async def preflight(outbound: ConfiguredOutbound) -> OutboundPreflight:
        return OutboundPreflight(outbound, outbound.target)

    async def send(outbound: ConfiguredOutbound, chunk: OutboundChunk) -> None:
        seen.sent.append((outbound.target.provider, outbound.target.destination, chunk.text))

    monkeypatch.setattr(db_session, "get_pool", lambda: Pool())
    monkeypatch.setattr(chat_goal, "schedule_background_task", schedule)
    monkeypatch.setattr(chat_goal, "execute_task", execute_task)
    monkeypatch.setattr(personal_burst_gateway, "wake_gateway_report_relay", lambda: None)
    monkeypatch.setattr(relay, "preflight_outbound", preflight)
    monkeypatch.setattr(relay, "send_chunk", send)
    return seen


async def _retarget(
    world: World, channel: ChannelType, identity: str | None = None, **fields: object
) -> ChannelConfigRecord:
    """Make the fixture's channel configuration a ``channel`` one; credentials are sealed per channel, so reseal them."""
    fixture = world.fixture
    async with transaction(fixture.db.first):
        if identity is not None:
            await fixture.db.first.execute("UPDATE identity_providers SET provider_type = %(type)s", {"type": identity})
        await fixture.db.first.execute("UPDATE channel_configs SET channel_type = %(type)s", {"type": channel.value})
        return await channel_config_dao.update(
            db_obj=replace(fixture.config, channel_type=channel), obj_in={"encrypt_key": None, **fields}
        )


@asynccontextmanager
async def _telegram(world: World, *, linked: bool = True) -> AsyncGenerator[TelegramChat]:
    config = await _retarget(
        world,
        ChannelType.TELEGRAM,
        app_id="123456",
        app_secret="123456:secret",
        verification_token="hook-secret",
    )
    app = FastAPI()
    app.include_router(telegram.router, prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        chat = TelegramChat(world, f"/api/channel/telegram/{config.id}/webhook", client)
        if linked:
            await chat.link()
        yield chat


def _event(world: World, provider: str, number: int, text: str, conversation: str, *, group: bool) -> ChannelEvent:
    return replace(
        world.fixture.event,
        provider=provider,
        event_key=f"native-{number}",
        conversation_id=conversation,
        text=text,
        is_group=group,
        provider_account_id=None,
        provider_timestamp=None,
    )


async def _teams(world: World) -> Seat:
    conversation = "19:goal-room@thread.v2"
    _ = await _retarget(
        world,
        ChannelType.MICROSOFT_TEAMS,
        "teams",
        app_secret="teams-secret",
        extra_config={"service_url": "https://smba.trafficmanager.net/amer"},
    )

    async def say(number: int, text: str) -> None:
        _ = await accept_channel_event(_event(world, "microsoft_teams", number, text, conversation, group=True))

    return Seat(OutboundProvider.MICROSOFT_TEAMS, conversation, conversation, True, "<at>Bot</at> ", say)


async def _slack(world: World) -> Seat:
    conversation = "slack_dm_15550001"
    _ = await _retarget(world, ChannelType.SLACK, "slack", app_secret="slack-token")

    async def say(number: int, text: str) -> None:
        _ = await accept_channel_event(_event(world, "slack", number, text, conversation, group=False))

    return Seat(OutboundProvider.SLACK, conversation, "15550001", False, "", say)


@pytest.fixture(params=["telegram", "teams", "slack"])
async def seat(request: pytest.FixtureRequest, world: World) -> AsyncIterator[Seat]:
    if request.param == "telegram":
        async with _telegram(world) as chat:
            yield chat.seat()
    else:
        yield await (_teams if request.param == "teams" else _slack)(world)


@pytest.fixture
async def telegram_chat(world: World) -> AsyncIterator[TelegramChat]:
    async with _telegram(world) as chat:
        yield chat


async def _select(world: World, sql: str, **params: object) -> list[dict[str, object]]:
    async with transaction(world.fixture.db.first):
        return [dict(row) for row in await world.fixture.db.first.fetchall(sql, params)]


async def _tally(world: World) -> dict[str, object]:
    (row,) = await _select(
        world,
        "SELECT (SELECT count(*) FROM tasks) AS tasks, "
        "(SELECT count(*) FROM gateway_messages WHERE routing_reason IS DISTINCT FROM %(reply)s) AS turns, "
        "(SELECT count(*) FROM gateway_messages WHERE routing_reason = %(reply)s) AS replies, "
        "(SELECT count(*) FROM chat_messages) AS messages, "
        "(SELECT count(*) FROM gateway_report_deliveries) AS intents, "
        "(SELECT quota_messages_used FROM users WHERE id = %(sender)s) AS charged",
        reply=CHAT_REPLY_ROUTING_REASON,
        sender=world.fixture.sender_id,
    )
    return row


async def _delivered_once(world: World) -> None:
    assert await relay.relay_batch() == 1
    assert await relay.relay_batch() == 0
    assert len(world.sent) == 1


async def test_command_is_consumed_and_acknowledged_once_in_the_chat(world: World, seat: Seat) -> None:
    await seat.say(1, f"{seat.prefix}{_COMMAND}")

    assert await _tally(world) == _ACKNOWLEDGED
    assert world.scheduled_in_transaction == [False]
    (session,) = await _select(
        world,
        "SELECT id, is_group FROM chat_sessions WHERE external_conv_id = %(external)s",
        external=seat.conversation,
    )
    assert session["is_group"] is seat.group
    if not seat.group:
        canonical = await _select(
            world,
            "SELECT id FROM chat_sessions WHERE user_id = %(sender)s AND external_conv_id IS NULL",
            sender=world.fixture.sender_id,
        )
        assert len(canonical) == 1
        assert canonical[0]["id"] != session["id"]
    (task,) = await _select(world, "SELECT origin_key, origin_session_id, created_by FROM tasks")
    assert str(task["origin_key"]).startswith("im:")
    assert len(str(task["origin_key"])) == 67
    assert (task["origin_session_id"], task["created_by"]) == (session["id"], world.fixture.sender_id)
    (reply,) = await _select(
        world, "SELECT id, status, conversation_id, sender_user_id, routing_reason, result FROM gateway_messages"
    )
    assert reply["status"] == GatewayMessageStatus.COMPLETED
    assert reply["conversation_id"] is None
    assert reply["sender_user_id"] == world.fixture.sender_id
    assert reply["routing_reason"] == CHAT_REPLY_ROUTING_REASON
    (intent,) = await _select(
        world, "SELECT message_id, destination_kind, destination_id FROM gateway_report_deliveries"
    )
    assert intent == {"message_id": reply["id"], "destination_kind": "im", "destination_id": session["id"]}

    await _delivered_once(world)
    assert world.sent == [(seat.provider, seat.destination, str(reply["result"]))]


async def test_redelivered_update_neither_starts_a_second_goal_nor_acknowledges_twice(
    world: World, telegram_chat: TelegramChat
) -> None:
    for _ in range(2):
        assert (await telegram_chat.say(1, _COMMAND)).status_code == 200

    assert await _tally(world) == _ACKNOWLEDGED
    await _delivered_once(world)


async def test_failing_handler_never_fails_the_webhook_and_a_redelivery_repairs_it(
    world: World, telegram_chat: TelegramChat, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = chat_goal.post_reply
    attempts: list[None] = []
    handler = AsyncMock(wraps=submissions.run_goal_operation)
    monkeypatch.setattr(submissions, "run_goal_operation", handler)

    async def flaky(session: ChatSessionRecord, agent: AgentRecord, user: UserRecord, text: str, key: str) -> UUID:
        attempts.append(None)
        if len(attempts) == 1:
            raise ValueError(f"canary {_COMMAND}")
        return await real(session, agent, user, text, key)

    monkeypatch.setattr(chat_goal, "post_reply", flaky)
    with captured_app_log() as lines:
        failed = await telegram_chat.say(1, _COMMAND)
    logged = "".join(lines)
    assert (failed.status_code, failed.json()) == (200, {"ok": True})
    assert "[ChatGoal] Channel command failed: ValueError" in logged
    assert "canary" not in logged
    assert await _tally(world) == {**_NOTHING, "tasks": 1}

    assert (await telegram_chat.say(1, _COMMAND)).status_code == 200
    assert await _tally(world) == _ACKNOWLEDGED
    assert handler.await_count == 2
    await _delivered_once(world)


async def test_redelivery_of_a_command_whose_ack_was_posted_never_runs_the_handler_again(
    world: World, telegram_chat: TelegramChat, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = AsyncMock(wraps=submissions.run_goal_operation)
    monkeypatch.setattr(submissions, "run_goal_operation", handler)

    for _ in range(2):
        assert (await telegram_chat.say(1, _COMMAND)).status_code == 200

    handler.assert_awaited_once()
    assert await _tally(world) == _ACKNOWLEDGED
    await _delivered_once(world)


async def test_receipt_of_a_command_matches_the_untouched_event(world: World) -> None:
    seat = await _slack(world)
    event = _event(world, "slack", 1, _COMMAND, seat.conversation, group=False)

    first = await accept_channel_event(event)
    # The provider modules ask this before every redelivery, with the event as they built it.
    assert await submissions.is_channel_event_replay(event)
    again = await accept_channel_event(event)

    assert (first, again) == (AcceptedChannelEvent(replayed=False), AcceptedChannelEvent(replayed=True))
    assert await _tally(world) == _ACKNOWLEDGED


async def test_commands_never_charge_the_senders_quota(world: World, telegram_chat: TelegramChat) -> None:
    for number, text in enumerate([_COMMAND, "/goal status", "/goal pause"], start=1):
        assert (await telegram_chat.say(number, text)).status_code == 200

    # The sender's allowance is two messages: a charged command would have refused the third.
    assert await _tally(world) == {**_NOTHING, "tasks": 1, "replies": 3, "intents": 3}


async def test_unlinked_sender_cannot_use_goal_commands(world: World) -> None:
    async with _telegram(world, linked=False) as chat:
        response = await chat.say(1, _COMMAND)

    assert response.status_code == 200
    assert response.json()["method"] == "sendMessage"
    assert await _tally(world) == _NOTHING


async def test_captioned_photo_stays_a_normal_turn(
    world: World, telegram_chat: TelegramChat, claim_store: ClaimStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def enrich(
        _config: ChannelConfigRecord, event: ChannelEvent, _message: TelegramMessage
    ) -> tuple[ChannelEvent, str]:
        attachment = ChatAttachment(path="workspace/uploads/photo.jpg", name="photo.jpg")
        return replace(event, attachments=(attachment,)), event.text

    monkeypatch.setattr(telegram_media, "enrich_media", enrich)
    response = await telegram_chat.post(1, photo=[{"file_id": "media1"}], caption=_COMMAND)

    assert response.status_code == 200
    assert claim_store.taken == 1
    assert await _tally(world) == {**_NOTHING, "turns": 1, "messages": 1, "intents": 1, "charged": 1}
    (turn,) = await _select(world, "SELECT sender_user_id FROM gateway_messages")
    assert turn["sender_user_id"] == world.fixture.sender_id


@pytest.mark.usefixtures("world")
async def test_whatsapp_personal_text_stays_a_normal_turn(linked: LinkedBurst) -> None:
    accepted = await submit(linked, "native-goal", _COMMAND)
    redelivered = await submit(linked, "native-goal", _COMMAND)

    assert not accepted.replayed
    assert isinstance(accepted.personal, PersonalAccepted)
    assert redelivered.replayed
    assert isinstance(redelivered.personal, PersonalReplayed)
    assert await scalar(linked, "SELECT count(*) FROM tasks") == 0
    (turn,) = await rows(linked, "SELECT sender_user_id, routing_reason FROM gateway_messages")
    assert turn["sender_user_id"] is not None
    assert turn["routing_reason"] != CHAT_REPLY_ROUTING_REASON


def test_a_plain_text_event_carries_a_command() -> None:
    command = submissions._goal_command(_PLAIN)
    assert command is not None
    assert command.kind == GoalCommandKind.START
    assert submissions._side_question(replace(_PLAIN, text="/btw why?")) == "why?"


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(replace(_PLAIN, personal_source=PersonalSource(*_SOURCE)), id="whatsapp_personal"),
        pytest.param(replace(_PLAIN, zalo_source=ZaloSource(*_SOURCE)), id="zalo_personal"),
        pytest.param(replace(_PLAIN, kind="application_command"), id="discord_slash_command"),
        pytest.param(replace(_PLAIN, kind="photo", media_ids=("media1",)), id="photo"),
        pytest.param(replace(_PLAIN, media_ids=("media1",)), id="media_id"),
        pytest.param(replace(_PLAIN, attachments=(ChatAttachment(path="a.txt", name="a.txt"),)), id="attachment"),
        pytest.param(replace(_PLAIN, media=(_STORED,)), id="stored_media"),
    ],
)
def test_other_events_never_carry_a_command(event: ChannelEvent) -> None:
    assert submissions._goal_command(event) is None
    assert submissions._side_question(replace(event, text="/btw why?")) is None


async def test_a_command_cut_off_before_its_reply_is_answered_by_recovery_through_its_chat_without_redelivery(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seat = await _slack(world)
    event = _event(world, "slack", 1, _COMMAND, seat.conversation, group=False)
    with monkeypatch.context() as lost:
        lost.setattr(chat_goal, "post_reply", AsyncMock(side_effect=ValueError("lost")))
        assert await accept_channel_event(event) == AcceptedChannelEvent(replayed=False)
    assert await _tally(world) == {**_NOTHING, "tasks": 1}
    # Slack drops this redelivery before it reaches the command, so only the recovery pass can answer it.
    assert await submissions.is_channel_event_replay(event)

    await chat_goal_worker.run_pass()

    assert await _tally(world) == _ACKNOWLEDGED
    (session,) = await _select(
        world, "SELECT id FROM chat_sessions WHERE external_conv_id = %(external)s", external=seat.conversation
    )
    (intent,) = await _select(world, "SELECT destination_kind, destination_id FROM gateway_report_deliveries")
    assert intent == {"destination_kind": "im", "destination_id": session["id"]}
    await _delivered_once(world)
    assert world.sent[0][:2] == (seat.provider, seat.destination)
    await chat_goal_worker.run_pass()
    assert await _tally(world) == _ACKNOWLEDGED
