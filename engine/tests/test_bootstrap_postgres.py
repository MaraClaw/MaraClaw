import os
import re
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Generator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import pytest
from anyio import create_task_group, fail_after
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from psycopg import AsyncConnection, sql
from psycopg.conninfo import make_conninfo
from psycopg.errors import QueryCanceled
from psycopg.rows import DictRow, dict_row

from advisory_lock_fixtures import held_advisory_lock, wait_for_advisory_waiters
from app.config import get_settings
from app.core.domain.avatars import AgentAvatar, BuiltinAvatar, UserAvatar
from app.core.domain.channels import ChannelType
from app.core.domain.gateway import GatewayMessageStatus
from app.core.domain.users import UserRole
from app.core.json_types import int_from_row
from app.core.row_memo import clear_row_memo
from app.core.security import check_generations, create_access_token, load_user_from_access_token
from app.dao.agent_dao import agent_dao
from app.dao.avatar_dao import builtin_avatar_url
from app.dao.channel_config_dao import channel_config_dao
from app.dao.gateway_message_dao import gateway_message_dao
from app.dao.identity_dao import identity_dao
from app.dao.org_member_dao import org_member_dao
from app.dao.skill_dao import skill_dao, skill_file_dao
from app.dao.trigger_dao import trigger_execution_dao
from app.dao.user_dao import user_dao
from app.dao.workspace_dao import workspace_file_revision_dao
from app.db.connection import DbConnection, Params, Row
from app.db.errors import (
    CheckViolationError,
    DbError,
    ForeignKeyViolationError,
    LockNotAvailableError,
    UniqueViolationError,
)
from app.db.pool import EnginePool, close_pool, durable_pool, get_pool, init_pool
from app.db.session import connection_ctx
from app.main import app
from app.records.channel_media import StoredFile
from app.records.outbound_plan import OutboundChunk, OutboundFileChunk, OutboundPlan, OutboundProvider, OutboundTarget
from app.scripts import bootstrap_db
from app.services import workspace_collaboration
from organization_admission_fixtures import insert_admission_row
from test_openclaw_update_postgres import agent as insert_agent, member, tenant as insert_tenant


@pytest.fixture
async def schema_db(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DbConnection]:
    conninfo = os.environ.get("BOOTSTRAP_TEST_DATABASE_URL", "")
    if not conninfo:
        pytest.skip("BOOTSTRAP_TEST_DATABASE_URL is required for isolated PostgreSQL QA")
    schema = f"bootstrap_qa_{uuid4().hex}"
    async with await AsyncConnection[DictRow].connect(conninfo, autocommit=True, row_factory=dict_row) as raw:
        db = DbConnection(raw)
        await db.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await db.execute(f'SET search_path TO "{schema}"')
            isolated = make_conninfo(conninfo, options=f"-csearch_path={schema}")

            async def open_isolated_pool() -> EnginePool:
                return await init_pool(conninfo=isolated, min_size=1, max_size=1)

            monkeypatch.setattr(bootstrap_db, "init_pool", open_isolated_pool)
            yield db
        finally:
            await close_pool()
            await db.execute(f'DROP SCHEMA "{schema}" CASCADE')


async def test_repeat_bootstrap_keeps_unresolved_chat_upload(schema_db: DbConnection) -> None:
    await bootstrap_db.main()
    await bootstrap_db.init_pool()
    user_id = uuid4()
    await schema_db.execute("INSERT INTO users (id, display_name) VALUES (%(id)s, 'Owner')", {"id": user_id})
    owner = await agent_dao.create(obj_in={"name": "Assistant", "creator_id": user_id})
    await schema_db.execute(
        """INSERT INTO chat_uploads(user_id, agent_id, upload_id, filename, sha256, candidate)
           VALUES (%(user)s, %(agent)s, gen_random_uuid(), 'scan.pdf', repeat('b', 64), 'scan_1.pdf')""",
        {"user": user_id, "agent": owner.id},
    )
    await close_pool()
    await bootstrap_db.main()
    assert await schema_db.fetchval("SELECT candidate FROM chat_uploads") == "scan_1.pdf"
    await schema_db.execute("DELETE FROM agents WHERE id = %(agent)s", {"agent": owner.id})
    assert await schema_db.fetchval("SELECT count(*) FROM chat_uploads") == 0


async def test_agent_workspace_id_is_generated_on_create_and_loaded_unchanged(schema_db: DbConnection) -> None:
    await bootstrap_db.main()
    await bootstrap_db.init_pool()
    creator = uuid4()
    await schema_db.execute("INSERT INTO users (id, display_name) VALUES (%(id)s, 'Owner')", {"id": creator})

    agents = [await agent_dao.create(obj_in={"name": name, "creator_id": creator}) for name in ("One", "Two")]

    assert agents[0].primary_workspace_id != agents[1].primary_workspace_id
    for agent in agents:
        workspace_id = agent.primary_workspace_id
        assert workspace_id is not None
        assert re.fullmatch(r"[a-f0-9]{20}", workspace_id)
        reloaded = await agent_dao.get(agent.id)
        assert reloaded is not None
        assert reloaded.primary_workspace_id == workspace_id


async def test_legacy_agents_receive_workspace_ids_without_changing_existing_data(schema_db: DbConnection) -> None:
    await bootstrap_db.main()
    await schema_db.execute("ALTER TABLE agents DROP COLUMN IF EXISTS primary_workspace_id")
    creator = uuid4()
    await schema_db.execute("INSERT INTO users (id, display_name) VALUES (%(id)s, 'Owner')", {"id": creator})
    for name in ("One", "Two"):
        await schema_db.execute(
            "INSERT INTO agents (id, name, role_description, creator_id, max_triggers, min_poll_interval_min, "
            "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes, container_id) "
            "VALUES (%(id)s, %(name)s, 'Legacy', %(creator)s, 20, 5, 5, 'company', 'use', 240, %(container)s)",
            {"id": uuid4(), "name": name, "creator": creator, "container": f"guest-{name}"},
        )
    state_query = "SELECT id, name, creator_id, container_id, updated_at FROM agents ORDER BY id"
    old_rows = await schema_db.fetchall(state_query)

    await bootstrap_db.main()

    assert await schema_db.fetchall(state_query) == old_rows
    ids = await schema_db.fetchall("SELECT id, primary_workspace_id FROM agents ORDER BY id")
    workspace_ids = {str(row["primary_workspace_id"]) for row in ids}
    assert len(workspace_ids) == 2
    assert all(re.fullmatch(r"[a-f0-9]{20}", value) for value in workspace_ids)
    with pytest.raises(UniqueViolationError):
        await schema_db.execute(
            "UPDATE agents SET primary_workspace_id = %(workspace)s WHERE id = %(id)s",
            {"workspace": ids[0]["primary_workspace_id"], "id": ids[1]["id"]},
        )
    await bootstrap_db.main()
    assert await schema_db.fetchall("SELECT id, primary_workspace_id FROM agents ORDER BY id") == ids


async def test_existing_channel_enum_accepts_new_integrations_without_replacing_legacy_rows(
    schema_db: DbConnection,
) -> None:
    await schema_db.execute(
        "CREATE TYPE channel_type_enum AS ENUM "
        "('feishu', 'wecom', 'wechat', 'whatsapp', 'dingtalk', 'slack', 'discord', "
        "'atlassian', 'microsoft_teams', 'retired_connector')"
    )
    await schema_db.execute("CREATE TABLE legacy_channel_probe (channel channel_type_enum PRIMARY KEY, body TEXT)")
    await schema_db.execute("INSERT INTO legacy_channel_probe VALUES ('whatsapp', 'preserved')")
    await schema_db.execute("INSERT INTO legacy_channel_probe VALUES ('retired_connector', 'retired')")
    original_type = await schema_db.fetchone("SELECT 'channel_type_enum'::regtype::oid AS oid")
    with pytest.raises(DbError):
        await schema_db.fetchone("SELECT %(channel)s::channel_type_enum", {"channel": "telegram"})

    await bootstrap_db.main()
    for channel in ("telegram", "zalo_personal"):
        row = await schema_db.fetchone("SELECT %(channel)s::channel_type_enum::text AS channel", {"channel": channel})
        assert row == {"channel": channel}
    company = await insert_tenant(schema_db)
    owner = await member(schema_db, company)
    agent_id = await insert_agent(schema_db, company, owner)
    await bootstrap_db.main()

    assert await schema_db.fetchone("SELECT 'channel_type_enum'::regtype::oid AS oid") == original_type
    assert await schema_db.fetchall("SELECT channel::text AS channel, body FROM legacy_channel_probe ORDER BY 1") == [
        {"channel": "retired_connector", "body": "retired"},
        {"channel": "whatsapp", "body": "preserved"},
    ]

    await bootstrap_db.init_pool()
    retired_id = uuid4()
    await schema_db.execute(
        "INSERT INTO channel_configs (id, agent_id, channel_type, app_secret, is_configured, is_connected) "
        "VALUES (%(id)s, %(agent)s, 'retired_connector', 'unreadable legacy secret', true, false)",
        {"id": retired_id, "agent": agent_id},
    )
    assert await channel_config_dao.get(retired_id) is None
    assert await channel_config_dao.get_for_admission(retired_id) is None
    assert await channel_config_dao.get_first_for_agent(agent_id) is None
    retained = await channel_config_dao.create(
        obj_in={
            "agent_id": agent_id,
            "channel_type": ChannelType.SLACK,
            "app_secret": "retained",
            "is_configured": True,
            "is_connected": False,
        }
    )
    assert await channel_config_dao.get(retained.id) == retained
    assert await channel_config_dao.get_for_admission(retained.id) == retained
    assert await channel_config_dao.get_first_for_agent(agent_id) == retained
    await agent_dao.delete_with_related(agent_id)
    assert await agent_dao.get(agent_id) is None


async def test_fresh_init_and_rerun_preserve_current_schema(schema_db: DbConnection) -> None:
    # Given an empty, uniquely owned schema.
    # When the real bootstrap initializes it and reruns.
    await bootstrap_db.main()
    await bootstrap_db.main()
    # Then current patch-origin defaults, columns, indexes, constraints and seed survive.
    assert {
        row["value"]
        for row in await schema_db.fetchall("SELECT unnest(enum_range(NULL::channel_type_enum))::text value")
    } == {kind.value for kind in ChannelType}
    columns = await schema_db.fetchall(
        "SELECT table_name, column_name, column_default, is_generated, is_nullable, data_type "
        "FROM information_schema.columns "
        "WHERE table_schema = current_schema()"
    )
    defaults = {(row["table_name"], row["column_name"]): row["column_default"] for row in columns}
    expected = {
        ("agents", "agent_type"): "'openclaw'::character varying",
        ("agents", "max_llm_calls_per_day"): "1000",
        ("agent_storage_usage", "change_stamp"): "0",
        ("tools", "source"): "'builtin'::character varying",
        ("agent_tools", "source"): "'system'::character varying",
        ("chat_sessions", "source_channel"): "'web'::character varying",
        ("identities", "must_change_password"): "false",
        ("users", "is_genesis"): "false",
        ("users", "quota_message_limit"): "50",
        ("users", "quota_message_period"): "'permanent'::character varying",
        ("users", "quota_messages_used"): "0",
        ("users", "quota_max_agents"): "2",
        ("users", "quota_agent_ttl_hours"): "0",
        ("llm_models", "auth_kind"): "'api_key'::character varying",
        ("agent_schedules", "timezone"): "'UTC'::text",
        ("tenants", "is_system"): "false",
        ("tenants", "is_default_end_user_org"): "false",
        ("local_departments", "description"): "''::text",
        ("workspace_file_revisions", "content_omitted"): "false",
        ("gateway_messages", "dispatch_attempts"): "0",
    }
    assert {key: defaults[key] for key in expected} == expected
    description = next(
        row for row in columns if (row["table_name"], row["column_name"]) == ("local_departments", "description")
    )
    assert (description["data_type"], description["is_nullable"]) == ("text", "NO")
    omitted = next(
        row
        for row in columns
        if (row["table_name"], row["column_name"]) == ("workspace_file_revisions", "content_omitted")
    )
    assert (omitted["data_type"], omitted["is_nullable"]) == ("boolean", "NO")
    required = {
        ("users", "quota_period_start"),
        ("tools", "tenant_id"),
        ("agent_tools", "installed_by_agent_id"),
        ("agents", "expires_at"),
        ("agents", "is_expired"),
        ("agents", "llm_calls_today"),
        ("agents", "llm_calls_reset_at"),
        ("agents", "last_daily_reset"),
        ("agents", "last_monthly_reset"),
        ("agents", "tokens_used_total"),
        ("agents", "api_key_hash"),
        ("agents", "openclaw_last_seen"),
        ("tenants", "sso_enabled"),
        ("tenants", "sso_domain"),
        ("tenants", "default_fallback_model_id"),
        ("llm_models", "reasoning_effort"),
        ("llm_models", "refresh_token_encrypted"),
        ("llm_models", "token_expires_at"),
        ("llm_models", "oauth_account_id"),
        ("gateway_messages", "selected_slot"),
        ("gateway_messages", "guest_model_ref"),
        ("gateway_messages", "routing_reason"),
        ("gateway_messages", "next_attempt_at"),
        ("local_departments", "name"),
        ("local_department_memberships", "department_id"),
        ("admin_audit_logs", "changes"),
        ("tenant_email_domains", "domain"),
        ("tavily_api_keys", "key_ciphertext"),
        ("web_search_events", "export_state"),
        ("web_search_export_payloads", "raw_query"),
    }
    assert required <= defaults.keys()
    member_columns = {row["column_name"] for row in columns if row["table_name"] == "org_members"}
    assert member_columns == {
        "id",
        "open_id",
        "unionid",
        "external_id",
        "provider_id",
        "name",
        "name_translit_full",
        "name_translit_initial",
        "email",
        "avatar_url",
        "title",
        "phone",
        "status",
        "tenant_id",
        "user_id",
    }
    assert (
        await schema_db.fetchall(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema() AND tablename = 'org_departments'"
        )
        == []
    )
    assert (
        next(
            row["is_generated"] for row in columns if (row["table_name"], row["column_name"]) == ("tenants", "name_tsv")
        )
        == "ALWAYS"
    )
    indexes = await schema_db.fetchall("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")
    assert {
        "ux_users_identity_single_tenant",
        "ux_users_genesis_platform_admin",
        "ux_users_genesis_org_admin",
        "ix_tenants_sso_domain",
        "ix_tenants_name_tsv",
        "ux_tenants_default_end_user_org",
        "ux_tenant_email_domains_domain",
        "ux_tenant_email_domains_default",
        "ux_llm_models_tenant_grok_subscription",
        "ux_llm_models_tenant_chatgpt_subscription",
        "ux_local_departments_tenant_name",
        "ux_agent_permissions_department",
        "ix_local_department_memberships_department",
        "ix_web_search_events_export_pending",
        "ix_web_search_events_occurred_tenant",
        "ix_web_search_events_tenant_occurred",
        "ix_web_search_events_hash_occurred",
        "ix_tavily_api_keys_position",
        "ux_tavily_api_keys_label",
        "ix_published_pages_agent_created",
    } <= {row["indexname"] for row in indexes}
    constraints = await schema_db.fetchall(
        "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
        "WHERE connamespace = current_schema()::regnamespace"
    )
    assert {
        "ck_department_permission_use",
        "ck_tavily_key_ring_state_singleton",
        "llm_models_tenant_id_fkey",
        "tenants_default_fallback_model_id_fkey",
        "local_department_memberships_user_id_tenant_id_fkey",
        "local_department_memberships_department_id_tenant_id_fkey",
    } <= {row["conname"] for row in constraints}
    definitions = {row["conname"]: row["definition"] for row in constraints}
    assert definitions["org_members_tenant_id_fkey"] == "FOREIGN KEY (tenant_id) REFERENCES tenants(id)"
    assert definitions["agent_relationships_member_id_fkey"] == "FOREIGN KEY (member_id) REFERENCES org_members(id)"
    assert (
        definitions["agent_relationships_agent_id_fkey"]
        == "FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE"
    )
    for audit_column in ("created_by_user_id", "updated_by_user_id"):
        expected_fk = f"FOREIGN KEY ({audit_column}) REFERENCES users(id)"
        assert definitions[f"agent_relationships_{audit_column}_fkey"] == expected_fk
    membership_key = await schema_db.fetchall(
        "SELECT pg_get_constraintdef(oid) AS definition FROM pg_constraint "
        "WHERE connamespace = current_schema()::regnamespace "
        "AND conrelid = 'local_department_memberships'::regclass AND contype = 'p'"
    )
    assert membership_key == [{"definition": "PRIMARY KEY (user_id, department_id)"}]
    assert await schema_db.fetchall("SELECT id FROM tavily_key_ring_state") == [{"id": 1}]
    enums = await schema_db.fetchall(
        "SELECT t.typname FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid "
        "WHERE t.typnamespace = current_schema()::regnamespace AND e.enumlabel = 'google_chat'"
    )
    assert {row["typname"] for row in enums} == {"im_provider_enum", "channel_type_enum"}
    with pytest.raises(RuntimeError):
        _ = get_pool()


async def test_rerun_keeps_old_events_out_of_recovery_and_preserves_kf_position(schema_db: DbConnection) -> None:
    await bootstrap_db.main()
    tenant = await insert_tenant(schema_db)
    user = await member(schema_db, tenant)
    agent = await insert_agent(schema_db, tenant, user)
    await schema_db.execute(
        "INSERT INTO invitation_codes (id, tenant_id, code, max_uses, used_count, invited_email) "
        "VALUES (gen_random_uuid(), %(tenant)s, 'legacy', 1, 0, 'old@example.org')",
        {"tenant": tenant},
    )
    await schema_db.execute(
        "INSERT INTO chat_messages (id, agent_id, user_id, role, content, conversation_id, client_submission_id, "
        "submission_fingerprint) VALUES (gen_random_uuid(), %(agent)s, %(user)s, 'user', '/goal pause', "
        "gen_random_uuid()::text, gen_random_uuid(), 'v1:' || repeat('1', 64))",
        {"agent": agent, "user": user},
    )
    await schema_db.execute(
        "INSERT INTO channel_configs (id, agent_id, channel_type, is_configured, is_connected) "
        "VALUES (gen_random_uuid(), %(agent)s, 'wecom', true, false), "
        "(gen_random_uuid(), %(agent)s, 'discord', true, false)",
        {"agent": agent},
    )
    await schema_db.execute(
        "INSERT INTO channel_event_receipts (config_id, provider, event_key, agent_id, fingerprint) "
        "SELECT id, 'discord', 'old', agent_id, 'v1:' || repeat('2', 64) FROM channel_configs "
        "WHERE channel_type = 'discord'"
    )
    await schema_db.execute(
        "INSERT INTO wecom_kf_cursors (channel_config_id, corp_id, open_kfid, cursor) "
        "SELECT id, 'corp', 'kf', 'checkpoint' FROM channel_configs WHERE channel_type = 'wecom'"
    )
    await bootstrap_db.main()
    assert await schema_db.fetchval("SELECT cursor FROM wecom_kf_cursors") == "checkpoint"
    assert await schema_db.fetchval("SELECT count(*) FROM invitation_email_deliveries") == 0
    assert await schema_db.fetchval("SELECT count(*) FROM discord_interaction_intakes") == 0
    assert await schema_db.fetchval("SELECT count(*) FROM dingtalk_media_intakes") == 0
    assert await schema_db.fetchval("SELECT count(*) FROM wecom_kf_backlog") == 0
    assert await schema_db.fetchval("SELECT count(*) FROM chat_goal_operations") == 0


@pytest.mark.parametrize(
    "update",
    [
        "UPDATE dingtalk_media_intakes SET phase = 'accepted'",
        "UPDATE dingtalk_media_intakes SET claim_token = gen_random_uuid()",
        "UPDATE dingtalk_media_intakes SET event = NULL",
    ],
)
async def test_rerun_preserves_an_open_dingtalk_intake_and_keeps_its_constraints(
    schema_db: DbConnection, update: str
) -> None:
    # Given a captured DingTalk media message with one confirmed file, in a bootstrapped schema.
    await bootstrap_db.main()
    tenant = await insert_tenant(schema_db)
    agent = await insert_agent(schema_db, tenant, await member(schema_db, tenant))
    await schema_db.execute(
        "INSERT INTO channel_configs (id, agent_id, channel_type, is_configured, is_connected) "
        "VALUES (gen_random_uuid(), %(agent)s, 'dingtalk', true, false)",
        {"agent": agent},
    )
    await schema_db.execute(
        "INSERT INTO dingtalk_media_intakes (id, config_id, agent_id, event_key, fingerprint, account_id, event, media, "
        "attempts, expires_at) SELECT gen_random_uuid(), id, agent_id, 'key', 'v1:fingerprint', 'app', '{}'::jsonb, "
        "jsonb_build_array(jsonb_build_object('outcome', 'missing', 'ordinal', 0, 'read', 0)), 1, "
        "now() + interval '1 day' FROM channel_configs WHERE channel_type = 'dingtalk'"
    )
    # When bootstrap reruns.
    await bootstrap_db.main()
    # Then the open work is untouched, and the table still refuses a row that breaks its phase or lease rules.
    assert await schema_db.fetchall(
        "SELECT phase, attempts, jsonb_array_length(media) AS confirmed FROM dingtalk_media_intakes"
    ) == [{"phase": "pending", "attempts": 1, "confirmed": 1}]
    with pytest.raises(CheckViolationError):
        await schema_db.execute(update)


async def test_dirty_duplicate_memberships_are_rejected(schema_db: DbConnection) -> None:
    # Given task-owned legacy duplicate memberships with the required index absent.
    await bootstrap_db.main()
    await schema_db.execute("DROP INDEX ux_users_identity_single_tenant")
    await schema_db.execute("INSERT INTO identities (id) VALUES ('00000000-0000-0000-0000-000000000001')")
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES ('00000000-0000-0000-0000-000000000002', 'QA', 'qa', 'ultra')"
    )
    await schema_db.execute(
        "INSERT INTO users (id, identity_id, tenant_id, display_name) "
        "SELECT gen_random_uuid(), '00000000-0000-0000-0000-000000000001'::uuid, "
        "'00000000-0000-0000-0000-000000000002'::uuid, 'QA' FROM generate_series(1, 2)"
    )
    # When bootstrap reruns, Then it fails instead of silently accepting dirty data.
    with pytest.raises(UniqueViolationError):
        await bootstrap_db.main()


async def test_singleton_constraint_rejects_second_row(schema_db: DbConnection) -> None:
    # Given the initialized task-owned schema.
    await bootstrap_db.main()
    # When a second singleton id is inserted, Then the database rejects it.
    with pytest.raises(CheckViolationError):
        await schema_db.execute("INSERT INTO tavily_key_ring_state (id) VALUES (2)")


@pytest.mark.parametrize("candidate", ["distinct", "duplicate", "other_tenant"])
async def test_department_membership_pair_constraints(schema_db: DbConnection, candidate: str) -> None:
    # Given one existing membership in a fresh, task-owned schema.
    await bootstrap_db.main()
    tenant_id, other_tenant_id, user_id = uuid4(), uuid4(), uuid4()
    first_id, second_id, foreign_id = uuid4(), uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(first)s, 'First', 'first', 'ultra'), (%(second)s, 'Second', 'second', 'ultra')",
        {"first": tenant_id, "second": other_tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(user)s, %(tenant)s, 'QA member')",
        {"user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO local_departments (id, tenant_id, name) VALUES "
        "(%(first)s, %(tenant)s, 'Engineering'), (%(second)s, %(tenant)s, 'Operations'), "
        "(%(foreign)s, %(other_tenant)s, 'Other company')",
        {
            "first": first_id,
            "second": second_id,
            "foreign": foreign_id,
            "tenant": tenant_id,
            "other_tenant": other_tenant_id,
        },
    )
    statement = (
        "INSERT INTO local_department_memberships (user_id, tenant_id, department_id) "
        "VALUES (%(user)s, %(tenant)s, %(department)s)"
    )
    await schema_db.execute(statement, {"user": user_id, "tenant": tenant_id, "department": first_id})
    # When another membership is submitted, Then only a distinct same-tenant pair is accepted.
    match candidate:
        case "distinct":
            await schema_db.execute(statement, {"user": user_id, "tenant": tenant_id, "department": second_id})
            rows = await schema_db.fetchall(
                "SELECT department_id FROM local_department_memberships WHERE user_id = %(user)s",
                {"user": user_id},
            )
            assert {row["department_id"] for row in rows} == {first_id, second_id}
        case "duplicate":
            with pytest.raises(UniqueViolationError):
                await schema_db.execute(statement, {"user": user_id, "tenant": tenant_id, "department": first_id})
        case "other_tenant":
            with pytest.raises(ForeignKeyViolationError):
                await schema_db.execute(statement, {"user": user_id, "tenant": tenant_id, "department": foreign_id})
        case _:
            pytest.fail(f"Unknown membership scenario: {candidate}")


async def test_legacy_tasks_without_lease_columns_are_upgraded_in_place(schema_db: DbConnection) -> None:
    # Given a pre-lease tasks table holding rows, without the lease columns, constraint or index.
    await bootstrap_db.main()
    tenant_id, user_id, agent_id, task_id = uuid4(), uuid4(), uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Legacy', 'legacy', 'ultra')",
        {"tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(user)s, %(tenant)s, 'Legacy')",
        {"user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(agent)s, 'Legacy', 'Legacy', %(user)s, %(tenant)s, 1, 1, 1, 'company', 'use', 1)",
        {"agent": agent_id, "user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO tasks (id, agent_id, title, type, status, priority, assignee, created_by) "
        "VALUES (%(task)s, %(agent)s, 'Keep me', 'todo', 'doing', 'high', 'self', %(user)s)",
        {"task": task_id, "agent": agent_id, "user": user_id},
    )
    await schema_db.execute("DROP INDEX ix_tasks_lease_expires_at")
    await schema_db.execute(
        "ALTER TABLE tasks DROP CONSTRAINT tasks_check, DROP COLUMN claim_token, DROP COLUMN lease_expires_at"
    )
    # When bootstrap upgrades it and then reruns.
    await bootstrap_db.main()
    await bootstrap_db.main()
    # Then rows survive with unleased state and the lease contract matches a fresh schema.
    rows = await schema_db.fetchall("SELECT title, status, claim_token, lease_expires_at FROM tasks")
    assert rows == [{"title": "Keep me", "status": "doing", "claim_token": None, "lease_expires_at": None}]
    constraints = await schema_db.fetchall(
        "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
        "WHERE conrelid = 'tasks'::regclass AND contype = 'c' AND conname NOT LIKE '%%not_null'"
    )
    assert constraints == [
        {"conname": "tasks_check", "definition": "CHECK (((claim_token IS NULL) = (lease_expires_at IS NULL)))"}
    ]
    index = await schema_db.fetchall(
        "SELECT indexdef LIKE '%%WHERE (claim_token IS NOT NULL)' AS is_partial "
        "FROM pg_indexes WHERE indexname = 'ix_tasks_lease_expires_at'"
    )
    assert index == [{"is_partial": True}]
    leased = await schema_db.fetchall(
        "UPDATE tasks SET claim_token = gen_random_uuid(), lease_expires_at = now() + interval '1 minute' "
        "WHERE id = %(task)s AND claim_token IS NULL RETURNING id",
        {"task": task_id},
    )
    assert leased == [{"id": task_id}]
    with pytest.raises(CheckViolationError):
        await schema_db.execute("UPDATE tasks SET lease_expires_at = NULL WHERE id = %(task)s", {"task": task_id})


_ADMISSION_CONSTRAINTS = (
    "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
    "WHERE conrelid = 'organization_admission_requests'::regclass AND conname LIKE 'ck_organization_admission_%%' "
    "ORDER BY conname"
)
_ADMISSION_COLUMNS = (
    "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'organization_admission_requests' ORDER BY column_name"
)


async def test_legacy_organization_admissions_are_upgraded_in_place(schema_db: DbConnection) -> None:
    # Given a fresh schema, recorded as the contract, then reverted to the pre-named-provisioning table with rows.
    await bootstrap_db.main()
    fresh_constraints = await schema_db.fetchall(_ADMISSION_CONSTRAINTS)
    fresh_columns = await schema_db.fetchall(_ADMISSION_COLUMNS)
    assert [row["conname"] for row in fresh_constraints] == [
        "ck_organization_admission_name",
        "ck_organization_admission_phone",
        "ck_organization_admission_provisioned",
    ]
    await schema_db.execute(
        "ALTER TABLE organization_admission_requests DROP CONSTRAINT ck_organization_admission_provisioned, "
        "DROP CONSTRAINT ck_organization_admission_name, DROP COLUMN organization_name, DROP COLUMN provisioned_at, "
        "DROP COLUMN provisioned_tenant_id, DROP COLUMN provisioned_admin_user_id, DROP COLUMN accepted_renewal_terms_version"
    )
    for email, status, reviewed_at in (
        ("pending@example.com", "pending", None),
        ("approved@example.com", "approved", datetime.now(UTC)),
    ):
        await insert_admission_row(schema_db, email=email, status=status, reviewed_at=reviewed_at)
    # When bootstrap upgrades it and then reruns.
    await bootstrap_db.main()
    await bootstrap_db.main()
    # Then rows survive as unnamed and unprovisioned, and the table matches the fresh definition.
    rows = await schema_db.fetchall(
        "SELECT email, status, organization_name, provisioned_at, provisioned_tenant_id, provisioned_admin_user_id "
        "FROM organization_admission_requests ORDER BY email"
    )
    assert rows == [
        {
            "email": email,
            "status": status,
            "organization_name": None,
            "provisioned_at": None,
            "provisioned_tenant_id": None,
            "provisioned_admin_user_id": None,
        }
        for email, status in (("approved@example.com", "approved"), ("pending@example.com", "pending"))
    ]
    assert await schema_db.fetchall(_ADMISSION_CONSTRAINTS) == fresh_constraints
    assert await schema_db.fetchall(_ADMISSION_COLUMNS) == fresh_columns
    assert (
        await schema_db.fetchval("SELECT count(accepted_renewal_terms_version) FROM organization_admission_requests")
        == 0
    )
    assert await schema_db.fetchval("SELECT count(*) FROM organization_billing_enrollments") == 0
    with pytest.raises(CheckViolationError):
        await schema_db.execute(
            "UPDATE organization_admission_requests SET organization_name = 'Named', status = 'approved', "
            "reviewed_at = now() WHERE email = 'pending@example.com'"
        )
    await schema_db.execute(
        "UPDATE organization_admission_requests SET organization_name = 'Named' WHERE email = 'pending@example.com'"
    )


_APPROVAL_COLUMNS = (
    "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'approval_requests' ORDER BY ordinal_position"
)


async def test_legacy_approvals_without_execution_args_are_upgraded_in_place(schema_db: DbConnection) -> None:
    # Given a fresh schema recorded as the contract, then reverted to the pre-replay table holding a pending row.
    await bootstrap_db.main()
    fresh_columns = await schema_db.fetchall(_APPROVAL_COLUMNS)
    assert fresh_columns[-1]["column_name"] == "execution_args"
    tenant_id, user_id, agent_id, approval_id = uuid4(), uuid4(), uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Legacy', 'legacy', 'ultra')",
        {"tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(user)s, %(tenant)s, 'Legacy')",
        {"user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(agent)s, 'Legacy', 'Legacy', %(user)s, %(tenant)s, 1, 1, 1, 'company', 'use', 1)",
        {"agent": agent_id, "user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO approval_requests (id, agent_id, action_type, details, status) "
        "VALUES (%(approval)s, %(agent)s, 'write_workspace_files', "
        '\'{"tool": "write_file", "args": "{}"}\'::json, \'pending\')',
        {"approval": approval_id, "agent": agent_id},
    )
    await schema_db.execute("ALTER TABLE approval_requests DROP COLUMN execution_args")
    # When bootstrap upgrades it and then reruns.
    await bootstrap_db.main()
    await bootstrap_db.main()
    # Then the row survives without stored arguments and the table matches the fresh definition.
    rows = await schema_db.fetchall("SELECT id, details, status, execution_args FROM approval_requests")
    assert rows == [
        {
            "id": approval_id,
            "details": {"tool": "write_file", "args": "{}"},
            "status": "pending",
            "execution_args": None,
        }
    ]
    assert await schema_db.fetchall(_APPROVAL_COLUMNS) == fresh_columns


_APPROVAL_CHECKS = (
    "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
    "WHERE conrelid = 'approval_requests'::regclass AND contype = 'c' ORDER BY conname"
)
_APPROVAL_INDEXES = (
    "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename = 'approval_requests' "
    "ORDER BY indexname"
)
_APPROVAL_STATE = "SELECT id, status, execution_outcome FROM approval_requests ORDER BY id"
_EXPECTED_APPROVAL_INDEXES = [
    "approval_requests_pkey",
    "ix_approval_requests_agent_id",
    "ix_approval_requests_agent_page",
    "ix_approval_requests_agent_pending_page",
    "ix_approval_requests_page",
]


async def _approval_agent(schema_db: DbConnection) -> UUID:
    tenant_id, user_id, agent_id = uuid4(), uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Evidence', 'evidence', 'ultra')",
        {"tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(user)s, %(tenant)s, 'Evidence')",
        {"user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(agent)s, 'Evidence', 'Evidence', %(user)s, %(tenant)s, 1, 1, 1, 'company', 'use', 1)",
        {"agent": agent_id, "user": user_id, "tenant": tenant_id},
    )
    return agent_id


async def test_repeat_bootstrap_keeps_pending_work_and_approval_evidence_and_keeps_enforcing_it(
    schema_db: DbConnection,
) -> None:
    # Given decisions in every state the evidence column can hold.
    await bootstrap_db.main()
    agent_id = await _approval_agent(schema_db)
    for status, outcome in (("pending", None), ("approved", "unknown"), ("approved", "succeeded"), ("rejected", None)):
        await schema_db.execute(
            "INSERT INTO approval_requests (id, agent_id, action_type, details, status, execution_outcome) "
            "VALUES (gen_random_uuid(), %(agent)s, 'write_workspace_files', '{}'::json, %(status)s, %(outcome)s)",
            {"agent": agent_id, "status": status, "outcome": outcome},
        )
    before = await schema_db.fetchall(_APPROVAL_STATE)
    indexes = await schema_db.fetchall(_APPROVAL_INDEXES)
    # When bootstrap runs again, after a restart of the pool, and once more.
    await bootstrap_db.main()
    await close_pool()
    await bootstrap_db.main()
    # Then outstanding work and every recorded outcome survive, the indexes are unchanged, and the ownership rules
    # still refuse an unknown value and an outcome on a pending request.
    assert len(before) == 4
    assert await schema_db.fetchall(_APPROVAL_STATE) == before
    assert await schema_db.fetchall(_APPROVAL_INDEXES) == indexes
    assert [row["indexname"] for row in indexes] == _EXPECTED_APPROVAL_INDEXES
    with pytest.raises(CheckViolationError):
        await schema_db.execute("UPDATE approval_requests SET execution_outcome = 'bogus' WHERE status = 'approved'")
    with pytest.raises(CheckViolationError):
        await schema_db.execute("UPDATE approval_requests SET execution_outcome = 'unknown' WHERE status = 'pending'")


async def test_legacy_approvals_without_execution_outcome_are_upgraded_in_place(schema_db: DbConnection) -> None:
    # Given a fresh schema recorded as the contract, then reverted to the table without evidence, holding a historical
    # approval and a pending request.
    await bootstrap_db.main()
    fresh_columns = sorted(await schema_db.fetchall(_APPROVAL_COLUMNS), key=lambda row: str(row["column_name"]))
    fresh_checks = await schema_db.fetchall(_APPROVAL_CHECKS)
    agent_id = await _approval_agent(schema_db)
    for status in ("approved", "pending"):
        await schema_db.execute(
            "INSERT INTO approval_requests (id, agent_id, action_type, details, status) "
            "VALUES (gen_random_uuid(), %(agent)s, 'write_workspace_files', '{}'::json, %(status)s)",
            {"agent": agent_id, "status": status},
        )
    await schema_db.execute("ALTER TABLE approval_requests DROP COLUMN execution_outcome")
    before = await schema_db.fetchall("SELECT id, status FROM approval_requests ORDER BY id")
    # When bootstrap upgrades it and then reruns.
    await bootstrap_db.main()
    await bootstrap_db.main()
    # Then both rows survive without invented evidence, and the table matches the fresh definition and its rules.
    assert await schema_db.fetchall("SELECT id, status FROM approval_requests ORDER BY id") == before
    assert await schema_db.fetchval("SELECT count(execution_outcome) FROM approval_requests") == 0
    upgraded = sorted(await schema_db.fetchall(_APPROVAL_COLUMNS), key=lambda row: str(row["column_name"]))
    assert upgraded == fresh_columns
    assert await schema_db.fetchall(_APPROVAL_CHECKS) == fresh_checks
    with pytest.raises(CheckViolationError):
        await schema_db.execute("UPDATE approval_requests SET execution_outcome = 'bogus' WHERE status = 'approved'")


_GATEWAY_COLUMNS = (
    "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'gateway_messages' ORDER BY column_name"
)
_GATEWAY_REPLY_FK = (
    "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
    "WHERE conrelid = 'gateway_messages'::regclass AND contype = 'f' AND conkey = ARRAY["
    "(SELECT attnum FROM pg_attribute WHERE attrelid = 'gateway_messages'::regclass AND attname = 'reply_binding_id')]"
)


async def test_legacy_gateway_messages_without_reply_binding_are_upgraded_in_place(schema_db: DbConnection) -> None:
    # Given a fresh schema recorded as the contract, then reverted to the pre-reply-binding table holding a pending row.
    await bootstrap_db.main()
    fresh_columns = await schema_db.fetchall(_GATEWAY_COLUMNS)
    fresh_fk = await schema_db.fetchall(_GATEWAY_REPLY_FK)
    assert [row["definition"] for row in fresh_fk] == [
        "FOREIGN KEY (reply_binding_id) REFERENCES openclaw_reply_bindings(id) ON DELETE SET NULL"
    ]
    tenant_id, user_id, agent_id, session_id, legacy_id = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Legacy', 'legacy', 'ultra')",
        {"tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(user)s, %(tenant)s, 'Legacy')",
        {"user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(agent)s, 'Legacy', 'Legacy', %(user)s, %(tenant)s, 1, 1, 1, 'company', 'use', 1)",
        {"agent": agent_id, "user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title) VALUES (%(session)s, %(agent)s, %(user)s, 'Legacy')",
        {"session": session_id, "agent": agent_id, "user": user_id},
    )
    await schema_db.execute(
        "INSERT INTO gateway_messages (id, agent_id, conversation_id, content, status) "
        "VALUES (%(id)s, %(agent)s, %(conversation)s, 'Keep me', 'pending')",
        {"id": legacy_id, "agent": agent_id, "conversation": str(session_id)},
    )
    await schema_db.execute("ALTER TABLE gateway_messages DROP COLUMN reply_binding_id")
    # When bootstrap upgrades it and then reruns.
    await bootstrap_db.main()
    await bootstrap_db.main()
    # Then the row survives unbound and the column, type, nullability and foreign key match the fresh definition.
    rows = await schema_db.fetchall("SELECT id, content, status, reply_binding_id FROM gateway_messages")
    assert rows == [
        {"id": legacy_id, "content": "Keep me", "status": GatewayMessageStatus.PENDING, "reply_binding_id": None}
    ]
    assert await schema_db.fetchall(_GATEWAY_COLUMNS) == fresh_columns
    assert await schema_db.fetchall(_GATEWAY_REPLY_FK) == fresh_fk
    # And the gateway DAO can scan, claim (binding the reply) and create rows again.
    _ = await bootstrap_db.init_pool()
    pending, _cursor = await gateway_message_dao.pending_dispatch_page(50)
    assert [message.id for message in pending] == [legacy_id]
    claimed = await gateway_message_dao.claim_ordinary_head(legacy_id, agent_id)
    assert claimed is not None
    binding = await schema_db.fetchall(
        "SELECT id FROM openclaw_reply_bindings WHERE session_id = %(s)s", {"s": session_id}
    )
    assert [claimed.reply_binding_id] == [row["id"] for row in binding]
    created = await gateway_message_dao.create(obj_in={"agent_id": agent_id, "content": "New"})
    assert (created.content, created.reply_binding_id) == ("New", None)


_GATEWAY_CHECKS = (
    "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
    "WHERE conrelid = 'gateway_messages'::regclass AND contype = 'c' ORDER BY conname"
)


async def test_legacy_gateway_messages_without_retry_state_are_upgraded_in_place(schema_db: DbConnection) -> None:
    # Given a fresh schema recorded as the contract, then reverted to the table that kept no retry state.
    await bootstrap_db.main()
    fresh_columns = await schema_db.fetchall(_GATEWAY_COLUMNS)
    fresh_checks = await schema_db.fetchall(_GATEWAY_CHECKS)
    assert {row["conname"] for row in fresh_checks} == {
        "ck_gateway_messages_dispatch_attempts",
        "ck_gateway_messages_retry_wait",
    }
    tenant_id, user_id, agent_id, pending_id, delivered_id = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Legacy', 'legacy', 'ultra')",
        {"tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(user)s, %(tenant)s, 'Legacy')",
        {"user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(agent)s, 'Legacy', 'Legacy', %(user)s, %(tenant)s, 1, 1, 1, 'company', 'use', 1)",
        {"agent": agent_id, "user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO gateway_messages (id, agent_id, content, status, delivered_at) VALUES "
        "(%(pending)s, %(agent)s, 'Keep me', 'pending', NULL), (%(delivered)s, %(agent)s, 'Running', 'delivered', now())",
        {"pending": pending_id, "delivered": delivered_id, "agent": agent_id},
    )
    await schema_db.execute("ALTER TABLE gateway_messages DROP COLUMN dispatch_attempts, DROP COLUMN next_attempt_at")
    # When bootstrap upgrades it, a wait is recorded, and bootstrap runs again.
    await bootstrap_db.main()
    kept = "SELECT id, dispatch_attempts, next_attempt_at FROM gateway_messages ORDER BY content"
    assert await schema_db.fetchall(kept) == [
        {"id": pending_id, "dispatch_attempts": 0, "next_attempt_at": None},
        {"id": delivered_id, "dispatch_attempts": 0, "next_attempt_at": None},
    ]
    await schema_db.execute(
        "UPDATE gateway_messages SET dispatch_attempts = 2, next_attempt_at = now() + interval '1 hour' "
        "WHERE id = %(id)s",
        {"id": pending_id},
    )
    one_row = "SELECT id, dispatch_attempts, next_attempt_at FROM gateway_messages WHERE id = %(id)s"
    waiting = await schema_db.fetchall(one_row, {"id": pending_id})
    await bootstrap_db.main()
    # Then the outstanding wait survives the rerun and the columns and checks match the fresh definition.
    assert await schema_db.fetchall(one_row, {"id": pending_id}) == waiting
    assert waiting[0]["dispatch_attempts"] == 2
    assert waiting[0]["next_attempt_at"] is not None
    assert await schema_db.fetchall(_GATEWAY_COLUMNS) == fresh_columns
    assert await schema_db.fetchall(_GATEWAY_CHECKS) == fresh_checks
    # And the rules hold on the upgraded table: a claimed row carries no wait, and attempts never go negative.
    with pytest.raises(CheckViolationError):
        await schema_db.execute(
            "UPDATE gateway_messages SET next_attempt_at = now() WHERE id = %(id)s", {"id": delivered_id}
        )
    with pytest.raises(CheckViolationError):
        await schema_db.execute(
            "UPDATE gateway_messages SET dispatch_attempts = -1 WHERE id = %(id)s", {"id": pending_id}
        )


_MIRROR_SKIP_CHECKS = (
    "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
    "WHERE conrelid = 'agent_workspace_mirror_entries'::regclass AND contype = 'c' ORDER BY conname"
)
_MIRROR_ENTRY = (
    "INSERT INTO agent_workspace_mirror_entries "
    "(agent_id, path, generation, local_ino, local_size, local_mtime_ns, local_ctime_ns, skip_reason) "
    "VALUES (%(agent)s, %(path)s, %(generation)s, 1, 1, 1, 1, %(skip)s)"
)


async def test_legacy_workspace_mirror_entries_accept_refused_paths_without_changing_their_rows(
    schema_db: DbConnection,
) -> None:
    # Given a fresh schema recorded as the contract, then reverted to the check that only knew 'too_large' with a row.
    await bootstrap_db.main()
    fresh = await schema_db.fetchall(_MIRROR_SKIP_CHECKS)
    assert len(fresh) == 1
    tenant_id, user_id, agent_id = uuid4(), uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Legacy', 'legacy', 'ultra')",
        {"tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(user)s, %(tenant)s, 'Legacy')",
        {"user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(agent)s, 'Legacy', 'Legacy', %(user)s, %(tenant)s, 1, 1, 1, 'company', 'use', 1)",
        {"agent": agent_id, "user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(f'ALTER TABLE agent_workspace_mirror_entries DROP CONSTRAINT "{fresh[0]["conname"]}"')
    await schema_db.execute(
        "ALTER TABLE agent_workspace_mirror_entries "
        "ADD CONSTRAINT legacy_skip_reason CHECK (skip_reason IS NULL OR skip_reason IN ('too_large'))"
    )
    params: dict[str, object] = {"agent": agent_id, "path": "workspace/big.bin", "generation": uuid4()}
    await schema_db.execute(_MIRROR_ENTRY, {**params, "skip": "too_large"})
    # When bootstrap upgrades it and then reruns.
    await bootstrap_db.main()
    await bootstrap_db.main()
    # Then the row survives, the check matches the fresh definition, and 'refused' is accepted but an unknown reason is not.
    assert await schema_db.fetchall(_MIRROR_SKIP_CHECKS) == fresh
    rows = await schema_db.fetchall("SELECT path, skip_reason FROM agent_workspace_mirror_entries")
    assert rows == [{"path": "workspace/big.bin", "skip_reason": "too_large"}]
    await schema_db.execute(_MIRROR_ENTRY, {**params, "path": "workspace/cold.bin", "skip": "refused"})
    with pytest.raises(CheckViolationError):
        await schema_db.execute(_MIRROR_ENTRY, {**params, "path": "workspace/other.bin", "skip": "oversized"})


async def test_legacy_gateway_report_plans_accept_files_without_changing_rows_or_other_checks(
    schema_db: DbConnection,
) -> None:
    await bootstrap_db.main()
    tenant_id, user_id, agent_id, message_id = uuid4(), uuid4(), uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Legacy', 'legacy', 'ultra')",
        {"tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(user)s, %(tenant)s, 'Legacy')",
        {"user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(agent)s, 'Legacy', 'Legacy', %(user)s, %(tenant)s, 1, 1, 1, 'company', 'use', 1)",
        {"agent": agent_id, "user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO gateway_messages (id, agent_id, content, status) VALUES (%(id)s, %(agent)s, 'Keep me', 'completed')",
        {"id": message_id, "agent": agent_id},
    )
    target = OutboundTarget(
        provider=OutboundProvider.ZALO_PERSONAL,
        mode="personal_qr",
        config_id=uuid4(),
        account=("account",),
        destination="peer",
    )
    text = OutboundChunk(text="Legacy text", key=uuid4())
    v1 = OutboundPlan(target=target, chunks=(text,)).model_dump_json()
    v2 = OutboundPlan(
        version=2,
        target=target,
        chunks=(
            text,
            OutboundFileChunk(
                key=uuid4(),
                file=StoredFile(
                    storage_key=f"{agent_id}/workspace/uploads/zalo/report.pdf",
                    path="workspace/uploads/zalo/report.pdf",
                    name="report.pdf",
                    size=12,
                    sha256="a" * 64,
                    kind="file",
                ),
            ),
        ),
    ).model_dump_json()
    insert = (
        "INSERT INTO gateway_report_deliveries "
        "(id, message_id, destination_kind, destination_id, tenant_id, im_plan, next_chunk) "
        "VALUES (%(id)s, %(message)s, 'im', %(destination)s, %(tenant)s, %(plan)s::jsonb, %(next)s)"
    )
    base = {"message": message_id, "tenant": tenant_id, "next": 0}
    # Fresh bootstrap accepts the real version 2 text/file plan before simulating the old database.
    fresh_id = uuid4()
    await schema_db.execute(insert, {**base, "id": fresh_id, "destination": uuid4(), "plan": v2})
    constraints_query = (
        "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
        "WHERE conrelid = 'gateway_report_deliveries'::regclass ORDER BY conname"
    )
    fresh_constraints = await schema_db.fetchall(constraints_query)
    [fresh_plan_check] = [row for row in fresh_constraints if "version" in str(row["definition"])]
    await schema_db.execute("UPDATE gateway_report_deliveries SET im_plan = %(plan)s::jsonb", {"plan": v1})
    await schema_db.execute(
        sql.SQL("ALTER TABLE gateway_report_deliveries DROP CONSTRAINT {}")
        .format(sql.Identifier(str(fresh_plan_check["conname"])))
        .as_string(schema_db.raw)
    )
    await schema_db.execute(
        "ALTER TABLE gateway_report_deliveries ADD CHECK (im_plan IS NULL OR ("
        "destination_kind = 'im' AND jsonb_typeof(im_plan) = 'object' "
        "AND im_plan->>'version' = '1' AND jsonb_typeof(im_plan->'chunks') = 'array' "
        "AND jsonb_array_length(im_plan->'chunks') > 0 "
        "AND next_chunk <= jsonb_array_length(im_plan->'chunks')) IS TRUE)"
    )
    [legacy_plan_check] = [
        row for row in await schema_db.fetchall(constraints_query) if "version" in str(row["definition"])
    ]
    # A renamed legacy check still upgrades; a custom check using its old name must survive.
    await schema_db.execute(
        sql.SQL('ALTER TABLE gateway_report_deliveries RENAME CONSTRAINT {} TO "legacy renamed plan check"')
        .format(sql.Identifier(str(legacy_plan_check["conname"])))
        .as_string(schema_db.raw)
    )
    await schema_db.execute(
        sql.SQL("ALTER TABLE gateway_report_deliveries ADD CONSTRAINT {} CHECK (attempts < 50)")
        .format(sql.Identifier(str(legacy_plan_check["conname"])))
        .as_string(schema_db.raw)
    )
    for plan in (None, v1):
        await schema_db.execute(insert, {**base, "id": uuid4(), "destination": uuid4(), "plan": plan})
    with pytest.raises(CheckViolationError):
        await schema_db.execute(insert, {**base, "id": uuid4(), "destination": uuid4(), "plan": v2})
    rows_query = "SELECT * FROM gateway_report_deliveries ORDER BY id"
    legacy_rows = await schema_db.fetchall(rows_query)
    identity_query = "SELECT oid, reltype, relfilenode FROM pg_class WHERE oid = 'gateway_report_deliveries'::regclass"
    table_identity = await schema_db.fetchone(identity_query)
    columns_query = (
        "SELECT attnum, attname, atttypid, atttypmod, attnotnull FROM pg_attribute "
        "WHERE attrelid = 'gateway_report_deliveries'::regclass AND attnum > 0 ORDER BY attnum"
    )
    columns = await schema_db.fetchall(columns_query)
    other_checks_query = (
        "SELECT oid, conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
        "WHERE conrelid = 'gateway_report_deliveries'::regclass "
        "AND conname <> 'legacy renamed plan check' AND conname <> 'ck_gateway_report_deliveries_im_plan' "
        "ORDER BY conname"
    )
    other_checks = await schema_db.fetchall(other_checks_query)

    await bootstrap_db.main()

    assert await schema_db.fetchall(rows_query) == legacy_rows
    assert await schema_db.fetchone(identity_query) == table_identity
    assert await schema_db.fetchall(columns_query) == columns
    assert await schema_db.fetchall(other_checks_query) == other_checks
    upgraded_constraints = await schema_db.fetchall(constraints_query)
    for plan, next_chunk in ((v1, 1), (v2, 2)):
        await schema_db.execute(
            insert, {**base, "id": uuid4(), "destination": uuid4(), "plan": plan, "next": next_chunk}
        )
    assert [row for row in upgraded_constraints if row["conname"] != legacy_plan_check["conname"]] == fresh_constraints
    for invalid_plan in (
        '{"version":0,"chunks":[{}]}',
        '{"version":3,"chunks":[{}]}',
        '{"chunks":[{}]}',
        '{"version":null,"chunks":[{}]}',
        '{"version":2}',
        '{"version":2,"chunks":null}',
        '{"version":2,"chunks":[]}',
        '{"version":2,"chunks":{}}',
        "[]",
        "null",
    ):
        # Invalid scalar/array JSON can also raise a native JSON shape error; both must reject the write.
        with pytest.raises(DbError):
            await schema_db.execute(insert, {**base, "id": uuid4(), "destination": uuid4(), "plan": invalid_plan})
    for assignment in (
        "next_chunk = -1",
        "next_chunk = 2",
        "im_plan = NULL, next_chunk = 1",
        "destination_kind = 'agent'",
        "destination_kind = 'unknown', im_plan = NULL",
        "terminal_reason = 'payload_rejected'",
        "terminal_at = now()",
        "terminal_reason = 'unknown', terminal_at = now()",
        "terminal_reason = 'payload_rejected', terminal_at = now(), delivered_at = now()",
        "attempts = 50",
    ):
        with pytest.raises(CheckViolationError):
            await schema_db.execute(
                sql.SQL("UPDATE gateway_report_deliveries SET {} WHERE id = %(id)s")
                .format(sql.SQL(assignment))
                .as_string(schema_db.raw),
                {"id": fresh_id},
            )
    settled = await schema_db.fetchall(rows_query)
    await bootstrap_db.main()
    assert await schema_db.fetchall(rows_query) == settled
    assert await schema_db.fetchall(constraints_query) == upgraded_constraints
    assert await schema_db.fetchone(identity_query) == table_identity
    assert await schema_db.fetchall(columns_query) == columns
    assert await schema_db.fetchall(other_checks_query) == other_checks


_JOURNAL_RECORDED_AT = (
    "SELECT ordinal_position, data_type, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'chat_history_changes' AND column_name = 'recorded_at'"
)
_JOURNAL_INDEX = (
    "SELECT indexrelid::regclass::text AS name, indexrelid::bigint AS oid, pg_get_indexdef(indexrelid) AS definition "
    "FROM pg_index WHERE indrelid = 'chat_history_changes'::regclass AND NOT indisprimary"
)
_JOURNAL_FUNCTION = "SELECT pg_get_functiondef('refresh_chat_history_revision'::regproc) AS definition"
_JOURNAL_FILENODE = "SELECT pg_relation_filenode('chat_history_changes')::bigint AS node"
_JOURNAL_ROWS = "SELECT session_id, revision, previous_revision, message_id FROM chat_history_changes ORDER BY revision"
_JOURNAL_STAMPS = "SELECT revision, recorded_at FROM chat_history_changes ORDER BY revision"
_LEGACY_JOURNAL = (
    "CREATE TABLE chat_history_changes ("
    "session_id UUID NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE, revision UUID NOT NULL, "
    "previous_revision UUID NOT NULL, message_id UUID, PRIMARY KEY (session_id, revision))"
)
_PREBUILD_JOURNAL = (
    "ALTER TABLE chat_history_changes ADD COLUMN IF NOT EXISTS recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_chat_history_changes_recorded_at ON chat_history_changes (recorded_at)",
)


_SCAN_COLUMNS = (
    "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'agent_triggers' AND column_name LIKE 'scan\\_%' "
    "ORDER BY column_name"
)
_SCAN_CHECK = (
    "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
    "WHERE conrelid = 'agent_triggers'::regclass AND conname = 'ck_agent_triggers_message_scan'"
)
_SCAN_TRIGGERS = (
    "SELECT tgrelid::regclass::text AS on_table, tgname, tgenabled, pg_get_triggerdef(oid) AS definition "
    "FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE 'trigger\\_scan\\_%' ORDER BY tgname"
)
_SCAN_FUNCTIONS = (
    "SELECT oid::regprocedure::text AS signature, pg_get_functiondef(oid) AS definition FROM pg_proc "
    "WHERE pronamespace = current_schema()::regnamespace AND proname LIKE 'trigger\\_scan\\_%' ORDER BY 1"
)
_SCAN_INDEXES = (
    "SELECT indexrelid::regclass::text AS name, pg_get_indexdef(indexrelid) AS definition FROM pg_index "
    "WHERE indrelid IN ('trigger_scan_changes'::regclass, 'trigger_executions'::regclass) "
    "AND indexrelid::regclass::text IN ('ix_trigger_scan_changes_txid', 'ix_trigger_executions_on_message_recent') "
    "ORDER BY 1"
)
_LEGACY_TRIGGER_ROWS = (
    "SELECT id, agent_id, name, type, config, reason, is_enabled, fire_count, cooldown_seconds, next_due_at "
    "FROM agent_triggers ORDER BY name"
)


async def _legacy_trigger_world(schema_db: DbConnection) -> tuple[UUID, UUID]:
    """An agent with an on_message and a cron trigger and one pending on_message execution, written before the scan."""
    tenant_id = await insert_tenant(schema_db)
    agent_id = await insert_agent(schema_db, tenant_id, await member(schema_db, tenant_id))
    insert = (
        "INSERT INTO agent_triggers (id, agent_id, name, type, config, reason, fire_count, cooldown_seconds, "
        "next_due_at) VALUES (%(id)s, %(agent)s, %(name)s, %(type)s, %(config)s::jsonb, 'legacy', 0, 60, now())"
    )
    watching = uuid4()
    for trigger_id, name, kind, config in (
        (watching, "watching", "on_message", '{"from_agent_name": "Ray"}'),
        (uuid4(), "daily", "cron", '{"expr": "0 9 * * *"}'),
    ):
        await schema_db.execute(
            insert, {"id": trigger_id, "agent": agent_id, "name": name, "type": kind, "config": config}
        )
    await schema_db.execute(
        "INSERT INTO trigger_executions (id, trigger_id, agent_id, source, status, idempotency_key, payload, "
        "payload_text, scheduled_at) VALUES (gen_random_uuid(), %(trigger)s, %(agent)s, 'on_message', 'pending', "
        "'legacy-key', '{}'::jsonb, '', now())",
        {"trigger": watching, "agent": agent_id},
    )
    return watching, agent_id


async def _drop_the_scan(schema_db: DbConnection) -> None:
    """Return a bootstrapped schema to the shape a database had before the message scan existed."""
    for row in await schema_db.fetchall(_SCAN_TRIGGERS):
        await schema_db.execute(f"DROP TRIGGER {row['tgname']} ON {row['on_table']}")
    await schema_db.execute("DROP TABLE trigger_scan_changes, trigger_scan_floors")
    await schema_db.execute("DROP INDEX ix_trigger_executions_on_message_recent")
    await schema_db.execute("ALTER TABLE agent_triggers DROP CONSTRAINT ck_agent_triggers_message_scan")
    await schema_db.execute(
        "ALTER TABLE agent_triggers DROP COLUMN scan_snapshot, DROP COLUMN scan_scopes, DROP COLUMN scan_version"
    )
    for row in await schema_db.fetchall(_SCAN_FUNCTIONS):
        await schema_db.execute(f"DROP FUNCTION {row['signature']}")


async def test_legacy_triggers_gain_the_message_scan_in_place_and_a_rerun_keeps_what_it_recorded(
    schema_db: DbConnection,
) -> None:
    # Given a fresh schema recorded as the contract
    await bootstrap_db.main()
    fresh = [
        await schema_db.fetchall(query)
        for query in (_SCAN_COLUMNS, _SCAN_CHECK, _SCAN_TRIGGERS, _SCAN_FUNCTIONS, _SCAN_INDEXES)
    ]
    assert [row["column_name"] for row in fresh[0]] == ["scan_scopes", "scan_snapshot", "scan_version"]
    assert {row["on_table"] for row in fresh[2]} >= {"agent_triggers", "chat_messages", "chat_sessions"}
    # And a legacy database: trigger rows and a pending execution, without the scan columns, journal or triggers
    watching, agent_id = await _legacy_trigger_world(schema_db)
    await _drop_the_scan(schema_db)
    rows = await schema_db.fetchall(_LEGACY_TRIGGER_ROWS)
    node = await schema_db.fetchval("SELECT pg_relation_filenode('agent_triggers')::bigint")
    # When bootstrap upgrades it
    await bootstrap_db.main()
    # Then every object equals the fresh one, the rows are kept untouched and unobserved, and the table was not rewritten
    upgraded = [
        await schema_db.fetchall(query)
        for query in (_SCAN_COLUMNS, _SCAN_CHECK, _SCAN_TRIGGERS, _SCAN_FUNCTIONS, _SCAN_INDEXES)
    ]
    assert upgraded == fresh
    assert await schema_db.fetchall(_LEGACY_TRIGGER_ROWS) == rows
    assert await schema_db.fetchval("SELECT pg_relation_filenode('agent_triggers')::bigint") == node
    assert (
        await schema_db.fetchall("SELECT scan_snapshot, scan_version FROM agent_triggers")
        == [{"scan_snapshot": None, "scan_version": 0}] * 2
    )
    # And the upgraded schema enforces the same rules: a half-written observation is refused, an edit forgets one
    with pytest.raises(CheckViolationError):
        await schema_db.execute(
            "UPDATE agent_triggers SET scan_snapshot = pg_current_snapshot() WHERE id = %(id)s", {"id": watching}
        )
    observe = (
        "UPDATE agent_triggers SET scan_snapshot = pg_current_snapshot(), scan_scopes = ARRAY[agent_id] "
        "WHERE id = %(id)s"
    )
    await schema_db.execute(observe, {"id": watching})
    await schema_db.execute("INSERT INTO trigger_scan_changes (scope) VALUES (%(agent)s)", {"agent": agent_id})
    await schema_db.execute(
        "INSERT INTO trigger_scan_floors (scope, txid) VALUES (%(agent)s, pg_current_xact_id())", {"agent": agent_id}
    )
    observed = await schema_db.fetchall("SELECT id, scan_snapshot::text, scan_scopes, scan_version FROM agent_triggers")
    journal = await schema_db.fetchall("SELECT scope, txid::text FROM trigger_scan_changes")
    floors = await schema_db.fetchall("SELECT scope, txid::text FROM trigger_scan_floors")
    pending = await schema_db.fetchall("SELECT id, status FROM trigger_executions")
    # When bootstrap runs again
    await bootstrap_db.main()
    # Then what the scan recorded and what was waiting to run are still there
    assert (
        await schema_db.fetchall("SELECT id, scan_snapshot::text, scan_scopes, scan_version FROM agent_triggers")
        == observed
    )
    assert await schema_db.fetchall("SELECT scope, txid::text FROM trigger_scan_changes") == journal
    assert await schema_db.fetchall("SELECT scope, txid::text FROM trigger_scan_floors") == floors
    assert await schema_db.fetchall("SELECT id, status FROM trigger_executions") == pending
    # And editing the watch still forgets the observation and moves its version
    await schema_db.execute(
        'UPDATE agent_triggers SET config = \'{"from_agent_name": "Sam"}\'::jsonb WHERE id = %(id)s', {"id": watching}
    )
    assert await schema_db.fetchone(
        "SELECT scan_snapshot, scan_scopes, scan_version FROM agent_triggers WHERE id = %(id)s", {"id": watching}
    ) == {"scan_snapshot": None, "scan_scopes": None, "scan_version": 1}


@pytest.mark.parametrize("prebuilt", [False, True], ids=["bootstrap", "operator-prebuilt"])
async def test_legacy_chat_history_journal_gains_write_time_without_rewrite(
    schema_db: DbConnection, prebuilt: bool
) -> None:
    # Given a fresh schema recorded as the contract.
    await bootstrap_db.main()
    fresh_column = await schema_db.fetchall(_JOURNAL_RECORDED_AT)
    fresh_index = await schema_db.fetchall(_JOURNAL_INDEX)
    fresh_function = await schema_db.fetchall(_JOURNAL_FUNCTION)
    assert fresh_column == [
        {"ordinal_position": 5, "data_type": "timestamp with time zone", "is_nullable": "NO", "column_default": "now()"}
    ]
    assert [(row["name"], str(row["definition"]).split(" USING ")[1]) for row in fresh_index] == [
        ("ix_chat_history_changes_recorded_at", "btree (recorded_at)")
    ]
    # And a legacy journal (no write time, no index, old trigger function) populated by real message writes.
    [current_function] = [
        statement
        for statement in bootstrap_db._statement_bodies(bootstrap_db.SCHEMA_BASELINE.read_text())
        if statement.startswith("CREATE OR REPLACE FUNCTION refresh_chat_history_revision()")
    ]
    legacy_function = current_function.replace(", recorded_at)", ")").replace(" END, clock_timestamp());", " END);")
    assert "recorded_at" not in legacy_function
    tenant_id, user_id, agent_id, session_id = uuid4(), uuid4(), uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Legacy', 'legacy', 'ultra')",
        {"tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(user)s, %(tenant)s, 'Legacy')",
        {"user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(agent)s, 'Legacy', 'Legacy', %(user)s, %(tenant)s, 1, 1, 1, 'company', 'use', 1)",
        {"agent": agent_id, "user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title) VALUES (%(session)s, %(agent)s, %(user)s, 'Legacy')",
        {"session": session_id, "agent": agent_id, "user": user_id},
    )
    await schema_db.execute("DROP TABLE chat_history_changes")
    await schema_db.execute(_LEGACY_JOURNAL)
    await schema_db.execute(legacy_function)
    message = {"agent": agent_id, "user": user_id, "session": str(session_id)}
    await schema_db.execute(
        "INSERT INTO chat_messages (id, agent_id, user_id, role, content, conversation_id) "
        "SELECT gen_random_uuid(), %(agent)s, %(user)s, 'user', 'legacy ' || n, %(session)s "
        "FROM generate_series(1, 200) AS n",
        message,
    )
    legacy_rows = await schema_db.fetchall(_JOURNAL_ROWS)
    assert len(legacy_rows) == 200
    prebuilt_state = None
    if prebuilt:
        # The operator sequence: a metadata-only column add, then an index built without blocking writes.
        for statement in _PREBUILD_JOURNAL:
            await schema_db.execute(statement)
        prebuilt_state = (await schema_db.fetchall(_JOURNAL_STAMPS), await schema_db.fetchall(_JOURNAL_INDEX))
    node = await schema_db.fetchval(_JOURNAL_FILENODE)
    # When bootstrap upgrades it.
    await bootstrap_db.main()
    # Then no row is lost, the heap was not rewritten, and every legacy row reads one upgrade-time stamp.
    assert await schema_db.fetchall(_JOURNAL_ROWS) == legacy_rows
    assert await schema_db.fetchval(_JOURNAL_FILENODE) == node
    stamps = await schema_db.fetchall(_JOURNAL_STAMPS)
    assert len({row["recorded_at"] for row in stamps}) == 1
    # And the column, index and trigger function match the fresh schema.
    assert await schema_db.fetchall(_JOURNAL_RECORDED_AT) == fresh_column
    index = await schema_db.fetchall(_JOURNAL_INDEX)
    assert [(row["name"], row["definition"]) for row in index] == [
        (row["name"], row["definition"]) for row in fresh_index
    ]
    assert await schema_db.fetchall(_JOURNAL_FUNCTION) == fresh_function
    if prebuilt_state is not None:
        # And over a prebuilt journal bootstrap kept the operator's column values and index untouched.
        assert (stamps, index) == prebuilt_state
    # When bootstrap reruns, Then it changes nothing.
    await bootstrap_db.main()
    assert await schema_db.fetchall(_JOURNAL_ROWS) == legacy_rows
    assert await schema_db.fetchval(_JOURNAL_FILENODE) == node
    assert await schema_db.fetchall(_JOURNAL_STAMPS) == stamps
    assert await schema_db.fetchall(_JOURNAL_INDEX) == index
    # And the trigger stamps each new change with its own write time, not its transaction's start.
    async with schema_db.raw.transaction():
        started = await schema_db.fetchval("SELECT now()")
        for content in ("first", "second"):
            await schema_db.execute(
                "INSERT INTO chat_messages (id, agent_id, user_id, role, content, conversation_id) "
                "VALUES (gen_random_uuid(), %(agent)s, %(user)s, 'user', %(content)s, %(session)s)",
                {**message, "content": content},
            )
    written = await schema_db.fetchall(
        "SELECT c.recorded_at FROM chat_history_changes c JOIN chat_messages m ON m.id = c.message_id "
        "WHERE m.content IN ('first', 'second') ORDER BY m.content"
    )
    legacy, first, second = stamps[0]["recorded_at"], written[0]["recorded_at"], written[1]["recorded_at"]
    assert isinstance(legacy, datetime)
    assert isinstance(started, datetime)
    assert isinstance(first, datetime)
    assert isinstance(second, datetime)
    assert legacy < started < first < second


_USER_ROWS = "SELECT id, tenant_id, display_name, role, is_active, updated_at FROM users ORDER BY display_name"
_USER_ROWS_WITH_GENERATION = (
    "SELECT id, tenant_id, display_name, role, is_active, updated_at, membership_generation FROM users "
    "ORDER BY display_name"
)
_USERS_COLUMNS = (
    "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'users' ORDER BY ordinal_position"
)


async def test_legacy_users_without_membership_generation_are_upgraded_in_place(schema_db: DbConnection) -> None:
    # Given a fresh schema recorded as the contract, with the generation as the table's last column.
    await bootstrap_db.main()
    fresh_columns = await schema_db.fetchall(_USERS_COLUMNS)
    assert fresh_columns[-1] == {
        "column_name": "membership_generation",
        "data_type": "integer",
        "is_nullable": "NO",
        "column_default": "0",
    }
    # And a legacy users table, without the column, holding active and already-inactive memberships.
    tenant_id = uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Legacy', 'legacy', 'ultra')",
        {"tenant": tenant_id},
    )
    ids = {name: uuid4() for name in ("active-a", "active-b", "inactive-a", "inactive-b")}
    for name, user_id in ids.items():
        await schema_db.execute(
            "INSERT INTO users (id, tenant_id, display_name, is_active) VALUES (%(id)s, %(tenant)s, %(name)s, %(active)s)",
            {"id": user_id, "tenant": tenant_id, "name": name, "active": name.startswith("active")},
        )
    legacy_rows = await schema_db.fetchall(_USER_ROWS)
    await schema_db.execute("ALTER TABLE users DROP COLUMN membership_generation")

    # When bootstrap upgrades it.
    await bootstrap_db.main()

    # Then no row is lost or touched, active memberships stay at the default and inactive ones start revoked.
    rows = await schema_db.fetchall(_USER_ROWS_WITH_GENERATION)
    assert [{key: value for key, value in row.items() if key != "membership_generation"} for row in rows] == legacy_rows
    generations = {str(row["display_name"]): int_from_row(row["membership_generation"]) for row in rows}
    assert generations["active-a"] == generations["active-b"] == 0
    assert generations["inactive-a"] > 0
    assert generations["inactive-b"] > 0
    # And the column matches the fresh definition.
    assert await schema_db.fetchall(_USERS_COLUMNS) == fresh_columns
    # And a token without a membership claim (generation 0) still works for an active row and never for an inactive one.
    _ = await bootstrap_db.init_pool()
    identity_ids = {name: uuid4() for name in ids}
    for name, user_id in ids.items():
        await schema_db.execute(
            "INSERT INTO identities (id, email, password_hash) VALUES (%(id)s, %(email)s, 'hash')",
            {"id": identity_ids[name], "email": f"{identity_ids[name]}@example.test"},
        )
        await schema_db.execute(
            "UPDATE users SET identity_id = %(identity)s WHERE id = %(id)s",
            {"identity": identity_ids[name], "id": user_id},
        )
    await check_generations(ids["active-a"], identity_ids["active-a"], auth=0, membership=0)
    with pytest.raises(HTTPException) as revoked:
        await check_generations(ids["inactive-a"], identity_ids["inactive-a"], auth=0, membership=0)
    assert revoked.value.status_code == 401

    # When later writes move generations and bootstrap reruns, Then it changes nothing.
    await schema_db.execute("UPDATE users SET membership_generation = 9 WHERE display_name = 'inactive-a'")
    await schema_db.execute("UPDATE users SET membership_generation = 3 WHERE display_name = 'active-b'")
    settled = await schema_db.fetchall(_USER_ROWS_WITH_GENERATION)
    await bootstrap_db.main()
    assert await schema_db.fetchall(_USER_ROWS_WITH_GENERATION) == settled
    assert await schema_db.fetchall(_USERS_COLUMNS) == fresh_columns


_TENANT_ROWS = "SELECT id, name, slug, tier, is_active, created_at FROM tenants ORDER BY slug"
_TENANT_BOARDS_COLUMN = (
    "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'tenants' AND column_name = 'boards_enabled'"
)
_TENANT_FILENODE = "SELECT relfilenode FROM pg_class WHERE oid = 'tenants'::regclass"


async def test_legacy_tenants_without_the_boards_switch_are_upgraded_in_place(schema_db: DbConnection) -> None:
    # Given a fresh schema recorded as the contract.
    await bootstrap_db.main()
    fresh_column = await schema_db.fetchall(_TENANT_BOARDS_COLUMN)
    assert fresh_column == [{"data_type": "boolean", "is_nullable": "NO", "column_default": "false"}]
    # And a legacy tenants table, without the column, holding companies.
    for slug in ("legacy-a", "legacy-b"):
        await schema_db.execute(
            "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, %(slug)s, %(slug)s, 'pro')",
            {"id": uuid4(), "slug": slug},
        )
    legacy_rows = await schema_db.fetchall(_TENANT_ROWS)
    await schema_db.execute("ALTER TABLE tenants DROP COLUMN boards_enabled")
    legacy_filenode = await schema_db.fetchval(_TENANT_FILENODE)

    # When bootstrap upgrades it.
    await bootstrap_db.main()

    # Then no row is lost or touched, every company starts with boards off, the column matches the fresh one and
    # the table is not rewritten.
    assert await schema_db.fetchall(_TENANT_ROWS) == legacy_rows
    assert await schema_db.fetchall("SELECT slug, boards_enabled FROM tenants ORDER BY slug") == [
        {"slug": "legacy-a", "boards_enabled": False},
        {"slug": "legacy-b", "boards_enabled": False},
    ]
    assert await schema_db.fetchall(_TENANT_BOARDS_COLUMN) == fresh_column
    assert await schema_db.fetchval(_TENANT_FILENODE) == legacy_filenode

    # When a platform admin turns boards on and bootstrap reruns, Then the switch stays as it was left.
    await schema_db.execute("UPDATE tenants SET boards_enabled = true WHERE slug = 'legacy-a'")
    await bootstrap_db.main()
    assert await schema_db.fetchall("SELECT slug, boards_enabled FROM tenants ORDER BY slug") == [
        {"slug": "legacy-a", "boards_enabled": True},
        {"slug": "legacy-b", "boards_enabled": False},
    ]


@pytest.mark.parametrize(
    ("avatars", "insert", "update", "select"),
    [
        (
            AgentAvatar,
            insert_agent,
            "UPDATE agents SET id = %(id)s, avatar_url = %(url)s WHERE id = %(old)s",
            "SELECT id, avatar_url FROM agents WHERE id = ANY(%(ids)s)",
        ),
        (
            UserAvatar,
            lambda db, company, _creator: member(db, company),
            "UPDATE users SET id = %(id)s, avatar_url = %(url)s WHERE id = %(old)s",
            "SELECT id, avatar_url FROM users WHERE id = ANY(%(ids)s)",
        ),
    ],
    ids=["agents", "accounts"],
)
async def test_rows_older_than_avatars_get_the_builtin_one_of_their_id_once(
    schema_db: DbConnection,
    avatars: type[BuiltinAvatar],
    insert: Callable[[DbConnection, UUID, UUID], Awaitable[UUID]],
    update: str,
    select: str,
) -> None:
    # Given a database from before avatars: an empty address, another site's, one a page can show, and none.
    await bootstrap_db.main()
    company = await insert_tenant(schema_db)
    creator = await member(schema_db, company)
    # The last byte of an id decides the avatar, so these reach every one of them, from both ends of the range.
    ids = [UUID(bytes=uuid4().bytes[:15] + bytes([last])) for last in (*range(24), *range(232, 256))]
    old_addresses = ("", "https://sso.example/photo.png", "/kept", *(None for _ in ids[3:]))
    for row_id, address in zip(ids, old_addresses, strict=True):
        old = await insert(schema_db, company, creator)
        await schema_db.execute(update, {"id": row_id, "url": address, "old": old})
    await schema_db.execute("DROP TABLE avatar_images")

    # When bootstrap upgrades it, Then each gets the avatar the application would have given it.
    await bootstrap_db.main()
    upgraded = {row_id: builtin_avatar_url(avatars.for_id(row_id)) for row_id in ids} | {ids[2]: "/kept"}
    assert {row["id"]: row["avatar_url"] for row in await schema_db.fetchall(select, {"ids": ids})} == upgraded

    # When bootstrap reruns, Then it touches none.
    await schema_db.execute(update, {"id": ids[3], "url": None, "old": ids[3]})
    await bootstrap_db.main()
    assert (await schema_db.fetchall(select, {"ids": [ids[3]]}))[0]["avatar_url"] is None


async def test_deactivation_writers_revoke_earlier_sessions_and_activation_never_does(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a real schema: one identity with a company membership and a tenantless one, plus a peer in the company.
    await bootstrap_db.main()
    monkeypatch.setattr(get_settings(), "USER_SESSION_CACHE_TTL_SECONDS", 0)
    clear_row_memo()
    tenant_id, identity_id = uuid4(), uuid4()
    member_id, elsewhere_id, peer_id = uuid4(), uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Revocation', 'revocation', 'ultra')",
        {"tenant": tenant_id},
    )
    await schema_db.execute("INSERT INTO identities (id) VALUES (%(id)s)", {"id": identity_id})
    for user_id, identity, tenant in (
        (member_id, identity_id, tenant_id),
        (elsewhere_id, identity_id, None),
        (peer_id, None, tenant_id),
    ):
        await schema_db.execute(
            "INSERT INTO users (id, identity_id, tenant_id, display_name) VALUES (%(id)s, %(identity)s, %(tenant)s, 'QA')",
            {"id": user_id, "identity": identity, "tenant": tenant},
        )
    _ = await bootstrap_db.init_pool()

    async def generation(user_id: UUID) -> int:
        value = await user_dao.get_membership_generation(user_id)
        assert value is not None
        return value

    async def identity_generation() -> int:
        return int_from_row(
            await schema_db.fetchval("SELECT auth_generation FROM identities WHERE id = %(id)s", {"id": identity_id})
        )

    async def outcome(token: str, *, require_active: bool = True) -> int:
        clear_row_memo()
        try:
            _ = await load_user_from_access_token(token, require_active=require_active)
        except HTTPException as error:
            return error.status_code
        return 200

    identity_before = await identity_generation()
    first = await create_access_token(str(member_id), "member")
    elsewhere = await create_access_token(str(elsewhere_id), "member")
    assert await outcome(first) == 200
    assert await outcome(elsewhere) == 200
    member = await user_dao.get(member_id)
    assert member is not None

    # When the generic writer deactivates the membership, then reactivates it.
    at_start = await generation(member_id)
    _ = await user_dao.update(db_obj=member, obj_in={"is_active": False})
    deactivated = await generation(member_id)
    assert deactivated > at_start
    assert await outcome(first) == 401
    assert await outcome(first, require_active=False) == 401
    # Then repeating either write, which is no transition, leaves the generation where it was.
    _ = await user_dao.update(db_obj=member, obj_in={"is_active": False})
    _ = await user_dao.update(db_obj=member, obj_in={"is_active": True})
    _ = await user_dao.update(db_obj=member, obj_in={"is_active": True})
    assert await generation(member_id) == deactivated
    # And the earlier session stays dead, the other membership is untouched and a new session works.
    assert await outcome(first) == 401
    assert await outcome(elsewhere) == 200
    second = await create_access_token(str(member_id), "member")
    assert await outcome(second) == 200

    # When the tenant is disabled and enabled again, every deactivated member's earlier session dies.
    assert await user_dao.deactivate_for_tenant(tenant_id) == 2
    disabled = await generation(member_id)
    assert disabled > deactivated
    assert await generation(peer_id) > 0
    assert await user_dao.reactivate_for_tenant(tenant_id) == 2
    assert await generation(member_id) == disabled
    assert await outcome(second) == 401
    assert await outcome(elsewhere) == 200
    third = await create_access_token(str(member_id), "member")
    assert await outcome(third) == 200

    # When the last-admin guard writer deactivates a member that has an active peer.
    removed = await user_dao.deactivate_unless_last_active(member_id, role=UserRole.MEMBER, tenant_id=tenant_id)
    assert removed is not None
    assert await generation(member_id) > disabled
    assert await outcome(third) == 401
    # Then deactivating the already inactive membership again changes nothing.
    settled = await generation(member_id)
    assert await user_dao.deactivate_unless_last_active(member_id, role=UserRole.MEMBER, tenant_id=tenant_id) is None
    assert await generation(member_id) == settled

    # And no path touched the identity's credential generation, or a row that does not exist.
    assert await identity_generation() == identity_before
    assert await user_dao.get_membership_generation(uuid4()) is None


_LIMIT_ENV = {
    "DATABASE_STATEMENT_TIMEOUT_MS": "200",
    "DATABASE_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_MS": "5000",
    "DATABASE_DURABLE_POOL_MAX_SIZE": "3",
}
_SLOW_SECONDS = 1.0


@pytest.fixture
def db_limits(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Mapping[str, str]], None]]:
    def apply(env: Mapping[str, str]) -> None:
        for name in _LIMIT_ENV:
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()

    yield apply
    get_settings.cache_clear()


@dataclass(frozen=True, slots=True)
class _Checkout:
    pid: int
    limits: tuple[str, str]


async def _checkout(pool: EnginePool) -> _Checkout:
    async with pool.connection() as raw:
        db = DbConnection(raw)
        return _Checkout(
            int_from_row(await db.fetchval("SELECT pg_backend_pid()")),
            (
                str(await db.fetchval("SHOW statement_timeout")),
                str(await db.fetchval("SHOW idle_in_transaction_session_timeout")),
            ),
        )


@pytest.mark.parametrize(
    ("env", "limits", "durable_size"),
    [
        pytest.param({}, ("30s", "1min"), 4, id="defaults"),
        pytest.param(_LIMIT_ENV, ("200ms", "5s"), 3, id="configured"),
    ],
)
async def test_both_pools_apply_limits_on_fresh_reused_and_replaced_connections(
    schema_db: DbConnection,
    db_limits: Callable[[Mapping[str, str]], None],
    env: Mapping[str, str],
    limits: tuple[str, str],
    durable_size: int,
) -> None:
    # Given the main pool (one connection) and the durable pool opened under the environment's settings.
    db_limits(env)
    main = await bootstrap_db.init_pool()
    durable = await durable_pool()
    # Then the durable pool sizes itself from its own setting instead of copying the main pool.
    assert (main.max_size, durable.max_size) == (1, durable_size)
    for pool in (main, durable):
        # When the pool serves a fresh connection, the same one again, then a replacement after a drain.
        fresh = await _checkout(pool)
        reused = await _checkout(pool)
        await pool.drain()
        replaced = await _checkout(pool)
        # Then the server reports the configured limits on every one of them.
        assert fresh.pid == reused.pid != replaced.pid
        assert (fresh.limits, reused.limits, replaced.limits) == (limits, limits, limits)


_SLOW_SEED_TRIGGER = (
    "CREATE TABLE slow_seed_hits (hit integer NOT NULL)",
    (
        "CREATE FUNCTION slow_seed() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN PERFORM pg_sleep(1); INSERT INTO slow_seed_hits VALUES (1); RETURN NEW; END $$"
    ),
    "CREATE TRIGGER slow_seed BEFORE INSERT ON tavily_key_ring_state FOR EACH ROW EXECUTE FUNCTION slow_seed()",
)
_SEED_KEY_RING = "INSERT INTO tavily_key_ring_state (id) VALUES (1) ON CONFLICT (id) DO NOTHING"


async def test_bootstrap_completes_under_tiny_limit_while_a_baseline_statement_outlasts_it(
    schema_db: DbConnection, db_limits: Callable[[Mapping[str, str]], None]
) -> None:
    # Given a 200 ms statement limit, an initialized schema, and a trigger making the baseline's seed insert take 1 s.
    db_limits(_LIMIT_ENV)
    await bootstrap_db.main()
    for statement in _SLOW_SEED_TRIGGER:
        await schema_db.execute(statement)
    pool = await bootstrap_db.init_pool()
    with pytest.raises(QueryCanceled):
        async with pool.connection() as raw:
            await raw.execute(_SEED_KEY_RING)
    await close_pool()
    assert await schema_db.fetchall("SELECT hit FROM slow_seed_hits") == []
    # When bootstrap reruns over it.
    await bootstrap_db.main()
    # Then it completes, because the slow seed statement ran under the bootstrap override.
    assert await schema_db.fetchall("SELECT hit FROM slow_seed_hits") == [{"hit": 1}]


async def _slow_through_dao() -> None:
    async with connection_ctx() as db:
        await db.execute("SELECT pg_sleep(%s)", (_SLOW_SECONDS,))


async def _slow_through_pool() -> None:
    async with get_pool().connection() as raw:
        await raw.execute("SELECT pg_sleep(%s)", (_SLOW_SECONDS,))


@pytest.mark.parametrize("slow_route", [_slow_through_dao, _slow_through_pool], ids=["dao", "direct-checkout"])
async def test_cancelled_statement_is_a_retryable_503_through_the_real_app(
    schema_db: DbConnection,
    db_limits: Callable[[Mapping[str, str]], None],
    slow_route: Callable[[], object],
) -> None:
    # Given the real app on a pool with a 200 ms statement limit and a route sleeping 1 s.
    db_limits(_LIMIT_ENV)
    _ = await bootstrap_db.init_pool()
    routes = list(app.router.routes)
    app.add_api_route("/api/qa/slow", slow_route, methods=["GET"])
    try:
        # When the server cancels the statement.
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            cancelled = await client.get("/api/qa/slow")
            # Then the client is told to retry, and the pool keeps serving afterwards.
            health = await client.get("/api/health")
    finally:
        app.router.routes[:] = routes
    assert cancelled.status_code == 503
    assert int(cancelled.headers["Retry-After"]) > 0
    assert health.status_code == 200
    with pytest.raises(DbError) as raised:
        async with connection_ctx() as db:
            await db.execute("SELECT pg_sleep(%s)", (_SLOW_SECONDS,))
    assert isinstance(raised.value.orig, QueryCanceled)


# A rerun on every start must not queue for ACCESS EXCLUSIVE behind readers, and concurrent starts must not race.
_SCHEMA_OF = "SELECT current_schema()"
_REVOCATION_TRIGGERS = (
    ("agents", "revoke_openclaw_replies_on_transfer", "AFTER UPDATE OF creator_id, tenant_id"),
    ("chat_messages", "revoke_openclaw_replies_on_clear", "AFTER DELETE"),
)
_TRIGGER_ROWS = (
    "SELECT tgname, tgenabled, xmin::text AS version, pg_get_triggerdef(oid) AS definition FROM pg_trigger "
    "WHERE tgrelid IN ('agents'::regclass, 'chat_messages'::regclass) AND tgname LIKE 'revoke_openclaw_replies_on_%%' "
    "ORDER BY tgname"
)
_SCHEMA_TABLES = (
    "SELECT count(*) AS total, string_agg(quote_ident(relname), ', ') AS names FROM pg_class "
    "WHERE relnamespace = current_schema()::regnamespace AND relkind IN ('r', 'p')"
)
_HELD_BY_OTHERS = (
    "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation WHERE l.pid <> pg_backend_pid() "
    "AND l.mode = 'RowExclusiveLock' AND c.relnamespace = current_schema()::regnamespace AND c.relkind IN ('r', 'p')"
)


@asynccontextmanager
async def _peer(db: DbConnection) -> AsyncGenerator[DbConnection]:
    """A second real connection into the schema of ``db``, in a transaction that stays open until the block ends."""
    schema = await db.fetchval(_SCHEMA_OF)
    conninfo = make_conninfo(os.environ["BOOTSTRAP_TEST_DATABASE_URL"], options=f"-csearch_path={schema}")
    async with await AsyncConnection[DictRow].connect(conninfo, row_factory=dict_row) as raw:
        yield DbConnection(raw)


def _bounded_lock_waits(monkeypatch: pytest.MonkeyPatch, milliseconds: int) -> None:
    """One short attempt, so a lock wait the baseline should not have fails the run at once instead of retrying."""
    monkeypatch.setattr(bootstrap_db, "_LOCK_TIMEOUT_MS", milliseconds)
    monkeypatch.setattr(bootstrap_db, "_MAX_ATTEMPTS", 1)


async def test_a_rerun_completes_while_writers_hold_every_table(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a bootstrapped schema and another session holding ROW EXCLUSIVE, the lock every write takes, on all its tables.
    await bootstrap_db.main()
    _bounded_lock_waits(monkeypatch, 200)
    tables = await schema_db.fetchone(_SCHEMA_TABLES)
    assert tables is not None
    async with _peer(schema_db) as writer:
        await writer.execute(f"LOCK TABLE {tables['names']} IN ROW EXCLUSIVE MODE")
        assert await schema_db.fetchval(_HELD_BY_OTHERS) == tables["total"]
        # When the runner reruns, Then it completes: re-declaring an index, trigger or constraint that already exists
        # would have locked its table against writes, waited out the 200 ms bound and failed.
        with fail_after(10):
            await bootstrap_db.main()


async def test_a_rerun_completes_while_open_reads_hold_agents_and_chat_messages(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a bootstrapped schema and one open read on each table, held by other sessions.
    await bootstrap_db.main()
    _bounded_lock_waits(monkeypatch, 200)
    async with _peer(schema_db) as agents_reader, _peer(schema_db) as messages_reader:
        await agents_reader.fetchval("SELECT count(*) FROM agents")
        await messages_reader.fetchval("SELECT count(*) FROM chat_messages")
        readers = await schema_db.fetchval(
            "SELECT count(*) FROM pg_locks WHERE mode = 'AccessShareLock' AND pid <> pg_backend_pid() "
            "AND relation IN ('agents'::regclass, 'chat_messages'::regclass)"
        )
        assert readers == 2
        # When the runner reruns, Then it completes: a DROP TRIGGER would have waited out the 200 ms bound and failed.
        await bootstrap_db.main()


async def test_trigger_definitions_are_unchanged_and_a_rerun_does_not_rewrite_them(schema_db: DbConnection) -> None:
    # Given the bootstrapped schema.
    schema = await schema_db.fetchval(_SCHEMA_OF)
    await bootstrap_db.main()
    first = await schema_db.fetchall(_TRIGGER_ROWS)
    # Then both triggers carry the definition the baseline always gave them.
    assert [(row["tgname"], row["tgenabled"], row["definition"]) for row in first] == [
        (
            "revoke_openclaw_replies_on_clear",
            "O",
            (
                f"CREATE TRIGGER revoke_openclaw_replies_on_clear AFTER DELETE ON {schema}.chat_messages "
                "FOR EACH ROW EXECUTE FUNCTION revoke_openclaw_reply_bindings()"
            ),
        ),
        (
            "revoke_openclaw_replies_on_transfer",
            "O",
            (
                "CREATE TRIGGER revoke_openclaw_replies_on_transfer AFTER UPDATE OF creator_id, tenant_id "
                f"ON {schema}.agents FOR EACH ROW EXECUTE FUNCTION revoke_openclaw_reply_bindings()"
            ),
        ),
    ]
    # When the baseline reruns, Then it left the catalog rows alone: same versions, not dropped and recreated.
    await bootstrap_db.main()
    assert await schema_db.fetchall(_TRIGGER_ROWS) == first


_DELETION_INDEXES = {
    "ix_gateway_messages_reply_binding_id": "gateway_messages",
    "ix_gateway_messages_sender_agent_id": "gateway_messages",
    "ix_gateway_messages_sender_user_id": "gateway_messages",
    "ix_chat_sessions_peer_agent_id": "chat_sessions",
    "ix_chat_sessions_participant_id": "chat_sessions",
    "ix_chat_messages_user_id": "chat_messages",
    "ix_audit_logs_agent_id": "audit_logs",
    "ix_audit_logs_user_id": "audit_logs",
    "ix_approval_requests_agent_id": "approval_requests",
    "ix_personal_burst_inputs_chat_message_id": "personal_burst_inputs",
    "ix_personal_burst_inputs_notice_id": "personal_burst_inputs",
    "ix_personal_burst_batches_agent_id": "personal_burst_batches",
    "ix_personal_busy_notices_agent_id": "personal_busy_notices",
    "ix_agent_schedule_manual_runs_agent_id": "agent_schedule_manual_runs",
    "ix_agent_agent_relationships_target_agent_id": "agent_agent_relationships",
    "ix_agent_tools_tool_id": "agent_tools",
    "ix_tasks_origin_session_id": "tasks",
    "ix_user_tenant_onboardings_personal_assistant_agent_id": "user_tenant_onboardings",
    "ix_company_admission_applicant": "company_admission_requests",
    "ix_company_transfer_applicant": "company_transfer_requests",
}
_DELETION_INDEX_ROWS = (
    "SELECT i.relname AS name, t.relname AS tbl, i.oid::text AS oid, i.relfilenode::text AS filenode, "
    "pg_get_indexdef(i.oid) AS definition FROM pg_class i JOIN pg_index x ON x.indexrelid = i.oid "
    "JOIN pg_class t ON t.oid = x.indrelid WHERE i.relnamespace = current_schema()::regnamespace "
    "AND i.relname = ANY(%(names)s) ORDER BY i.relname"
)


async def test_deletion_indexes_exist_and_a_rerun_leaves_them_alone(schema_db: DbConnection) -> None:
    # Given the baseline bootstrapped once.
    await bootstrap_db.main()
    names = {"names": list(_DELETION_INDEXES)}
    first = await schema_db.fetchall(_DELETION_INDEX_ROWS, names)
    # Then every deletion index is a non-unique btree on its table, and only those on a nullable column are partial.
    assert {row["name"]: row["tbl"] for row in first} == _DELETION_INDEXES
    assert all(str(row["definition"]).startswith("CREATE INDEX ") for row in first)
    assert all(" USING btree (" in str(row["definition"]) for row in first)
    predicates = {row["name"]: str(row["definition"]).partition(" WHERE ")[2] for row in first}
    assert {name: predicate for name, predicate in predicates.items() if predicate} == {
        "ix_personal_burst_inputs_chat_message_id": "(chat_message_id IS NOT NULL)",
        "ix_personal_burst_inputs_notice_id": "(notice_id IS NOT NULL)",
        "ix_tasks_origin_session_id": "(origin_session_id IS NOT NULL)",
        "ix_user_tenant_onboardings_personal_assistant_agent_id": "(personal_assistant_agent_id IS NOT NULL)",
    }
    # When the baseline reruns, Then no index was dropped, rebuilt or replaced.
    await bootstrap_db.main()
    assert await schema_db.fetchall(_DELETION_INDEX_ROWS, names) == first


_HEARTBEAT_INDEX_ROWS = (
    "SELECT i.relname AS name, i.oid::text AS oid, x.indisvalid AS valid, pg_get_indexdef(i.oid) AS definition "
    "FROM pg_class i JOIN pg_index x ON x.indexrelid = i.oid WHERE x.indrelid = 'agents'::regclass "
    "AND i.relname LIKE 'ix_agents_heartbeat%%' ORDER BY i.relname"
)


async def test_heartbeat_indexes_are_partial_and_a_lost_one_is_rebuilt_without_rewriting_agents(
    schema_db: DbConnection,
) -> None:
    # Given the baseline bootstrapped once.
    await bootstrap_db.main()
    first = await schema_db.fetchall(_HEARTBEAT_INDEX_ROWS)
    # Then the due bound indexes the immutable UTC expression and the expiry bound indexes expires_at, both partial.
    assert [row["name"] for row in first] == ["ix_agents_heartbeat_due", "ix_agents_heartbeat_expiry"]
    due, expiry = (str(row["definition"]) for row in first)
    for token in ("last_heartbeat_at AT TIME ZONE 'UTC'", "heartbeat_interval_minutes", "'-infinity'", ", id) WHERE"):
        assert token in due, due
    assert ".agents USING btree (expires_at, id) WHERE" in expiry
    for definition in (due, expiry):
        for token in ("heartbeat_enabled IS TRUE", "is_expired IS FALSE", "'running'", "'idle'"):
            assert token in definition, definition
    # When the baseline reruns, Then neither index was rebuilt.
    await bootstrap_db.main()
    assert await schema_db.fetchall(_HEARTBEAT_INDEX_ROWS) == first
    # And when one is missing from a populated table, the rerun builds it again without rewriting the table.
    creator_id = uuid4()
    await schema_db.execute("INSERT INTO users (id, display_name) VALUES (%(id)s, 'Owner')", {"id": creator_id})
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(id)s, 'Idle', 'Populated', %(creator)s, 20, 5, 5, 'company', 'use', 240)",
        {"id": uuid4(), "creator": creator_id},
    )
    table_node = "SELECT pg_relation_filenode('agents')::bigint AS node"
    node = await schema_db.fetchval(table_node)
    await schema_db.execute("DROP INDEX ix_agents_heartbeat_due")
    await bootstrap_db.main()
    assert await schema_db.fetchval(table_node) == node
    rebuilt = await schema_db.fetchall(_HEARTBEAT_INDEX_ROWS)
    assert [(row["name"], row["definition"], row["valid"]) for row in rebuilt] == [
        (row["name"], row["definition"], True) for row in first
    ]


_SESSION_PAGE_INDEXES = (
    "ix_chat_sessions_agent_page",
    "ix_chat_sessions_agent_user_page",
    "ix_chat_sessions_last_message",
    "ix_chat_sessions_peer_page",
)


async def test_session_page_indexes_replace_the_old_one_and_keep_rows(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a populated database from before the ordered session indexes: only the old index exists.
    await bootstrap_db.main()
    names = {"names": list(_SESSION_PAGE_INDEXES)}
    fresh = await schema_db.fetchall(_DELETION_INDEX_ROWS, names)
    new = [name for name in _SESSION_PAGE_INDEXES if name != "ix_chat_sessions_last_message"]
    assert [row["name"] for row in fresh] == new
    creator_id, agent_id = uuid4(), uuid4()
    await schema_db.execute("INSERT INTO users (id, display_name) VALUES (%(id)s, 'Owner')", {"id": creator_id})
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(id)s, 'Busy', 'Populated', %(creator)s, 20, 5, 5, 'company', 'use', 240)",
        {"id": agent_id, "creator": creator_id},
    )
    await schema_db.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title, last_message_at) "
        "SELECT gen_random_uuid(), %(agent)s, %(user)s, 'Session ' || n, CASE WHEN n > 2 THEN now() END "
        "FROM generate_series(1, 5) n",
        {"agent": agent_id, "user": creator_id},
    )
    sessions = "SELECT * FROM chat_sessions ORDER BY id"
    kept = await schema_db.fetchall(sessions)
    for name in new:
        await schema_db.execute(f"DROP INDEX {name}")
    await schema_db.execute(
        "CREATE INDEX ix_chat_sessions_last_message ON chat_sessions (agent_id, last_message_at DESC)"
    )
    old = await schema_db.fetchall(_DELETION_INDEX_ROWS, names)
    _bounded_lock_waits(monkeypatch, 200)
    # When the runner meets a writer of the table, Then it gives up and only the old index is there.
    async with _peer(schema_db) as writer:
        await writer.execute("LOCK TABLE chat_sessions IN ROW EXCLUSIVE MODE")
        with fail_after(10), pytest.raises(LockNotAvailableError):
            await bootstrap_db.main()
    assert await schema_db.fetchall(_DELETION_INDEX_ROWS, names) == old
    # And when the writer is gone, Then the new indexes match a fresh database, the old one is gone, the rows are kept.
    await bootstrap_db.main()
    upgraded = await schema_db.fetchall(_DELETION_INDEX_ROWS, names)
    assert [(row["name"], row["definition"]) for row in upgraded] == [(row["name"], row["definition"]) for row in fresh]
    assert await schema_db.fetchall(sessions) == kept
    # And one more run rebuilds nothing.
    await bootstrap_db.main()
    assert await schema_db.fetchall(_DELETION_INDEX_ROWS, names) == upgraded


_RETIRED_INDEXES = {
    "ix_chat_messages_agent_id": "CREATE INDEX ix_chat_messages_agent_id ON chat_messages (agent_id)",
    "ix_chat_messages_conversation_id": (
        "CREATE INDEX ix_chat_messages_conversation_id ON chat_messages (conversation_id)"
    ),
    "ix_chat_sessions_agent_id": "CREATE INDEX ix_chat_sessions_agent_id ON chat_sessions (agent_id)",
    "ix_chat_sessions_is_primary": "CREATE INDEX ix_chat_sessions_is_primary ON chat_sessions (is_primary)",
    "ix_whatsapp_personal_agent": "CREATE INDEX ix_whatsapp_personal_agent ON whatsapp_personal_connections (agent_id)",
}
_KEPT_ROWS = (
    "SELECT 'chat_messages' AS tbl, id::text AS key, xmin::text AS version FROM chat_messages "
    "UNION ALL SELECT 'chat_sessions', id::text, xmin::text FROM chat_sessions "
    "UNION ALL SELECT 'whatsapp_personal_connections', config_id::text, xmin::text FROM whatsapp_personal_connections "
    "ORDER BY tbl, key"
)
_KEPT_INDEXES = (
    "SELECT i.relname AS name, i.oid::text AS oid, pg_get_indexdef(i.oid) AS definition FROM pg_class i "
    "JOIN pg_index x ON x.indexrelid = i.oid JOIN pg_class t ON t.oid = x.indrelid "
    "WHERE i.relnamespace = current_schema()::regnamespace AND i.relname <> ALL(%(names)s) "
    "AND t.relname IN ('chat_messages', 'chat_sessions', 'whatsapp_personal_connections') ORDER BY i.relname"
)
_UNINDEXED_CHAT_KEYS = (
    "SELECT c.conname FROM pg_constraint AS c WHERE c.contype = 'f' "
    "AND c.conrelid IN ('chat_messages'::regclass, 'chat_sessions'::regclass) AND NOT EXISTS "
    "(SELECT 1 FROM pg_index AS x WHERE x.indrelid = c.conrelid AND x.indpred IS NULL AND x.indkey[0] = c.conkey[1])"
)
_WHATSAPP_INDEXES = (
    "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
    "AND tablename = 'whatsapp_personal_connections' ORDER BY indexname"
)


async def test_retired_indexes_are_dropped_and_rows_are_kept(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a database from before the indexes were retired: rows in the three tables and all five indexes.
    await bootstrap_db.main()
    retired = {"names": list(_RETIRED_INDEXES)}
    assert await schema_db.fetchall(_DELETION_INDEX_ROWS, retired) == []
    agent = {"agent": await _approval_agent(schema_db)}
    await schema_db.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title) "
        "SELECT gen_random_uuid(), id, creator_id, 'Kept' FROM agents WHERE id = %(agent)s",
        agent,
    )
    await schema_db.execute(
        "INSERT INTO chat_messages (id, agent_id, user_id, role, content, conversation_id) "
        "SELECT gen_random_uuid(), id, creator_id, 'user', 'Kept', 'kept' FROM agents WHERE id = %(agent)s",
        agent,
    )
    await schema_db.execute(
        "INSERT INTO whatsapp_personal_connections "
        "(config_id, agent_id, tenant_id, owner_id, auth_epoch, generation, attempt_id) "
        "SELECT gen_random_uuid(), id, tenant_id, creator_id, gen_random_uuid(), gen_random_uuid(), "
        "gen_random_uuid() FROM agents WHERE id = %(agent)s",
        agent,
    )
    for statement in _RETIRED_INDEXES.values():
        await schema_db.execute(statement)
    rows = await schema_db.fetchall(_KEPT_ROWS)
    others = await schema_db.fetchall(_KEPT_INDEXES, retired)
    assert [row["tbl"] for row in rows] == ["chat_messages", "chat_sessions", "whatsapp_personal_connections"]
    _bounded_lock_waits(monkeypatch, 200)
    # When the runner meets an open read of a table it has to change, Then it gives up with all five in place.
    async with _peer(schema_db) as reader:
        await reader.fetchval("SELECT count(*) FROM chat_messages")
        with fail_after(10), pytest.raises(LockNotAvailableError):
            await bootstrap_db.main()
    present = await schema_db.fetchall(_DELETION_INDEX_ROWS, retired)
    assert [row["name"] for row in present] == list(_RETIRED_INDEXES)
    # And when the read has ended, Then the five are gone and every row and every other index is the one from before.
    await bootstrap_db.main()
    assert await schema_db.fetchall(_DELETION_INDEX_ROWS, retired) == []
    assert await schema_db.fetchall(_KEPT_ROWS) == rows
    assert await schema_db.fetchall(_KEPT_INDEXES, retired) == others
    # And one more run drops nothing: it completes while an open read holds all three tables.
    async with _peer(schema_db) as reader:
        await reader.fetchval(
            "SELECT (SELECT count(*) FROM chat_messages) + (SELECT count(*) FROM chat_sessions) "
            "+ (SELECT count(*) FROM whatsapp_personal_connections)"
        )
        with fail_after(10):
            await bootstrap_db.main()


async def test_the_information_table_all_companies_shared_is_dropped_and_accounts_are_kept(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a database from before the table was retired, with an entry that names the account that wrote it.
    await bootstrap_db.main()
    shared = "SELECT to_regclass('enterprise_info') IS NOT NULL"
    accounts = "SELECT id::text AS id, xmin::text AS version FROM users ORDER BY id"
    assert await schema_db.fetchval(shared) is False
    agent = await _approval_agent(schema_db)
    await schema_db.execute(
        "CREATE TABLE enterprise_info (id UUID NOT NULL, info_type VARCHAR(50) NOT NULL, content JSON NOT NULL, "
        "version INTEGER NOT NULL, visible_roles JSON NOT NULL, updated_by UUID, "
        "created_at TIMESTAMPTZ DEFAULT now() NOT NULL, updated_at TIMESTAMPTZ DEFAULT now() NOT NULL, "
        "PRIMARY KEY (id), UNIQUE (info_type), FOREIGN KEY (updated_by) REFERENCES users (id))"
    )
    await schema_db.execute(
        "INSERT INTO enterprise_info (id, info_type, content, version, visible_roles, updated_by) "
        "SELECT gen_random_uuid(), 'profile', '{}', 1, '[]', creator_id FROM agents WHERE id = %(agent)s",
        {"agent": agent},
    )
    kept = await schema_db.fetchall(accounts)
    assert len(kept) == 1
    _bounded_lock_waits(monkeypatch, 200)
    # When the runner meets an open read of the accounts, which the drop locks too, Then it gives up with the entry kept.
    async with _peer(schema_db) as reader:
        await reader.fetchval("SELECT count(*) FROM users")
        with fail_after(10), pytest.raises(LockNotAvailableError):
            await bootstrap_db.main()
    assert await schema_db.fetchval("SELECT count(*) FROM enterprise_info") == 1
    # And when the read has ended, Then the table is gone and the accounts are the ones from before.
    await bootstrap_db.main()
    assert await schema_db.fetchval(shared) is False
    assert await schema_db.fetchall(accounts) == kept
    # And one more run drops nothing: it completes while an open read holds the accounts.
    async with _peer(schema_db) as reader:
        await reader.fetchval("SELECT count(*) FROM users")
        with fail_after(10):
            await bootstrap_db.main()


async def test_retired_indexes_leave_every_key_served(schema_db: DbConnection) -> None:
    # Given a fresh database.
    await bootstrap_db.main()
    # Then every foreign key of the chat tables still leads a full index, so deleting a parent never scans them.
    assert await schema_db.fetchall(_UNINDEXED_CHAT_KEYS) == []
    # And one index alone, the unique constraint, finds an agent's WhatsApp connection.
    definitions = [str(row["indexdef"]) for row in await schema_db.fetchall(_WHATSAPP_INDEXES)]
    by_agent = [definition for definition in definitions if definition.endswith("(agent_id)")]
    assert len(by_agent) == 1, definitions
    assert by_agent[0].startswith("CREATE UNIQUE INDEX "), by_agent


_OLD_LEASE_INDEXES = ["ix_whatsapp_personal_live_leases", "ix_zalo_personal_live_leases"]
_NEW_LEASE_INDEXES = ["ix_whatsapp_personal_claimed", "ix_zalo_personal_claimed"]
_LEGACY_LEASE_INDEXES = (
    "DROP INDEX IF EXISTS ix_whatsapp_personal_claimed, ix_zalo_personal_claimed",
    (
        "CREATE INDEX IF NOT EXISTS ix_whatsapp_personal_live_leases ON whatsapp_personal_connections (lease_until) "
        "WHERE claim_token IS NOT NULL"
    ),
    (
        "CREATE INDEX IF NOT EXISTS ix_zalo_personal_live_leases ON zalo_personal_connections (lease_until) "
        "WHERE claim_token IS NOT NULL"
    ),
)
_ONE_CLAIMED_ONE_FREE = (
    (
        "INSERT INTO whatsapp_personal_connections (config_id, agent_id, tenant_id, owner_id, auth_epoch, generation, "
        "attempt_id, claim_token, lease_until) SELECT gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), "
        "gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), "
        "CASE WHEN n = 1 THEN gen_random_uuid() END, CASE WHEN n = 1 THEN now() END FROM generate_series(1, 2) AS n"
    ),
    (
        "INSERT INTO zalo_personal_connections (config_id, agent_id, tenant_id, owner_id, auth_epoch, generation, "
        "attempt_id, claim_token, lease_until) SELECT gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), "
        "gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), "
        "CASE WHEN n = 1 THEN gen_random_uuid() END, CASE WHEN n = 1 THEN now() END FROM generate_series(1, 2) AS n"
    ),
)
_CONNECTION_ROWS = (
    "SELECT 'whatsapp' AS bridge, config_id::text AS key, xmin::text AS version, claim_token IS NOT NULL AS claimed "
    "FROM whatsapp_personal_connections UNION ALL SELECT 'zalo_personal', config_id::text, xmin::text, "
    "claim_token IS NOT NULL FROM zalo_personal_connections ORDER BY bridge, claimed"
)
_CONNECTION_FILES = (
    "SELECT pg_relation_filenode('whatsapp_personal_connections')::bigint AS whatsapp, "
    "pg_relation_filenode('zalo_personal_connections')::bigint AS zalo_personal"
)


async def test_legacy_live_lease_indexes_are_replaced_and_connections_kept(schema_db: DbConnection) -> None:
    # Given a database whose lease indexes are keyed on lease_until, with a claimed and a free connection of each bridge.
    await bootstrap_db.main()
    for statement in (*_LEGACY_LEASE_INDEXES, *_ONE_CLAIMED_ONE_FREE):
        await schema_db.execute(statement)
    rows = await schema_db.fetchall(_CONNECTION_ROWS)
    files = await schema_db.fetchall(_CONNECTION_FILES)
    assert [(row["bridge"], row["claimed"]) for row in rows] == [
        ("whatsapp", False),
        ("whatsapp", True),
        ("zalo_personal", False),
        ("zalo_personal", True),
    ]
    # When bootstrap runs on it.
    await bootstrap_db.main()
    # Then only the new indexes are left, both on config_id for claimed rows, and neither table was rewritten.
    assert await schema_db.fetchall(_DELETION_INDEX_ROWS, {"names": _OLD_LEASE_INDEXES}) == []
    upgraded = await schema_db.fetchall(_DELETION_INDEX_ROWS, {"names": _NEW_LEASE_INDEXES})
    assert [row["name"] for row in upgraded] == _NEW_LEASE_INDEXES
    for row in upgraded:
        assert str(row["definition"]).endswith(" USING btree (config_id) WHERE (claim_token IS NOT NULL)"), row
    assert await schema_db.fetchall(_CONNECTION_ROWS) == rows
    assert await schema_db.fetchall(_CONNECTION_FILES) == files
    # And one more run rebuilds neither.
    await bootstrap_db.main()
    assert await schema_db.fetchall(_DELETION_INDEX_ROWS, {"names": _NEW_LEASE_INDEXES}) == upgraded


async def test_an_open_read_fails_the_lease_index_upgrade_with_nothing_half_applied(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the old lease indexes, and another session in the middle of reading the Zalo connections.
    await bootstrap_db.main()
    for statement in _LEGACY_LEASE_INDEXES:
        await schema_db.execute(statement)
    names = {"names": _OLD_LEASE_INDEXES + _NEW_LEASE_INDEXES}
    old = await schema_db.fetchall(_DELETION_INDEX_ROWS, names)
    assert [row["name"] for row in old] == _OLD_LEASE_INDEXES
    _bounded_lock_waits(monkeypatch, 200)
    async with _peer(schema_db) as reader:
        await reader.fetchval("SELECT count(*) FROM zalo_personal_connections")
        # When bootstrap runs, Then it gives up with both old indexes still there and no new one.
        with fail_after(10), pytest.raises(LockNotAvailableError):
            await bootstrap_db.main()
    assert await schema_db.fetchall(_DELETION_INDEX_ROWS, names) == old
    # And when the read has ended, Then the next run completes the upgrade.
    await bootstrap_db.main()
    assert [row["name"] for row in await schema_db.fetchall(_DELETION_INDEX_ROWS, names)] == _NEW_LEASE_INDEXES


_LIVE_CLAIM_INDEX_ROWS = (
    "SELECT i.relname AS name, i.oid::text AS oid, pg_relation_filenode(i.oid)::bigint AS node, "
    "x.indisvalid AS valid, pg_get_indexdef(i.oid) AS definition "
    "FROM pg_class i JOIN pg_index x ON x.indexrelid = i.oid WHERE x.indrelid = 'tasks'::regclass "
    "AND i.relname IN ('ix_tasks_lease_expires_at', 'ix_tasks_live_claims') ORDER BY i.relname"
)


async def test_the_live_claim_index_is_partial_beside_the_lease_index_and_a_rerun_leaves_both_alone(
    schema_db: DbConnection,
) -> None:
    # Given the baseline bootstrapped once.
    await bootstrap_db.main()
    first = await schema_db.fetchall(_LIVE_CLAIM_INDEX_ROWS)
    # Then the lease index is still there and the live-claim index is one partial btree in the supervisor's order.
    assert [row["name"] for row in first] == ["ix_tasks_lease_expires_at", "ix_tasks_live_claims"]
    live = str(first[1]["definition"])
    assert ".tasks USING btree (lease_expires_at, id) WHERE" in live
    for token in ("status = 'doing'", "claim_token IS NOT NULL"):
        assert token in live, live
    assert all(row["valid"] for row in first)
    # When the baseline reruns, Then neither index was dropped, rebuilt or replaced.
    await bootstrap_db.main()
    assert await schema_db.fetchall(_LIVE_CLAIM_INDEX_ROWS) == first


async def test_okr_collection_deliveries_follow_their_execution_and_a_rerun_manufactures_none(
    schema_db: DbConnection,
) -> None:
    # Given a bootstrapped schema holding executions from before: one finished long ago and one still waiting
    await bootstrap_db.main()
    tenant_id = await insert_tenant(schema_db)
    agent_id = await insert_agent(schema_db, tenant_id, await member(schema_db, tenant_id))
    trigger_id, finished, waiting = uuid4(), uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO agent_triggers (id, agent_id, name, type, config, reason, fire_count, cooldown_seconds) "
        "VALUES (%(id)s, %(agent)s, 'daily_okr_collection', 'cron', '{}', '', 0, 60)",
        {"id": trigger_id, "agent": agent_id},
    )
    for execution, status, finished_at in (
        (finished, "completed", datetime.now(UTC) - timedelta(days=90)),
        (waiting, "pending", None),
    ):
        await schema_db.execute(
            "INSERT INTO trigger_executions (id, trigger_id, agent_id, source, status, idempotency_key, payload, "
            "payload_text, finished_at) "
            "VALUES (%(id)s, %(trigger)s, %(agent)s, 'cron', %(status)s, %(key)s, '{}', '', %(finished_at)s)",
            {
                "id": execution,
                "trigger": trigger_id,
                "agent": agent_id,
                "status": status,
                "key": str(execution),
                "finished_at": finished_at,
            },
        )
    # When the baseline reruns over them, Then it manufactured no plan and no delivery for either
    await bootstrap_db.main()
    assert await schema_db.fetchval("SELECT count(*) FROM okr_collection_plans") == 0
    assert await schema_db.fetchval("SELECT count(*) FROM okr_collection_deliveries") == 0
    # And a delivery needs the plan of its execution, is one row per typed target, and has a known kind and state
    for execution in (finished, waiting):
        await schema_db.execute(
            "INSERT INTO okr_collection_plans (execution_id) VALUES (%(execution)s)", {"execution": execution}
        )
    insert = (
        "INSERT INTO okr_collection_deliveries (id, execution_id, target_kind, target_id, position, status) "
        "VALUES (gen_random_uuid(), %(execution)s, %(kind)s, %(target)s, 1, %(status)s)"
    )
    target = uuid4()
    for execution in (finished, waiting):
        await schema_db.execute(insert, {"execution": execution, "kind": "member", "target": target, "status": "sent"})
    with pytest.raises(UniqueViolationError):
        await schema_db.execute(insert, {"execution": waiting, "kind": "member", "target": target, "status": "sent"})
    await schema_db.execute(insert, {"execution": waiting, "kind": "agent", "target": target, "status": "pending"})
    for kind, status in (("team", "pending"), ("agent", "done")):
        with pytest.raises(CheckViolationError):
            await schema_db.execute(insert, {"execution": waiting, "kind": kind, "target": uuid4(), "status": status})
    with pytest.raises(ForeignKeyViolationError):
        await schema_db.execute(insert, {"execution": uuid4(), "kind": "member", "target": uuid4(), "status": "sent"})
    # When the baseline reruns over rows it did not write, Then they are not rewritten
    rows = "SELECT id, execution_id, xmin::text AS version FROM okr_collection_deliveries ORDER BY id"
    before = await schema_db.fetchall(rows)
    await bootstrap_db.main()
    assert await schema_db.fetchall(rows) == before
    # And retiring the finished execution takes its plan and deliveries with it, and the deleted trigger the rest
    await bootstrap_db.init_pool()
    assert await trigger_execution_dao.purge_finished_before(finished_before=datetime.now(UTC), limit=10) == 1
    plans = await schema_db.fetchall("SELECT execution_id FROM okr_collection_plans")
    assert [row["execution_id"] for row in plans] == [waiting]
    left = await schema_db.fetchall("SELECT DISTINCT execution_id FROM okr_collection_deliveries")
    assert [row["execution_id"] for row in left] == [waiting]
    await schema_db.execute("DELETE FROM agent_triggers WHERE id = %(id)s", {"id": trigger_id})
    assert await schema_db.fetchval("SELECT count(*) FROM okr_collection_plans") == 0
    assert await schema_db.fetchval("SELECT count(*) FROM okr_collection_deliveries") == 0


async def test_clearing_messages_revokes_bindings_only_for_a_canonical_session_id(schema_db: DbConnection) -> None:
    # Given a bootstrapped schema, a bound web session, and a bound agent transfer trigger left as defined.
    await bootstrap_db.main()
    tenant_id, user_id, agent_id, session_id = (uuid4() for _ in range(4))
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Clear', 'clear', 'ultra')",
        {"tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(user)s, %(tenant)s, 'Owner')",
        {"user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(agent)s, 'Clear', 'Clear', %(user)s, %(tenant)s, 1, 1, 1, 'company', 'use', 1)",
        {"agent": agent_id, "user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title, source_channel, is_primary) "
        "VALUES (%(session)s, %(agent)s, %(user)s, 'Conversation', 'web', TRUE)",
        {"session": session_id, "agent": agent_id, "user": user_id},
    )
    bound = "SELECT count(*) FROM openclaw_reply_bindings WHERE session_id = %(session)s"
    assert await schema_db.fetchval(
        "SELECT bind_openclaw_reply(%(agent)s, %(conversation)s)", {"agent": agent_id, "conversation": str(session_id)}
    )

    async def clear(conversation_id: str) -> None:
        await schema_db.execute(
            "INSERT INTO chat_messages (id, agent_id, user_id, role, content, conversation_id) "
            "VALUES (gen_random_uuid(), %(agent)s, %(user)s, 'user', 'Hello', %(conversation)s)",
            {"agent": agent_id, "user": user_id, "conversation": conversation_id},
        )
        await schema_db.execute(
            "DELETE FROM chat_messages WHERE conversation_id = %(conversation)s", {"conversation": conversation_id}
        )

    # When messages of a non-UUID conversation (feishu_ ids), an upper-case spelling of the UUID, and a malformed
    # UUID are deleted.
    for foreign in ("feishu_oc_0123456789abcdef", str(session_id).upper(), str(session_id)[:-1] + "g", ""):
        await clear(foreign)
        # Then each delete succeeds and the session keeps its binding.
        assert await schema_db.fetchval(bound, {"session": session_id}) == 1, foreign
    # When the session's own messages are deleted, Then its binding is revoked and the session remains.
    await clear(str(session_id))
    assert await schema_db.fetchval(bound, {"session": session_id}) == 0
    assert await schema_db.fetchval("SELECT count(*) FROM chat_sessions WHERE id = %(id)s", {"id": session_id}) == 1


_DAMAGE = {
    "dropped": ["DROP TRIGGER {name} ON {table}"],
    "disabled": ["ALTER TABLE {table} DISABLE TRIGGER {name}"],
    "redefined": [
        "DROP TRIGGER {name} ON {table}",
        "CREATE TRIGGER {name} {event} ON {table} FOR EACH STATEMENT EXECUTE FUNCTION revoke_openclaw_reply_bindings()",
    ],
}


@pytest.mark.parametrize("damage", _DAMAGE)
async def test_a_rerun_restores_a_trigger_that_is_missing_disabled_or_defined_differently(
    schema_db: DbConnection, damage: str
) -> None:
    # Given a bootstrapped schema whose two revocation triggers were then damaged.
    await bootstrap_db.main()
    intact = [(row["tgname"], row["tgenabled"], row["definition"]) for row in await schema_db.fetchall(_TRIGGER_ROWS)]
    for table, name, event in _REVOCATION_TRIGGERS:
        for statement in _DAMAGE[damage]:
            await schema_db.execute(statement.format(table=table, name=name, event=event))
    # When the baseline reruns.
    await bootstrap_db.main()
    # Then each trigger is back, enabled, with its original definition.
    restored = [(row["tgname"], row["tgenabled"], row["definition"]) for row in await schema_db.fetchall(_TRIGGER_ROWS)]
    assert restored == intact


async def test_two_concurrent_runs_on_an_empty_schema_both_succeed_one_after_the_other(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an empty schema, a pool for two runners, and a lock bound of 1 ms: a runner that set it before the advisory
    # lock would fail while queued, and one that took no advisory lock would never queue.
    schema = await schema_db.fetchval(_SCHEMA_OF)
    _ = await init_pool(
        conninfo=make_conninfo(os.environ["BOOTSTRAP_TEST_DATABASE_URL"], options=f"-csearch_path={schema}"),
        min_size=1,
        max_size=3,
    )
    _bounded_lock_waits(monkeypatch, 1)
    finished: list[str] = []

    async def run(name: str) -> None:
        await bootstrap_db._apply_sql_script(bootstrap_db.SCHEMA_BASELINE)
        finished.append(name)

    # When both start while a third session holds the bootstrap lock, and both are queued behind it.
    async with create_task_group() as runners, held_advisory_lock(schema_db, bootstrap_db._ADVISORY_LOCK_KEY):
        runners.start_soon(run, "first")
        runners.start_soon(run, "second")
        await wait_for_advisory_waiters(schema_db, 2)
        # And the lock is released, Then both finish.
    assert sorted(finished) == ["first", "second"]
    built = await schema_db.fetchall(_TRIGGER_ROWS)
    assert [row["tgname"] for row in built] == [name for _, name, _ in sorted(_REVOCATION_TRIGGERS, key=lambda t: t[1])]


async def test_a_foreign_lock_fails_the_run_within_the_bound_and_leaves_nothing_half_applied(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a bootstrapped schema missing system_settings, which the baseline creates long before it reaches agents.
    await bootstrap_db.main()
    await schema_db.execute("DROP TABLE system_settings")
    _bounded_lock_waits(monkeypatch, 200)
    absent = "SELECT count(*) FROM pg_tables WHERE schemaname = current_schema() AND tablename = 'system_settings'"
    # When another session holds ACCESS EXCLUSIVE on agents and the runner reaches it.
    async with _peer(schema_db) as foreign:
        await foreign.execute("LOCK TABLE agents IN ACCESS EXCLUSIVE MODE")
        with fail_after(10), pytest.raises(LockNotAvailableError) as failed:
            await bootstrap_db.main()
    # Then it gave up on the lock timeout, and the table it had already recreated was rolled back with the rest.
    assert getattr(failed.value.orig, "sqlstate", None) == "55P03"
    assert await schema_db.fetchval(absent) == 0
    # And once the foreign lock is gone, the same run applies cleanly.
    await bootstrap_db.main()
    assert await schema_db.fetchval(absent) == 1


async def test_the_lock_bound_lasts_only_as_long_as_the_runs_transaction(
    schema_db: DbConnection, tmp_path: Path
) -> None:
    # Given a baseline that records the lock bound it runs under, and a one-connection pool the run shares afterwards.
    probe = tmp_path / "bound.sql"
    _ = probe.write_text("CREATE TABLE bound_seen AS SELECT current_setting('lock_timeout') AS bound;\n")
    _ = await bootstrap_db.init_pool()
    # When the runner applies it.
    await bootstrap_db._apply_sql_script(probe)
    # Then the statements ran under the bound, and the next checkout of that same connection has none.
    assert await schema_db.fetchval("SELECT bound FROM bound_seen") == f"{bootstrap_db._LOCK_TIMEOUT_MS // 1000}s"
    async with connection_ctx() as db:
        assert await db.fetchval("SHOW lock_timeout") == "0"


_TRANSCRIPT_COLUMNS = (
    "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema() "
    "AND table_name IN ('personal_burst_batches', 'personal_busy_notices') "
    "AND column_name IN ('transcript_session_id', 'shared_session_id') ORDER BY table_name, column_name"
)
_TRANSCRIPT_INDEXES = (
    "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema() "
    "AND indexname IN ('ix_personal_burst_batches_open', 'ix_personal_busy_notices_cooldown') ORDER BY indexname"
)


async def test_reply_binding_accepts_only_web_sessions_and_burst_tables_name_the_transcript(
    schema_db: DbConnection,
) -> None:
    # Given a fresh schema bootstrapped twice, with an owner's canonical web session and a legacy 'shared' row.
    await bootstrap_db.main()
    await bootstrap_db.main()
    tenant_id, user_id, agent_id, canonical_id, shared_id = (uuid4() for _ in range(5))
    await schema_db.execute(
        "INSERT INTO tenants (id, name, slug, tier) VALUES (%(tenant)s, 'Lane', 'lane', 'ultra')", {"tenant": tenant_id}
    )
    await schema_db.execute(
        "INSERT INTO users (id, tenant_id, display_name) VALUES (%(user)s, %(tenant)s, 'Owner')",
        {"user": user_id, "tenant": tenant_id},
    )
    await schema_db.execute(
        "INSERT INTO agents (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
        "VALUES (%(agent)s, 'Lane', 'Lane', %(user)s, %(tenant)s, 1, 1, 1, 'company', 'use', 1)",
        {"agent": agent_id, "user": user_id, "tenant": tenant_id},
    )
    for session_id, channel in ((canonical_id, "web"), (shared_id, "shared")):
        await schema_db.execute(
            "INSERT INTO chat_sessions (id, agent_id, user_id, title, source_channel, is_primary) "
            "VALUES (%(session)s, %(agent)s, %(user)s, 'Conversation', %(channel)s, TRUE)",
            {"session": session_id, "agent": agent_id, "user": user_id, "channel": channel},
        )
    bind = "SELECT bind_openclaw_reply(%(agent)s, %(conversation)s)"
    # When each session is bound for a native reply.
    bound = await schema_db.fetchval(bind, {"agent": agent_id, "conversation": str(canonical_id)})
    refused = await schema_db.fetchval(bind, {"agent": agent_id, "conversation": str(shared_id)})
    # Then only the web session gets a binding, owned by its user.
    assert isinstance(bound, UUID)
    assert refused is None
    assert await schema_db.fetchall("SELECT id, session_id, user_id FROM openclaw_reply_bindings") == [
        {"id": bound, "session_id": canonical_id, "user_id": user_id}
    ]
    # And the burst and notice tables name the transcript session, in their columns and their indexes.
    columns = await schema_db.fetchall(_TRANSCRIPT_COLUMNS)
    assert columns == [
        {"table_name": "personal_burst_batches", "column_name": "transcript_session_id"},
        {"table_name": "personal_busy_notices", "column_name": "transcript_session_id"},
    ]
    indexes = await schema_db.fetchall(_TRANSCRIPT_INDEXES)
    assert [row["indexname"] for row in indexes] == [
        "ix_personal_burst_batches_open",
        "ix_personal_busy_notices_cooldown",
    ]
    assert all("transcript_session_id" in str(row["indexdef"]) for row in indexes)
    # And a rerun changes none of it.
    await bootstrap_db.main()
    assert await schema_db.fetchval(bind, {"agent": agent_id, "conversation": str(canonical_id)}) == bound
    assert await schema_db.fetchval(bind, {"agent": agent_id, "conversation": str(shared_id)}) is None
    assert await schema_db.fetchall(_TRANSCRIPT_COLUMNS) == columns
    assert await schema_db.fetchall(_TRANSCRIPT_INDEXES) == indexes


async def test_workspace_revisions_keep_the_omitted_content_marker_through_the_dao(schema_db: DbConnection) -> None:
    # Given a fresh baseline with an agent.
    await bootstrap_db.main()
    user_id, agent_id = uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO users (id, display_name, quota_message_limit) VALUES (%(id)s, 'Revision QA', 1)", {"id": user_id}
    )
    await schema_db.execute(
        "INSERT INTO agents (id, name, creator_id, role_description, max_triggers, min_poll_interval_min, "
        "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) VALUES (%(id)s, "
        "'Revision QA', %(user)s, '', 20, 5, 5, 'private', 'use', 240)",
        {"id": agent_id, "user": user_id},
    )
    _ = await bootstrap_db.init_pool()

    async def record(path: str, operation: str, before: str | None, after: str | None, *, omitted: bool) -> UUID:
        revision = await workspace_collaboration.record_revision(
            agent_id=agent_id,
            path=path,
            operation=operation,
            actor_type="user",
            actor_id=user_id,
            before_content=before,
            after_content=after,
            content_omitted=omitted,
        )
        assert revision is not None
        return revision.id

    # When an ordinary write, a delete of a file too large to store, and an overwrite that changed nothing stored
    # are recorded.
    ordinary = await record("workspace/a.txt", "write", "old", "new", omitted=False)
    deleted = await record("workspace/big.log", "delete", None, None, omitted=True)
    overwritten = await record("workspace/big.log", "write", None, "small", omitted=True)
    # Then the marker is stored per row, defaults to false, and reads back through the DAO.
    stored = {
        row["id"]: row["content_omitted"]
        for row in await schema_db.fetchall("SELECT id, content_omitted FROM workspace_file_revisions")
    }
    assert stored == {ordinary: False, deleted: True, overwritten: True}
    revision = await workspace_file_revision_dao.get_for_agent(deleted, agent_id)
    assert revision is not None
    assert (revision.content_omitted, revision.before_content, revision.after_content) == (True, None, None)
    listed = await workspace_file_revision_dao.list_for_path(agent_id, "workspace/big.log")
    assert {row.id: row.content_omitted for row in listed} == {deleted: True, overwritten: True}
    # And a rerun of the baseline keeps the data and the marker.
    await bootstrap_db.main()
    _ = await bootstrap_db.init_pool()
    assert await workspace_file_revision_dao.get_for_agent(ordinary, agent_id) is not None
    assert await schema_db.fetchval("SELECT count(*) FROM workspace_file_revisions WHERE content_omitted") == 2


def plan_text(rows: list[Row]) -> str:
    return "\n".join(str(row["QUERY PLAN"]) for row in rows)


@contextmanager
def recorded_reads(
    monkeypatch: pytest.MonkeyPatch, method: Literal["fetchone", "fetchall"]
) -> Generator[list[tuple[str, Params]]]:
    """Record the statement and parameters of every ``DbConnection`` read of one kind inside the block."""
    captured: list[tuple[str, Params]] = []
    original = getattr(DbConnection, method)

    async def spy(self: DbConnection, query: str, params: Params = None) -> object:
        captured.append((query, params))
        return await original(self, query, params)

    with monkeypatch.context() as patch:
        patch.setattr(DbConnection, method, spy)
        yield captured


async def test_identity_email_lookups_use_the_lowercase_index(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an identity whose address is stored with capitals.
    await bootstrap_db.main()
    _ = await bootstrap_db.init_pool()
    identity = await identity_dao.create(obj_in={"email": "Anna.Smith@Example.com"})

    # When both email lookups search for it in lower case.
    with recorded_reads(monkeypatch, "fetchone") as captured:
        by_identifier = await identity_dao.get_by_login_identifier("anna.smith@example.com")
        by_email = await identity_dao.get_by_email("anna.smith@example.com")

    # Then each finds it, and the one statement each sent can use the lowercase index.
    assert by_identifier is not None
    assert by_identifier.id == identity.id
    assert by_email is not None
    assert by_email.id == identity.id
    assert len(captured) == 2
    # The planner prefers a sequential scan of a one-row table, so sequential scans are off.
    await schema_db.execute("SET enable_seqscan = off")
    for query, params in captured:
        rows = await schema_db.fetchall("EXPLAIN (COSTS OFF) " + query, params)
        assert "ix_identities_email_lower" in plan_text(rows)


async def test_bootstrap_indexes_addresses_that_differ_only_in_case(schema_db: DbConnection) -> None:
    # Given an older database: no lowercase index, and two addresses that differ only in case.
    await bootstrap_db.main()
    await schema_db.execute("DROP INDEX ix_identities_email_lower")
    await schema_db.execute(
        "INSERT INTO identities (id, email) VALUES (gen_random_uuid(), 'Anna@example.com'), "
        "(gen_random_uuid(), 'anna@example.com')"
    )
    rows_query = "SELECT * FROM identities ORDER BY email"
    before = await schema_db.fetchall(rows_query)
    assert len(before) == 2

    # When bootstrap runs over it.
    await bootstrap_db.main()

    # Then both rows are unchanged, and only the index on the stored spelling is unique.
    assert await schema_db.fetchall(rows_query) == before
    indexes = await schema_db.fetchall(
        "SELECT i.relname AS name, x.indisunique AS is_unique FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid "
        "WHERE i.relnamespace = current_schema()::regnamespace AND i.relname = ANY(%(names)s)",
        {"names": ["ix_identities_email", "ix_identities_email_lower"]},
    )
    assert {row["name"]: row["is_unique"] for row in indexes} == {
        "ix_identities_email": True,
        "ix_identities_email_lower": False,
    }


async def test_skill_file_index_is_built_over_duplicate_paths_and_a_rerun_leaves_it_alone(
    schema_db: DbConnection,
) -> None:
    # Given an older database: no skill file index, and one skill that holds the same path twice.
    await bootstrap_db.main()
    await schema_db.execute("DROP INDEX ix_skill_files_skill_path")
    skill_id = uuid4()
    await schema_db.execute(
        "INSERT INTO skills (id, name, description, category, icon, folder_name, is_builtin, is_default) "
        "VALUES (%(id)s, 'Notes', '', 'custom', 'x', 'notes', false, false)",
        {"id": skill_id},
    )
    await schema_db.execute(
        "INSERT INTO skill_files (id, skill_id, path, content) VALUES "
        "(gen_random_uuid(), %(skill)s, 'SKILL.md', 'first'), (gen_random_uuid(), %(skill)s, 'SKILL.md', 'second')",
        {"skill": skill_id},
    )
    rows_query = "SELECT * FROM skill_files ORDER BY content"
    files = await schema_db.fetchall(rows_query)
    assert len(files) == 2

    # When bootstrap runs over it.
    await bootstrap_db.main()

    # Then it builds the index, not unique and with no extra columns, and keeps both files.
    names = {"names": ["ix_skill_files_skill_path"]}
    built = await schema_db.fetchall(_DELETION_INDEX_ROWS, names)
    assert len(built) == 1
    definition = str(built[0]["definition"])
    assert definition.startswith("CREATE INDEX ")
    assert definition.endswith("USING btree (skill_id, path)")
    assert await schema_db.fetchall(rows_query) == files
    # And a rerun leaves it alone.
    await bootstrap_db.main()
    assert await schema_db.fetchall(_DELETION_INDEX_ROWS, names) == built
    # And the DAO still stores a repeated path and returns every file.
    _ = await bootstrap_db.init_pool()
    await skill_dao.replace_files(skill_id, [("SKILL.md", "third"), ("SKILL.md", "fourth")])
    stored = await skill_file_dao.list_for_skill(skill_id)
    assert sorted((file.path, file.content) for file in stored) == [("SKILL.md", "fourth"), ("SKILL.md", "third")]


async def test_listing_one_skills_files_uses_the_skill_file_index(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given 400 skills of ten files each, with collected statistics.
    await bootstrap_db.main()
    _ = await bootstrap_db.init_pool()
    await schema_db.execute(
        "INSERT INTO skills (id, name, description, category, icon, folder_name, is_builtin, is_default) "
        "SELECT gen_random_uuid(), 'skill-' || n, '', 'custom', 'x', 'skill-' || n, false, false "
        "FROM generate_series(1, 400) n"
    )
    await schema_db.execute(
        "INSERT INTO skill_files (id, skill_id, path, content) "
        "SELECT gen_random_uuid(), s.id, 'docs/' || lpad(n::text, 2, '0') || '.md', repeat('x', 500) "
        "FROM skills s CROSS JOIN generate_series(1, 10) n"
    )
    await schema_db.execute("ANALYZE skill_files")
    skill_id = await schema_db.fetchval("SELECT id FROM skills WHERE name = 'skill-1'")
    assert isinstance(skill_id, UUID)

    # When the DAO lists the files of one skill.
    with recorded_reads(monkeypatch, "fetchall") as captured:
        files = await skill_file_dao.list_for_skill(skill_id)

    # Then it returns all ten in path order, with one statement.
    assert [file.path for file in files] == [f"docs/{n:02d}.md" for n in range(1, 11)]
    assert len(captured) == 1
    query, params = captured[0]
    # And with the default planner settings that statement reads them through the index.
    plan = plan_text(await schema_db.fetchall(f"EXPLAIN (COSTS OFF) {query}", params))
    assert "ix_skill_files_skill_path" in plan
    assert "Seq Scan" not in plan
    # And without bitmap scans the index supplies the path order, so nothing sorts.
    async with schema_db.raw.transaction():
        await schema_db.execute("SET LOCAL enable_bitmapscan = off")
        rows = await schema_db.fetchall(f"EXPLAIN (COSTS OFF) {query}", params)
    plan = plan_text(rows)
    assert "Index Scan using ix_skill_files_skill_path" in plan
    assert "Sort" not in plan


async def test_org_member_user_index_is_partial_and_a_rerun_leaves_it_alone(schema_db: DbConnection) -> None:
    # Given an older database: no member index by user, and one member with an account and one without.
    await bootstrap_db.main()
    await schema_db.execute("DROP INDEX ix_org_members_user_tenant")
    await schema_db.execute(
        "INSERT INTO org_members (id, name, title, status, user_id) VALUES "
        "(gen_random_uuid(), 'Linked', '', 'active', gen_random_uuid()), "
        "(gen_random_uuid(), 'Unlinked', '', 'active', NULL)"
    )
    rows_query = "SELECT * FROM org_members ORDER BY name"
    members = await schema_db.fetchall(rows_query)
    assert len(members) == 2

    # When bootstrap runs over it.
    await bootstrap_db.main()

    # Then it builds the partial index, not unique, and keeps both members.
    names = {"names": ["ix_org_members_user_tenant"]}
    built = await schema_db.fetchall(_DELETION_INDEX_ROWS, names)
    assert len(built) == 1
    definition = str(built[0]["definition"])
    assert definition.startswith("CREATE INDEX ")
    assert definition.endswith("USING btree (user_id, tenant_id) WHERE (user_id IS NOT NULL)")
    assert await schema_db.fetchall(rows_query) == members
    # And a rerun leaves it alone.
    await bootstrap_db.main()
    assert await schema_db.fetchall(_DELETION_INDEX_ROWS, names) == built


async def test_org_member_lookup_by_user_and_provider_uses_the_user_index(
    schema_db: DbConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given 4,000 members of one provider, half of them linked to an account.
    await bootstrap_db.main()
    _ = await bootstrap_db.init_pool()
    provider_id, user_id = uuid4(), uuid4()
    await schema_db.execute(
        "INSERT INTO org_members (id, name, title, status, provider_id, user_id) "
        "SELECT gen_random_uuid(), 'Member ' || n, '', 'active', %(provider)s, "
        "CASE WHEN n <= 2000 THEN gen_random_uuid() END "
        "FROM generate_series(1, 4000) n",
        {"provider": provider_id},
    )
    # And one more user with a member for that provider and one for another, neither in a company.
    wanted = await org_member_dao.create(obj_in={"name": "Wanted", "provider_id": provider_id, "user_id": user_id})
    _ = await org_member_dao.create(obj_in={"name": "Elsewhere", "provider_id": uuid4(), "user_id": user_id})
    await schema_db.execute("ANALYZE org_members")

    # When the DAO looks the user up for that provider.
    with recorded_reads(monkeypatch, "fetchall") as captured:
        found = await org_member_dao.list_by_user_and_provider(user_id, provider_id)

    # Then it returns only the member of that provider, with one statement.
    assert [row.id for row in found] == [wanted.id]
    assert len(captured) == 1
    query, params = captured[0]
    # And with the default planner settings that statement reads through the index by user.
    plan = plan_text(await schema_db.fetchall(f"EXPLAIN (COSTS OFF) {query}", params))
    assert "ix_org_members_user_tenant" in plan
    assert "Seq Scan" not in plan
