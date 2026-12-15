"""Real PostgreSQL: the WeChat poll projection and the writes fenced on the login generation."""

from uuid import UUID, uuid4

import pytest

from app.core.domain.channels import ChannelType
from app.core.json_types import JsonObject
from app.dao.channel_config_dao import channel_config_dao
from app.db.connection import DbConnection
from app.records.wechat_poll import WeChatPollState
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
