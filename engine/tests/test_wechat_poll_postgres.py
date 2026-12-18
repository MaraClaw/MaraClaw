"""Real PostgreSQL: the WeChat poll projection and the writes fenced on the login generation."""

from uuid import UUID, uuid4

import pytest

from app.core.domain.channels import ChannelType
from app.core.json_types import JsonObject
from app.dao.channel_config_dao import channel_config_dao
from app.db.connection import DbConnection
from app.db.errors import CheckViolationError
from app.records.wechat_poll import WeChatPollState, WeChatRejectionReason
from app.scripts import bootstrap_db
from app.services.wechat_channel import get_wechat_context_entry
from test_openclaw_update_postgres import db
from wechat_poll_fixtures import context_entries, count_opened_credentials, new_agent, seed_wechat_channel

__all__ = ["db"]


async def projection(agent_id: UUID) -> WeChatPollState:
    poll = await channel_config_dao.poll_state(agent_id)
    assert poll is not None
    return poll


async def raw_row(db: DbConnection, agent_id: UUID) -> dict[str, object]:
    """The row as stored: the JSON, the timestamp and the row version a rewrite would change."""
    row = await db.fetchone(
        "SELECT extra_config::jsonb AS extra, updated_at, is_connected, login_generation, xmin::text AS version "
        "FROM channel_configs WHERE agent_id = %(agent)s",
        {"agent": agent_id},
    )
    assert row is not None
    return row


async def replace_login(db: DbConnection, agent_id: UUID, generation: str = "g2") -> None:
    await db.execute(
        "UPDATE channel_configs SET login_generation = %(generation)s WHERE agent_id = %(agent)s",
        {"generation": generation, "agent": agent_id},
    )


async def test_bootstrap_restores_legacy_wechat_configs_without_resetting_a_relinked_login(db: DbConnection) -> None:
    agent_id = await new_agent(db)
    config = await seed_wechat_channel(agent_id, generation="")
    before = await raw_row(db, agent_id)
    await db.execute("ALTER TABLE channel_configs DROP COLUMN login_generation")

    await bootstrap_db._apply_sql_script(bootstrap_db.SCHEMA_BASELINE)

    assert await channel_config_dao.list_configured(ChannelType.WECHAT) == [config]
    assert await raw_row(db, agent_id) == before

    await replace_login(db, agent_id)
    relinked = await raw_row(db, agent_id)
    await bootstrap_db._apply_sql_script(bootstrap_db.SCHEMA_BASELINE)
    assert await raw_row(db, agent_id) == relinked


async def test_the_poll_projection_reads_the_poll_fields_and_opens_only_the_bot_token(
    db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a connected login whose context cache holds three sealed entries.
    agent_id = await new_agent(db)
    config = await seed_wechat_channel(
        agent_id, credential="the-token", cursor="cur", generation="g1", context=context_entries(3)
    )
    opened = count_opened_credentials(monkeypatch)
    # When the poll reads it.
    poll = await channel_config_dao.poll_state(agent_id)
    # Then it gets the poll fields and the login generation, and opened exactly one sealed value.
    assert poll == WeChatPollState(
        config_id=config.id,
        agent_id=agent_id,
        app_id="bot-1",
        is_connected=True,
        login_generation="g1",
        token="the-token",
        base_url="https://ilink.test",
        route_tag=None,
        cursor="cur",
        session_expired=False,
    )
    assert opened == [("extra_config", "bot_token")]
    assert await channel_config_dao.poll_state(uuid4()) is None


async def test_a_poll_write_for_a_replaced_login_changes_nothing(db: DbConnection) -> None:
    # Given a poll read under generation g1, and a relink that has since written g2.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1", context=context_entries(3))
    poll = await projection(agent_id)
    await replace_login(db, agent_id)
    before = await raw_row(db, agent_id)
    # When that poll tries to record its cursor and its session flag.
    stored_cursor = await channel_config_dao.record_poll(poll, cursor="c9")
    stored_flag = await channel_config_dao.record_poll(poll, cursor="", session_expired=True)
    # Then neither matched, and the row was not rewritten at all.
    assert (stored_cursor, stored_flag) == (False, False)
    assert await raw_row(db, agent_id) == before


async def test_a_poll_write_merges_only_the_keys_it_names_and_reseals_nothing(db: DbConnection) -> None:
    # Given a login with a sealed token and a sealed three-entry context cache.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1", context=context_entries(3))
    poll = await projection(agent_id)
    before = await raw_row(db, agent_id)
    assert isinstance(before["extra"], dict)
    # When the poll records a new cursor, then an expired session.
    assert await channel_config_dao.record_poll(poll, cursor="c2") is True
    after_cursor = await raw_row(db, agent_id)
    assert await channel_config_dao.record_poll(poll, cursor="", session_expired=True) is True
    after_expiry = await raw_row(db, agent_id)
    # Then each write changed exactly the keys it named: every sealed value is byte for byte as stored, and
    # updated_at, which marks a person's edit, did not move.
    assert after_cursor["extra"] == {**before["extra"], "get_updates_buf": "c2"}
    assert after_expiry["extra"] == {**before["extra"], "get_updates_buf": "", "session_expired": True}
    assert after_expiry["updated_at"] == before["updated_at"]
    assert after_expiry["login_generation"] == "g1"


async def test_connector_health_for_a_replaced_login_is_not_written(db: DbConnection) -> None:
    # Given a relinked login that is connected.
    agent_id = await new_agent(db)
    config = await seed_wechat_channel(agent_id, generation="g1", connected=False)
    await replace_login(db, agent_id)
    # When the old login reports health, then the current one does.
    await channel_config_dao.set_connected(config.id, connected=True, login_generation="g1")
    stale = await raw_row(db, agent_id)
    await channel_config_dao.set_connected(config.id, connected=True, login_generation="g2")
    current = await raw_row(db, agent_id)
    # Then only the current login's report landed, and neither touched updated_at.
    assert (stale["is_connected"], current["is_connected"]) == (False, True)
    assert stale["updated_at"] == current["updated_at"]
    # And a caller without a generation (WeCom) still writes health as before.
    await channel_config_dao.set_connected(config.id, connected=False)
    assert (await raw_row(db, agent_id))["is_connected"] is False


async def test_a_context_entry_is_sealed_under_the_paths_a_full_save_uses(db: DbConnection) -> None:
    # Given a login with two cached senders.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1", context=context_entries(2))
    poll = await projection(agent_id)
    entry: JsonObject = {
        "context_token": "ctx-new",
        "conv_id": "wechat_chat-new",
        "updated_at": "2026-02-01T00:00:00+00:00",
    }
    # When a third sender is merged in.
    assert await channel_config_dao.merge_context(poll, from_user_id="newcomer", entry=entry, limit=100) is True
    # Then every reader that opens the whole row succeeds and sees the three-key shape, and the new leaves are sealed.
    opened = await channel_config_dao.get_configured_for_agent(agent_id, channel_type=ChannelType.WECHAT)
    assert opened is not None
    assert get_wechat_context_entry(opened.extra_config, from_user_id="newcomer") == entry
    assert get_wechat_context_entry(opened.extra_config, from_user_id="friend-1") == context_entries(2)["friend-1"]
    stored = (await raw_row(db, agent_id))["extra"]
    assert isinstance(stored, dict)
    sealed = stored["recent_context_tokens"]["newcomer"]
    assert all(str(value).startswith("mcred:v1:") for value in sealed.values())


async def test_a_context_write_for_a_replaced_login_changes_nothing(db: DbConnection) -> None:
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1", context=context_entries(2))
    poll = await projection(agent_id)
    await replace_login(db, agent_id)
    before = await raw_row(db, agent_id)
    entry: JsonObject = {
        "context_token": "ctx-new",
        "conv_id": "wechat_chat-new",
        "updated_at": "2026-02-01T00:00:00+00:00",
    }
    edits: list[JsonObject] = []

    def edit(cache: JsonObject) -> JsonObject:
        edits.append(cache)
        return cache

    assert await channel_config_dao.merge_context(poll, from_user_id="newcomer", entry=entry, limit=100) is False
    assert await channel_config_dao.rewrite_context(poll, edit=edit) is False
    assert edits == []
    assert await raw_row(db, agent_id) == before


async def test_a_full_cache_takes_a_known_sender_in_place_and_refuses_a_new_one_to_the_rewrite(
    db: DbConnection,
) -> None:
    # Given a cache at its limit of four senders.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1", context=context_entries(4))
    poll = await projection(agent_id)
    entry: JsonObject = {
        "context_token": "ctx-new",
        "conv_id": "wechat_chat-new",
        "updated_at": "2026-02-01T00:00:00+00:00",
    }
    # When a known sender and a new sender are merged.
    known = await channel_config_dao.merge_context(poll, from_user_id="friend-2", entry=entry, limit=4)
    unknown = await channel_config_dao.merge_context(poll, from_user_id="newcomer", entry=entry, limit=4)
    # Then the known one replaced its entry and the new one was left for the locked rewrite.
    assert (known, unknown) == (True, False)
    opened = await channel_config_dao.get_configured_for_agent(agent_id, channel_type=ChannelType.WECHAT)
    assert opened is not None
    assert get_wechat_context_entry(opened.extra_config, from_user_id="friend-2") == entry
    assert get_wechat_context_entry(opened.extra_config, from_user_id="newcomer") is None


async def test_the_locked_rewrite_hands_the_opened_cache_to_the_edit_and_stores_its_result_sealed(
    db: DbConnection,
) -> None:
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1", context=context_entries(2))
    poll = await projection(agent_id)

    def edit(cache: JsonObject) -> JsonObject:
        assert cache == context_entries(2)
        return {
            "only": {"context_token": "ctx-only", "conv_id": "wechat_only", "updated_at": "2026-02-01T00:00:00+00:00"}
        }

    assert await channel_config_dao.rewrite_context(poll, edit=edit) is True
    opened = await channel_config_dao.get_configured_for_agent(agent_id, channel_type=ChannelType.WECHAT)
    assert opened is not None
    cache = opened.extra_config["recent_context_tokens"]
    assert isinstance(cache, dict)
    assert list(cache) == ["only"]
    assert opened.extra_config["bot_token"] == "old-token"


async def stored_rejections(db: DbConnection, agent_id: UUID) -> list[dict[str, object]]:
    return await db.fetchall(
        "SELECT r.login_generation, r.event_key, r.reason FROM wechat_message_rejections r "
        "JOIN channel_configs c ON c.id = r.config_id WHERE c.agent_id = %(agent)s "
        "ORDER BY r.login_generation, r.event_key",
        {"agent": agent_id},
    )


async def test_a_rejection_is_stored_once_per_message_and_keeps_only_its_identity_and_reason(db: DbConnection) -> None:
    # Given a login that polled a page with two malformed messages.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1", context=context_entries(2))
    poll = await projection(agent_id)
    before = await raw_row(db, agent_id)
    # When the first message is rejected twice and the second once.
    key, descriptor = WeChatRejectionReason.INVALID_KEY, WeChatRejectionReason.INVALID_DESCRIPTOR
    first = await channel_config_dao.reject_message(poll, event_key="bot-1:chat:m-1", reason=key)
    again = await channel_config_dao.reject_message(poll, event_key="bot-1:chat:m-1", reason=key)
    other = await channel_config_dao.reject_message(poll, event_key="bot-1:chat:m-2", reason=descriptor)
    # Then every call reports that the login owns the row, and there is one row per message.
    assert (first, again, other) == (True, True, True)
    assert await stored_rejections(db, agent_id) == [
        {"login_generation": "g1", "event_key": "bot-1:chat:m-1", "reason": "invalid_key"},
        {"login_generation": "g1", "event_key": "bot-1:chat:m-2", "reason": "invalid_descriptor"},
    ]
    # And a row holds the identity, the reason and the time, nothing of the message, and the channel row is untouched.
    columns = await db.fetchall(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'wechat_message_rejections'"
    )
    assert {column["column_name"] for column in columns} == {
        "config_id",
        "login_generation",
        "event_key",
        "reason",
        "rejected_at",
    }
    assert await raw_row(db, agent_id) == before


async def test_a_replaced_login_cannot_reject_and_its_rejections_never_suppress_the_new_login(db: DbConnection) -> None:
    # Given a message rejected under g1, and a relink that has since written g2.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1")
    stale = await projection(agent_id)
    reason = WeChatRejectionReason.INVALID_KEY
    assert await channel_config_dao.reject_message(stale, event_key="bot-1:chat:m-1", reason=reason) is True
    await replace_login(db, agent_id)
    # When the old login rejects another message, and the new login rejects the message the old one already did.
    refused = await channel_config_dao.reject_message(stale, event_key="bot-1:chat:m-2", reason=reason)
    stored = await channel_config_dao.reject_message(
        await projection(agent_id), event_key="bot-1:chat:m-1", reason=reason
    )
    # Then the old login stored nothing more, and the new login got a row of its own.
    assert (refused, stored) == (False, True)
    assert [(row["login_generation"], row["event_key"]) for row in await stored_rejections(db, agent_id)] == [
        ("g1", "bot-1:chat:m-1"),
        ("g2", "bot-1:chat:m-1"),
    ]


async def test_a_rejection_is_seen_by_the_login_that_stored_it_for_the_message_it_stored(db: DbConnection) -> None:
    # Given a message rejected under g1.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1")
    old = await projection(agent_id)
    reason = WeChatRejectionReason.INVALID_KEY
    assert await channel_config_dao.reject_message(old, event_key="bot-1:chat:m-1", reason=reason) is True
    # When the login asks about that message and about another one, and after a relink the new login asks about the first.
    same = await channel_config_dao.is_message_rejected(old, event_key="bot-1:chat:m-1")
    other = await channel_config_dao.is_message_rejected(old, event_key="bot-1:chat:m-2")
    await replace_login(db, agent_id)
    relinked = await channel_config_dao.is_message_rejected(await projection(agent_id), event_key="bot-1:chat:m-1")
    # Then only the message and the login of the stored row are a replay, and asking stored nothing.
    assert (same, other, relinked) == (True, False, False)
    assert len(await stored_rejections(db, agent_id)) == 1


async def test_a_deleted_channel_takes_its_rejections_along_and_refuses_new_ones(db: DbConnection) -> None:
    # Given a rejected message of a login that polls.
    agent_id = await new_agent(db)
    config = await seed_wechat_channel(agent_id, generation="g1")
    poll = await projection(agent_id)
    reason = WeChatRejectionReason.INVALID_DESCRIPTOR
    assert await channel_config_dao.reject_message(poll, event_key="bot-1:chat:m-1", reason=reason) is True
    # When its channel is deleted and the poll that read it rejects another message.
    await db.execute("DELETE FROM channel_configs WHERE id = %(id)s", {"id": config.id})
    refused = await channel_config_dao.reject_message(poll, event_key="bot-1:chat:m-2", reason=reason)
    # Then the delete removed the stored rejection and the late one was refused.
    assert refused is False
    assert await db.fetchval("SELECT count(*) FROM wechat_message_rejections") == 0


async def test_a_stored_reason_must_be_one_of_the_known_codes(db: DbConnection) -> None:
    agent_id = await new_agent(db)
    config = await seed_wechat_channel(agent_id, generation="g1")
    with pytest.raises(CheckViolationError):
        await db.execute(
            "INSERT INTO wechat_message_rejections (config_id, login_generation, event_key, reason) "
            "VALUES (%(id)s, 'g1', 'bot-1:chat:m-1', 'free text with a token')",
            {"id": config.id},
        )


async def test_reapplying_the_baseline_keeps_the_stored_rejections(db: DbConnection) -> None:
    # Given two rejections under the first login and one under a relinked one.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1")
    reason = WeChatRejectionReason.INVALID_KEY
    for key in ("bot-1:chat:m-1", "bot-1:chat:m-2"):
        assert await channel_config_dao.reject_message(await projection(agent_id), event_key=key, reason=reason)
    await replace_login(db, agent_id)
    assert await channel_config_dao.reject_message(
        await projection(agent_id), event_key="bot-1:chat:m-1", reason=reason
    )
    stored = await stored_rejections(db, agent_id)
    # When bootstrap runs again.
    await bootstrap_db._apply_sql_script(bootstrap_db.SCHEMA_BASELINE)
    # Then every rejection is still there, and the ownership rules still hold.
    assert await stored_rejections(db, agent_id) == stored
    assert len(stored) == 3
    assert await channel_config_dao.reject_message(
        await projection(agent_id), event_key="bot-1:chat:m-1", reason=reason
    )
    assert await stored_rejections(db, agent_id) == stored


async def test_every_rejection_reason_is_a_code_the_schema_accepts(db: DbConnection) -> None:
    # Given a login that polls.
    agent_id = await new_agent(db)
    _ = await seed_wechat_channel(agent_id, generation="g1")
    poll = await projection(agent_id)
    # When one message is rejected for each reason the code knows.
    for reason in WeChatRejectionReason:
        assert await channel_config_dao.reject_message(poll, event_key=f"bot-1:chat:{reason.name}", reason=reason)
    # Then the table took every one of them.
    stored = await stored_rejections(db, agent_id)
    assert {row["reason"] for row in stored} == {reason.value for reason in WeChatRejectionReason}
