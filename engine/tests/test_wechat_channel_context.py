import asyncio
import uuid
from dataclasses import dataclass, field
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.domain.channels import ChannelType
from app.core.json_types import JsonObject, json_loads_object, json_object_from
from app.dao.channel_config_dao import channel_config_dao
from app.db.connection import DbConnection
from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.org import OrgMemberRecord
from app.records.outbound_plan import OutboundChunk
from app.records.wechat_poll import WeChatPollState, WeChatRejectionReason
from app.services import wechat_channel
from app.services.agent_tool_exec import channel_provider_chat
from app.services.channels import submissions
from app.services.channels.outbound_plan import configured_outbound
from app.services.channels.outbound_transport import send_chunk
from app.services.wechat_channel import (
    WECHAT_CONTEXT_CACHE_KEY,
    WECHAT_CONTEXT_CACHE_LIMIT,
    get_wechat_context_entry,
    update_wechat_context_cache,
)
from personal_tick_fixtures import record_statements, touching
from test_channel_delivery_transport import transport
from test_openclaw_update_postgres import db
from wechat_poll_fixtures import (
    CORRUPT_IMAGE_CAPTION,
    CORRUPT_IMAGE_KEY,
    CORRUPT_IMAGE_QUERY,
    ILinkWire,
    context_entries,
    install_wire,
    link_wechat_sender,
    new_agent,
    record_retry_waits,
    seed_wechat_channel,
    stored_channel,
    stub_agent_turn,
    wechat_corrupt_image,
    wechat_text,
)

__all__ = ["db"]


def test_update_wechat_context_cache_stores_latest_entry():
    extra = update_wechat_context_cache(
        {},
        from_user_id="wx_user_123",
        context_token="ctx_abc",
        conv_id="wechat_session_1",
    )

    assert WECHAT_CONTEXT_CACHE_KEY in extra
    entry = get_wechat_context_entry(extra, from_user_id="wx_user_123")
    assert entry is not None
    assert entry["context_token"] == "ctx_abc"
    assert entry["conv_id"] == "wechat_session_1"


def test_update_wechat_context_cache_prunes_old_entries():
    extra = {}
    for idx in range(WECHAT_CONTEXT_CACHE_LIMIT + 5):
        extra = update_wechat_context_cache(
            extra,
            from_user_id=f"wx_user_{idx}",
            context_token=f"ctx_{idx}",
            conv_id=f"wechat_session_{idx}",
        )

    cache = extra[WECHAT_CONTEXT_CACHE_KEY]
    assert isinstance(cache, dict)
    assert len(cache) == WECHAT_CONTEXT_CACHE_LIMIT
    assert get_wechat_context_entry(extra, from_user_id="wx_user_0") is None
    assert get_wechat_context_entry(extra, from_user_id=f"wx_user_{WECHAT_CONTEXT_CACHE_LIMIT + 4}") is not None


async def remembered_poll(agent_id: uuid.UUID):
    poll = await channel_config_dao.poll_state(agent_id)
    assert poll is not None
    return poll


async def test_a_remembered_context_is_one_narrow_write_in_the_shape_every_reader_opens(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a login with no cached sender.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1")
    poll = await remembered_poll(agent_id)
    statements = record_statements(monkeypatch)
    # When a message's context is remembered.
    await wechat_channel.remember_wechat_context(
        poll=poll, from_user_id="friend", context_token="ctx-1", conv_id="wechat_chat-1"
    )
    # Then it cost one write of that row and no read, and the whole row still opens with the three-key entry.
    assert touching(statements, "channel_configs") == [("UPDATE", "channel_configs")]
    opened = await channel_config_dao.get_configured_for_agent(agent_id, channel_type=ChannelType.WECHAT)
    assert opened is not None
    entry = get_wechat_context_entry(opened.extra_config, from_user_id="friend")
    assert entry is not None
    assert set(entry) == {"context_token", "conv_id", "updated_at"}
    assert (entry["context_token"], entry["conv_id"]) == ("ctx-1", "wechat_chat-1")
    # And the relay's delivery and an agent's proactive send both find that context.
    relayed: list[object] = []

    def respond(request: httpx.Request) -> httpx.Response:
        relayed.append(json_object_from(json_loads_object(request.content).get("msg")).get("context_token"))
        return httpx.Response(200, json={"ret": 0})

    transport(monkeypatch, respond)
    agent = AgentRecord(id=agent_id, name="agent", creator_id=uuid.uuid4())
    session = ChatSessionRecord(
        id=uuid.uuid4(),
        agent_id=agent_id,
        user_id=uuid.uuid4(),
        source_channel="wechat",
        external_conv_id="wechat_friend",
    )
    _ = await send_chunk(await configured_outbound(agent, session), OutboundChunk(text="hello", key=uuid.uuid4()))
    assert relayed == ["ctx-1"]
    send = AsyncMock()
    monkeypatch.setattr(wechat_channel, "send_wechat_text_message", send)
    monkeypatch.setattr(channel_provider_chat, "_save_channel_message", AsyncMock())
    friend = OrgMemberRecord(id=uuid.uuid4(), name="Friend", external_id="friend")
    _ = await channel_provider_chat._send_wechat_channel_message(agent_id, "Friend", "hello", friend)
    assert [call.kwargs["context_token"] for call in send.await_args_list] == ["ctx-1"]


async def test_a_full_context_cache_keeps_the_limit_and_drops_the_oldest_sender(db: DbConnection) -> None:
    # Given a cache already at the limit.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1", context=context_entries(WECHAT_CONTEXT_CACHE_LIMIT))
    poll = await remembered_poll(agent_id)
    # When a known sender and then a new sender are remembered.
    await wechat_channel.remember_wechat_context(
        poll=poll, from_user_id="friend-50", context_token="ctx-50b", conv_id="wechat_chat-50"
    )
    await wechat_channel.remember_wechat_context(
        poll=poll, from_user_id="newcomer", context_token="ctx-new", conv_id="wechat_chat-new"
    )
    # Then the cache still holds the limit, the new sender replaced only the oldest, and the rest of the row is intact.
    opened = await channel_config_dao.get_configured_for_agent(agent_id, channel_type=ChannelType.WECHAT)
    assert opened is not None
    cache = opened.extra_config[WECHAT_CONTEXT_CACHE_KEY]
    assert isinstance(cache, dict)
    assert len(cache) == WECHAT_CONTEXT_CACHE_LIMIT
    assert "friend-0" not in cache
    assert {"friend-1", "friend-99", "newcomer"} <= set(cache)
    friend = get_wechat_context_entry(opened.extra_config, from_user_id="friend-50")
    assert friend is not None
    assert friend["context_token"] == "ctx-50b"
    assert opened.extra_config["bot_token"] == "old-token"
    assert opened.extra_config["get_updates_buf"] == "c1"


async def test_context_is_not_remembered_for_a_login_that_was_replaced(db: DbConnection) -> None:
    # Given a poll read under g1 and a row that has since been relinked.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1")
    poll = await remembered_poll(agent_id)
    await db.execute(
        "UPDATE channel_configs SET login_generation = 'g2' WHERE agent_id = %(agent)s", {"agent": agent_id}
    )
    # When that poll tries to remember a sender.
    # Then the write is refused before anything is accepted, and nothing was stored.
    with pytest.raises(wechat_channel.WeChatLoginChangedError):
        await wechat_channel.remember_wechat_context(
            poll=poll, from_user_id="friend", context_token="ctx-1", conv_id="wechat_chat-1"
        )
    stored = await stored_channel(agent_id)
    assert stored is not None
    assert WECHAT_CONTEXT_CACHE_KEY not in stored.extra_config


async def test_a_rejection_is_not_stored_for_a_login_that_was_replaced(db: DbConnection) -> None:
    # Given a poll read under g1 and a row that has since been relinked.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1")
    poll = await remembered_poll(agent_id)
    await db.execute(
        "UPDATE channel_configs SET login_generation = 'g2' WHERE agent_id = %(agent)s", {"agent": agent_id}
    )
    # When that poll tries to reject a message.
    # Then the rejection is refused, so the page is dropped, and nothing was stored.
    with pytest.raises(wechat_channel.WeChatLoginChangedError):
        await wechat_channel.reject_wechat_message(
            poll, event_key="bot-1:chat-1:m-1", reason=WeChatRejectionReason.INVALID_KEY
        )
    assert await db.fetchval("SELECT count(*) FROM wechat_message_rejections") == 0


async def test_a_page_that_fails_midway_replays_from_the_last_settled_cursor(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a page of three messages whose second one meets a storage outage the first time it is accepted.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, cursor="c1")
    page: JsonObject = {"ret": 0, "get_updates_buf": "c2", "msgs": [wechat_text(f"m-{n}", "friend") for n in (1, 2, 3)]}
    accepted: list[str] = []
    outage = ["m-2"]

    async def replay(event: submissions.ChannelEvent) -> bool:
        return event.event_key in accepted

    async def accept(event: submissions.ChannelEvent, **_kwargs: object) -> submissions.AcceptedChannelEvent:
        if event.event_key.endswith(":m-2") and outage:
            _ = outage.pop()
            raise OSError("storage unavailable")
        accepted.append(event.event_key)
        return submissions.AcceptedChannelEvent(replayed=False)

    monkeypatch.setattr(submissions, "is_channel_event_replay", replay)
    monkeypatch.setattr(submissions, "accept_channel_event", accept)
    delays = record_retry_waits(monkeypatch)
    wire = ILinkWire()
    _ = install_wire(monkeypatch, wire)
    manager = wechat_channel.WeChatPollManager()
    await manager.start_client(agent_id)
    try:
        # When the first fetch of that page fails halfway through.
        first = await wire.next_poll()
        first.answer(page)
        # Then no cursor was stored, and the poller fetches again from the cursor it had settled.
        second = await wire.next_poll()
        assert second.cursor == "c1"
        stored = await stored_channel(agent_id)
        assert stored is not None
        assert stored.extra_config["get_updates_buf"] == "c1"
        assert len(delays) == 1
        # And when the redelivered page then settles, the cursor moves past it once, with each message accepted once.
        second.answer(page)
        third = await wire.next_poll()
        assert third.cursor == "c2"
        assert [key.rsplit(":", 1)[1] for key in accepted] == ["m-1", "m-2", "m-3"]
        assert len(delays) == 1
    finally:
        await manager.stop_all()


@dataclass
class CursorCrash:
    """The write of one cursor, parked for good: the process dies just before it stores that cursor."""

    cursor: str
    armed: bool = True
    arrived: asyncio.Event = field(default_factory=asyncio.Event)


def crash_before_cursor(monkeypatch: pytest.MonkeyPatch, cursor: str) -> CursorCrash:
    crash = CursorCrash(cursor)
    record_poll = channel_config_dao.record_poll

    async def parked(poll: WeChatPollState, *, cursor: str | None = None, session_expired: bool | None = None) -> bool:
        if crash.armed and cursor == crash.cursor:
            crash.arrived.set()
            await asyncio.Event().wait()
        return await record_poll(poll, cursor=cursor, session_expired=session_expired)

    monkeypatch.setattr(channel_config_dao, "record_poll", parked)
    return crash


async def reply_token(agent_id: uuid.UUID) -> object:
    """The reply context token stored for the sender ``friend``."""
    stored = await stored_channel(agent_id)
    assert stored is not None
    entry = get_wechat_context_entry(stored.extra_config, from_user_id="friend")
    assert entry is not None
    return entry["context_token"]


async def page_state(db: DbConnection) -> dict[str, object]:
    """What a page leaves behind: its receipts, the turns that were queued, and its rejections."""
    return {
        "receipts": await db.fetchval("SELECT count(*) FROM channel_event_receipts"),
        "chat_messages": await db.fetchval("SELECT count(*) FROM chat_messages"),
        "gateway_messages": await db.fetchval("SELECT count(*) FROM gateway_messages"),
        "rejections": await db.fetchval("SELECT count(*) FROM wechat_message_rejections"),
    }


async def test_a_page_with_a_malformed_message_settles_once_however_often_a_crash_replays_it(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a linked sender and a captured page: a good message, one whose image key can never decrypt anything, and
    # another good message, each carrying its own reply context token.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, cursor="c1", connected=False)
    await link_wechat_sender(db, agent_id, "friend")
    stub_agent_turn(monkeypatch)
    page: JsonObject = {
        "ret": 0,
        "get_updates_buf": "c2",
        "msgs": [
            wechat_text("m-1", "friend", reply_context="ctx-1"),
            wechat_corrupt_image("m-2", "friend", reply_context="ctx-2"),
            wechat_text("m-3", "friend", reply_context="ctx-3"),
        ],
    }
    crash = crash_before_cursor(monkeypatch, "c2")
    delays = record_retry_waits(monkeypatch)
    wire = ILinkWire()
    _ = install_wire(monkeypatch, wire)
    # When the process dies after the rejection is stored and before the cursor is, and each restarted poller is handed
    # the captured page again.
    after_crash: list[dict[str, object]] = []
    reply_tokens: list[object] = []
    for _attempt in range(2):
        manager = wechat_channel.WeChatPollManager()
        await manager.start_client(agent_id)
        try:
            resumed = await wire.next_poll()
            assert resumed.cursor == "c1"
            resumed.answer(page)
            await asyncio.wait_for(crash.arrived.wait(), 10)
        finally:
            await manager.stop_all()
        crash.arrived.clear()
        after_crash.append(await page_state(db))
        reply_tokens.append(await reply_token(agent_id))
    # Then both crashes left the same two receipts, the same turns and one rejection, and the cursor never moved.
    assert after_crash[0] == after_crash[1]
    assert (after_crash[0]["receipts"], after_crash[0]["rejections"]) == (2, 1)
    # And the replay of the rejected message left the sender's reply context at the newest message's token.
    assert reply_tokens == ["ctx-3", "ctx-3"]
    unsettled = await stored_channel(agent_id)
    assert unsettled is not None
    assert unsettled.extra_config["get_updates_buf"] == "c1"
    # And when the page is replayed a third time without a crash, the cursor moves past it and nothing is duplicated.
    crash.armed = False
    manager = wechat_channel.WeChatPollManager()
    await manager.start_client(agent_id)
    try:
        resumed = await wire.next_poll()
        assert resumed.cursor == "c1"
        resumed.answer(page)
        settled = await wire.next_poll()
        assert settled.cursor == "c2"
    finally:
        await manager.stop_all()
    assert await page_state(db) == after_crash[0]
    stored = await stored_channel(agent_id)
    assert stored is not None
    assert stored.extra_config["get_updates_buf"] == "c2"
    assert delays == []
    # And only the two good messages have receipts, the bad one is rejected once under its login, and its sender's
    # reply context was kept.
    receipts = await db.fetchall("SELECT event_key FROM channel_event_receipts ORDER BY event_key")
    assert [row["event_key"] for row in receipts] == ["bot-1:chat-friend:m-1", "bot-1:chat-friend:m-3"]
    rejections = await db.fetchall("SELECT login_generation, event_key, reason FROM wechat_message_rejections")
    assert rejections == [{"login_generation": "g1", "event_key": "bot-1:chat-friend:m-2", "reason": "invalid_key"}]
    context = get_wechat_context_entry(stored.extra_config, from_user_id="friend")
    assert context is not None
    assert (context["conv_id"], context["context_token"]) == ("wechat_chat-friend", "ctx-3")
    # And nothing of the bad message, its caption, its key or its download address, or of the login was stored with it.
    caption = {"caption": f"%{CORRUPT_IMAGE_CAPTION}%"}
    assert await db.fetchval("SELECT count(*) FROM chat_messages WHERE content LIKE %(caption)s", caption) == 0
    assert await db.fetchval("SELECT count(*) FROM gateway_messages WHERE content LIKE %(caption)s", caption) == 0
    row_text = str(await db.fetchval("SELECT row_to_json(r)::text FROM wechat_message_rejections r"))
    for secret in (
        CORRUPT_IMAGE_CAPTION,
        CORRUPT_IMAGE_KEY,
        CORRUPT_IMAGE_QUERY,
        "old-token",
        "ctx-1",
        "ctx-2",
        "ctx-3",
    ):
        assert secret not in row_text


async def test_a_rejection_racing_a_relink_is_dropped_and_the_new_login_rejects_the_message_itself(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a linked sender, and a login that is replaced after the sender's reply context was stored under it and
    # before the rejection of its malformed message.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, cursor="c1", connected=False)
    await link_wechat_sender(db, agent_id, "friend")
    stub_agent_turn(monkeypatch)
    remember = wechat_channel.remember_wechat_context

    async def remember_then_relink(
        *, poll: WeChatPollState, from_user_id: str, context_token: str, conv_id: str
    ) -> None:
        await remember(poll=poll, from_user_id=from_user_id, context_token=context_token, conv_id=conv_id)
        await db.execute(
            "UPDATE channel_configs SET login_generation = 'g2' WHERE agent_id = %(agent)s", {"agent": agent_id}
        )

    monkeypatch.setattr(wechat_channel, "remember_wechat_context", remember_then_relink)
    page: JsonObject = {"ret": 0, "get_updates_buf": "c2", "msgs": [wechat_corrupt_image("m-1", "friend")]}
    delays = record_retry_waits(monkeypatch)
    wire = ILinkWire()
    _ = install_wire(monkeypatch, wire)
    manager = wechat_channel.WeChatPollManager()
    await manager.start_client(agent_id)
    try:
        # When the old login's poll returns the page.
        stale = await wire.next_poll()
        assert stale.cursor == "c1"
        stale.answer(page)
        # Then the page is dropped without a rejection, a cursor or a backoff, and the poller reads the new login.
        fresh = await wire.next_poll()
        assert fresh.cursor == "c1"
        assert await page_state(db) == {"receipts": 0, "chat_messages": 0, "gateway_messages": 0, "rejections": 0}
        assert delays == []
        # And when the new login's poll returns the same message, it rejects it under its own generation.
        fresh.answer(page)
        settled = await wire.next_poll()
        assert settled.cursor == "c2"
        rejections = await db.fetchall("SELECT login_generation, event_key, reason FROM wechat_message_rejections")
        assert rejections == [{"login_generation": "g2", "event_key": "bot-1:chat-friend:m-1", "reason": "invalid_key"}]
    finally:
        await manager.stop_all()
