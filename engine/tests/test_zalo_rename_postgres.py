"""Upgrade populated Zalo connector schemas without revoking their stored identity."""

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from anyio import fail_after
from pydantic import SecretStr

from app.config import get_settings
from app.core.domain.channels import ChannelType
from app.core.stored_credentials import CredentialContext, seal_credential
from app.dao.channel_config_dao import channel_config_dao
from app.db.connection import DbConnection
from app.db.errors import CheckViolationError, LockNotAvailableError, UniqueViolationError
from app.scripts import bootstrap_db
from app.services.channels.sender_links import consume_link_command
from app.services.channels.submissions import ChannelEvent
from test_bootstrap_postgres import _bounded_lock_waits, _peer, insert_agent, insert_tenant, member, schema_db

__all__ = ["schema_db"]


async def _restore_legacy_link_checks(db: DbConnection, *, bot: bool) -> None:
    providers = "'telegram', 'zalo', 'zalo-bot'" if bot else "'telegram', 'zalo'"
    numeric = "'^[0-9]{1,64}$'"
    pattern = f"CASE WHEN provider = 'zalo-bot' THEN '^[A-Za-z0-9._-]{{1,64}}$' ELSE {numeric} END" if bot else numeric
    for table in ("channel_sender_bindings", "channel_link_codes"):
        await db.execute(
            f"ALTER TABLE {table} DROP CONSTRAINT {table}_provider_identity_check, "
            f"ADD CHECK (provider IN ({providers})), ADD CHECK (provider_account_id ~ ({pattern}))"
        )
    await db.execute(f"ALTER TABLE channel_sender_bindings ADD CHECK (external_user_id ~ ({pattern}))")


async def _insert_config(db: DbConnection, agent: UUID, provider: str, account: str) -> UUID:
    config = uuid4()
    values = {
        name: seal_credential(
            "synthetic-value", CredentialContext("channel", str(agent), str(config), (name,), provider)
        )
        for name in ("app_secret", "verification_token")
    }
    await db.execute(
        "INSERT INTO channel_configs (id, agent_id, channel_type, app_id, app_secret, verification_token,"
        " is_configured, is_connected) VALUES (%(id)s,%(agent)s,%(provider)s,%(account)s,"
        " %(app_secret)s,%(verification_token)s,TRUE,TRUE)",
        {"id": config, "agent": agent, "provider": provider, "account": account, **values},
    )
    return config


async def test_zalo_rename_is_atomic_and_preserves_sealed_credentials_receipts_and_live_codes(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await bootstrap_db.main()
    await schema_db.execute("ALTER TYPE channel_type_enum RENAME VALUE 'zalo_personal' TO 'zalo'")
    await schema_db.execute("ALTER TYPE channel_type_enum RENAME VALUE 'zalo_bot' TO 'zalo-bot'")
    await _restore_legacy_link_checks(schema_db, bot=True)
    await schema_db.execute(
        "ALTER TABLE channel_sender_bindings ADD CONSTRAINT qa_reserved_account CHECK (provider_account_id <> 'reserved')"
    )
    company = await insert_tenant(schema_db)
    owner = await member(schema_db, company)
    sender = await member(schema_db, company)
    agent = await insert_agent(schema_db, company, owner)
    personal = await _insert_config(schema_db, agent, "zalo", "1234567")
    bot = await _insert_config(schema_db, agent, "zalo-bot", "bot.account")
    session = uuid4()
    route = f"zalo-bot:{bot.hex}:bot.account:person.id:chat.id"
    code = "ABCDEFGH12"
    digest = hmac.new(
        get_settings().JWT_SECRET_KEY.encode(),
        json.dumps(["channel-link-v1", str(bot), "zalo-bot", "bot.account", code]).encode(),
        hashlib.sha256,
    ).hexdigest()
    await schema_db.execute(
        "INSERT INTO channel_link_codes (code_hash,config_id,provider,provider_account_id,user_id,tenant_id,expires_at) "
        "VALUES (%(hash)s,%(config)s,'zalo-bot','bot.account',%(user)s,%(tenant)s,%(expires)s)",
        {
            "hash": digest,
            "config": bot,
            "user": sender,
            "tenant": company,
            "expires": datetime.now(UTC) + timedelta(minutes=10),
        },
    )
    await schema_db.execute(
        "INSERT INTO channel_sender_bindings (config_id,provider,provider_account_id,external_user_id,user_id,tenant_id) "
        "VALUES (%(config)s,'zalo','1234567','1234568',%(user)s,%(tenant)s)",
        {"config": personal, "user": sender, "tenant": company},
    )
    await schema_db.execute(
        "INSERT INTO chat_sessions (id,agent_id,user_id,title,source_channel,external_conv_id) "
        "VALUES (%(id)s,%(agent)s,%(user)s,'Existing conversation','zalo-bot',%(route)s)",
        {"id": session, "agent": agent, "user": sender, "route": route},
    )
    await schema_db.execute(
        "INSERT INTO channel_event_receipts (config_id,provider,event_key,agent_id,tenant_id,fingerprint,conversation_id) "
        "VALUES (%(config)s,'zalo-bot','original',%(agent)s,%(tenant)s,%(fingerprint)s,%(route)s)",
        {"config": bot, "agent": agent, "tenant": company, "fingerprint": "v1:" + "1" * 64, "route": route},
    )
    original_receipt = await schema_db.fetchone("SELECT * FROM channel_event_receipts")
    type_oid = await schema_db.fetchval("SELECT 'channel_type_enum'::regtype::oid")
    enum_for = "SELECT channel_type::text FROM channel_configs WHERE id=%(id)s"

    _bounded_lock_waits(monkeypatch, 200)
    async with _peer(schema_db) as foreign:
        await foreign.execute("LOCK TABLE chat_sessions IN SHARE MODE")
        with fail_after(10), pytest.raises(LockNotAvailableError):
            await bootstrap_db.main()
    assert await schema_db.fetchval(enum_for, {"id": bot}) == "zalo-bot"
    assert await schema_db.fetchval("SELECT provider FROM channel_sender_bindings") == "zalo"
    assert await schema_db.fetchval("SELECT provider FROM channel_link_codes") == "zalo-bot"

    await bootstrap_db.main()
    await bootstrap_db.main()
    assert await schema_db.fetchval("SELECT 'channel_type_enum'::regtype::oid") == type_oid
    assert await schema_db.fetchone("SELECT * FROM channel_event_receipts") == original_receipt
    assert await schema_db.fetchone("SELECT id, source_channel, external_conv_id FROM chat_sessions") == {
        "id": session,
        "source_channel": "zalo_bot",
        "external_conv_id": route,
    }
    assert await schema_db.fetchval("SELECT provider FROM channel_sender_bindings") == "zalo_personal"
    assert await schema_db.fetchval("SELECT provider FROM channel_link_codes") == "zalo_bot"

    await bootstrap_db.init_pool()
    for config_id, channel in ((personal, ChannelType.ZALO_PERSONAL), (bot, ChannelType.ZALO_BOT)):
        config = await channel_config_dao.get(config_id)
        assert config is not None
        assert config.channel_type is channel
        assert config.app_secret == config.verification_token == "synthetic-value"
    assert (
        await consume_link_command(
            ChannelEvent(
                bot,
                agent,
                "zalo_bot",
                "new-link",
                "person.id",
                route,
                f"/link {code}",
                provider_account_id="bot.account",
                provider_webhook_secret=SecretStr("synthetic-value"),
            ),
            code,
        )
        == "linked"
    )
    assert (
        await schema_db.fetchval("SELECT provider FROM channel_sender_bindings WHERE external_user_id='person.id'")
        == "zalo_bot"
    )
    with pytest.raises(CheckViolationError) as invalid_account:
        await schema_db.execute(
            "UPDATE channel_sender_bindings SET provider_account_id='reserved' WHERE provider='zalo_bot'"
        )
    assert invalid_account.value.constraint == "qa_reserved_account"


async def test_pre_bot_schema_can_opt_in_and_enforces_unique_bot_account_on_first_boot(schema_db: DbConnection) -> None:
    await schema_db.execute("CREATE TYPE channel_type_enum AS ENUM ('telegram', 'zalo')")
    await bootstrap_db.main()
    assert not await schema_db.fetchval("SELECT pg_input_is_valid('zalo_bot', 'channel_type_enum')")
    await _restore_legacy_link_checks(schema_db, bot=False)
    # Operator adds this in a committed statement before the normal one-transaction bootstrap.
    await schema_db.execute("ALTER TYPE channel_type_enum ADD VALUE 'zalo_bot'")
    await bootstrap_db.main()
    company = await insert_tenant(schema_db)
    owner = await member(schema_db, company)
    one = await insert_agent(schema_db, company, owner)
    two = await insert_agent(schema_db, company, owner)
    bot = await _insert_config(schema_db, one, "zalo_bot", "bot.account")
    with pytest.raises(UniqueViolationError) as duplicate_account:
        await _insert_config(schema_db, two, "zalo_bot", "bot.account")
    assert duplicate_account.value.constraint == "uq_channel_configs_zalo_bot_account"
    await schema_db.execute(
        "INSERT INTO channel_sender_bindings(config_id,provider,provider_account_id,external_user_id,user_id,tenant_id)"
        " VALUES(%(config)s,'zalo_bot','bot.account','person.id',%(user)s,%(tenant)s)",
        {"config": bot, "user": owner, "tenant": company},
    )
    with pytest.raises(CheckViolationError):
        await schema_db.execute("UPDATE channel_sender_bindings SET provider='zalo_personal'")
