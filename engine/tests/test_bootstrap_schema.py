"""Contract tests for the greenfield schema baseline."""

from __future__ import annotations

import re
from pathlib import Path

from app.scripts.bootstrap_db import _statement_bodies

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "scripts" / "schema_baseline.sql"


def test_baseline_defines_every_referenced_enum() -> None:
    sql = BASELINE.read_text(encoding="utf-8")
    used = set(re.findall(r"\b([a-z_]+_enum)\b", sql))
    created = set(re.findall(r"CREATE TYPE\s+([a-z_]+_enum)\s+AS ENUM", sql))
    assert used, "baseline should reference enum types"
    assert used <= created, f"enums used without CREATE TYPE: {sorted(used - created)}"


def test_llm_models_fk_is_deferred_until_tenants_exist() -> None:
    sql = BASELINE.read_text(encoding="utf-8")
    tenants_at = sql.find("CREATE TABLE IF NOT EXISTS tenants")
    llm_at = sql.find("CREATE TABLE IF NOT EXISTS llm_models")
    fk_at = sql.find("llm_models_tenant_id_fkey")
    assert 0 <= llm_at < tenants_at < fk_at


def test_users_persist_genesis_flag() -> None:
    sql = BASELINE.read_text(encoding="utf-8")
    start = sql.find("CREATE TABLE IF NOT EXISTS users")
    end = sql.find("CREATE TABLE IF NOT EXISTS", start + 10)
    block = sql[start:end]
    assert "is_genesis BOOLEAN NOT NULL DEFAULT false" in block
    idx_at = sql.find("ux_users_genesis_platform_admin")
    assert 0 <= start < idx_at


def test_tenant_not_null_columns_have_defaults() -> None:
    sql = BASELINE.read_text(encoding="utf-8")
    start = sql.find("CREATE TABLE IF NOT EXISTS tenants")
    end = sql.find("CREATE TABLE IF NOT EXISTS", start + 10)
    block = sql[start:end]
    for column in (
        "is_active BOOLEAN NOT NULL DEFAULT true",
        "default_message_limit INTEGER NOT NULL DEFAULT 50",
        "sso_enabled BOOLEAN NOT NULL DEFAULT false",
        "a2a_async_enabled BOOLEAN NOT NULL DEFAULT true",
        "is_system BOOLEAN NOT NULL DEFAULT false",
        "is_default_end_user_org BOOLEAN NOT NULL DEFAULT false",
        "default_fallback_model_id UUID",
    ):
        assert column in block, column
    assert "CREATE TABLE IF NOT EXISTS tenant_email_domains" in sql
    assert "ux_tenants_default_end_user_org" in sql
    assert "ux_tenant_email_domains_domain" in sql
    assert "ux_users_identity_single_tenant" in sql
    assert "WHEN unique_violation THEN" not in sql


def test_baseline_defines_openclaw_routing_columns() -> None:
    sql = BASELINE.read_text(encoding="utf-8")
    start = sql.find("CREATE TABLE IF NOT EXISTS gateway_messages")
    end = sql.find("CREATE TABLE IF NOT EXISTS", start + 10)
    block = sql[start:end]
    assert "selected_slot VARCHAR(20)" in block
    assert "guest_model_ref VARCHAR(200)" in block
    assert "routing_reason VARCHAR(40)" in block


def test_baseline_defaults_agents_to_openclaw() -> None:
    sql = BASELINE.read_text(encoding="utf-8")
    assert "agent_type VARCHAR(20) NOT NULL DEFAULT 'openclaw'" in sql


def test_baseline_defines_subscription_columns() -> None:
    sql = BASELINE.read_text(encoding="utf-8")
    start = sql.find("CREATE TABLE IF NOT EXISTS llm_models")
    end = sql.find("CREATE TABLE IF NOT EXISTS", start + 10)
    block = sql[start:end]
    assert "api_key_encrypted TEXT NOT NULL" in block
    assert "auth_kind VARCHAR(32) NOT NULL DEFAULT 'api_key'" in block
    assert "refresh_token_encrypted TEXT" in block
    assert "oauth_account_id VARCHAR(128)" in block
    assert "ux_llm_models_tenant_grok_subscription" in sql
    assert "ux_llm_models_tenant_chatgpt_subscription" in sql


def test_hot_path_indexes_are_declared() -> None:
    sql = BASELINE.read_text(encoding="utf-8")
    for name in (
        "ix_agents_tenant_id",
        "ix_agents_creator_id",
        "ix_agents_api_key_hash",
        "ix_agents_heartbeat_due",
        "ix_agents_heartbeat_expiry",
        "ix_agent_tools_agent_id",
        "ix_agent_permissions_agent_id",
        "ix_agent_permissions_user_scope",
        "ix_users_tenant_id",
        "ux_users_genesis_platform_admin",
        "ux_users_genesis_org_admin",
        "ux_users_identity_single_tenant",
        "ix_tools_tenant_source",
        "ix_chat_messages_conv_created",
        "ix_chat_sessions_agent_page",
        "ix_chat_sessions_agent_user_page",
        "ix_chat_sessions_peer_page",
        "ix_tenants_name_tsv",
        "ix_identities_email_lower",
        "ix_skill_files_skill_path",
        "ix_org_members_user_tenant",
        "ix_whatsapp_personal_sends_in_flight",
        "ix_zalo_personal_sends_in_flight",
        "ix_zalo_personal_media_sends_in_flight",
        "ix_whatsapp_personal_claimed",
        "ix_zalo_personal_claimed",
        "ix_personal_burst_inputs_chat_message_id",
        "ix_personal_burst_inputs_notice_id",
        "ix_personal_burst_batches_agent_id",
        "ix_personal_busy_notices_agent_id",
        "ix_agent_schedule_manual_runs_agent_id",
        "ix_agent_agent_relationships_target_agent_id",
        "ix_agent_tools_tool_id",
        "ix_tasks_origin_session_id",
        "ix_user_tenant_onboardings_personal_assistant_agent_id",
        "ix_company_admission_applicant",
        "ix_company_transfer_applicant",
    ):
        assert name in sql, name


def test_retired_indexes_are_dropped_and_never_declared() -> None:
    # Given the baseline, which every start reruns against databases of every age.
    sql = BASELINE.read_text(encoding="utf-8")
    # Then each retired index is removed from an older database and no statement brings it back.
    for name in (
        "ix_chat_messages_conversation_id",
        "ix_chat_messages_agent_id",
        "ix_chat_sessions_agent_id",
        "ix_chat_sessions_is_primary",
        "ix_whatsapp_personal_agent",
    ):
        assert f"SELECT pg_temp.baseline_drop_index('{name}');" in sql, name
        assert not re.search(rf"INDEX IF NOT EXISTS {name}\b", sql), name


def test_old_lease_indexes_are_dropped_before_the_new_ones_are_built() -> None:
    # Given the baseline, whose statements run in order inside one transaction.
    sql = BASELINE.read_text(encoding="utf-8")
    # Then both drops come first: a bridge tick reads its row before it updates it, so a run that blocked writers
    # to build an index and then asked for the drop lock could deadlock with that tick.
    last_drop = max(
        sql.index(f"SELECT pg_temp.baseline_drop_index('{name}');")
        for name in ("ix_whatsapp_personal_live_leases", "ix_zalo_personal_live_leases")
    )
    first_build = min(
        sql.index(f"INDEX IF NOT EXISTS {name}")
        for name in ("ix_whatsapp_personal_claimed", "ix_zalo_personal_claimed")
    )
    assert last_drop < first_build


def test_statement_bodies_keeps_semicolon_inside_comment() -> None:
    sql = (
        "-- Do not rely on Alembic; this file is the source of truth.\n"
        "CREATE TABLE IF NOT EXISTS identities (id UUID NOT NULL);\n"
    )
    bodies = _statement_bodies(sql)
    assert bodies == ["CREATE TABLE IF NOT EXISTS identities (id UUID NOT NULL)"]


def test_statement_bodies_keeps_dollar_quoted_do_blocks() -> None:
    sql = (
        "DO $$ BEGIN CREATE TYPE im_provider_enum AS ENUM ('feishu', 'wecom'); "
        "EXCEPTION WHEN duplicate_object THEN NULL; END $$;\n"
        "CREATE TABLE IF NOT EXISTS identities (id UUID NOT NULL);\n"
    )
    bodies = _statement_bodies(sql)
    assert len(bodies) == 2
    assert bodies[0].startswith("DO $$ BEGIN CREATE TYPE im_provider_enum")
    assert bodies[0].endswith("END $$")
    assert bodies[1].startswith("CREATE TABLE IF NOT EXISTS identities")


def test_statement_bodies_skips_transaction_wrappers() -> None:
    sql = "BEGIN;\nCREATE TABLE IF NOT EXISTS t (id UUID);\nCOMMIT;\n"
    assert _statement_bodies(sql) == ["CREATE TABLE IF NOT EXISTS t (id UUID)"]


def test_baseline_splits_into_complete_statements() -> None:
    sql = BASELINE.read_text(encoding="utf-8")
    bodies = _statement_bodies(sql)
    assert bodies, "baseline should produce statements"
    assert all(not body.startswith("this file") for body in bodies)
    assert all(not body.upper().startswith("EXCEPTION") for body in bodies)
    assert all(not body.upper().startswith(("BEGIN", "COMMIT", "END $$")) for body in bodies)
    do_blocks = [body for body in bodies if body.lstrip().startswith("DO $$")]
    assert do_blocks, "baseline should include DO $$ enum/constraint blocks"
    assert all(body.rstrip().endswith("$$") for body in do_blocks)


def test_schedule_timezone_defaults_to_utc() -> None:
    # Given the fresh-install schedule statement.
    sql = BASELINE.read_text(encoding="utf-8")
    # When bootstrap parses the table definition.
    statement = next(
        body for body in _statement_bodies(sql) if body.startswith("CREATE TABLE IF NOT EXISTS agent_schedules")
    )
    # Then omitted timezone values persist as UTC, not the database host zone.
    assert "timezone TEXT NOT NULL DEFAULT 'UTC'" in statement


def test_department_memberships_allow_distinct_department_pairs() -> None:
    # Given the fresh-install membership statement.
    sql = BASELINE.read_text(encoding="utf-8")
    # When bootstrap parses the table definition.
    statement = next(
        body
        for body in _statement_bodies(sql)
        if body.startswith("CREATE TABLE IF NOT EXISTS local_department_memberships")
    )
    # Then uniqueness applies to a membership, not the user's whole department set.
    assert "PRIMARY KEY (user_id, department_id)" in statement
    assert "user_id UUID PRIMARY KEY" not in statement


def test_baseline_defines_openclaw_upgrade_journal_and_image_pin() -> None:
    sql = BASELINE.read_text(encoding="utf-8")
    assert "openclaw_image_id VARCHAR(200)" in sql
    assert (
        "ux_openclaw_update_runs_active_agent ON openclaw_update_runs (agent_id) WHERE state IN ('pending', 'cutover')"
        in sql
    )
    assert (
        "ux_openclaw_update_runs_succeeded ON openclaw_update_runs (agent_id, notice_id) WHERE state = 'succeeded'"
        in sql
    )
    assert "FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE" in sql


def test_broadcast_submissions_are_unique_per_sender_key_and_cascade_with_tenant() -> None:
    # Given the fresh-install receipt statement.
    sql = BASELINE.read_text(encoding="utf-8")
    statement = next(
        body for body in _statement_bodies(sql) if body.startswith("CREATE TABLE IF NOT EXISTS broadcast_submissions")
    )
    # Then one tenant sender cannot hold two receipts for a key, and receipts leave with their tenant or sender.
    assert "UNIQUE (tenant_id, sender_id, idempotency_key)" in statement
    assert "tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE" in statement
    assert "sender_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE" in statement
    assert "ALTER TABLE broadcast_submissions" not in sql


def test_workspace_mirror_entries_are_keyed_by_agent_path_and_leave_with_their_agent() -> None:
    # Given the fresh-install manifest statement.
    sql = BASELINE.read_text(encoding="utf-8")
    statement = next(
        body
        for body in _statement_bodies(sql)
        if body.startswith("CREATE TABLE IF NOT EXISTS agent_workspace_mirror_entries")
    )
    # Then one row exists per agent path, rows leave with their agent, and only the known skip reasons are accepted.
    assert "PRIMARY KEY (agent_id, path)" in statement
    assert "agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE" in statement
    assert "skip_reason TEXT CHECK (skip_reason IS NULL OR skip_reason IN ('too_large', 'refused'))" in statement
    # And the only change an existing table gets is the guarded replacement of a legacy skip_reason check.
    assert sql.count("ADD CONSTRAINT agent_workspace_mirror_entries_skip_reason_check") == 1


def test_workspace_mirror_entries_keep_the_guest_file_mode_in_a_nullable_column() -> None:
    # Given the fresh-install manifest statement.
    sql = BASELINE.read_text(encoding="utf-8")
    statement = next(
        body
        for body in _statement_bodies(sql)
        if body.startswith("CREATE TABLE IF NOT EXISTS agent_workspace_mirror_entries")
    )
    # Then the mode lives in the CREATE TABLE itself, may be NULL, and no upgrade patch adds it.
    assert "local_mode INTEGER," in statement
    assert "local_mode INTEGER NOT NULL" not in statement
    assert "ADD COLUMN local_mode" not in sql
