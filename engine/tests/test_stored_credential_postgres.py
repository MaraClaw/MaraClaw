from pathlib import Path
from uuid import uuid4

import pytest

from app.core.domain.channels import ChannelType
from app.core.stored_credentials import StoredCredentialError
from app.dao.channel_config_dao import channel_config_dao as channels
from app.dao.llm_dao import llm_model_dao as models
from app.db.connection import DbConnection
from app.services.channels.config import get_channel_config_metadata
from app.services.channels.redact import channel_config_out
from app.services.enterprise_llm import company_provider_catalog
from app.services.llm.utils import get_model_api_key
from test_openclaw_update_postgres import agent, db, member, tenant

__all__ = ["db"]


@pytest.mark.parametrize(
    "reader", ["get", "get_many", "get_all", "list_enabled", "list_for_tenant", "get_subscription_for_tenant"]
)
async def test_model_row_substitution_fails_on_every_secret_read(db: DbConnection, reader: str) -> None:
    company = await tenant(db)
    original = await models.create(
        obj_in={
            "tenant_id": company,
            "provider": "openai",
            "model": "model-a",
            "label": "Original model",
            "api_key_encrypted": "provider-key",
        }
    )
    copied = await models.create(
        obj_in={
            "tenant_id": company,
            "provider": "openai",
            "model": "model-b",
            "label": "Copied model",
            "api_key_encrypted": "other-key",
        }
    )
    assert get_model_api_key(original) == "provider-key"
    await db.execute(
        "UPDATE llm_models SET api_key_encrypted = %(secret)s WHERE id = %(id)s",
        {"secret": original.api_key_encrypted, "id": copied.id},
    )

    async def read() -> None:
        match reader:
            case "get":
                await models.get(copied.id)
            case "get_many":
                await models.get_many([copied.id])
            case "get_all":
                await models.get_all()
            case "list_enabled":
                await models.list_enabled(tenant_id=company)
            case "list_for_tenant":
                await models.list_for_tenant(company)
            case "get_subscription_for_tenant":
                await models.get_subscription_for_tenant(company, auth_kind="api_key")
            case _:
                raise AssertionError(reader)

    with pytest.raises(StoredCredentialError):
        await read()
    metadata = await models.get_metadata(copied.id)
    assert metadata is not None
    assert metadata.api_key_encrypted == ""
    replaced = await models.update(db_obj=metadata, obj_in={"api_key_encrypted": "replacement-key"})
    assert get_model_api_key(replaced) == "replacement-key"
    assert await models.delete(record_id=copied.id) is not None


async def test_the_readable_enabled_list_skips_a_row_whose_key_does_not_open_and_keeps_the_others(
    db: DbConnection,
) -> None:
    company = await tenant(db)
    base = {"tenant_id": company, "provider": "openai", "enabled": True}
    original = await models.create(
        obj_in={**base, "model": "model-a", "label": "Original", "api_key_encrypted": "key-a"}
    )
    copied = await models.create(obj_in={**base, "model": "model-b", "label": "Copied", "api_key_encrypted": "key-b"})
    intact = await models.create(obj_in={**base, "model": "model-c", "label": "Intact", "api_key_encrypted": "key-c"})
    await db.execute(
        "UPDATE llm_models SET api_key_encrypted = %(secret)s WHERE id = %(id)s",
        {"secret": original.api_key_encrypted, "id": copied.id},
    )

    with pytest.raises(StoredCredentialError):
        await models.list_enabled(tenant_id=company)

    assert [row.id for row in await models.list_enabled_readable(tenant_id=company)] == sorted([original.id, intact.id])

    # A row that is turned off is in the other list only, which a transfer reads for the keys it has to look for.
    await db.execute("UPDATE llm_models SET enabled = FALSE WHERE id = %(id)s", {"id": intact.id})
    assert [row.id for row in await models.list_enabled_readable(tenant_id=company)] == [original.id]
    readable = await models.list_readable(tenant_id=company)
    assert {row.id: get_model_api_key(row) for row in readable} == {original.id: "key-a", intact.id: "key-c"}
    assert await models.list_readable(tenant_id=uuid4()) == []


async def test_the_company_catalog_lists_only_the_enabled_keyed_rows_of_that_company(db: DbConnection) -> None:
    company, other = await tenant(db), await tenant(db)
    listed = await models.create(
        obj_in={
            "tenant_id": company,
            "provider": "openai",
            "model": "listed",
            "label": "Listed",
            "api_key_encrypted": "k",
        }
    )
    for tenant_id, enabled in ((company, False), (other, True), (None, True)):
        _ = await models.create(
            obj_in={
                "tenant_id": tenant_id,
                "provider": "openai",
                "model": "unlisted",
                "label": "Unlisted",
                "api_key_encrypted": "k",
                "enabled": enabled,
            }
        )

    assert [row.id for row in await company_provider_catalog(company)] == [listed.id]
    assert await company_provider_catalog(None) == ()


@pytest.mark.parametrize(
    "reader",
    [
        "get",
        "get_many",
        "get_all",
        "get_for_agent",
        "get_first_for_agent",
        "list_configured",
        "get_for_tenant_channel",
        "get_configured_for_agent",
        "get_for_admission",
        "load_stream_rows",
    ],
)
async def test_channel_field_substitution_fails_on_every_secret_read(db: DbConnection, reader: str) -> None:
    company = await tenant(db)
    owner = await member(db, company)
    agent_id = await agent(db, company, owner)
    config = await channels.create(
        obj_in={
            "agent_id": agent_id,
            "channel_type": ChannelType.WECOM,
            "app_id": "public-id",
            "app_secret": "provider-secret",
            "verification_token": "callback-token",
            "is_configured": True,
            "extra_config": {"bot_secret": "bot-secret", "nested": {"private_key": "key-material"}},
        }
    )
    assert config.app_secret == "provider-secret"
    assert config.extra_config["bot_secret"] == "bot-secret"
    await db.execute("UPDATE channel_configs SET verification_token = app_secret WHERE id = %(id)s", {"id": config.id})

    async def read() -> None:
        match reader:
            case "get":
                await channels.get(config.id)
            case "get_many":
                await channels.get_many([config.id])
            case "get_all":
                await channels.get_all()
            case "get_for_agent":
                await channels.get_for_agent(agent_id=agent_id, channel_type=ChannelType.WECOM)
            case "get_first_for_agent":
                await channels.get_first_for_agent(agent_id)
            case "list_configured":
                await channels.list_configured(ChannelType.WECOM)
            case "get_for_tenant_channel":
                await channels.get_for_tenant_channel(tenant_id=company, channel_type=ChannelType.WECOM)
            case "get_configured_for_agent":
                await channels.get_configured_for_agent(agent_id, channel_type=ChannelType.WECOM)
            case "get_for_admission":
                await channels.get_for_admission(config.id)
            case "load_stream_rows":
                await channels.load_stream_rows([config.id], ChannelType.WECOM, lambda _authority: True)
            case _:
                raise AssertionError(reader)

    with pytest.raises(StoredCredentialError):
        await read()
    metadata = await get_channel_config_metadata(agent_id, ChannelType.WECOM)
    assert metadata is not None
    public = channel_config_out(metadata).model_dump_json()
    assert "mcred:" not in public
    assert "provider-secret" not in public
    assert "bot-secret" not in public
    edited = await channels.update(db_obj=metadata, obj_in={"is_connected": False})
    assert edited.id == config.id
    with pytest.raises(StoredCredentialError):
        await channels.get(config.id)
    replaced = await channels.update(db_obj=metadata, obj_in={"verification_token": "replacement-token"})
    assert replaced.app_secret == "provider-secret"
    assert replaced.verification_token == "replacement-token"
    assert await channels.delete(record_id=config.id) is not None


async def test_the_stream_projection_reads_a_substituted_row_without_opening_it(db: DbConnection) -> None:
    company = await tenant(db)
    owner = await member(db, company)
    agent_id = await agent(db, company, owner)
    config = await channels.create(
        obj_in={
            "agent_id": agent_id,
            "channel_type": ChannelType.WECOM,
            "app_secret": "provider-secret",
            "verification_token": "callback-token",
            "is_configured": True,
            "extra_config": {"connection_mode": "stream", "bot_id": "bot", "bot_secret": "bot-secret"},
        }
    )
    await db.execute("UPDATE channel_configs SET verification_token = app_secret WHERE id = %(id)s", {"id": config.id})

    projected = await channels.list_configured_authority(ChannelType.WECOM)

    assert [row.id for row in projected] == [config.id]
    assert projected[0].extra["bot_id"] == "bot"
    with pytest.raises(StoredCredentialError):
        await channels.load_stream_rows([config.id], ChannelType.WECOM, lambda _authority: True)


async def test_existing_channel_columns_can_store_full_length_authenticated_replacements(db: DbConnection) -> None:
    await db.execute(
        "ALTER TABLE channel_configs ALTER COLUMN app_secret TYPE VARCHAR(512), "
        "ALTER COLUMN encrypt_key TYPE VARCHAR(255), ALTER COLUMN verification_token TYPE VARCHAR(255)"
    )
    await db.execute((Path(__file__).parents[1] / "scripts" / "widen_channel_credential_columns.sql").read_text())
    company = await tenant(db)
    owner = await member(db, company)
    agent_id = await agent(db, company, owner)
    config = await channels.create(
        obj_in={
            "agent_id": agent_id,
            "channel_type": ChannelType.WECOM,
            "app_secret": "s" * 512,
            "encrypt_key": "e" * 255,
            "verification_token": "t" * 255,
        }
    )
    assert config.app_secret == "s" * 512
    assert config.encrypt_key == "e" * 255
    assert config.verification_token == "t" * 255
    replaced = await channels.update(db_obj=config, obj_in={"encrypt_key": "replacement" * 100})
    assert replaced.encrypt_key == "replacement" * 100
