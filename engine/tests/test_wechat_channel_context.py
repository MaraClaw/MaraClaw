import uuid
from unittest.mock import AsyncMock

import pytest

from app.core.domain.channels import ChannelType
from app.core.json_types import JsonObject
from app.dao.channel_config_dao import channel_config_dao
from app.db.connection import DbConnection
from app.records.agent import AgentRecord
from app.records.org import OrgMemberRecord
from app.services import wechat_channel
from app.services.agent_tool_exec import channel_provider_chat
from app.services.channels import outbound, submissions
from app.services.wechat_channel import (
    WECHAT_CONTEXT_CACHE_KEY,
    WECHAT_CONTEXT_CACHE_LIMIT,
    get_wechat_context_entry,
    update_wechat_context_cache,
)
from personal_tick_fixtures import record_statements, touching
from test_openclaw_update_postgres import db
from wechat_poll_fixtures import (
    ILinkWire,
    context_entries,
    install_wire,
    new_agent,
    record_retry_waits,
    seed_wechat_channel,
    stored_channel,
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
    send = AsyncMock()
    monkeypatch.setattr(wechat_channel, "send_wechat_text_message", send)
    monkeypatch.setattr(channel_provider_chat, "_save_channel_message", AsyncMock())
    agent = AgentRecord(id=agent_id, name="agent", creator_id=uuid.uuid4())
    await outbound._deliver_wechat(agent, "wechat_friend", "hello", strict=True)
    friend = OrgMemberRecord(id=uuid.uuid4(), name="Friend", external_id="friend")
    _ = await channel_provider_chat._send_wechat_channel_message(agent_id, "Friend", "hello", friend)
    assert [call.kwargs["context_token"] for call in send.await_args_list] == ["ctx-1", "ctx-1"]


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
