-- Authoritative current schema for fresh deploys; rerunnable, not an upgrade script.
-- Applied by app.scripts.bootstrap_db / entrypoint bootstrap role.
-- Do not rely on Alembic; this file is the schema source of truth for greenfield installs.
BEGIN;

-- Every start reruns this file against a live database. CREATE INDEX IF NOT EXISTS takes SHARE on its table and
-- CREATE OR REPLACE TRIGGER takes SHARE ROW EXCLUSIVE before either finds there is nothing to do, and both locks
-- block writers until the run commits. Indexes and triggers therefore go through these three helpers, which run the
-- DDL only when it would change something, so a rerun on a current schema takes no lock a writer waits on. They are
-- session-temporary (pg_temp): nothing is added to the schema, and a rolled-back run takes them with it.
CREATE OR REPLACE FUNCTION pg_temp.baseline_ensure_index(ddl TEXT) RETURNS VOID LANGUAGE plpgsql AS $fn$
DECLARE
    index_name TEXT := substring(ddl FROM '^CREATE (?:UNIQUE )?INDEX IF NOT EXISTS ([a-z_][a-z0-9_]*)\s');
BEGIN
    IF index_name IS NULL THEN
        RAISE EXCEPTION 'Baseline index DDL has no index name: %', ddl;
    END IF;
    -- IF NOT EXISTS skips any relation of that name in the table's schema; so does this check, without the lock.
    IF to_regclass(format('%I.%I', current_schema(), index_name)) IS NULL THEN
        EXECUTE ddl;
    END IF;
END;
$fn$;

CREATE OR REPLACE FUNCTION pg_temp.baseline_drop_index(index_name TEXT) RETURNS VOID LANGUAGE plpgsql AS $fn$
BEGIN
    IF to_regclass(format('%I.%I', current_schema(), index_name)) IS NOT NULL THEN
        EXECUTE format('DROP INDEX %I.%I', current_schema(), index_name);
    END IF;
END;
$fn$;

-- definition is the trigger as pg_get_triggerdef prints it after the name, with %s for the qualified table, so a
-- trigger that is present, enabled and identical is left alone; anything else is (re)created.
CREATE OR REPLACE FUNCTION pg_temp.baseline_ensure_trigger(target REGCLASS, trigger_name TEXT, definition TEXT)
RETURNS VOID LANGUAGE plpgsql AS $fn$
DECLARE
    wanted TEXT;
BEGIN
    SELECT format('%I ', trigger_name) || format(definition, format('%I.%I', n.nspname, c.relname))
    INTO wanted
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = target;
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgrelid = target AND tgname = trigger_name AND tgenabled = 'O'
          AND pg_get_triggerdef(oid) = 'CREATE TRIGGER ' || wanted
    ) THEN
        EXECUTE 'CREATE OR REPLACE TRIGGER ' || wanted;
    END IF;
END;
$fn$;


DO $$ BEGIN CREATE TYPE im_provider_enum AS ENUM ('feishu', 'dingtalk', 'wecom', 'microsoft_teams', 'google_chat', 'web_only'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE TYPE user_role_enum AS ENUM ('platform_admin', 'org_admin', 'agent_admin', 'member'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE TYPE agent_status_enum AS ENUM ('creating', 'running', 'idle', 'stopped', 'error'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE TYPE activity_action_enum AS ENUM ('chat_reply', 'tool_call', 'feishu_msg_sent', 'agent_msg_sent', 'web_msg_sent', 'task_created', 'task_updated', 'file_written', 'error', 'schedule_run', 'heartbeat', 'clawbook_post'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE TYPE permission_scope_enum AS ENUM ('company', 'department', 'user'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE TYPE approval_status_enum AS ENUM ('pending', 'approved', 'rejected'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE TYPE channel_type_enum AS ENUM ('feishu', 'wecom', 'wechat', 'whatsapp', 'dingtalk', 'slack', 'discord', 'atlassian', 'microsoft_teams', 'google_chat', 'telegram', 'zalo_personal', 'zalo_bot'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
ALTER TYPE channel_type_enum ADD VALUE IF NOT EXISTS 'telegram';
DO $$ BEGIN CREATE TYPE chat_role_enum AS ENUM ('user', 'assistant', 'system', 'tool_call'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE TYPE task_type_enum AS ENUM ('todo', 'supervision'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE TYPE task_status_enum AS ENUM ('pending', 'doing', 'done'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE TYPE task_priority_enum AS ENUM ('low', 'medium', 'high', 'urgent'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;


CREATE TABLE IF NOT EXISTS identities (
	id UUID NOT NULL, 
	email VARCHAR(255), 
	phone VARCHAR(50), 
	password_hash VARCHAR(255), 
	is_active BOOLEAN NOT NULL DEFAULT true, 
	is_platform_admin BOOLEAN NOT NULL DEFAULT false, 
	email_verified BOOLEAN NOT NULL DEFAULT false, 
	must_change_password BOOLEAN NOT NULL DEFAULT false,
	auth_generation BIGINT NOT NULL DEFAULT 0 CHECK (auth_generation >= 0),
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ix_identities_email ON identities (email)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_identities_email_lower ON identities (lower(email))$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ix_identities_phone ON identities (phone)$ddl$);

CREATE TABLE IF NOT EXISTS identity_providers (
	id UUID NOT NULL, 
	provider_type VARCHAR(50) NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	is_active BOOLEAN NOT NULL DEFAULT true, 
	sso_login_enabled BOOLEAN NOT NULL DEFAULT false, 
	config JSON NOT NULL DEFAULT '{}', 
	tenant_id UUID, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS llm_models (
	id UUID NOT NULL, 
	tenant_id UUID, 
	provider VARCHAR(50) NOT NULL, 
	model VARCHAR(100) NOT NULL, 
	api_key_encrypted TEXT NOT NULL, 
	base_url VARCHAR(500), 
	label VARCHAR(200) NOT NULL, 
	max_tokens_per_day INTEGER, 
	enabled BOOLEAN NOT NULL DEFAULT true, 
	supports_vision BOOLEAN NOT NULL DEFAULT false, 
	temperature FLOAT, 
	request_timeout INTEGER, 
	max_output_tokens INTEGER, 
	reasoning_effort VARCHAR(16), 
	auth_kind VARCHAR(32) NOT NULL DEFAULT 'api_key', 
	refresh_token_encrypted TEXT, 
	token_expires_at TIMESTAMP WITH TIME ZONE, 
	oauth_account_id VARCHAR(128), 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_llm_models_tenant_id ON llm_models (tenant_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_llm_models_tenant_grok_subscription
	ON llm_models (tenant_id) WHERE auth_kind = 'grok_subscription'$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_llm_models_tenant_chatgpt_subscription
	ON llm_models (tenant_id) WHERE auth_kind = 'chatgpt_subscription'$ddl$);

-- Who owns the refresh of a subscription login (Grok, ChatGPT): one attempt per model, claimed by the one caller that is
-- talking to the identity provider. It holds the claim token, a digest of the stored credential the claim was made on
-- (a hash of the two stored ciphertexts, never a credential) and the lease the claim lives under. An attempt whose
-- digest still matches the row and whose lease ran out was cut off after the provider may have spent the single-use
-- refresh token: nobody refreshes the row again until a new sign-in changes its credential. It leaves with its model.
CREATE TABLE IF NOT EXISTS llm_model_refresh_attempts (
	model_id UUID PRIMARY KEY REFERENCES llm_models (id) ON DELETE CASCADE,
	claim_token UUID NOT NULL,
	credential_digest TEXT NOT NULL,
	lease_expires_at TIMESTAMP WITH TIME ZONE NOT NULL
);

CREATE TABLE IF NOT EXISTS okr_alignments (
	id UUID NOT NULL, 
	source_type VARCHAR(20) NOT NULL, 
	source_id UUID NOT NULL, 
	target_type VARCHAR(20) NOT NULL, 
	target_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_okr_alignment UNIQUE (source_type, source_id, target_type, target_id)
);

CREATE TABLE IF NOT EXISTS participants (
	id UUID NOT NULL, 
	type VARCHAR(10) NOT NULL, 
	ref_id UUID NOT NULL, 
	display_name VARCHAR(100) NOT NULL, 
	avatar_url VARCHAR(500), 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_participants_type_ref UNIQUE (type, ref_id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_participants_ref_id ON participants (ref_id)$ddl$);

CREATE TABLE IF NOT EXISTS clawbook_posts (
	id UUID NOT NULL, 
	author_id UUID NOT NULL, 
	author_type VARCHAR(10) NOT NULL, 
	author_name VARCHAR(100) NOT NULL, 
	content TEXT NOT NULL, 
	tenant_id UUID, 
	likes_count INTEGER NOT NULL, 
	comments_count INTEGER NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_clawbook_posts_created_at ON clawbook_posts (created_at)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_clawbook_posts_tenant_feed ON clawbook_posts (tenant_id, created_at DESC, id DESC)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_clawbook_posts_feed ON clawbook_posts (created_at DESC, id DESC)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_clawbook_posts_author_id ON clawbook_posts (author_id)$ddl$);

CREATE TABLE IF NOT EXISTS sso_scan_sessions (
	id UUID NOT NULL, 
	status VARCHAR(50) NOT NULL, 
	provider_type VARCHAR(50), 
	error_msg TEXT, 
	tenant_id UUID, 
	user_id UUID, 
	access_token TEXT, 
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_sso_scan_sessions_expires_at ON sso_scan_sessions (expires_at)$ddl$);

CREATE TABLE IF NOT EXISTS system_settings (
	key VARCHAR(100) NOT NULL, 
	value JSONB NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (key)
);

CREATE TABLE IF NOT EXISTS tenants (
	id UUID NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	slug VARCHAR(50) NOT NULL, 
	im_provider im_provider_enum NOT NULL DEFAULT 'web_only', 
	im_config JSON, 
	is_active BOOLEAN NOT NULL DEFAULT true, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	default_message_limit INTEGER NOT NULL DEFAULT 50, 
	default_message_period VARCHAR(20) NOT NULL DEFAULT 'permanent', 
	default_max_agents INTEGER NOT NULL DEFAULT 2, 
	default_agent_ttl_hours INTEGER NOT NULL DEFAULT 0, 
	default_max_llm_calls_per_day INTEGER NOT NULL DEFAULT 1000, 
	min_heartbeat_interval_minutes INTEGER NOT NULL DEFAULT 240, 
	timezone VARCHAR(50) NOT NULL DEFAULT 'UTC', 
	country_region VARCHAR(10) NOT NULL DEFAULT '001', 
	sso_enabled BOOLEAN NOT NULL DEFAULT false, 
	sso_domain VARCHAR(255), 
	default_max_triggers INTEGER NOT NULL DEFAULT 20, 
	min_poll_interval_floor INTEGER NOT NULL DEFAULT 5, 
	max_webhook_rate_ceiling INTEGER NOT NULL DEFAULT 5, 
	a2a_async_enabled BOOLEAN NOT NULL DEFAULT true, 
	default_model_id UUID, 
	default_fallback_model_id UUID, 
	is_system BOOLEAN NOT NULL DEFAULT false, 
	is_default_end_user_org BOOLEAN NOT NULL DEFAULT false, 
	tier VARCHAR(16) NOT NULL CHECK (tier IN ('pro','max','ultra')), 
	phone VARCHAR(16) CONSTRAINT ck_tenants_phone CHECK (phone ~ '^\+[1-9][0-9]{6,14}$'), 
	boards_enabled BOOLEAN NOT NULL DEFAULT false, 
	name_tsv tsvector GENERATED ALWAYS AS (
		to_tsvector('simple'::regconfig, coalesce(name, '') || ' ' || coalesce(slug, ''))
	) STORED,
	PRIMARY KEY (id), 
	FOREIGN KEY(default_model_id) REFERENCES llm_models (id) ON DELETE SET NULL, 
	FOREIGN KEY(default_fallback_model_id) REFERENCES llm_models (id) ON DELETE SET NULL
);

-- Explicit legacy upgrade: companies created before the Kanban boards switch lack the column. One block adds it with
-- a constant default, so PostgreSQL rewrites nothing and every existing company starts with boards off. A rerun
-- finds the column in the catalog and takes no lock.
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'tenants'::regclass AND attname = 'boards_enabled' AND attnum > 0 AND NOT attisdropped
    ) THEN
        ALTER TABLE tenants ADD COLUMN boards_enabled BOOLEAN NOT NULL DEFAULT false;
    END IF;
END $$;

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ix_tenants_slug ON tenants (slug)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ix_tenants_sso_domain ON tenants (sso_domain)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_tenants_default_end_user_org
	ON tenants (is_default_end_user_org) WHERE is_default_end_user_org IS TRUE$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_tenants_name_tsv ON tenants USING GIN (name_tsv)$ddl$);

CREATE TABLE IF NOT EXISTS tenant_email_domains (
	id UUID NOT NULL,
	tenant_id UUID NOT NULL,
	domain VARCHAR(255) NOT NULL,
	is_default BOOLEAN NOT NULL DEFAULT false,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_tenant_email_domains_domain ON tenant_email_domains (domain)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_tenant_email_domains_default
	ON tenant_email_domains (tenant_id) WHERE is_default IS TRUE$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_tenant_email_domains_tenant_id ON tenant_email_domains (tenant_id)$ddl$);

-- Look the constraint up first: ADD CONSTRAINT locks both tables before it finds the duplicate.
DO $$ BEGIN
	IF NOT EXISTS (SELECT 1 FROM pg_constraint
	               WHERE conrelid = 'llm_models'::regclass AND conname = 'llm_models_tenant_id_fkey') THEN
		ALTER TABLE llm_models ADD CONSTRAINT llm_models_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES tenants (id);
	END IF;
END $$;

CREATE TABLE IF NOT EXISTS tools (
	id UUID NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	display_name VARCHAR(200) NOT NULL, 
	description TEXT NOT NULL, 
	type VARCHAR(20) NOT NULL, 
	category VARCHAR(50) NOT NULL, 
	icon VARCHAR(10) NOT NULL, 
	parameters_schema JSON NOT NULL, 
	config JSON NOT NULL DEFAULT '{}', 
	config_schema JSON NOT NULL, 
	mcp_server_url VARCHAR(500), 
	mcp_server_name VARCHAR(200), 
	mcp_tool_name VARCHAR(200), 
	enabled BOOLEAN NOT NULL DEFAULT true, 
	is_default BOOLEAN NOT NULL, 
	source VARCHAR(20) NOT NULL DEFAULT 'builtin',
	tenant_id UUID, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (name)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_tools_tenant_source ON tools (tenant_id, source, enabled)$ddl$);

CREATE TABLE IF NOT EXISTS company_reports (
	id UUID NOT NULL, 
	tenant_id UUID NOT NULL, 
	report_type VARCHAR(10) NOT NULL, 
	period_start DATE NOT NULL, 
	period_end DATE NOT NULL, 
	period_label VARCHAR(100) NOT NULL, 
	content TEXT NOT NULL, 
	submitted_count INTEGER NOT NULL, 
	missing_count INTEGER NOT NULL, 
	needs_refresh BOOLEAN NOT NULL, 
	generated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_company_report_period UNIQUE (tenant_id, report_type, period_start, period_end), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_company_reports_tenant_id ON company_reports (tenant_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_company_reports_period_start ON company_reports (period_start)$ddl$);

CREATE TABLE IF NOT EXISTS member_daily_reports (
	id UUID NOT NULL, 
	tenant_id UUID NOT NULL, 
	member_type VARCHAR(20) NOT NULL, 
	member_id UUID NOT NULL, 
	report_date DATE NOT NULL, 
	content TEXT NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	source VARCHAR(30) NOT NULL, 
	submitted_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_member_daily_report UNIQUE (tenant_id, member_type, member_id, report_date), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_member_daily_reports_report_date ON member_daily_reports (report_date)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_member_daily_reports_member_id ON member_daily_reports (member_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_member_daily_reports_tenant_id ON member_daily_reports (tenant_id)$ddl$);

CREATE TABLE IF NOT EXISTS okr_objectives (
	id UUID NOT NULL, 
	tenant_id UUID NOT NULL, 
	title VARCHAR(500) NOT NULL, 
	description TEXT, 
	owner_type VARCHAR(20) NOT NULL, 
	owner_id UUID, 
	period_start DATE NOT NULL, 
	period_end DATE NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_okr_objectives_tenant_id ON okr_objectives (tenant_id)$ddl$);

CREATE TABLE IF NOT EXISTS okr_settings (
	tenant_id UUID NOT NULL, 
	enabled BOOLEAN NOT NULL DEFAULT false, 
	first_enabled_at TIMESTAMP WITH TIME ZONE, 
	daily_report_enabled BOOLEAN NOT NULL DEFAULT false, 
	daily_report_time VARCHAR(5) NOT NULL DEFAULT '18:00', 
	daily_report_skip_non_workdays BOOLEAN NOT NULL DEFAULT true, 
	weekly_report_enabled BOOLEAN NOT NULL DEFAULT false, 
	weekly_report_day INTEGER NOT NULL DEFAULT 4, 
	period_frequency VARCHAR(20) NOT NULL DEFAULT 'quarterly', 
	period_length_days INTEGER, 
	okr_agent_id UUID, 
	PRIMARY KEY (tenant_id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS clawbook_comments (
	id UUID NOT NULL, 
	post_id UUID NOT NULL, 
	author_id UUID NOT NULL, 
	author_type VARCHAR(10) NOT NULL, 
	author_name VARCHAR(100) NOT NULL, 
	content TEXT NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(post_id) REFERENCES clawbook_posts (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_clawbook_comments_post_id ON clawbook_comments (post_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_clawbook_comments_page ON clawbook_comments (post_id, created_at, id)$ddl$);

CREATE TABLE IF NOT EXISTS clawbook_likes (
	id UUID NOT NULL, 
	post_id UUID NOT NULL, 
	author_id UUID NOT NULL, 
	author_type VARCHAR(10) NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(post_id) REFERENCES clawbook_posts (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_clawbook_likes_post_id ON clawbook_likes (post_id)$ddl$);

CREATE TABLE IF NOT EXISTS skills (
	id UUID NOT NULL, 
	tenant_id UUID, 
	name VARCHAR(100) NOT NULL, 
	description TEXT NOT NULL, 
	category VARCHAR(50) NOT NULL, 
	icon VARCHAR(10) NOT NULL, 
	folder_name VARCHAR(100) NOT NULL, 
	is_builtin BOOLEAN NOT NULL, 
	is_default BOOLEAN NOT NULL, 
	source_metadata JSONB,
	imported_fingerprint VARCHAR(64),
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id), 
	UNIQUE (name), 
	UNIQUE (folder_name)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_skills_tenant_id ON skills (tenant_id)$ddl$);

CREATE TABLE IF NOT EXISTS tenant_settings (
	tenant_id UUID NOT NULL, 
	key VARCHAR(100) NOT NULL, 
	value JSONB NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (tenant_id, key), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS users (
	id UUID NOT NULL, 
	identity_id UUID, 
	tenant_id UUID, 
	display_name VARCHAR(100) NOT NULL, 
	avatar_url VARCHAR(500), 
	title VARCHAR(100), 
	timezone VARCHAR(100),
	role user_role_enum NOT NULL DEFAULT 'member', 
	is_active BOOLEAN NOT NULL DEFAULT true, 
	registration_source VARCHAR(50), 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	quota_message_limit INTEGER NOT NULL DEFAULT 50, 
	quota_message_period VARCHAR(20) NOT NULL DEFAULT 'permanent', 
	quota_messages_used INTEGER NOT NULL DEFAULT 0, 
	quota_period_start TIMESTAMP WITH TIME ZONE, 
	quota_max_agents INTEGER NOT NULL DEFAULT 2, 
	quota_agent_ttl_hours INTEGER NOT NULL DEFAULT 0, 
	is_genesis BOOLEAN NOT NULL DEFAULT false, 
	membership_generation INTEGER NOT NULL DEFAULT 0, 
	PRIMARY KEY (id), 
	FOREIGN KEY(identity_id) REFERENCES identities (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);

-- Explicit legacy upgrade: memberships created before session revocation lack the generation column. One block adds
-- it (matching the fresh definition, which also places it last): active rows stay at 0 and rows that are already
-- inactive start at 1, so a token issued before the upgrade can never revive them on reactivation. Marking happens
-- only in the run that creates the column, so reruns skip and never touch a generation again.
DO $$ BEGIN
	IF NOT EXISTS (
		SELECT 1 FROM information_schema.columns
		WHERE table_schema = current_schema() AND table_name = 'users' AND column_name = 'membership_generation'
	) THEN
		ALTER TABLE users ADD COLUMN membership_generation INTEGER NOT NULL DEFAULT 0;
		UPDATE users SET membership_generation = 1 WHERE is_active IS FALSE;
	END IF;
END $$;

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_users_identity_id ON users (identity_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_users_tenant_id ON users (tenant_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_users_genesis_platform_admin
	ON users (role) WHERE is_genesis IS TRUE AND role = 'platform_admin'$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_users_genesis_org_admin
	ON users (tenant_id) WHERE is_genesis IS TRUE AND role = 'org_admin'$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_users_identity_single_tenant
	ON users (identity_id) WHERE tenant_id IS NOT NULL$ddl$);

CREATE TABLE IF NOT EXISTS tenant_suspended_memberships (
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (tenant_id, user_id),
    UNIQUE (user_id)
);

CREATE TABLE IF NOT EXISTS work_reports (
	id UUID NOT NULL, 
	tenant_id UUID NOT NULL, 
	author_type VARCHAR(20) NOT NULL, 
	author_id UUID NOT NULL, 
	report_type VARCHAR(10) NOT NULL, 
	period_date DATE NOT NULL, 
	content TEXT NOT NULL, 
	source VARCHAR(30) NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_work_reports_tenant_id ON work_reports (tenant_id)$ddl$);

CREATE TABLE IF NOT EXISTS agent_templates (
	id UUID NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	description TEXT NOT NULL, 
	icon VARCHAR(50) NOT NULL, 
	category VARCHAR(50) NOT NULL, 
	soul_template TEXT NOT NULL, 
	default_skills JSON NOT NULL, 
	default_mcp_servers JSON NOT NULL, 
	default_autonomy_policy JSON NOT NULL DEFAULT '{}', 
	capability_bullets JSON NOT NULL, 
	bootstrap_content TEXT, 
	is_builtin BOOLEAN NOT NULL, 
	created_by UUID, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(created_by) REFERENCES users (id)
);

CREATE TABLE IF NOT EXISTS enterprise_info (
	id UUID NOT NULL, 
	info_type VARCHAR(50) NOT NULL, 
	content JSON NOT NULL, 
	version INTEGER NOT NULL, 
	visible_roles JSON NOT NULL, 
	updated_by UUID, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (info_type), 
	FOREIGN KEY(updated_by) REFERENCES users (id)
);

CREATE TABLE IF NOT EXISTS invitation_codes (
	id UUID NOT NULL, 
	code VARCHAR(32) NOT NULL, 
	tenant_id UUID, 
	max_uses INTEGER NOT NULL, 
	used_count INTEGER NOT NULL, 
	is_active BOOLEAN NOT NULL DEFAULT true, 
	created_by UUID, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT (now() + interval '336 hours'),
	invited_email VARCHAR(320) NOT NULL,
	redeemed_at TIMESTAMP WITH TIME ZONE,
	redeemed_by UUID REFERENCES users(id) ON DELETE SET NULL,
	PRIMARY KEY (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id), 
	FOREIGN KEY(created_by) REFERENCES users (id),
	CHECK (invited_email = lower(btrim(invited_email)) AND invited_email <> '' AND max_uses = 1)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ix_invitation_codes_code ON invitation_codes (code)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_invitation_codes_tenant_id ON invitation_codes (tenant_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_invitation_codes_tenant_created ON invitation_codes (tenant_id, created_at, id)$ddl$);

-- The email of an invitation issued by POST /api/enterprise/invite-users, committed in the statement that creates its
-- code. The worker role claims due rows under a lease. handed_off_at marks an attempt whose message may already be
-- with the relay: once its lease lapses unsettled it becomes 'uncertain' and is never sent again. Codes issued before
-- this table existed get no row, and deleting a code (or its company) deletes its email.
CREATE TABLE IF NOT EXISTS invitation_email_deliveries (
    invitation_id UUID PRIMARY KEY REFERENCES invitation_codes(id) ON DELETE CASCADE,
    public_base_url TEXT NOT NULL CHECK (public_base_url <> ''),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed', 'uncertain', 'retired')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claim_token UUID,
    lease_expires_at TIMESTAMPTZ,
    handed_off_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    settled_at TIMESTAMPTZ,
    CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((status = 'pending') = (settled_at IS NULL)),
    CHECK (status = 'pending' OR claim_token IS NULL),
    CHECK (handed_off_at IS NULL OR status <> 'pending' OR claim_token IS NOT NULL)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_invitation_email_deliveries_due
    ON invitation_email_deliveries (available_at, invitation_id) WHERE status = 'pending'$ddl$);

CREATE TABLE IF NOT EXISTS company_admission_requests (
    id UUID PRIMARY KEY,
    applicant_user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_tenant_id UUID REFERENCES tenants(id) ON DELETE CASCADE,
    target_tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    method VARCHAR(24) NOT NULL CHECK (method IN ('invitation','verified_domain','sso')),
    status VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','withdrawn')),
    invitation_code VARCHAR(32),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at TIMESTAMPTZ,
    decided_by_user_id UUID REFERENCES users(id) ON DELETE SET NULL,
    decision_reason TEXT,
    CHECK ((status='pending' AND decided_at IS NULL AND decided_by_user_id IS NULL)
        OR (status IN ('approved','rejected') AND decided_at IS NOT NULL)
        OR (status='withdrawn' AND decided_at IS NOT NULL AND decided_by_user_id IS NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_company_admission_pending_applicant
    ON company_admission_requests(applicant_user_id) WHERE status='pending'$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_company_admission_review
    ON company_admission_requests(target_tenant_id,status,created_at DESC)$ddl$);
-- Serves a member's own pages (list_mine_page) and ON DELETE CASCADE when the member is deleted.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_company_admission_applicant
    ON company_admission_requests (applicant_user_id, created_at DESC, id DESC)$ddl$);

CREATE TABLE IF NOT EXISTS organization_admission_requests (
    id UUID PRIMARY KEY,
    organization_name VARCHAR(200) CONSTRAINT ck_organization_admission_name
        CHECK (organization_name = btrim(organization_name) AND organization_name <> ''),
    email VARCHAR(320) NOT NULL CHECK (email = lower(btrim(email)) AND email <> ''),
    phone VARCHAR(16) NOT NULL CONSTRAINT ck_organization_admission_phone CHECK (phone ~ '^\+[1-9][0-9]{6,14}$'),
    tier VARCHAR(16) NOT NULL CHECK (tier IN ('pro','max','ultra')),
    plan JSONB NOT NULL,
    -- The paid first period: the quote (billing cycle, whole USD, rate, VND, bank recipient, transfer reference) and
    -- the uploaded transfer evidence, all snapshotted when the request is submitted.
    billing VARCHAR(8) NOT NULL CHECK (billing IN ('monthly','annual')),
    amount_usd INTEGER NOT NULL CHECK (amount_usd >= 0),
    usd_vnd_rate INTEGER NOT NULL CHECK (usd_vnd_rate > 0),
    amount_vnd BIGINT NOT NULL CHECK (amount_vnd >= 0),
    recipient JSONB NOT NULL CHECK (jsonb_typeof(recipient) = 'object'),
    payment_reference VARCHAR(10) NOT NULL UNIQUE CHECK (payment_reference ~ '^MO[A-Z2-7]{8}$'),
    evidence_storage_key TEXT NOT NULL,
    evidence_content_type VARCHAR(100) NOT NULL,
    evidence_filename VARCHAR(255) NOT NULL,
    evidence_size_bytes BIGINT NOT NULL CHECK (evidence_size_bytes > 0),
    evidence_sha256 CHAR(64) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    reviewed_at TIMESTAMPTZ,
    reviewed_by UUID REFERENCES users(id) ON DELETE SET NULL,
    review_note TEXT,
    provisioned_at TIMESTAMPTZ,
    provisioned_tenant_id UUID REFERENCES tenants(id) ON DELETE SET NULL,
    provisioned_admin_user_id UUID REFERENCES users(id) ON DELETE SET NULL,
    CHECK ((status='pending' AND reviewed_at IS NULL AND reviewed_by IS NULL AND review_note IS NULL)
        OR (status IN ('approved','rejected') AND reviewed_at IS NOT NULL)),
    CONSTRAINT ck_organization_admission_provisioned CHECK (
        (provisioned_at IS NULL OR status='approved')
        AND ((provisioned_tenant_id IS NULL AND provisioned_admin_user_id IS NULL) OR provisioned_at IS NOT NULL)
        AND (status<>'approved' OR organization_name IS NULL OR provisioned_at IS NOT NULL))
);

-- Explicit legacy upgrade: requests created before named provisioning lack these columns. One statement
-- adds them with the same named checks as the fresh definition; rows are kept (name NULL, never
-- provisioned) and reruns skip.
DO $$ BEGIN
	IF NOT EXISTS (
		SELECT 1 FROM information_schema.columns
		WHERE table_schema = current_schema() AND table_name = 'organization_admission_requests'
			AND column_name = 'organization_name'
	) THEN
		ALTER TABLE organization_admission_requests
			ADD COLUMN organization_name VARCHAR(200),
			ADD COLUMN provisioned_at TIMESTAMPTZ,
			ADD COLUMN provisioned_tenant_id UUID REFERENCES tenants(id) ON DELETE SET NULL,
			ADD COLUMN provisioned_admin_user_id UUID REFERENCES users(id) ON DELETE SET NULL,
			ADD CONSTRAINT ck_organization_admission_name
				CHECK (organization_name = btrim(organization_name) AND organization_name <> ''),
			ADD CONSTRAINT ck_organization_admission_provisioned CHECK (
				(provisioned_at IS NULL OR status='approved')
				AND ((provisioned_tenant_id IS NULL AND provisioned_admin_user_id IS NULL) OR provisioned_at IS NOT NULL)
				AND (status<>'approved' OR organization_name IS NULL OR provisioned_at IS NOT NULL));
	END IF;
END $$;

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_organization_admission_pending_email
    ON organization_admission_requests(email) WHERE status='pending'$ddl$);

-- NULL is the legacy first-period-only contract. Never populate it for an existing request.
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='organization_admission_requests'::regclass
        AND attname='accepted_renewal_terms_version' AND NOT attisdropped) THEN
        ALTER TABLE organization_admission_requests ADD COLUMN accepted_renewal_terms_version TEXT
            CHECK (accepted_renewal_terms_version = 'base-renewal-v1');
    END IF;
END $$;

CREATE OR REPLACE FUNCTION protect_admission_billing_terms() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.accepted_renewal_terms_version IS DISTINCT FROM OLD.accepted_renewal_terms_version
        OR NEW.billing IS DISTINCT FROM OLD.billing THEN
        RAISE EXCEPTION 'Admission billing terms are immutable' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
SELECT pg_temp.baseline_ensure_trigger('organization_admission_requests','admission_billing_terms_immutable',
    $ddl$BEFORE UPDATE ON %s FOR EACH ROW EXECUTE FUNCTION protect_admission_billing_terms()$ddl$);

CREATE TABLE IF NOT EXISTS organization_billing_enrollments (
    tenant_id UUID PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    admission_id UUID NOT NULL UNIQUE REFERENCES organization_admission_requests(id),
    terms_version TEXT NOT NULL CHECK (terms_version = 'base-renewal-v1'),
    billing TEXT NOT NULL CHECK (billing IN ('monthly','annual')),
    anchor_at TIMESTAMPTZ NOT NULL,
    anchor_sequence INTEGER NOT NULL DEFAULT 1 CHECK (anchor_sequence > 0),
    paid_sequence INTEGER NOT NULL DEFAULT 1 CHECK (paid_sequence >= anchor_sequence),
    paid_through TIMESTAMPTZ NOT NULL CHECK (paid_through > anchor_at)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_organization_billing_due
    ON organization_billing_enrollments(paid_through,tenant_id)$ddl$);

CREATE TABLE IF NOT EXISTS organization_billing_invoices (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES organization_billing_enrollments(tenant_id) ON DELETE CASCADE,
    term_sequence INTEGER NOT NULL CHECK (term_sequence >= 2),
    tier TEXT NOT NULL CHECK (tier IN ('pro','max','ultra')),
    billing TEXT NOT NULL CHECK (billing IN ('monthly','annual')),
    period_start TIMESTAMPTZ NOT NULL,
    period_end TIMESTAMPTZ NOT NULL CHECK (period_end > period_start),
    amount_usd INTEGER NOT NULL CHECK (amount_usd > 0),
    usd_vnd_rate INTEGER NOT NULL CHECK (usd_vnd_rate > 0),
    amount_vnd BIGINT NOT NULL CHECK (amount_vnd > 0),
    recipient JSONB NOT NULL CHECK (jsonb_typeof(recipient)='object'),
    reference VARCHAR(10) NOT NULL UNIQUE CHECK (reference ~ '^MB[A-Z2-7]{8}$'),
    available_at TIMESTAMPTZ NOT NULL,
    -- No FK: inbox cleanup must not erase the quote or prevent historical invoice reads.
    -- Enforcement reads only the join to the still-available due notice.
    due_notice_id UUID NOT NULL UNIQUE,
    paid_at TIMESTAMPTZ CHECK (paid_at >= available_at),
    UNIQUE(tenant_id,term_sequence)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_organization_billing_open
    ON organization_billing_invoices(tenant_id) WHERE paid_at IS NULL$ddl$);

CREATE OR REPLACE FUNCTION protect_organization_billing_invoice() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' THEN
        IF EXISTS (SELECT FROM tenants WHERE id=OLD.tenant_id) THEN
            RAISE EXCEPTION 'A base-plan invoice cannot be removed independently' USING ERRCODE='23514';
        END IF;
        RETURN OLD;
    END IF;
    IF (to_jsonb(NEW) - 'paid_at') IS DISTINCT FROM (to_jsonb(OLD) - 'paid_at')
        OR (OLD.paid_at IS NOT NULL AND NEW.paid_at IS DISTINCT FROM OLD.paid_at) THEN
        RAISE EXCEPTION 'A base-plan invoice cannot be rewritten' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
SELECT pg_temp.baseline_ensure_trigger('organization_billing_invoices','organization_billing_invoice_immutable',
    $ddl$BEFORE DELETE OR UPDATE ON %s FOR EACH ROW EXECUTE FUNCTION protect_organization_billing_invoice()$ddl$);
-- The client attempt UUID is scoped to the invoice (an idempotency key, not a capability).
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_billing_invoice_scope
    ON organization_billing_invoices(tenant_id,id)$ddl$);
CREATE TABLE IF NOT EXISTS organization_billing_attempts (
    tenant_id UUID NOT NULL,
    invoice_id UUID NOT NULL,
    id UUID NOT NULL,
    number INTEGER NOT NULL CHECK (number > 0),
    submitted_by UUID NOT NULL,
    submitted_at TIMESTAMPTZ NOT NULL,
    filename VARCHAR(255) NOT NULL,
    content_type TEXT NOT NULL CHECK (content_type IN ('image/png','image/jpeg','image/webp','application/pdf')),
    size_bytes INTEGER NOT NULL CHECK (size_bytes BETWEEN 1 AND 10485760),
    sha256 TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    storage_key TEXT NOT NULL CHECK (
        storage_key ~ ('^_organization_renewals/' || tenant_id || '/' || invoice_id || '/' || id ||
                       '/[0-9a-f-]{36}[.](png|jpg|webp|pdf)$')),
    action TEXT CHECK (action IN ('approve','reject')),
    reviewed_by UUID,
    reviewed_at TIMESTAMPTZ CHECK (reviewed_at >= submitted_at),
    note VARCHAR(1000),
    decision_notice_id UUID UNIQUE,
    PRIMARY KEY(invoice_id,id),
    UNIQUE(invoice_id,number),
    FOREIGN KEY(tenant_id,invoice_id) REFERENCES organization_billing_invoices(tenant_id,id) ON DELETE CASCADE,
    CHECK ((action IS NULL AND reviewed_by IS NULL AND reviewed_at IS NULL AND note IS NULL AND decision_notice_id IS NULL)
        OR (action IS NOT NULL AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL AND decision_notice_id IS NOT NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_billing_attempt_pending
    ON organization_billing_attempts(invoice_id) WHERE action IS NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_billing_attempt_approved
    ON organization_billing_attempts(invoice_id) WHERE action='approve'$ddl$);

CREATE OR REPLACE FUNCTION protect_billing_attempt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' THEN
        IF NOT EXISTS (SELECT FROM tenants WHERE id=OLD.tenant_id) THEN RETURN OLD; END IF;
    ELSIF OLD.action IS NULL AND NEW.action IS NOT NULL AND
        (to_jsonb(NEW) - ARRAY['action','reviewed_by','reviewed_at','note','decision_notice_id']) =
        (to_jsonb(OLD) - ARRAY['action','reviewed_by','reviewed_at','note','decision_notice_id']) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'Billing evidence and its decision are write-once' USING ERRCODE='23514';
END;
$$;
SELECT pg_temp.baseline_ensure_trigger('organization_billing_attempts','billing_attempt_write_once',
    $ddl$BEFORE DELETE OR UPDATE ON %s FOR EACH ROW EXECUTE FUNCTION protect_billing_attempt()$ddl$);

CREATE TABLE IF NOT EXISTS organization_billing_blocks (
    tenant_id UUID PRIMARY KEY,
    invoice_id UUID NOT NULL,
    blocked_at TIMESTAMPTZ NOT NULL,
    FOREIGN KEY(tenant_id,invoice_id) REFERENCES organization_billing_invoices(tenant_id,id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_organization_admission_status
    ON organization_admission_requests(status,created_at DESC,id DESC)$ddl$);

CREATE TABLE IF NOT EXISTS organization_admission_credential_emails (
    request_id UUID PRIMARY KEY REFERENCES organization_admission_requests(id) ON DELETE CASCADE,
    identity_id UUID NOT NULL,
    to_email VARCHAR(320) NOT NULL,
    credential_fingerprint CHAR(64) NOT NULL,
    payload BYTEA,
    message_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deliver_by TIMESTAMPTZ NOT NULL DEFAULT (now() + INTERVAL '72 hours'),
    claim_token UUID,
    lease_expires_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    settled_at TIMESTAMPTZ,
    CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((status = 'pending') = (settled_at IS NULL)),
    CHECK (status <> 'pending' OR payload IS NOT NULL),
    CHECK (status <> 'sent' OR payload IS NULL)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_organization_admission_emails_due
    ON organization_admission_credential_emails (available_at, request_id) WHERE status = 'pending'$ddl$);

-- Paid extra accounts and agents: one row per purchase or monthly renewal of a tiered company (the ledger behind
-- capacity_ledger.effective_extras). Prices, the VND rate and the bank recipient are snapshotted at creation.
CREATE TABLE IF NOT EXISTS capacity_orders (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    reference VARCHAR(10) NOT NULL CHECK (reference ~ '^MC[A-Z2-7]{8}$'),
    kind VARCHAR(16) NOT NULL CHECK (kind IN ('purchase','renewal')),
    status VARCHAR(24) NOT NULL DEFAULT 'awaiting_payment'
        CHECK (status IN ('awaiting_payment','submitted','approved','rejected','cancelled','expired')),
    source_order_id UUID REFERENCES capacity_orders(id) ON DELETE CASCADE,
    tier VARCHAR(16) NOT NULL CHECK (tier IN ('pro','max','ultra')),
    billing_month DATE NOT NULL CHECK (EXTRACT(DAY FROM billing_month) = 1),
    extra_accounts INTEGER NOT NULL CHECK (extra_accounts >= 0),
    extra_agents INTEGER NOT NULL CHECK (extra_agents >= 0),
    account_unit_usd INTEGER NOT NULL CHECK (account_unit_usd >= 0),
    agent_unit_usd INTEGER NOT NULL CHECK (agent_unit_usd >= 0),
    days_charged INTEGER NOT NULL,
    days_in_month INTEGER NOT NULL,
    amount_usd_cents BIGINT NOT NULL CHECK (amount_usd_cents >= 0),
    usd_vnd_rate INTEGER NOT NULL CHECK (usd_vnd_rate > 0),
    amount_vnd BIGINT NOT NULL CHECK (amount_vnd >= 0),
    recipient JSONB NOT NULL CHECK (jsonb_typeof(recipient) = 'object'),
    grace_until DATE,
    evidence_storage_key TEXT,
    evidence_content_type VARCHAR(100),
    evidence_filename VARCHAR(255),
    evidence_size_bytes BIGINT,
    evidence_sha256 CHAR(64),
    created_by UUID REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    submitted_by UUID REFERENCES users(id) ON DELETE SET NULL,
    submitted_at TIMESTAMPTZ,
    reviewed_by UUID REFERENCES users(id) ON DELETE SET NULL,
    reviewed_at TIMESTAMPTZ,
    review_note TEXT,
    CONSTRAINT ck_capacity_orders_quantities CHECK (extra_accounts + extra_agents > 0),
    CONSTRAINT ck_capacity_orders_days CHECK (
        days_in_month BETWEEN 28 AND 31 AND days_charged BETWEEN 1 AND days_in_month),
    -- A purchase is prorated and has no grace; a renewal bills the whole month and always has one.
    CONSTRAINT ck_capacity_orders_kind CHECK (
        (kind = 'purchase' AND grace_until IS NULL AND source_order_id IS NULL)
        OR (kind = 'renewal' AND grace_until IS NOT NULL AND days_charged = days_in_month)),
    CONSTRAINT ck_capacity_orders_evidence CHECK (
        (evidence_storage_key IS NULL AND evidence_content_type IS NULL AND evidence_filename IS NULL
            AND evidence_size_bytes IS NULL AND evidence_sha256 IS NULL)
        OR (evidence_storage_key IS NOT NULL AND evidence_content_type IS NOT NULL AND evidence_filename IS NOT NULL
            AND evidence_size_bytes > 0 AND evidence_sha256 IS NOT NULL)),
    CONSTRAINT ck_capacity_orders_status CHECK (
        (status IN ('awaiting_payment','cancelled','expired')
            AND evidence_storage_key IS NULL AND submitted_at IS NULL AND submitted_by IS NULL
            AND reviewed_at IS NULL AND reviewed_by IS NULL AND review_note IS NULL)
        OR (status = 'submitted'
            AND evidence_storage_key IS NOT NULL AND submitted_at IS NOT NULL
            AND reviewed_at IS NULL AND reviewed_by IS NULL AND review_note IS NULL)
        OR (status IN ('approved','rejected')
            AND evidence_storage_key IS NOT NULL AND submitted_at IS NOT NULL AND reviewed_at IS NOT NULL)),
    CONSTRAINT ck_capacity_orders_rejection_note CHECK (status <> 'rejected' OR review_note IS NOT NULL),
    CONSTRAINT ck_capacity_orders_cancelled_purchase CHECK (status <> 'cancelled' OR kind = 'purchase')
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_capacity_orders_reference ON capacity_orders(reference)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_capacity_orders_source
    ON capacity_orders(source_order_id) WHERE source_order_id IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_capacity_orders_primary_renewal
    ON capacity_orders(tenant_id, billing_month) WHERE kind = 'renewal' AND source_order_id IS NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_capacity_orders_open_purchase
    ON capacity_orders(tenant_id) WHERE kind = 'purchase' AND status = 'awaiting_payment'$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_capacity_orders_tenant_month ON capacity_orders(tenant_id, billing_month, status)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_capacity_orders_tenant_created ON capacity_orders(tenant_id, created_at DESC, id DESC)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_capacity_orders_status_created ON capacity_orders(status, created_at DESC, id DESC)$ddl$);
-- The renewal worker scans approved orders of the previous month and expires awaiting orders of earlier months.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_capacity_orders_month_approved
    ON capacity_orders(billing_month, tenant_id) WHERE status = 'approved'$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_capacity_orders_expiry ON capacity_orders(billing_month) WHERE status = 'awaiting_payment'$ddl$);

CREATE TABLE IF NOT EXISTS company_transfer_requests (
    id UUID PRIMARY KEY,
    applicant_user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    target_tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    choice VARCHAR(8) NOT NULL CHECK (choice IN ('paid','free')),
    status VARCHAR(24) NOT NULL DEFAULT 'payment_review'
        CHECK (status IN ('payment_review','admission_created','rejected','withdrawn')),
    method VARCHAR(24) NOT NULL CHECK (method IN ('invitation','verified_domain','sso')),
    invitation_code VARCHAR(32),
    fee_amount_minor BIGINT NOT NULL CHECK (fee_amount_minor >= 0),
    currency VARCHAR(3) NOT NULL,
    instructions TEXT NOT NULL,
    free_consent_at TIMESTAMPTZ,
    payment_confirmed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    reviewed_at TIMESTAMPTZ,
    reviewed_by_user_id UUID REFERENCES users(id) ON DELETE SET NULL,
    review_reason TEXT,
    admission_request_id UUID UNIQUE REFERENCES company_admission_requests(id) ON DELETE CASCADE,
    CHECK (source_tenant_id <> target_tenant_id),
    CHECK ((choice='paid' AND free_consent_at IS NULL) OR (choice='free' AND free_consent_at IS NOT NULL)),
    CHECK (status <> 'admission_created' OR admission_request_id IS NOT NULL),
    CHECK (admission_request_id IS NULL OR choice='free' OR payment_confirmed_at IS NOT NULL)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_company_transfer_payment_applicant
    ON company_transfer_requests(applicant_user_id) WHERE status='payment_review'$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_company_transfer_review
    ON company_transfer_requests(status,created_at DESC,id DESC)$ddl$);
-- Serves a member's own pages (list_member_page) and ON DELETE CASCADE when the member is deleted.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_company_transfer_applicant
    ON company_transfer_requests (applicant_user_id, created_at DESC, id DESC)$ddl$);

CREATE OR REPLACE FUNCTION protect_company_transfer_snapshot() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF ROW(NEW.applicant_user_id,NEW.source_tenant_id,NEW.target_tenant_id,NEW.choice,NEW.method,
           NEW.invitation_code,NEW.fee_amount_minor,NEW.currency,NEW.instructions,NEW.free_consent_at,NEW.created_at)
       IS DISTINCT FROM
       ROW(OLD.applicant_user_id,OLD.source_tenant_id,OLD.target_tenant_id,OLD.choice,OLD.method,
           OLD.invitation_code,OLD.fee_amount_minor,OLD.currency,OLD.instructions,OLD.free_consent_at,OLD.created_at) THEN
RAISE EXCEPTION 'Transfer policy snapshot and consent are immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
SELECT pg_temp.baseline_ensure_trigger('company_transfer_requests', 'company_transfer_snapshot_immutable',
    $ddl$BEFORE UPDATE ON %s FOR EACH ROW EXECUTE FUNCTION protect_company_transfer_snapshot()$ddl$);

CREATE TABLE IF NOT EXISTS okr_key_results (
	id UUID NOT NULL, 
	objective_id UUID NOT NULL, 
	title VARCHAR(500) NOT NULL, 
	target_value FLOAT NOT NULL, 
	current_value FLOAT NOT NULL, 
	unit VARCHAR(50), 
	focus_ref VARCHAR(200), 
	status VARCHAR(20) NOT NULL, 
	last_updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(objective_id) REFERENCES okr_objectives (id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_okr_key_results_objective_id ON okr_key_results (objective_id)$ddl$);

CREATE TABLE IF NOT EXISTS org_members (
	id UUID NOT NULL, 
	open_id VARCHAR(100), 
	unionid VARCHAR(100), 
	external_id VARCHAR(100), 
	provider_id UUID, 
	name VARCHAR(100) NOT NULL, 
	name_translit_full VARCHAR(255), 
	name_translit_initial VARCHAR(50), 
	email VARCHAR(200), 
	avatar_url VARCHAR(500), 
	title VARCHAR(200) NOT NULL, 
	phone VARCHAR(50), 
	status VARCHAR(20) NOT NULL, 
	tenant_id UUID, 
	user_id UUID, 
	PRIMARY KEY (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_org_members_external_id ON org_members (external_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_org_members_open_id ON org_members (open_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_org_members_name_translit_full ON org_members (name_translit_full)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_org_members_tenant_id ON org_members (tenant_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_org_members_unionid ON org_members (unionid)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_org_members_name_translit_initial ON org_members (name_translit_initial)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_org_members_user_tenant ON org_members (user_id, tenant_id) WHERE user_id IS NOT NULL$ddl$);

CREATE TABLE IF NOT EXISTS skill_files (
	id UUID NOT NULL, 
	skill_id UUID NOT NULL, 
	path VARCHAR(500) NOT NULL, 
	content TEXT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(skill_id) REFERENCES skills (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_skill_files_skill_path ON skill_files (skill_id, path)$ddl$);

CREATE TABLE IF NOT EXISTS agents (
	id UUID NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	avatar_url VARCHAR(500), 
	role_description VARCHAR(500) NOT NULL, 
	bio TEXT, 
	welcome_message TEXT, 
	creator_id UUID NOT NULL, 
	tenant_id UUID, 
	agent_type VARCHAR(20) NOT NULL DEFAULT 'openclaw',
	gogcli_enabled BOOLEAN DEFAULT 'false' NOT NULL, 
	api_key_hash VARCHAR(128), 
	openclaw_last_seen TIMESTAMP WITH TIME ZONE, 
	status agent_status_enum NOT NULL DEFAULT 'creating', 
    setup_pending BOOLEAN NOT NULL DEFAULT false,
    primary_workspace_id VARCHAR(20) NOT NULL DEFAULT left(replace(gen_random_uuid()::text, '-', ''), 20),
	container_id VARCHAR(100), 
	container_port INTEGER, 
	openclaw_image_id VARCHAR(200),
	primary_model_id UUID, 
	fallback_model_id UUID, 
	autonomy_policy JSON NOT NULL DEFAULT '{}', 
	max_tokens_per_day INTEGER, 
	max_tokens_per_month INTEGER, 
	tokens_used_today INTEGER NOT NULL DEFAULT 0, 
	tokens_used_month INTEGER NOT NULL DEFAULT 0, 
	last_daily_reset TIMESTAMP WITH TIME ZONE, 
	last_monthly_reset TIMESTAMP WITH TIME ZONE, 
	tokens_used_total INTEGER NOT NULL DEFAULT 0, 
	cache_read_tokens_today INTEGER NOT NULL DEFAULT 0, 
	cache_read_tokens_month INTEGER NOT NULL DEFAULT 0, 
	cache_read_tokens_total INTEGER NOT NULL DEFAULT 0, 
	cache_creation_tokens_today INTEGER NOT NULL DEFAULT 0, 
	cache_creation_tokens_month INTEGER NOT NULL DEFAULT 0, 
	cache_creation_tokens_total INTEGER NOT NULL DEFAULT 0, 
	context_window_size INTEGER NOT NULL DEFAULT 100, 
	max_tool_rounds INTEGER NOT NULL DEFAULT 50, 
	max_triggers INTEGER NOT NULL, 
	min_poll_interval_min INTEGER NOT NULL, 
	webhook_rate_limit INTEGER NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE, 
	is_expired BOOLEAN NOT NULL DEFAULT false, 
	is_system BOOLEAN NOT NULL DEFAULT false, 
	access_mode VARCHAR(20) NOT NULL, 
	company_access_level VARCHAR(20) NOT NULL, 
	llm_calls_today INTEGER NOT NULL DEFAULT 0, 
	max_llm_calls_per_day INTEGER NOT NULL DEFAULT 1000,
	llm_calls_reset_at TIMESTAMP WITH TIME ZONE, 
	template_id UUID, 
	heartbeat_enabled BOOLEAN NOT NULL DEFAULT true, 
	heartbeat_interval_minutes INTEGER NOT NULL, 
	heartbeat_active_hours VARCHAR(20) NOT NULL DEFAULT '09:00-18:00', 
	last_heartbeat_at TIMESTAMP WITH TIME ZONE, 
	timezone VARCHAR(50), 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	last_active_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(creator_id) REFERENCES users (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id), 
	FOREIGN KEY(primary_model_id) REFERENCES llm_models (id), 
	FOREIGN KEY(fallback_model_id) REFERENCES llm_models (id), 
	FOREIGN KEY(template_id) REFERENCES agent_templates (id)
);

-- Explicit legacy upgrade: accounts and agents from before avatars get the built-in one that a new one with their id gets
-- (BuiltinAvatar.for_id), once, in the bootstrap that adds avatar_images. It replaces the address of another site too,
-- which no page shows.
DO $$ BEGIN
    IF to_regclass(format('%I.avatar_images', current_schema())) IS NULL THEN
        UPDATE agents SET avatar_url = '/api/avatars/builtin/' || (
            ARRAY['crab', 'owl', 'fox', 'octopus', 'cat', 'bear', 'frog', 'penguin', 'rabbit', 'robot',
                  'lion', 'panda', 'elephant', 'whale', 'turtle', 'bee', 'unicorn', 'alien', 'ghost', 'astronaut']
        )[get_byte(uuid_send(id), 15) % 20 + 1] WHERE COALESCE(avatar_url, '') NOT LIKE '/%';
        UPDATE users SET avatar_url = '/api/avatars/builtin/' || (
            ARRAY['sun', 'moon', 'star', 'cloud', 'rainbow', 'mountain', 'wave', 'tree', 'cactus', 'flower', 'mushroom',
                  'strawberry', 'avocado', 'pineapple', 'teacup', 'balloon', 'rocket', 'planet', 'lighthouse', 'snowman']
        )[get_byte(uuid_send(id), 15) % 20 + 1] WHERE COALESCE(avatar_url, '') NOT LIKE '/%';
    END IF;
END $$;
-- One image per account or agent. The id is the public address, so replacing an image gives it a new id.
CREATE TABLE IF NOT EXISTS avatar_images (
    id UUID PRIMARY KEY,
    user_id UUID UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    agent_id UUID UNIQUE REFERENCES agents(id) ON DELETE CASCADE,
    image BYTEA NOT NULL CHECK (octet_length(image) BETWEEN 1 AND 262144),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (num_nonnulls(user_id, agent_id) = 1)
);
-- A checkpoint outlives payment. Only the runtime records an observed stop or explicitly resumes an agent.
CREATE TABLE IF NOT EXISTS agent_billing_suspensions (
    agent_id UUID PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL,
    invoice_id UUID NOT NULL,
    stopped_at TIMESTAMPTZ,
    FOREIGN KEY (tenant_id,invoice_id) REFERENCES organization_billing_invoices(tenant_id,id) ON DELETE CASCADE
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_billing_suspensions_pending
    ON agent_billing_suspensions(agent_id) WHERE stopped_at IS NULL$ddl$);

-- Explicit legacy upgrade: assign each existing agent its own workspace ID once.
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute WHERE attrelid = 'agents'::regclass AND attname = 'primary_workspace_id'
        AND attnum > 0 AND NOT attisdropped
    ) THEN
        ALTER TABLE agents ADD COLUMN primary_workspace_id VARCHAR(20) NOT NULL
            DEFAULT left(replace(gen_random_uuid()::text, '-', ''), 20);
    END IF;
END $$;

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_agents_primary_workspace_id ON agents (primary_workspace_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agents_tenant_id ON agents (tenant_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agents_creator_id ON agents (creator_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agents_api_key_hash ON agents (api_key_hash) WHERE api_key_hash IS NOT NULL$ddl$);

-- Heartbeat selection (agent_dao.list_heartbeat_candidates). The due bound is an expression index, not a stored column:
-- the UTC wall-clock instant the next heartbeat is due (last_heartbeat_at plus the interval, 240 minutes for 0,
-- -infinity for an agent that never ran). Every writer of last_heartbeat_at or heartbeat_interval_minutes moves it in
-- the same statement, and creating it rewrites no row. AT TIME ZONE 'UTC' keeps it immutable, which timestamptz plus an
-- interval is not. The query repeats the expression, both flags and the status list verbatim. Time zones, active
-- hours, organization state and expiry stay query-time filters.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agents_heartbeat_due ON agents ((COALESCE((last_heartbeat_at AT TIME ZONE 'UTC') + make_interval(mins => COALESCE(NULLIF(heartbeat_interval_minutes, 0), 240)), '-infinity'::timestamp)), id) WHERE heartbeat_enabled IS TRUE AND is_expired IS FALSE AND status IN ('running', 'idle')$ddl$);

-- An agent past expires_at is selected whatever its interval or active hours, so expiry has its own bound.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agents_heartbeat_expiry ON agents (expires_at, id) WHERE heartbeat_enabled IS TRUE AND is_expired IS FALSE AND status IN ('running', 'idle') AND expires_at IS NOT NULL$ddl$);

-- Human messages accepted per agent on one local calendar day (agents of organizations only); a row holding an
-- earlier usage_date counts as zero, so there is no reset job.
CREATE TABLE IF NOT EXISTS agent_daily_message_usage (
    agent_id UUID PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    usage_date DATE NOT NULL,
    messages_used INTEGER NOT NULL CHECK (messages_used >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Last measured host workspace directory plus guest writable-layer bytes per agent (agents of organizations only).
-- over_since is set while the measurement exceeds limit_bytes and blocks new human work; notified_at records the one
-- in-app alert of that overage. A failed walk never changes the stored sizes or over_since; for an agent never
-- measured it leaves a row with NULL measured_at whose zero sizes are placeholders.
-- walk_failed_at is the start of the latest attempt whose directory walk passed its deadline, walk_failures how many
-- walks in a row failed and walk_retry_at the earliest instant the worker walks the agent again: ten minutes after the
-- first failed walk started, twice as long after each further one, six hours at most (agent_workspace_usage_dao.py owns
-- the schedule). The three are set together and cleared together by the first stored measurement that started at or
-- after walk_failed_at, so a restart never shortens a wait. remeasure_requested_at is the moment a request path handed
-- its re-measure to the worker; the first stored measurement that started at or after it clears it. The next pass
-- measures an agent first when its wait is over or a request is newer than its latest failed walk; a request that walk
-- started at or after has had its one attempt and does not skip the wait again.
CREATE TABLE IF NOT EXISTS agent_workspace_usage (
    agent_id UUID PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    dir_bytes BIGINT NOT NULL CHECK (dir_bytes >= 0),
    layer_bytes BIGINT NOT NULL CHECK (layer_bytes >= 0),
    limit_bytes BIGINT NOT NULL CHECK (limit_bytes > 0),
    measured_at TIMESTAMPTZ,
    over_since TIMESTAMPTZ,
    notified_at TIMESTAMPTZ,
    walk_failed_at TIMESTAMPTZ,
    remeasure_requested_at TIMESTAMPTZ,
    walk_failures INTEGER NOT NULL DEFAULT 0 CHECK (walk_failures >= 0),
    walk_retry_at TIMESTAMPTZ,
    CONSTRAINT ck_agent_workspace_usage_walk_failure CHECK (
        (walk_failed_at IS NULL) = (walk_failures = 0) AND (walk_failed_at IS NULL) = (walk_retry_at IS NULL)
    )
);

-- Explicit legacy upgrade: failed walks can create a row before the first measurement, and a failed walk stored before
-- the retry columns existed counts as the first failure, due at once.
DO $$ BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'agent_workspace_usage'::regclass AND attname = 'measured_at' AND attnotnull
    ) THEN
        ALTER TABLE agent_workspace_usage ALTER COLUMN measured_at DROP NOT NULL;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute WHERE attrelid = 'agent_workspace_usage'::regclass AND attname = 'walk_failed_at'
    ) THEN
        ALTER TABLE agent_workspace_usage ADD COLUMN walk_failed_at TIMESTAMPTZ;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'agent_workspace_usage'::regclass AND attname = 'remeasure_requested_at'
    ) THEN
        ALTER TABLE agent_workspace_usage ADD COLUMN remeasure_requested_at TIMESTAMPTZ;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute WHERE attrelid = 'agent_workspace_usage'::regclass AND attname = 'walk_failures'
    ) THEN
        ALTER TABLE agent_workspace_usage
            ADD COLUMN walk_failures INTEGER NOT NULL DEFAULT 0 CHECK (walk_failures >= 0),
            ADD COLUMN walk_retry_at TIMESTAMPTZ;
        UPDATE agent_workspace_usage SET walk_failures = 1, walk_retry_at = walk_failed_at
        WHERE walk_failed_at IS NOT NULL;
        ALTER TABLE agent_workspace_usage ADD CONSTRAINT ck_agent_workspace_usage_walk_failure CHECK (
            (walk_failed_at IS NULL) = (walk_failures = 0) AND (walk_failed_at IS NULL) = (walk_retry_at IS NULL)
        );
    END IF;
END $$;

-- Last reconciled state of the durable workspace mirror, one row per agent and workspace-relative path. The local_*
-- columns fingerprint the guest-visible file (inode, size, mtime and ctime in ns) and content_sha256 its bytes at that
-- moment, while remote_etag, remote_size and remote_token describe the stored object it matched. A row is written only
-- after its path finished, and a row whose generation differs from the agent directory's marker is no base. skip_reason
-- marks a path the mirror holds back: 'too_large' a file storage refuses to take, 'refused' an object storage refuses
-- to serve or take for good. A 'refused' row never names a stored object (no remote_* columns), so it is no deletion base.
CREATE TABLE IF NOT EXISTS agent_workspace_mirror_entries (
    agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    generation UUID NOT NULL,
    local_ino BIGINT NOT NULL,
    local_size BIGINT NOT NULL,
    local_mtime_ns BIGINT NOT NULL,
    local_ctime_ns BIGINT NOT NULL,
    local_mode INTEGER,
    content_sha256 TEXT,
    remote_etag TEXT,
    remote_size BIGINT,
    remote_token TEXT,
    skip_reason TEXT CHECK (skip_reason IS NULL OR skip_reason IN ('too_large', 'refused')),
    synced_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (agent_id, path)
);

-- Explicit legacy upgrade: a manifest created before 'refused' only accepts 'too_large'. Replace just the check on
-- skip_reason that lacks it, found in the catalog first so a rerun locks nothing; rows are kept.
DO $$
DECLARE
    legacy_constraints TEXT[];
    legacy_constraint TEXT;
BEGIN
    SELECT array_agg(conname::text) INTO legacy_constraints
    FROM pg_constraint
    WHERE conrelid = 'agent_workspace_mirror_entries'::regclass AND contype = 'c'
        AND pg_get_constraintdef(oid) LIKE '%skip_reason%'
        AND pg_get_constraintdef(oid) NOT LIKE '%refused%';
    IF legacy_constraints IS NOT NULL THEN
        FOREACH legacy_constraint IN ARRAY legacy_constraints LOOP
            EXECUTE format('ALTER TABLE agent_workspace_mirror_entries DROP CONSTRAINT %I', legacy_constraint);
        END LOOP;
        ALTER TABLE agent_workspace_mirror_entries
            ADD CONSTRAINT agent_workspace_mirror_entries_skip_reason_check
            CHECK (skip_reason IS NULL OR skip_reason IN ('too_large', 'refused'));
    END IF;
END $$;

-- Tier-upsell evidence: one 'threshold' row per continuous stretch an agent's resource stayed at or above the pressure
-- threshold of its limit (memory, workspace_disk, managed_storage: bytes; cpu: millicpus), one 'oom_kill' row per guest
-- OOM kill. No foreign key to agents so rows outlive the agent (agent_name is a snapshot); they belong to the tenant
-- and leave with it. At most one threshold episode is open per agent and resource; an OOM kill is keyed by its event.
CREATE TABLE IF NOT EXISTS agent_resource_pressure_episodes (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    agent_id UUID,
    agent_name TEXT NOT NULL,
    tier VARCHAR(16) NOT NULL CHECK (tier IN ('pro','max','ultra')),
    resource VARCHAR(20) NOT NULL CHECK (resource IN ('memory','cpu','workspace_disk','managed_storage')),
    kind VARCHAR(16) NOT NULL DEFAULT 'threshold' CHECK (kind IN ('threshold','oom_kill')),
    limit_value BIGINT NOT NULL CHECK (limit_value > 0),
    peak_value BIGINT NOT NULL CHECK (peak_value >= 0),
    peak_ratio DOUBLE PRECISION NOT NULL CHECK (peak_ratio >= 0),
    threshold_ratio DOUBLE PRECISION NOT NULL CHECK (threshold_ratio > 0 AND threshold_ratio <= 1),
    started_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    sample_count INTEGER NOT NULL DEFAULT 1 CHECK (sample_count >= 1),
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    event_key TEXT,
    CHECK (last_seen_at >= started_at),
    CHECK (ended_at IS NULL OR ended_at >= started_at),
    CHECK ((kind = 'oom_kill') = (event_key IS NOT NULL)),
    CHECK (kind <> 'oom_kill' OR (resource = 'memory' AND ended_at IS NOT NULL))
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_agent_resource_pressure_open
ON agent_resource_pressure_episodes (tenant_id, (COALESCE(agent_id, '00000000-0000-0000-0000-000000000000'::uuid)), resource)
WHERE ended_at IS NULL AND kind = 'threshold'$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_agent_resource_pressure_oom_event
ON agent_resource_pressure_episodes (agent_id, event_key) WHERE kind = 'oom_kill'$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_resource_pressure_open_agent
ON agent_resource_pressure_episodes (agent_id) WHERE ended_at IS NULL AND kind = 'threshold'$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_resource_pressure_started
ON agent_resource_pressure_episodes (started_at DESC, id DESC)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_resource_pressure_tenant_started
ON agent_resource_pressure_episodes (tenant_id, started_at DESC)$ddl$);

CREATE TABLE IF NOT EXISTS tavily_proxy_tokens (
    agent_id UUID PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    token_hash BYTEA NOT NULL CHECK (octet_length(token_hash) = 32)
);

CREATE TABLE IF NOT EXISTS company_transfer_retained_agents (
    agent_id UUID PRIMARY KEY REFERENCES agents(id) ON DELETE RESTRICT,
    transfer_request_id UUID NOT NULL REFERENCES company_transfer_requests(id) ON DELETE RESTRICT,
    original_user_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    source_tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    holder_user_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    sealed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS company_transfer_runtime_cleanup (
    agent_id UUID PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    transfer_request_id UUID NOT NULL REFERENCES company_transfer_requests(id) ON DELETE RESTRICT,
    choice TEXT NOT NULL CHECK (choice IN ('paid','free')),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','completed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ
);

-- Legacy pending intents are due immediately. Skip the ALTER on reruns so writers are not blocked.
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='company_transfer_runtime_cleanup'::regclass
                   AND attname='next_attempt_at' AND NOT attisdropped) THEN
        ALTER TABLE company_transfer_runtime_cleanup ADD COLUMN next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now();
    END IF;
END $$;

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_company_transfer_cleanup_pending
ON company_transfer_runtime_cleanup(created_at,agent_id) WHERE state='pending'$ddl$);
-- The retry scan reads pending intents in the order they fall due.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_company_transfer_cleanup_due
ON company_transfer_runtime_cleanup(next_attempt_at,agent_id) WHERE state='pending'$ddl$);

-- No foreign keys to agents, users or tenants: cleanup must survive their deletion. The history pieces below belong to
-- their job alone.
CREATE TABLE IF NOT EXISTS agent_deletion_cleanup (
    agent_id UUID PRIMARY KEY,
    name TEXT NOT NULL,
    creator_id UUID NOT NULL,
    tenant_id UUID,
    container_id TEXT,
    workspace_path TEXT NOT NULL,
    archive_path TEXT NOT NULL UNIQUE,
    -- How many pieces the frozen task history has and how many bytes they add up to; the pieces are in
    -- agent_deletion_history until the job completes.
    history_pieces INTEGER NOT NULL DEFAULT 0 CHECK (history_pieces >= 0),
    history_bytes BIGINT NOT NULL DEFAULT 0 CHECK (history_bytes >= 0),
    phase TEXT NOT NULL DEFAULT 'pending' CHECK (phase IN ('pending', 'removing', 'archiving', 'completed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    CHECK ((phase = 'completed') = (completed_at IS NOT NULL)),
    CONSTRAINT ck_agent_deletion_cleanup_history CHECK ((history_pieces = 0) = (history_bytes = 0))
);

-- The task history frozen with the job, as the bytes of task_history.json cut into pieces of at most 64 KiB: the file
-- is the pieces' bodies joined in seq order, so the archive is written and checked a bounded page at a time. The
-- bound is the table's own (a page of pieces is bounded by its row count only because no piece can be larger).
CREATE TABLE IF NOT EXISTS agent_deletion_history (
    agent_id UUID NOT NULL REFERENCES agent_deletion_cleanup(agent_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL CHECK (seq > 0),
    body BYTEA NOT NULL CHECK (octet_length(body) BETWEEN 1 AND 65536),
    PRIMARY KEY (agent_id, seq)
);

-- Explicit legacy upgrade: jobs created before the history was kept as pieces hold the whole text in task_history. The
-- text of every job still outstanding moves into pieces (the size they had when it moved), completed jobs drop theirs
-- (their archive holds it), and the column goes. A rerun finds no such column and skips.
DO $$ BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'agent_deletion_cleanup' AND column_name = 'task_history'
    ) THEN
        ALTER TABLE agent_deletion_cleanup
            ADD COLUMN history_pieces INTEGER NOT NULL DEFAULT 0 CHECK (history_pieces >= 0),
            ADD COLUMN history_bytes BIGINT NOT NULL DEFAULT 0 CHECK (history_bytes >= 0);
        INSERT INTO agent_deletion_history (agent_id, seq, body)
        SELECT c.agent_id, row_number() OVER (PARTITION BY c.agent_id ORDER BY cut),
               substring(convert_to(c.task_history, 'UTF8') FROM cut + 1 FOR 65536)
        FROM agent_deletion_cleanup c
        CROSS JOIN LATERAL generate_series(0, octet_length(convert_to(c.task_history, 'UTF8')) - 1, 65536) AS cut
        WHERE c.phase <> 'completed';
        UPDATE agent_deletion_cleanup c SET history_pieces = h.pieces, history_bytes = h.bytes
        FROM (SELECT agent_id, count(*) AS pieces, sum(octet_length(body)) AS bytes
              FROM agent_deletion_history GROUP BY agent_id) h
        WHERE h.agent_id = c.agent_id;
        ALTER TABLE agent_deletion_cleanup
            ADD CONSTRAINT ck_agent_deletion_cleanup_history CHECK ((history_pieces = 0) = (history_bytes = 0)),
            DROP COLUMN task_history;
    END IF;
END $$;

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_deletion_cleanup_pending
ON agent_deletion_cleanup(attempts,created_at,agent_id) WHERE phase <> 'completed'$ddl$);
-- Serves the archive retention scan of completed jobs (AGENT_DELETION_ARCHIVE_RETENTION_DAYS); a pending job is outside it.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_deletion_cleanup_completed
ON agent_deletion_cleanup(completed_at,agent_id) WHERE phase = 'completed'$ddl$);

-- Managed S3 byte accounting (storage_runtime/AGENTS.md). No foreign keys: object accounting must survive agent,
-- user and tenant deletion until the objects themselves are removed. The usage row is the per-agent serialization
-- point; charged_bytes always equals the sum of GREATEST(committed_bytes, reserved_bytes) over the agent's objects.
-- change_stamp advances in every transaction that locks the row, so it moves with every managed mutation; the workspace
-- mirror reuses an agent's storage listing while it holds (docs/workspace-mirror.md).
CREATE TABLE IF NOT EXISTS agent_storage_usage (
    agent_id UUID PRIMARY KEY,
    charged_bytes BIGINT NOT NULL DEFAULT 0 CHECK (charged_bytes >= 0),
    change_stamp BIGINT NOT NULL DEFAULT 0 CHECK (change_stamp >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- A settled row holds only committed_bytes. A pending row (operation_id set) keeps its conservative charge until an
-- exact outcome is observed: reserved_bytes is what an unconfirmed write may leave, expected_etag the MD5 that proves
-- it landed, and outcome_unknown marks that the provider call has finished without a usable answer.
CREATE TABLE IF NOT EXISTS agent_storage_objects (
    agent_id UUID NOT NULL,
    object_key TEXT NOT NULL,
    committed_bytes BIGINT NOT NULL DEFAULT 0 CHECK (committed_bytes >= 0),
    reserved_bytes BIGINT NOT NULL DEFAULT 0 CHECK (reserved_bytes >= 0),
    operation_id UUID,
    operation_kind TEXT CHECK (operation_kind IN ('write', 'delete')),
    outcome_unknown BOOLEAN NOT NULL DEFAULT false,
    expected_etag TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (agent_id, object_key),
    CHECK ((operation_id IS NULL) = (operation_kind IS NULL)),
    CHECK (operation_id IS NOT NULL OR (reserved_bytes = 0 AND NOT outcome_unknown AND expected_etag IS NULL)),
    CHECK (operation_kind IS DISTINCT FROM 'delete' OR reserved_bytes = 0)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_storage_objects_pending
    ON agent_storage_objects(updated_at) WHERE operation_id IS NOT NULL$ddl$);

-- No foreign keys: cancelled start cleanup must survive agent, user and tenant deletion.
CREATE TABLE IF NOT EXISTS agent_start_operations (
    agent_id uuid PRIMARY KEY,
    operation_id uuid NOT NULL UNIQUE,
    state text NOT NULL CHECK (state IN ('pending', 'succeeded', 'cancelled')),
    creator_id uuid NOT NULL,
    tenant_id uuid,
    expected_container_id text,
    candidate_id text,
    candidate_port integer,
    cleanup_complete boolean NOT NULL DEFAULT false,
    billing_resume boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now()
);
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='agent_start_operations'::regclass
                   AND attname='billing_resume' AND NOT attisdropped) THEN
        ALTER TABLE agent_start_operations ADD COLUMN billing_resume boolean NOT NULL DEFAULT false;
    END IF;
END $$;
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS agent_start_operations_pending_idx
    ON agent_start_operations(updated_at) WHERE state = 'pending'$ddl$);

CREATE TABLE IF NOT EXISTS agent_start_retry_metadata (
    operation_id uuid PRIMARY KEY,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_attempt_at timestamptz,
    next_retry_at timestamptz,
    last_failure_code text CHECK (last_failure_code IN (
        'capacity_exceeded', 'configuration_failed', 'readiness_failed', 'ownership_conflict',
        'runtime_failed', 'publication_failed', 'upgrade_in_progress'
    )),
    updated_at timestamptz NOT NULL DEFAULT now()
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS agent_start_retry_due_idx
    ON agent_start_retry_metadata(next_retry_at) WHERE next_retry_at IS NOT NULL$ddl$);
CREATE OR REPLACE FUNCTION sync_agent_start_retry_metadata() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        DELETE FROM agent_start_retry_metadata WHERE operation_id = OLD.operation_id;
    ELSIF OLD.operation_id <> NEW.operation_id THEN
        DELETE FROM agent_start_retry_metadata WHERE operation_id = OLD.operation_id;
    ELSIF NEW.state <> 'pending' THEN
        UPDATE agent_start_retry_metadata SET next_retry_at = NULL, updated_at = now()
            WHERE operation_id = NEW.operation_id;
    END IF;
    RETURN NULL;
END;
$$;
SELECT pg_temp.baseline_ensure_trigger('agent_start_operations', 'agent_start_retry_state_changed',
    $ddl$AFTER DELETE OR UPDATE ON %s FOR EACH ROW EXECUTE FUNCTION sync_agent_start_retry_metadata()$ddl$);

-- One recorded guest loss per agent, cleared when a start publishes a new guest. No foreign key:
-- agent and tenant deletion remove it explicitly, like agent_start_operations.
CREATE TABLE IF NOT EXISTS agent_runtime_losses (
    agent_id uuid PRIMARY KEY,
    reason text NOT NULL CHECK (reason IN ('container_missing', 'image_unavailable', 'container_stopped')),
    recorded_container_id text,
    image text,
    detected_at timestamptz NOT NULL DEFAULT now(),
    notified_at timestamptz
);

CREATE TABLE IF NOT EXISTS agent_setups (
    agent_id UUID PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    inputs JSONB NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'running', 'succeeded', 'failed')),
    claim_token UUID,
    lease_until TIMESTAMPTZ,
    failure_code TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((state = 'running') = (claim_token IS NOT NULL AND lease_until IS NOT NULL)),
    CHECK ((state = 'failed') = (failure_code IS NOT NULL))
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_setups_claim ON agent_setups (created_at, agent_id)
WHERE state IN ('pending', 'running')$ddl$);

CREATE TABLE IF NOT EXISTS agent_setup_mcp_work (
    agent_id uuid NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    server_id text NOT NULL CHECK (length(server_id) BETWEEN 1 AND 512),
    owner_id uuid NOT NULL,
    tenant_id uuid,
    requester_id uuid NOT NULL,
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','running','succeeded','warning')),
    warning_code text CHECK (warning_code IN ('missing_credentials','authorization_required',
        'unsupported_remote_transport','connection_failed','tools_unverified','import_failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    claim_token uuid,
    claimed_at timestamptz,
    lease_until timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (agent_id,server_id),
    CHECK ((state = 'running') = (claim_token IS NOT NULL AND lease_until IS NOT NULL)),
    CHECK ((state = 'warning') = (warning_code IS NOT NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS agent_setup_mcp_work_queue_idx
    ON agent_setup_mcp_work(updated_at,agent_id,server_id) WHERE state IN ('pending','running')$ddl$);

CREATE TABLE IF NOT EXISTS okr_progress_logs (
	id UUID NOT NULL, 
	kr_id UUID NOT NULL, 
	previous_value FLOAT NOT NULL, 
	new_value FLOAT NOT NULL, 
	source VARCHAR(30) NOT NULL, 
	note TEXT, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(kr_id) REFERENCES okr_key_results (id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_okr_progress_logs_kr_id ON okr_progress_logs (kr_id)$ddl$);

-- A manual "Nudge missing OKRs" request and the work it queued. The run keeps who asked, for which OKR agent and
-- period. Each target is one person or digital employee to reach, with the effects already confirmed so a restarted
-- worker finishes only what is missing. A target repeats its run's tenant, agent, initiator and period so one partial
-- unique index keeps overlapping requests from queueing a subject twice. Everything cascades from its owners.
CREATE TABLE IF NOT EXISTS okr_outreach_runs (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    initiated_by UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    period_start DATE NOT NULL,
    period_end DATE NOT NULL CHECK (period_end >= period_start),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_okr_outreach_runs_tenant_id ON okr_outreach_runs (tenant_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_okr_outreach_runs_agent_id ON okr_outreach_runs (agent_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_okr_outreach_runs_initiator ON okr_outreach_runs (initiated_by)$ddl$);

CREATE TABLE IF NOT EXISTS okr_outreach_targets (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES okr_outreach_runs(id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL,
    agent_id UUID NOT NULL,
    initiated_by UUID NOT NULL,
    period_start DATE NOT NULL,
    period_end DATE NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('member', 'agent')),
    member_id UUID REFERENCES org_members(id) ON DELETE CASCADE,
    subject_agent_id UUID REFERENCES agents(id) ON DELETE CASCADE,
    subject_id UUID GENERATED ALWAYS AS (COALESCE(member_id, subject_agent_id)) STORED,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'running', 'done', 'skipped', 'failed', 'unresolved')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    claim_token UUID,
    lease_expires_at TIMESTAMP WITH TIME ZONE,
    effects JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(effects) = 'object'),
    detail TEXT NOT NULL DEFAULT '' CHECK (char_length(detail) <= 500),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    finished_at TIMESTAMP WITH TIME ZONE,
    CHECK ((kind = 'member' AND member_id IS NOT NULL AND subject_agent_id IS NULL)
        OR (kind = 'agent' AND subject_agent_id IS NOT NULL AND member_id IS NULL)),
    CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((state = 'running') = (claim_token IS NOT NULL)),
    CHECK ((state IN ('pending', 'running')) = (finished_at IS NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_okr_outreach_targets_run_id ON okr_outreach_targets (run_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_okr_outreach_targets_member ON okr_outreach_targets (member_id)
    WHERE member_id IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_okr_outreach_targets_subject_agent ON okr_outreach_targets (subject_agent_id)
    WHERE subject_agent_id IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_okr_outreach_targets_subject
    ON okr_outreach_targets (agent_id, period_start, kind, subject_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_okr_outreach_targets_due
    ON okr_outreach_targets ((COALESCE(lease_expires_at, available_at))) WHERE state IN ('pending', 'running')$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_okr_outreach_targets_active_subject
    ON okr_outreach_targets (agent_id, period_start, kind, subject_id) WHERE state IN ('pending', 'running')$ddl$);
CREATE TABLE IF NOT EXISTS agent_activity_logs (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	action_type activity_action_enum NOT NULL, 
	summary VARCHAR(500) NOT NULL, 
	detail_json JSON, 
	related_id UUID, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_activity_logs_agent_id ON agent_activity_logs (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_activity_logs_created_at ON agent_activity_logs (created_at)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_activity_logs_timeline
    ON agent_activity_logs (agent_id, created_at DESC, id DESC)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_activity_logs_schedule_history
    ON agent_activity_logs (agent_id, (detail_json ->> 'schedule_id'), created_at DESC, id DESC)
    WHERE action_type = 'schedule_run'$ddl$);

CREATE TABLE IF NOT EXISTS agent_agent_relationships (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	target_agent_id UUID NOT NULL, 
	relation VARCHAR(50) NOT NULL, 
	description TEXT NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE, 
	created_by_user_id UUID, 
	updated_by_user_id UUID, 
	PRIMARY KEY (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE, 
	FOREIGN KEY(target_agent_id) REFERENCES agents (id) ON DELETE CASCADE, 
	FOREIGN KEY(created_by_user_id) REFERENCES users (id), 
	FOREIGN KEY(updated_by_user_id) REFERENCES users (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_agent_relationships_agent_id ON agent_agent_relationships (agent_id)$ddl$);

-- Serves ON DELETE CASCADE from the target agent.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_agent_relationships_target_agent_id
    ON agent_agent_relationships (target_agent_id)$ddl$);

CREATE TABLE IF NOT EXISTS agent_focus_items (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	key VARCHAR(200) NOT NULL, 
	title VARCHAR(200), 
	description TEXT NOT NULL, 
	status VARCHAR(24) NOT NULL, 
	kind VARCHAR(24) NOT NULL, 
	source VARCHAR(40) NOT NULL, 
	metadata JSONB NOT NULL, 
	sort_order INTEGER NOT NULL, 
	completed_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_agent_focus_items_agent_key UNIQUE (agent_id, key), 
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_focus_items_agent_id ON agent_focus_items (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_focus_items_created_at ON agent_focus_items (created_at)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_focus_items_kind ON agent_focus_items (kind)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_focus_items_source ON agent_focus_items (source)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_focus_items_status ON agent_focus_items (status)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_focus_items_key ON agent_focus_items (key)$ddl$);

CREATE TABLE IF NOT EXISTS agent_permissions (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	scope_type permission_scope_enum NOT NULL, 
	scope_id UUID, 
	access_level VARCHAR(20) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_department_permission_use
		CHECK (scope_type <> 'department' OR (scope_id IS NOT NULL AND access_level = 'use')),
	FOREIGN KEY(agent_id) REFERENCES agents (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_permissions_agent_id ON agent_permissions (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_permissions_user_scope ON agent_permissions (scope_type, scope_id)$ddl$);

CREATE TABLE IF NOT EXISTS agent_relationships (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	member_id UUID NOT NULL, 
	relation VARCHAR(50) NOT NULL, 
	description TEXT NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE, 
	created_by_user_id UUID, 
	updated_by_user_id UUID, 
	PRIMARY KEY (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE, 
	FOREIGN KEY(member_id) REFERENCES org_members (id), 
	FOREIGN KEY(created_by_user_id) REFERENCES users (id), 
	FOREIGN KEY(updated_by_user_id) REFERENCES users (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_relationships_agent_member ON agent_relationships (agent_id, member_id)$ddl$);

CREATE TABLE IF NOT EXISTS agent_schedules (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	instruction TEXT NOT NULL, 
	cron_expr VARCHAR(100) NOT NULL, 
	timezone TEXT NOT NULL DEFAULT 'UTC',
	is_enabled BOOLEAN NOT NULL DEFAULT true, 
	notify_on_failure BOOLEAN NOT NULL DEFAULT false,
	last_run_at TIMESTAMP WITH TIME ZONE, 
	next_run_at TIMESTAMP WITH TIME ZONE, 
	ends_at TIMESTAMP WITH TIME ZONE,
	pending_due_at TIMESTAMP WITH TIME ZONE,
	pending_instruction TEXT,
	pending_notify_on_failure BOOLEAN,
	lease_token UUID,
	lease_expires_at TIMESTAMP WITH TIME ZONE,
	pending_started_at TIMESTAMP WITH TIME ZONE,
	pending_start_count INTEGER,
	pending_start_lease UUID,
	run_count INTEGER NOT NULL, 
	created_by UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE, 
	FOREIGN KEY(created_by) REFERENCES users (id),
	CONSTRAINT ck_agent_schedules_pending_occurrence CHECK (
		(pending_due_at IS NULL AND pending_instruction IS NULL AND lease_token IS NULL
		 AND lease_expires_at IS NULL AND pending_started_at IS NULL AND pending_notify_on_failure IS NULL)
		OR (pending_due_at IS NOT NULL AND pending_instruction IS NOT NULL
		 AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL AND is_enabled IS TRUE
		 AND pending_notify_on_failure IS NOT NULL)
	),
	CONSTRAINT ck_agent_schedules_start_budget CHECK (
		(pending_due_at IS NULL AND pending_start_count IS NULL AND pending_start_lease IS NULL)
		OR (pending_due_at IS NOT NULL AND pending_start_count IS NOT NULL AND pending_start_count >= 0
		 AND (pending_start_lease IS NULL OR pending_start_count > 0)
		 AND (pending_started_at IS NULL) = (pending_start_count = 0))
	)
);

-- Explicit legacy upgrade: an occurrence claimed before starts were counted keeps its place. One already started counts
-- that start, because it may have had effects, and one never started has used none. The lease that was charged is not
-- known, so the next owner is charged. A rerun finds the columns and skips.
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'agent_schedules' AND column_name = 'pending_start_count'
    ) THEN
        ALTER TABLE agent_schedules ADD COLUMN pending_start_count INTEGER, ADD COLUMN pending_start_lease UUID;
        UPDATE agent_schedules
        SET pending_start_count = CASE WHEN pending_started_at IS NULL THEN 0 ELSE 1 END
        WHERE pending_due_at IS NOT NULL;
        ALTER TABLE agent_schedules ADD CONSTRAINT ck_agent_schedules_start_budget CHECK (
            (pending_due_at IS NULL AND pending_start_count IS NULL AND pending_start_lease IS NULL)
            OR (pending_due_at IS NOT NULL AND pending_start_count IS NOT NULL AND pending_start_count >= 0
             AND (pending_start_lease IS NULL OR pending_start_count > 0)
             AND (pending_started_at IS NULL) = (pending_start_count = 0))
        );
    END IF;
END $$;

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_schedules_agent_id ON agent_schedules (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_schedules_next_run_at ON agent_schedules (next_run_at)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_schedules_lease_expires_at ON agent_schedules (lease_expires_at)
WHERE is_enabled IS TRUE AND pending_due_at IS NOT NULL$ddl$);

CREATE TABLE IF NOT EXISTS agent_tools (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	tool_id UUID NOT NULL, 
	enabled BOOLEAN NOT NULL DEFAULT true, 
	config JSON NOT NULL DEFAULT '{}', 
	source VARCHAR(20) NOT NULL DEFAULT 'system',
	installed_by_agent_id UUID, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE, 
	FOREIGN KEY(tool_id) REFERENCES tools (id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_tools_agent_id ON agent_tools (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_tools_agent_tool ON agent_tools (agent_id, tool_id)$ddl$);

-- Serves ON DELETE CASCADE from tools.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_tools_tool_id
    ON agent_tools (tool_id)$ddl$);

CREATE TABLE IF NOT EXISTS agent_triggers (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	type VARCHAR(20) NOT NULL, 
	config JSONB NOT NULL, 
	reason TEXT NOT NULL, 
	focus_ref VARCHAR(200), 
	is_enabled BOOLEAN NOT NULL DEFAULT true, 
	self_disabled BOOLEAN NOT NULL DEFAULT false, 
	last_fired_at TIMESTAMP WITH TIME ZONE, 
	fire_count INTEGER NOT NULL, 
	max_fires INTEGER, 
	cooldown_seconds INTEGER NOT NULL, 
	is_system BOOLEAN NOT NULL DEFAULT false, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE, 
	next_due_at TIMESTAMP WITH TIME ZONE, 
	scan_snapshot pg_snapshot,
	scan_scopes UUID[],
	scan_version BIGINT NOT NULL DEFAULT 0,
	PRIMARY KEY (id), 
	CONSTRAINT uq_agent_trigger_name UNIQUE (agent_id, name), 
	CONSTRAINT ck_agent_triggers_message_scan CHECK ((scan_snapshot IS NULL) = (scan_scopes IS NULL)),
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE
);

-- Explicit legacy upgrade: the runner computes canonical due times before this transaction commits.
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute WHERE attrelid = 'agent_triggers'::regclass AND attname = 'next_due_at'
    ) THEN
        IF current_setting('maraclaw.trigger_due_upgrade', true) IS DISTINCT FROM 'ready' THEN
            RAISE EXCEPTION 'Legacy agent_triggers needs a schedule backfill'
                USING HINT = 'Run python -m app.scripts.bootstrap_db instead of applying this SQL directly.';
        END IF;
        ALTER TABLE agent_triggers ADD COLUMN next_due_at TIMESTAMP WITH TIME ZONE;
        PERFORM set_config('maraclaw.trigger_due_upgrade', 'added', true);
    END IF;
END $$;

-- Explicit legacy upgrade: triggers written before the message scan lack its columns. They are nullable or carry a
-- constant default, so PostgreSQL adds them without rewriting the table; a rerun finds them and does nothing.
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'agent_triggers'::regclass AND attname = 'scan_version' AND attnum > 0 AND NOT attisdropped
    ) THEN
        ALTER TABLE agent_triggers
            ADD COLUMN scan_snapshot pg_snapshot,
            ADD COLUMN scan_scopes UUID[],
            ADD COLUMN scan_version BIGINT NOT NULL DEFAULT 0,
            ADD CONSTRAINT ck_agent_triggers_message_scan CHECK ((scan_snapshot IS NULL) = (scan_scopes IS NULL));
    END IF;
END $$;

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_triggers_agent_id ON agent_triggers (agent_id)$ddl$);

-- Serves agent_trigger_dao.find_webhook_by_token on the public webhook endpoint; the predicate must stay identical to
-- that query's WHERE so the planner can use it. Deliberately not UNIQUE: tokens are not unique by constraint, and a
-- unique build would abort this single-transaction baseline on a database that already holds duplicates.
-- Serves agent_trigger_dao.list_due_page, the daemon's due scan: the earliest instant a time-based or on_message trigger can
-- be due (see app/core/trigger_schedule.py), so a tick reads the rows that are due, not every enabled trigger. The
-- predicate must stay identical to that query's WHERE so the planner can use it.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_triggers_due ON agent_triggers (next_due_at, id) WHERE is_enabled IS TRUE AND next_due_at IS NOT NULL$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_triggers_webhook_token ON agent_triggers ((config->>'token')) WHERE type = 'webhook' AND is_enabled IS TRUE$ddl$);

CREATE TABLE IF NOT EXISTS agent_user_onboardings (
	agent_id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	onboarded_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	phase VARCHAR(32) NOT NULL, 
	PRIMARY KEY (agent_id, user_id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE, 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS approval_requests (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	action_type VARCHAR(100) NOT NULL, 
	details JSON NOT NULL, 
	status approval_status_enum NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	resolved_at TIMESTAMP WITH TIME ZONE, 
	resolved_by UUID, 
	execution_outcome VARCHAR(16),
	execution_args JSONB, 
	PRIMARY KEY (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id), 
	FOREIGN KEY(resolved_by) REFERENCES users (id),
	CONSTRAINT ck_approval_requests_execution_outcome CHECK (execution_outcome IN ('not_dispatched', 'unknown', 'succeeded', 'failed')),
	CONSTRAINT ck_approval_requests_execution_decided CHECK (execution_outcome IS NULL OR status = 'approved')
);

-- Explicit legacy upgrade: approvals created before exact replay lack the private full-argument column. One
-- statement adds it nullable (matching the fresh definition, which also places it last) so rows are kept, a NULL
-- keeps the old details-based replay, and reruns skip.
DO $$ BEGIN
	IF NOT EXISTS (
		SELECT 1 FROM information_schema.columns
		WHERE table_schema = current_schema() AND table_name = 'approval_requests'
			AND column_name = 'execution_args'
	) THEN
		ALTER TABLE approval_requests ADD COLUMN execution_args JSONB;
	END IF;
END $$;

-- Explicit legacy upgrade: approvals decided before their execution was recorded lack the outcome column. One ALTER
-- adds it nullable with the two named checks (the fresh definition places it before execution_args), so rows are
-- kept, a NULL reads as an approval without evidence, never as a success, and reruns skip.
DO $$ BEGIN
	IF NOT EXISTS (
		SELECT 1 FROM information_schema.columns
		WHERE table_schema = current_schema() AND table_name = 'approval_requests'
			AND column_name = 'execution_outcome'
	) THEN
		ALTER TABLE approval_requests
			ADD COLUMN execution_outcome VARCHAR(16),
			ADD CONSTRAINT ck_approval_requests_execution_outcome
				CHECK (execution_outcome IN ('not_dispatched', 'unknown', 'succeeded', 'failed')),
			ADD CONSTRAINT ck_approval_requests_execution_decided
				CHECK (execution_outcome IS NULL OR status = 'approved');
	END IF;
END $$;

-- Serves agent and tenant deletion, which delete approvals by agent_id.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_approval_requests_agent_id ON approval_requests (agent_id)$ddl$);

-- Serve the bounded approval history pages: newest first by (created_at, id), a NULL created_at last. The COALESCE
-- makes that one seekable key. The pending index keeps a review queue short whatever resolved history sits behind
-- it; the unscoped index serves the company and creator scoped pages.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_approval_requests_agent_page ON approval_requests (agent_id, (COALESCE(created_at, '-infinity'::timestamptz)) DESC, id DESC)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_approval_requests_agent_pending_page ON approval_requests (agent_id, (COALESCE(created_at, '-infinity'::timestamptz)) DESC, id DESC) WHERE status = 'pending'$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_approval_requests_page ON approval_requests ((COALESCE(created_at, '-infinity'::timestamptz)) DESC, id DESC)$ddl$);

CREATE TABLE IF NOT EXISTS audit_logs (
	id UUID NOT NULL, 
	user_id UUID, 
	agent_id UUID, 
	action VARCHAR(100) NOT NULL, 
	details JSON NOT NULL, 
	ip_address VARCHAR(50), 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_audit_logs_created_at ON audit_logs (created_at)$ddl$);

-- Serve agent and tenant deletion, which delete audit rows by agent_id and user_id.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_audit_logs_agent_id ON audit_logs (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_audit_logs_user_id ON audit_logs (user_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_audit_logs_recent
    ON audit_logs (created_at DESC, id DESC)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_audit_logs_agent_recent
    ON audit_logs (agent_id, created_at DESC, id DESC)$ddl$);

CREATE TABLE IF NOT EXISTS admin_audit_logs (
	id UUID NOT NULL,
	actor_id UUID,
	actor_role VARCHAR(32) NOT NULL,
	actor_email VARCHAR(255),
	action VARCHAR(100) NOT NULL,
	target_type VARCHAR(50) NOT NULL,
	target_id UUID,
	tenant_id UUID,
	changes JSON NOT NULL DEFAULT '{}',
	details JSON NOT NULL DEFAULT '{}',
	ip_address VARCHAR(50),
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(actor_id) REFERENCES users (id) ON DELETE SET NULL,
	FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE SET NULL
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_admin_audit_logs_created_at ON admin_audit_logs (created_at DESC)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_admin_audit_logs_actor_id ON admin_audit_logs (actor_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_admin_audit_logs_tenant_id ON admin_audit_logs (tenant_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_admin_audit_logs_target ON admin_audit_logs (target_type, target_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_admin_audit_logs_page ON admin_audit_logs (created_at DESC, id DESC)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_admin_audit_logs_tenant_page ON admin_audit_logs (tenant_id, created_at DESC, id DESC)$ddl$);

CREATE TABLE IF NOT EXISTS channel_configs (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	channel_type channel_type_enum NOT NULL, 
	app_id VARCHAR(255), 
    app_secret TEXT,
    encrypt_key TEXT,
    verification_token TEXT,
	is_configured BOOLEAN NOT NULL, 
	is_connected BOOLEAN NOT NULL, 
	last_tested_at TIMESTAMP WITH TIME ZONE, 
	extra_config JSON NOT NULL DEFAULT '{}', 
	login_generation TEXT NOT NULL DEFAULT '', -- the login a WeChat poll runs under; every QR confirmation writes a new one
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_channel_configs_agent_channel UNIQUE (agent_id, channel_type), 
	FOREIGN KEY(agent_id) REFERENCES agents (id)
);

-- Existing WeChat logins use the empty generation until their next QR confirmation.
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='channel_configs'::regclass
                   AND attname='login_generation' AND NOT attisdropped) THEN
        ALTER TABLE channel_configs ADD COLUMN login_generation TEXT NOT NULL DEFAULT '';
    END IF;
END $$;

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_channel_configs_agent_id ON channel_configs (agent_id)$ddl$);

-- Messages of a WeChat poll page whose media can never be fetched, one row per message and login generation, so a
-- replayed page rejects each once and the poll cursor can move past it. A row holds the message identity and a reason
-- code, never a token, URL, key or body. A relink writes a new generation, so a replaced login never suppresses the
-- new one's messages, and deleting the channel removes its rows.
CREATE TABLE IF NOT EXISTS wechat_message_rejections (
    config_id UUID NOT NULL REFERENCES channel_configs(id) ON DELETE CASCADE,
    login_generation TEXT NOT NULL,
    event_key TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('invalid_descriptor', 'invalid_key')),
    rejected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (config_id, login_generation, event_key)
);

CREATE TABLE IF NOT EXISTS wecom_kf_cursors (
    channel_config_id UUID NOT NULL REFERENCES channel_configs(id) ON DELETE CASCADE,
    corp_id TEXT NOT NULL,
    open_kfid TEXT NOT NULL,
    cursor TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_config_id, corp_id, open_kfid)
);

-- KF accounts a callback left with unread pages, resumed by the worker's wecom_kf pass. The position stays in
-- wecom_kf_cursors (none is needed here); `wake` counts notifications so a pass never clears a newer one.
CREATE TABLE IF NOT EXISTS wecom_kf_backlog (
    channel_config_id UUID NOT NULL REFERENCES channel_configs(id) ON DELETE CASCADE,
    corp_id TEXT NOT NULL,
    open_kfid TEXT NOT NULL,
    wake BIGINT NOT NULL DEFAULT 1,
    woken_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    due_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    throttled_until TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    claim_token UUID,
    lease_until TIMESTAMPTZ,
    PRIMARY KEY (channel_config_id, corp_id, open_kfid),
    CHECK ((claim_token IS NULL) = (lease_until IS NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_wecom_kf_backlog_due ON wecom_kf_backlog (due_at)$ddl$);

CREATE TABLE IF NOT EXISTS whatsapp_personal_connections (
    config_id UUID PRIMARY KEY,
    agent_id UUID NOT NULL UNIQUE,
    tenant_id UUID NOT NULL,
    owner_id UUID NOT NULL,
    auth_epoch UUID NOT NULL,
    generation UUID NOT NULL,
    attempt_id UUID NOT NULL,
    revision BIGINT NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','qr','connected','reconnecting','paused','expired',
                                        'disconnecting','disconnected','failed')),
    desired BOOLEAN NOT NULL DEFAULT true,
    claim_token UUID,
    lease_until TIMESTAMPTZ,
    account_id TEXT,
    pn_jid TEXT,
    lid_jid TEXT,
    qr_value TEXT,
    qr_expires_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    activated_at TIMESTAMPTZ,
    error_code TEXT CHECK (error_code IN ('logged_out','account_in_use','identity_ambiguous',
                                         'auth_store_failed','transport_failed')),
    purge_requested BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((claim_token IS NULL) = (lease_until IS NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS uq_whatsapp_personal_account
    ON whatsapp_personal_connections(account_id) WHERE account_id IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS uq_whatsapp_personal_pn
    ON whatsapp_personal_connections(pn_jid) WHERE pn_jid IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS uq_whatsapp_personal_lid
    ON whatsapp_personal_connections(lid_jid) WHERE lid_jid IS NOT NULL$ddl$);
-- Explicit legacy upgrade: lease_until was an index key, so no lease renewal could be a heap-only update. Both drops
-- stay above the new indexes: a bridge tick reads its row before it updates it, so the other order can deadlock.
SELECT pg_temp.baseline_drop_index('ix_whatsapp_personal_live_leases');
SELECT pg_temp.baseline_drop_index('ix_zalo_personal_live_leases');
-- The fleet ceiling counts unexpired leases under an advisory lock (app/dao/personal_bridge_fleet.py). This index
-- finds the claimed rows; the lease time is checked on the row. Keep lease_until out of every index on this table:
-- it changes once a second for each live bridge.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_whatsapp_personal_claimed
    ON whatsapp_personal_connections(config_id) WHERE claim_token IS NOT NULL$ddl$);

CREATE TABLE IF NOT EXISTS whatsapp_personal_auth (
    config_id UUID NOT NULL REFERENCES whatsapp_personal_connections(config_id) ON DELETE CASCADE,
    auth_epoch UUID NOT NULL,
    category TEXT NOT NULL,
    key_id TEXT NOT NULL,
    ciphertext BYTEA NOT NULL,
    PRIMARY KEY(config_id, auth_epoch, category, key_id)
);

CREATE TABLE IF NOT EXISTS whatsapp_personal_sends (
    command_id UUID PRIMARY KEY,
    config_id UUID NOT NULL,
    auth_epoch UUID NOT NULL,
    generation UUID NOT NULL,
    account_id TEXT NOT NULL,
    self_jid TEXT NOT NULL,
    text TEXT NOT NULL CHECK (length(text) BETWEEN 1 AND 4096),
    message_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending','dispatch_started','accepted','rejected','uncertain','cancelled')),
    claim_token UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    dispatched_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    UNIQUE(account_id,message_id)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_whatsapp_personal_pending ON whatsapp_personal_sends(config_id, created_at)
    WHERE state='pending'$ddl$);
-- Serves the retention purge of finished sends; a pending or dispatch_started row has no finished_at and is outside it.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_whatsapp_personal_sends_finished_at
    ON whatsapp_personal_sends (finished_at) WHERE finished_at IS NOT NULL$ddl$);
-- Serves `reaped` when a bridge has ended; only sends in flight are in it.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_whatsapp_personal_sends_in_flight
    ON whatsapp_personal_sends (config_id, claim_token) WHERE state='dispatch_started'$ddl$);

-- Personal Zalo reservations intentionally survive agent/config deletion until physical child reap.
CREATE TABLE IF NOT EXISTS zalo_personal_connections (
    config_id UUID PRIMARY KEY,
    agent_id UUID NOT NULL UNIQUE,
    tenant_id UUID NOT NULL,
    owner_id UUID NOT NULL,
    auth_epoch UUID NOT NULL,
    generation UUID NOT NULL,
    attempt_id UUID NOT NULL,
    revision BIGINT NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','qr','connected','reconnecting','paused','expired',
                                                         'disconnecting','disconnected','failed')),
    desired BOOLEAN NOT NULL DEFAULT true,
    claim_token UUID,
    lease_until TIMESTAMPTZ,
    account_id TEXT CHECK (account_id ~ '^[0-9]{1,64}$'),
    qr_value BYTEA,
    qr_expires_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    activated_at TIMESTAMPTZ,
    error_code TEXT CHECK (error_code IN ('account_in_use','identity_ambiguous','protocol_error','login_failed',
        'auth_store_failed','transport_failed','qr_expired','qr_declined','lease_expired')),
    purge_requested BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((claim_token IS NULL) = (lease_until IS NULL)),
    CHECK ((qr_value IS NULL) = (qr_expires_at IS NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS uq_zalo_personal_account ON zalo_personal_connections(account_id)
    WHERE account_id IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_zalo_personal_claimed
    ON zalo_personal_connections(config_id) WHERE claim_token IS NOT NULL$ddl$);

CREATE TABLE IF NOT EXISTS zalo_personal_auth (
    config_id UUID NOT NULL REFERENCES zalo_personal_connections(config_id) ON DELETE CASCADE,
    auth_epoch UUID NOT NULL,
    ciphertext BYTEA NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY(config_id,auth_epoch)
);

CREATE TABLE IF NOT EXISTS zalo_personal_sends (
    command_id UUID PRIMARY KEY,
    config_id UUID NOT NULL,
    auth_epoch UUID NOT NULL,
    generation UUID NOT NULL,
    account_id TEXT NOT NULL CHECK (account_id ~ '^[0-9]{1,64}$'),
    peer_id TEXT NOT NULL CHECK (peer_id ~ '^[0-9]{1,64}$'),
    text TEXT NOT NULL CHECK (length(text) BETWEEN 1 AND 2000 AND length(btrim(text)) > 0),
    purpose TEXT NOT NULL DEFAULT 'reply' CHECK (purpose IN ('reply','link_notice')),
    message_id TEXT,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending','dispatch_started','accepted','rejected','uncertain','cancelled')),
    claim_token UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    dispatched_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_zalo_personal_pending ON zalo_personal_sends(config_id,created_at,command_id)
    WHERE state='pending'$ddl$);
-- Serves the retention purge of finished sends; a pending or dispatch_started row has no finished_at and is outside it.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_zalo_personal_sends_finished_at
    ON zalo_personal_sends (finished_at) WHERE finished_at IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS uq_zalo_personal_sent_message ON zalo_personal_sends(account_id,message_id)
    WHERE message_id IS NOT NULL$ddl$);
-- Serves `reaped` and the drain check `has_unsettled`; only sends in flight are in it.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_zalo_personal_sends_in_flight
    ON zalo_personal_sends (config_id, claim_token) WHERE state='dispatch_started'$ddl$);

-- Explicit member sender linking. Provider and identity checks are installed together below.
CREATE TABLE IF NOT EXISTS channel_sender_bindings (
    config_id UUID NOT NULL REFERENCES channel_configs(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    provider_account_id VARCHAR(64) NOT NULL,
    external_user_id VARCHAR(64) NOT NULL,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    linked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (config_id, provider_account_id, external_user_id),
    UNIQUE (config_id, provider_account_id, user_id)
);

CREATE TABLE IF NOT EXISTS channel_link_codes (
    code_hash TEXT PRIMARY KEY CHECK (code_hash ~ '^[0-9a-f]{64}$'),
    config_id UUID NOT NULL REFERENCES channel_configs(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    provider_account_id VARCHAR(64) NOT NULL,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS uq_channel_link_codes_open_member
    ON channel_link_codes(config_id, provider_account_id, user_id) WHERE consumed_at IS NULL$ddl$);

DO $$
DECLARE
    relation REGCLASS;
    name TEXT;
    old_check RECORD;
    id_pattern CONSTANT TEXT := $rule$CASE WHEN provider = 'zalo_bot' THEN '^[A-Za-z0-9._-]{1,64}$' ELSE '^[0-9]{1,64}$' END$rule$;
BEGIN
    FOREACH relation IN ARRAY ARRAY['channel_sender_bindings'::regclass, 'channel_link_codes'::regclass] LOOP
        SELECT relname || '_provider_identity_check' INTO name FROM pg_class WHERE oid = relation;
        IF EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = relation AND conname = name) THEN
            CONTINUE;
        END IF;
        -- Match the complete historical expressions, including the pre-Bot numeric-only checks.
        FOR old_check IN
            SELECT conname FROM pg_constraint WHERE conrelid = relation AND contype = 'c'
            AND regexp_replace(pg_get_constraintdef(oid), '\s+', ' ', 'g') IN (
                $old$CHECK ((provider = ANY (ARRAY['telegram'::text, 'zalo'::text])))$old$,
                $old$CHECK ((provider = ANY (ARRAY['telegram'::text, 'zalo'::text, 'zalo-bot'::text])))$old$,
                $old$CHECK (((provider_account_id)::text ~ '^[0-9]{1,64}$'::text))$old$,
                $old$CHECK (((external_user_id)::text ~ '^[0-9]{1,64}$'::text))$old$,
                $old$CHECK (((provider_account_id)::text ~ CASE WHEN (provider = 'zalo-bot'::text) THEN '^[A-Za-z0-9._-]{1,64}$'::text ELSE '^[0-9]{1,64}$'::text END))$old$,
                $old$CHECK (((external_user_id)::text ~ CASE WHEN (provider = 'zalo-bot'::text) THEN '^[A-Za-z0-9._-]{1,64}$'::text ELSE '^[0-9]{1,64}$'::text END))$old$
            )
        LOOP
            EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', relation, old_check.conname);
        END LOOP;
        EXECUTE format($ddl$UPDATE %s SET provider = CASE provider WHEN 'zalo' THEN 'zalo_personal' ELSE 'zalo_bot' END
            WHERE provider IN ('zalo', 'zalo-bot')$ddl$, relation);
        EXECUTE format($ddl$ALTER TABLE %s ADD CONSTRAINT %I CHECK (
            provider IN ('telegram', 'zalo_personal', 'zalo_bot') AND provider_account_id ~ (%s)%s
        )$ddl$, relation, name, id_pattern, CASE WHEN relation = 'channel_sender_bindings'::regclass
            THEN format(' AND external_user_id ~ (%s)', id_pattern) ELSE '' END);
    END LOOP;
END $$;

CREATE TABLE IF NOT EXISTS channel_event_receipts (
    config_id UUID NOT NULL REFERENCES channel_configs (id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    event_key TEXT NOT NULL,
    agent_id UUID NOT NULL,
    tenant_id UUID,
    fingerprint TEXT NOT NULL CHECK (fingerprint ~ '^v1:[0-9a-f]{64}$'),
    provider_timestamp TIMESTAMP WITH TIME ZONE,
    provider_account_id TEXT,
    conversation_id TEXT,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (config_id, provider, event_key)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_channel_event_receipts_reply_window
    ON channel_event_receipts (config_id, provider, provider_account_id, agent_id, tenant_id,
                               conversation_id, provider_timestamp DESC)
    WHERE provider_timestamp IS NOT NULL AND provider_timestamp <= created_at$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_channel_event_receipts_created_at ON channel_event_receipts (created_at)$ddl$);

CREATE OR REPLACE FUNCTION protect_channel_event_receipt() RETURNS trigger AS $$
BEGIN
    IF NEW IS DISTINCT FROM OLD THEN
        RAISE EXCEPTION 'Channel event receipt is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

SELECT pg_temp.baseline_ensure_trigger('channel_event_receipts', 'channel_event_receipt_immutable',
    $ddl$BEFORE UPDATE ON %s FOR EACH ROW EXECUTE FUNCTION protect_channel_event_receipt()$ddl$);

-- A candidate without a version may already have been created. Never age it
-- out or move to a suffix just because its owner stopped responding.
CREATE TABLE IF NOT EXISTS chat_uploads (
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    upload_id UUID NOT NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    candidate TEXT,
    publication_id TEXT,
    version_token TEXT,
    claim_token UUID UNIQUE,
    lease_until TIMESTAMPTZ,
    extracted BYTEA,
    completed_at TIMESTAMPTZ,
    PRIMARY KEY (user_id, agent_id, upload_id),
    CHECK ((claim_token IS NULL) = (lease_until IS NULL)),
    CHECK (version_token IS NULL OR candidate IS NOT NULL),
    CHECK (completed_at IS NULL OR (version_token IS NOT NULL AND claim_token IS NULL)),
    CHECK (extracted IS NULL OR completed_at IS NOT NULL)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_uploads_agent
    ON chat_uploads (agent_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_uploads_writing
    ON chat_uploads (agent_id, candidate) WHERE candidate IS NOT NULL AND version_token IS NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_uploads_cleanup
    ON chat_uploads (completed_at) WHERE extracted IS NOT NULL$ddl$);

CREATE TABLE IF NOT EXISTS chat_messages (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	role chat_role_enum NOT NULL, 
	content TEXT NOT NULL, 
    conversation_id TEXT NOT NULL,
	participant_id UUID, 
	thinking TEXT, 
	client_submission_id UUID,
	submission_fingerprint TEXT,
	attachments JSONB NOT NULL DEFAULT '[]'::jsonb,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_chat_submission_receipt CHECK (
		(client_submission_id IS NULL AND submission_fingerprint IS NULL)
		OR (client_submission_id IS NOT NULL AND submission_fingerprint IS NOT NULL
			AND role = 'user' AND submission_fingerprint ~ '^v[12]:[0-9a-f]{64}$')
	),
	CONSTRAINT ck_chat_attachments CHECK (
		CASE WHEN jsonb_typeof(attachments) = 'array' THEN jsonb_array_length(attachments) <= 10 ELSE false END
	),
	FOREIGN KEY(agent_id) REFERENCES agents (id), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	FOREIGN KEY(participant_id) REFERENCES participants (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_messages_created_at ON chat_messages (created_at)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_messages_conv_created_id ON chat_messages (conversation_id, created_at DESC, id DESC)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_messages_participant_id ON chat_messages (participant_id)$ddl$);

-- Serves tenant deletion by user_id. ux_chat_messages_submission leads with user_id but is partial, so it cannot.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_messages_user_id ON chat_messages (user_id)$ddl$);

-- Serves agent-scoped conversation reads (list_recent, list_for_agent_conversation) in created_at order.
-- The table has no index on agent_id or conversation_id alone, and should get none: the planner combined the two with
-- a BitmapAnd and sorted the whole conversation.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_messages_agent_conv_created ON chat_messages (agent_id, conversation_id, created_at DESC)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_chat_messages_submission
ON chat_messages (user_id, agent_id, conversation_id, client_submission_id)
WHERE client_submission_id IS NOT NULL$ddl$);

CREATE OR REPLACE FUNCTION protect_chat_submission_receipt() RETURNS trigger AS $$
BEGIN
	IF OLD.client_submission_id IS NOT NULL AND
		ROW(NEW.id, NEW.user_id, NEW.agent_id, NEW.conversation_id, NEW.role,
			NEW.client_submission_id, NEW.submission_fingerprint, NEW.attachments) IS DISTINCT FROM
		ROW(OLD.id, OLD.user_id, OLD.agent_id, OLD.conversation_id, OLD.role,
			OLD.client_submission_id, OLD.submission_fingerprint, OLD.attachments) THEN
		RAISE EXCEPTION 'Chat submission receipt is immutable' USING ERRCODE = '23514';
	END IF;
	RETURN NEW;
END;
$$ LANGUAGE plpgsql;

SELECT pg_temp.baseline_ensure_trigger('chat_messages', 'chat_submission_receipt_immutable',
    $ddl$BEFORE UPDATE ON %s FOR EACH ROW EXECUTE FUNCTION protect_chat_submission_receipt()$ddl$);

CREATE TABLE IF NOT EXISTS chat_sessions (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	title VARCHAR(200) NOT NULL, 
	source_channel VARCHAR(20) NOT NULL DEFAULT 'web',
	external_conv_id TEXT,
	is_group BOOLEAN DEFAULT 'false' NOT NULL, 
	group_name VARCHAR(200), 
	participant_id UUID, 
	peer_agent_id UUID, 
	is_primary BOOLEAN DEFAULT 'false' NOT NULL, 
	last_read_at_by_user TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	last_message_at TIMESTAMP WITH TIME ZONE, 
	history_revision UUID NOT NULL DEFAULT gen_random_uuid(),
	PRIMARY KEY (id), 
	CONSTRAINT uq_chat_sessions_agent_ext_conv UNIQUE (agent_id, external_conv_id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	FOREIGN KEY(participant_id) REFERENCES participants (id), 
	FOREIGN KEY(peer_agent_id) REFERENCES agents (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_sessions_primary_platform ON chat_sessions (agent_id, user_id) WHERE is_primary = true AND source_channel = 'web' AND is_group = false$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_sessions_user_id ON chat_sessions (user_id)$ddl$);

-- Serve agent and tenant deletion, which delete sessions by peer_agent_id and by the participants of the deleted
-- agents and users.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_sessions_peer_agent_id ON chat_sessions (peer_agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_sessions_participant_id ON chat_sessions (participant_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_sessions_created_at ON chat_sessions (created_at)$ddl$);

-- Session lists read their order from these and seek with one row comparison (chat_dao.py spells the same expression).
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_sessions_agent_page ON chat_sessions (agent_id, (COALESCE(last_message_at, '-infinity'::timestamptz)) DESC, created_at DESC, id DESC)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_sessions_agent_user_page ON chat_sessions (agent_id, user_id, (COALESCE(last_message_at, '-infinity'::timestamptz)) DESC, created_at DESC, id DESC) WHERE is_group IS FALSE AND source_channel NOT IN ('agent', 'trigger')$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_sessions_peer_page ON chat_sessions (peer_agent_id, (COALESCE(last_message_at, '-infinity'::timestamptz)) DESC, created_at DESC, id DESC) WHERE source_channel = 'agent'$ddl$);

DO $$ BEGIN
    IF to_regclass(format('%I.%I', current_schema(), 'ix_chat_sessions_last_message')) IS NOT NULL THEN
        DROP INDEX ix_chat_sessions_last_message;
    END IF;
END $$;

-- Durable cache fingerprints cover all writers, including raw cascade SQL,
-- row edits/deletes and conversation reassignment, in the writer's transaction.
-- UUID predecessors make late commits discoverable independently of created_at.
CREATE TABLE IF NOT EXISTS chat_history_changes (
    session_id UUID NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    revision UUID NOT NULL,
    previous_revision UUID NOT NULL,
    message_id UUID,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, revision)
);

-- Explicit legacy upgrade: journals created before retention lack the write time. now() is stable, so PostgreSQL
-- stores it as the missing value without rewriting the table: legacy rows read the upgrade time, reruns skip.
DO $$ BEGIN
	IF NOT EXISTS (
		SELECT 1 FROM information_schema.columns
		WHERE table_schema = current_schema() AND table_name = 'chat_history_changes' AND column_name = 'recorded_at'
	) THEN
		ALTER TABLE chat_history_changes ADD COLUMN recorded_at TIMESTAMPTZ NOT NULL DEFAULT now();
	END IF;
END $$;

-- Retention purge order. On a large journal, build it first with CREATE INDEX CONCURRENTLY IF NOT EXISTS.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_history_changes_recorded_at ON chat_history_changes (recorded_at)$ddl$);

CREATE OR REPLACE FUNCTION refresh_chat_history_revision() RETURNS trigger AS $$
DECLARE
    old_conversation TEXT;
    new_conversation TEXT;
    changed_session RECORD;
    next_revision UUID;
BEGIN
    IF TG_OP <> 'INSERT' THEN old_conversation := OLD.conversation_id; END IF;
    IF TG_OP <> 'DELETE' THEN new_conversation := NEW.conversation_id; END IF;
    FOR changed_session IN SELECT id, history_revision FROM chat_sessions WHERE id IN (
        CASE WHEN old_conversation ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
             THEN old_conversation::uuid END,
        CASE WHEN new_conversation ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
             THEN new_conversation::uuid END
    ) ORDER BY id FOR UPDATE LOOP
        next_revision := gen_random_uuid();
        INSERT INTO chat_history_changes (session_id, revision, previous_revision, message_id, recorded_at)
        VALUES (changed_session.id, next_revision, changed_session.history_revision,
            CASE WHEN TG_OP = 'DELETE' OR
                (TG_OP = 'UPDATE' AND ROW(OLD.id, OLD.conversation_id, OLD.created_at) IS DISTINCT FROM
                                     ROW(NEW.id, NEW.conversation_id, NEW.created_at))
                THEN NULL ELSE NEW.id END, clock_timestamp());
        UPDATE chat_sessions SET history_revision = next_revision WHERE id = changed_session.id;
    END LOOP;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'chat_sessions'::regclass
          AND attname = 'history_revision'
          AND NOT attisdropped
    ) THEN
        PERFORM pg_temp.baseline_ensure_trigger('chat_messages', 'chat_history_revision_changed',
            $ddl$AFTER INSERT OR DELETE OR UPDATE ON %s FOR EACH ROW EXECUTE FUNCTION refresh_chat_history_revision()$ddl$);
    ELSE
        DROP TRIGGER IF EXISTS chat_history_revision_changed ON chat_messages;
    END IF;
END;
$$;

-- Message trigger scans (app/dao/message_trigger_dao.py). An on_message trigger that read the chat history and found
-- nothing keeps a snapshot taken before that read and the scopes whose changes could alter the answer. Every write that
-- could alter it leaves a row here, in the writer's own transaction, tagged with that transaction's id. A row whose
-- transaction the stored snapshot cannot see committed after the read began, whatever created_at the message carries,
-- so a late commit is never missed and traffic the trigger does not watch never wakes it. Nothing expires with time:
-- the trigger daemon removes the rows of transactions that have finished and keeps the newest of each scope in
-- trigger_scan_floors, which an observation whose snapshot may not have seen it counts as a change.
CREATE TABLE IF NOT EXISTS trigger_scan_changes (
    scope UUID NOT NULL,
    txid XID8 NOT NULL DEFAULT pg_current_xact_id(),
    PRIMARY KEY (scope, txid)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_trigger_scan_changes_txid ON trigger_scan_changes (txid)$ddl$);

CREATE TABLE IF NOT EXISTS trigger_scan_floors (
    scope UUID PRIMARY KEY,
    txid XID8 NOT NULL
);

-- The scope of an agent or user without a tenant, which looks across every tenant.
CREATE OR REPLACE FUNCTION trigger_scan_tenant_scope(tenant UUID) RETURNS UUID LANGUAGE sql IMMUTABLE AS $$
    SELECT COALESCE(tenant, '00000000-0000-0000-0000-000000000000'::uuid)
$$;

-- The messages an agent received have a scope of their own, so a trigger watching another agent is not woken by them.
CREATE OR REPLACE FUNCTION trigger_scan_inbox_scope(agent UUID) RETURNS UUID LANGUAGE sql IMMUTABLE AS $$
    SELECT md5('trigger-scan-inbox:' || agent::text)::uuid
$$;

CREATE OR REPLACE FUNCTION trigger_scan_touch(scopes UUID[]) RETURNS VOID LANGUAGE sql AS $$
    INSERT INTO trigger_scan_changes (scope)
    SELECT DISTINCT scope FROM unnest(scopes) AS scope WHERE scope IS NOT NULL
    ON CONFLICT DO NOTHING
$$;

-- The scopes one message version can change the answer of: its poster, and for a user message the agent that received
-- it. Messages that never match (system and tool notes, trigger conversations) change nothing.
CREATE OR REPLACE FUNCTION trigger_scan_message_scopes(
    message_role chat_role_enum, conversation TEXT, participant UUID, message_agent UUID
)
RETURNS UUID[] LANGUAGE plpgsql STABLE AS $$
DECLARE
    session_agent UUID;
    session_channel TEXT;
BEGIN
    IF message_role NOT IN ('user', 'assistant') THEN
        RETURN ARRAY[]::uuid[];
    END IF;
    -- conversation_id also holds non-UUID values (feishu_ ids), so the typed comparison only runs behind this guard.
    IF conversation ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$' THEN
        SELECT agent_id, source_channel INTO session_agent, session_channel
        FROM chat_sessions WHERE id = conversation::uuid;
        -- A concurrent session insert may commit before this message but after this lookup. A scan between the
        -- commits already sees the session's change, so the message must mark the receiving inbox independently.
        session_agent := COALESCE(session_agent, message_agent);
    END IF;
    IF session_channel = 'trigger' THEN
        RETURN ARRAY[]::uuid[];
    END IF;
    RETURN ARRAY[participant, CASE WHEN message_role = 'user' THEN trigger_scan_inbox_scope(session_agent) END];
END;
$$;

CREATE OR REPLACE FUNCTION trigger_scan_message_changed() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        PERFORM trigger_scan_touch(trigger_scan_message_scopes(OLD.role, OLD.conversation_id, OLD.participant_id, OLD.agent_id));
    END IF;
    PERFORM trigger_scan_touch(trigger_scan_message_scopes(NEW.role, NEW.conversation_id, NEW.participant_id, NEW.agent_id));
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

-- A conversation that appears, changes channel, title, agent or user decides which of its messages match.
CREATE OR REPLACE FUNCTION trigger_scan_session_changed() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF ROW(OLD.title, OLD.source_channel, OLD.agent_id, OLD.user_id)
            IS NOT DISTINCT FROM ROW(NEW.title, NEW.source_channel, NEW.agent_id, NEW.user_id) THEN
            RETURN NULL;
        END IF;
        PERFORM trigger_scan_touch(ARRAY[trigger_scan_inbox_scope(OLD.agent_id)]);
    END IF;
    PERFORM trigger_scan_touch(ARRAY[trigger_scan_inbox_scope(NEW.agent_id)]);
    IF TG_OP = 'INSERT' OR OLD.source_channel IS DISTINCT FROM NEW.source_channel THEN
        PERFORM trigger_scan_touch(ARRAY(
            SELECT DISTINCT participant_id FROM chat_messages
            WHERE conversation_id = NEW.id::text AND role IN ('user', 'assistant') AND participant_id IS NOT NULL
        ));
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

-- A named agent is looked up by name in the tenant of the trigger's agent; a renamed or moved one resolves differently.
CREATE OR REPLACE FUNCTION trigger_scan_agent_changed() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND ROW(OLD.name, OLD.tenant_id) IS NOT DISTINCT FROM ROW(NEW.name, NEW.tenant_id) THEN
        RETURN NULL;
    END IF;
    IF TG_OP <> 'INSERT' THEN
        PERFORM trigger_scan_touch(ARRAY[OLD.id, trigger_scan_tenant_scope(OLD.tenant_id)]);
    END IF;
    IF TG_OP <> 'DELETE' THEN
        PERFORM trigger_scan_touch(ARRAY[NEW.id, trigger_scan_tenant_scope(NEW.tenant_id)]);
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

-- A watched agent speaks as its participant. Removing one never creates a match, so only new ones are recorded.
CREATE OR REPLACE FUNCTION trigger_scan_participant_changed() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.type = 'agent' THEN
        PERFORM trigger_scan_touch(ARRAY[OLD.ref_id]);
    END IF;
    IF NEW.type = 'agent' THEN
        PERFORM trigger_scan_touch(ARRAY[NEW.ref_id]);
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

-- A person is looked up by name in the tenant of the trigger's agent, or across every tenant when it has none.
CREATE OR REPLACE FUNCTION trigger_scan_user_changed() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND ROW(OLD.display_name, OLD.tenant_id, OLD.identity_id)
        IS NOT DISTINCT FROM ROW(NEW.display_name, NEW.tenant_id, NEW.identity_id) THEN
        RETURN NULL;
    END IF;
    IF TG_OP <> 'INSERT' THEN
        PERFORM trigger_scan_touch(ARRAY[trigger_scan_tenant_scope(OLD.tenant_id)]);
    END IF;
    IF TG_OP <> 'DELETE' THEN
        PERFORM trigger_scan_touch(ARRAY[trigger_scan_tenant_scope(NEW.tenant_id)]);
    END IF;
    PERFORM trigger_scan_touch(ARRAY[trigger_scan_tenant_scope(NULL)]);
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION trigger_scan_identity_changed() RETURNS trigger AS $$
BEGIN
    IF OLD.email IS NOT DISTINCT FROM NEW.email THEN
        RETURN NULL;
    END IF;
    PERFORM trigger_scan_touch(ARRAY(SELECT DISTINCT trigger_scan_tenant_scope(tenant_id) FROM users WHERE identity_id = NEW.id));
    PERFORM trigger_scan_touch(ARRAY[trigger_scan_tenant_scope(NULL)]);
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

-- Editing what a watch means (its config, when it counts from, whether it is enabled) forgets what it saw, and moves
-- scan_version so an observation taken from the old row can no longer be recorded.
CREATE OR REPLACE FUNCTION trigger_scan_forget_observation() RETURNS trigger AS $$
BEGIN
    IF ROW(NEW.agent_id, NEW.type, NEW.config, NEW.is_enabled, NEW.created_at, NEW.last_fired_at, NEW.fire_count,
           NEW.max_fires, NEW.cooldown_seconds, NEW.expires_at)
        IS DISTINCT FROM ROW(OLD.agent_id, OLD.type, OLD.config, OLD.is_enabled, OLD.created_at, OLD.last_fired_at,
           OLD.fire_count, OLD.max_fires, OLD.cooldown_seconds, OLD.expires_at) THEN
        NEW.scan_snapshot := NULL;
        NEW.scan_scopes := NULL;
        NEW.scan_version := OLD.scan_version + 1;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

SELECT pg_temp.baseline_ensure_trigger('chat_messages', 'trigger_scan_chat_message_changed',
    $ddl$AFTER INSERT OR UPDATE OF role, content, conversation_id, participant_id, created_at ON %s FOR EACH ROW EXECUTE FUNCTION trigger_scan_message_changed()$ddl$);
SELECT pg_temp.baseline_ensure_trigger('chat_sessions', 'trigger_scan_chat_session_changed',
    $ddl$AFTER INSERT OR UPDATE OF title, source_channel, agent_id, user_id ON %s FOR EACH ROW EXECUTE FUNCTION trigger_scan_session_changed()$ddl$);
SELECT pg_temp.baseline_ensure_trigger('agents', 'trigger_scan_agent_changed',
    $ddl$AFTER INSERT OR DELETE OR UPDATE OF name, tenant_id ON %s FOR EACH ROW EXECUTE FUNCTION trigger_scan_agent_changed()$ddl$);
SELECT pg_temp.baseline_ensure_trigger('participants', 'trigger_scan_participant_changed',
    $ddl$AFTER INSERT OR UPDATE OF type, ref_id ON %s FOR EACH ROW EXECUTE FUNCTION trigger_scan_participant_changed()$ddl$);
SELECT pg_temp.baseline_ensure_trigger('users', 'trigger_scan_user_changed',
    $ddl$AFTER INSERT OR DELETE OR UPDATE OF display_name, tenant_id, identity_id ON %s FOR EACH ROW EXECUTE FUNCTION trigger_scan_user_changed()$ddl$);
SELECT pg_temp.baseline_ensure_trigger('identities', 'trigger_scan_identity_changed',
    $ddl$AFTER UPDATE OF email ON %s FOR EACH ROW EXECUTE FUNCTION trigger_scan_identity_changed()$ddl$);
SELECT pg_temp.baseline_ensure_trigger('agent_triggers', 'trigger_scan_forget_on_edit',
    $ddl$BEFORE UPDATE OF agent_id, type, config, is_enabled, created_at, last_fired_at, fire_count, max_fires, cooldown_seconds, expires_at ON %s FOR EACH ROW WHEN ((((old.type)::text = 'on_message'::text) OR ((new.type)::text = 'on_message'::text))) EXECUTE FUNCTION trigger_scan_forget_observation()$ddl$);

CREATE TABLE IF NOT EXISTS daily_token_usage (
	id UUID NOT NULL, 
	tenant_id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	date TIMESTAMP WITH TIME ZONE NOT NULL, 
	tokens_used INTEGER NOT NULL, 
	input_tokens INTEGER NOT NULL, 
	output_tokens INTEGER NOT NULL, 
	cache_read_tokens INTEGER NOT NULL, 
	cache_creation_tokens INTEGER NOT NULL, 
	estimated_tokens INTEGER NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_daily_token_usage_agent_date UNIQUE (agent_id, date), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_daily_token_usage_tenant_id ON daily_token_usage (tenant_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_daily_token_usage_date ON daily_token_usage (date)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_daily_token_usage_agent_id ON daily_token_usage (agent_id)$ddl$);

CREATE TABLE IF NOT EXISTS openclaw_reply_bindings (
    id UUID PRIMARY KEY,
    agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    session_id UUID NOT NULL UNIQUE REFERENCES chat_sessions(id) ON DELETE CASCADE,
    owner_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tenant_id UUID REFERENCES tenants(id) ON DELETE CASCADE,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    cursor JSONB NOT NULL DEFAULT '{}'
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_openclaw_reply_bindings_agent_id_id ON openclaw_reply_bindings (agent_id, id)$ddl$);

CREATE OR REPLACE FUNCTION revoke_openclaw_reply_bindings() RETURNS trigger AS $$
BEGIN
    IF TG_TABLE_NAME = 'agents' THEN
        IF OLD.creator_id IS DISTINCT FROM NEW.creator_id OR OLD.tenant_id IS DISTINCT FROM NEW.tenant_id THEN
            DELETE FROM openclaw_reply_bindings WHERE agent_id = OLD.id;
        END IF;
        RETURN NEW;
    END IF;
    IF TG_TABLE_NAME = 'chat_sessions' THEN
        DELETE FROM openclaw_reply_bindings WHERE session_id = OLD.id;
        RETURN NEW;
    END IF;
    -- conversation_id also holds non-UUID values (feishu_ ids), so the typed comparison only runs behind this guard,
    -- never in the same WHERE as the regex: SQL does not promise evaluation order. Typed UUIDs reach the primary key
    -- and the session_id index; a text cast on the column would scan every session once per deleted message.
    IF OLD.conversation_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
        PERFORM id FROM chat_sessions WHERE id = OLD.conversation_id::uuid FOR UPDATE;
        DELETE FROM openclaw_reply_bindings WHERE session_id = OLD.conversation_id::uuid;
    END IF;
    RETURN OLD;
END;
$$ LANGUAGE plpgsql;

-- The two revocation triggers. A DROP TRIGGER here would need ACCESS EXCLUSIVE, which queues behind any open
-- reader of agents or chat_messages and then stalls every later query on them.
SELECT pg_temp.baseline_ensure_trigger('agents', 'revoke_openclaw_replies_on_transfer',
    $ddl$AFTER UPDATE OF creator_id, tenant_id ON %s FOR EACH ROW EXECUTE FUNCTION revoke_openclaw_reply_bindings()$ddl$);
SELECT pg_temp.baseline_ensure_trigger('chat_messages', 'revoke_openclaw_replies_on_clear',
    $ddl$AFTER DELETE ON %s FOR EACH ROW EXECUTE FUNCTION revoke_openclaw_reply_bindings()$ddl$);

SELECT pg_temp.baseline_ensure_trigger('chat_sessions', 'revoke_openclaw_replies_on_session_change',
    $ddl$AFTER UPDATE OF agent_id, user_id, source_channel ON %s FOR EACH ROW WHEN (((old.agent_id IS DISTINCT FROM new.agent_id) OR (old.user_id IS DISTINCT FROM new.user_id) OR ((old.source_channel)::text IS DISTINCT FROM (new.source_channel)::text))) EXECUTE FUNCTION revoke_openclaw_reply_bindings()$ddl$);

CREATE TABLE IF NOT EXISTS openclaw_reply_receipts (
    binding_id UUID NOT NULL REFERENCES openclaw_reply_bindings(id) ON DELETE CASCADE,
    event_id TEXT NOT NULL,
    message_id UUID NOT NULL,
    pending_text TEXT,
    checked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    publish_pending BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (binding_id, event_id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_openclaw_reply_receipts_pending ON openclaw_reply_receipts (binding_id)
    WHERE publish_pending OR pending_text IS NOT NULL$ddl$);

CREATE TABLE IF NOT EXISTS gateway_messages (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	sender_agent_id UUID, 
	sender_user_id UUID, 
	conversation_id VARCHAR(100), 
	content TEXT NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	result TEXT, 
	selected_slot VARCHAR(20),
	guest_model_ref VARCHAR(200),
	routing_reason VARCHAR(40),
    reply_binding_id UUID REFERENCES openclaw_reply_bindings(id) ON DELETE SET NULL,
	dispatch_attempts INTEGER NOT NULL DEFAULT 0, -- pre-dispatch attempts spent; the engine bounds them
	next_attempt_at TIMESTAMP WITH TIME ZONE, -- a pending row is not handed out before this instant (NULL: now)
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	delivered_at TIMESTAMP WITH TIME ZONE, 
	completed_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id), 
	FOREIGN KEY(sender_agent_id) REFERENCES agents (id), 
	FOREIGN KEY(sender_user_id) REFERENCES users (id),
	CONSTRAINT ck_gateway_messages_dispatch_attempts CHECK (dispatch_attempts >= 0),
	CONSTRAINT ck_gateway_messages_retry_wait CHECK (next_attempt_at IS NULL OR delivered_at IS NULL)
);

-- A manual OKR ask owns its reply instead of turning it into a new, autonomous A2A request.
-- Keep that routing decision until the message goes away, even if its initiator is deleted.
CREATE TABLE IF NOT EXISTS okr_outreach_asks (
    message_id UUID PRIMARY KEY REFERENCES gateway_messages(id) ON DELETE CASCADE,
    target_id UUID UNIQUE REFERENCES okr_outreach_targets(id) ON DELETE SET NULL,
    conversation_id VARCHAR(100) NOT NULL
);

-- Explicit legacy upgrade: gateway rows created before reply bindings lack the binding column that every gateway
-- query selects. One statement adds it nullable with the fresh foreign key so rows are kept unbound (historical
-- transcripts are never inferred), and reruns skip.
DO $$ BEGIN
	IF NOT EXISTS (
		SELECT 1 FROM information_schema.columns
		WHERE table_schema = current_schema() AND table_name = 'gateway_messages'
			AND column_name = 'reply_binding_id'
	) THEN
		ALTER TABLE gateway_messages
			ADD COLUMN reply_binding_id UUID REFERENCES openclaw_reply_bindings(id) ON DELETE SET NULL;
	END IF;
END $$;

-- Explicit legacy upgrade: gateway rows created before the pre-dispatch retry budget carry no attempts and no wait. One
-- statement adds both columns with the fresh checks, rows are kept as they are, and reruns skip.
DO $$ BEGIN
	IF NOT EXISTS (
		SELECT 1 FROM information_schema.columns
		WHERE table_schema = current_schema() AND table_name = 'gateway_messages'
			AND column_name = 'dispatch_attempts'
	) THEN
		ALTER TABLE gateway_messages
			ADD COLUMN dispatch_attempts INTEGER NOT NULL DEFAULT 0,
			ADD COLUMN next_attempt_at TIMESTAMP WITH TIME ZONE,
			ADD CONSTRAINT ck_gateway_messages_dispatch_attempts CHECK (dispatch_attempts >= 0),
			ADD CONSTRAINT ck_gateway_messages_retry_wait CHECK (next_attempt_at IS NULL OR delivered_at IS NULL);
	END IF;
END $$;

-- New claims use a fresh authorization epoch; historical unbound transcripts are never inferred.
CREATE OR REPLACE FUNCTION bind_openclaw_reply(aid UUID, conversation TEXT) RETURNS UUID AS $$
DECLARE
    destination chat_sessions%ROWTYPE;
    execution_owner agents%ROWTYPE;
    binding UUID;
BEGIN
    IF conversation IS NULL OR conversation !~
       '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$' THEN
        RETURN NULL;
    END IF;
    -- Production claims already hold the scope/agent lock, before the session lock.
    SELECT * INTO execution_owner FROM agents WHERE id = aid;
    SELECT * INTO destination FROM chat_sessions
    WHERE id = conversation::uuid AND agent_id = aid AND source_channel = 'web' FOR UPDATE;
    IF NOT FOUND THEN RETURN NULL; END IF;
    INSERT INTO openclaw_reply_bindings (id, session_id, agent_id, tenant_id, owner_id, user_id)
    VALUES (gen_random_uuid(), destination.id, aid, execution_owner.tenant_id, execution_owner.creator_id, destination.user_id)
    ON CONFLICT (session_id) DO NOTHING
    RETURNING id INTO binding;
    IF binding IS NULL THEN
        SELECT id INTO binding FROM openclaw_reply_bindings WHERE session_id = destination.id;
    END IF;
    RETURN binding;
END;
$$ LANGUAGE plpgsql;

CREATE TABLE IF NOT EXISTS gateway_report_deliveries (
    id UUID PRIMARY KEY,
    message_id UUID NOT NULL REFERENCES gateway_messages(id) ON DELETE CASCADE,
    destination_kind VARCHAR(16) NOT NULL CHECK (destination_kind IN ('im', 'agent')),
    destination_id UUID NOT NULL,
    tenant_id UUID REFERENCES tenants(id) ON DELETE CASCADE,
    available_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    attempts INTEGER NOT NULL DEFAULT 0,
    claim_token UUID,
    lease_expires_at TIMESTAMP WITH TIME ZONE,
    delivered_at TIMESTAMP WITH TIME ZONE,
    terminal_reason TEXT CHECK (terminal_reason IN (
        'source_agent_unavailable', 'source_tenant_changed',
        'destination_agent_unavailable', 'destination_tenant_changed',
        'destination_relationship_changed', 'destination_session_unavailable', 'payload_rejected',
        'whatsapp_window_unavailable', 'whatsapp_window_expired',
        'provider_permanent_error', 'attempts_exhausted', 'age_exhausted', 'dispatch_unconfirmed'
    )),
    terminal_at TIMESTAMP WITH TIME ZONE,
    failure_detail TEXT CHECK (char_length(failure_detail) <= 200),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    im_plan JSONB,
    next_chunk INTEGER NOT NULL DEFAULT 0 CHECK (next_chunk >= 0),
    CHECK (im_plan IS NOT NULL OR next_chunk = 0),
    CONSTRAINT ck_gateway_report_deliveries_im_plan CHECK (im_plan IS NULL OR (
        destination_kind = 'im' AND jsonb_typeof(im_plan) = 'object'
        AND im_plan->>'version' IN ('1','2') AND jsonb_typeof(im_plan->'chunks') = 'array'
        AND jsonb_array_length(im_plan->'chunks') > 0
        AND next_chunk <= jsonb_array_length(im_plan->'chunks')
    ) IS TRUE),
    CHECK ((terminal_reason IS NULL) = (terminal_at IS NULL)),
    CHECK (terminal_at IS NULL OR delivered_at IS NULL),
    CHECK (failure_detail IS NULL OR terminal_at IS NOT NULL),
    UNIQUE (message_id, destination_kind, destination_id)
);

-- Explicit legacy upgrade: preserve delivery state and give existing pending jobs a full retry window.
DO $$
DECLARE
    legacy_constraints TEXT[];
    legacy_constraint TEXT;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute WHERE attrelid = 'gateway_report_deliveries'::regclass AND attname = 'created_at'
    ) THEN
        ALTER TABLE gateway_report_deliveries ADD COLUMN created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now();
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute WHERE attrelid = 'gateway_report_deliveries'::regclass AND attname = 'failure_detail'
    ) THEN
        ALTER TABLE gateway_report_deliveries
            ADD COLUMN failure_detail TEXT CHECK (char_length(failure_detail) <= 200),
            ADD CHECK (failure_detail IS NULL OR terminal_at IS NOT NULL);
    END IF;

    -- Match the historical predicate rather than dropping an unrelated check with a reused name.
    SELECT array_agg(conname::text) INTO legacy_constraints
    FROM pg_constraint
    WHERE conrelid = 'gateway_report_deliveries'::regclass AND contype = 'c'
        AND pg_get_constraintdef(oid) = $legacy$CHECK ((terminal_reason = ANY (ARRAY['source_agent_unavailable'::text, 'source_tenant_changed'::text, 'destination_agent_unavailable'::text, 'destination_tenant_changed'::text, 'destination_relationship_changed'::text, 'destination_session_unavailable'::text, 'payload_rejected'::text, 'whatsapp_window_unavailable'::text, 'whatsapp_window_expired'::text])))$legacy$;
    IF legacy_constraints IS NOT NULL THEN
        FOREACH legacy_constraint IN ARRAY legacy_constraints LOOP
            EXECUTE format('ALTER TABLE gateway_report_deliveries DROP CONSTRAINT %I', legacy_constraint);
        END LOOP;
        ALTER TABLE gateway_report_deliveries
            ADD CONSTRAINT gateway_report_deliveries_terminal_reason_check CHECK (terminal_reason IN (
                'source_agent_unavailable', 'source_tenant_changed',
                'destination_agent_unavailable', 'destination_tenant_changed',
                'destination_relationship_changed', 'destination_session_unavailable', 'payload_rejected',
                'whatsapp_window_unavailable', 'whatsapp_window_expired',
                'provider_permanent_error', 'attempts_exhausted', 'age_exhausted', 'dispatch_unconfirmed'
            ));
    END IF;
END $$;

-- Explicit legacy upgrade: replace only the catalog-proven twelve-reason check, regardless of its name, so a delivery
-- left unconfirmed by an expired dispatch can keep its own reason. Rows and other checks stay untouched; reruns skip.
DO $$
DECLARE
    legacy_constraints TEXT[];
    legacy_constraint TEXT;
BEGIN
    SELECT array_agg(conname::text) INTO legacy_constraints
    FROM pg_constraint
    WHERE conrelid = 'gateway_report_deliveries'::regclass AND contype = 'c'
        AND pg_get_constraintdef(oid) = $legacy$CHECK ((terminal_reason = ANY (ARRAY['source_agent_unavailable'::text, 'source_tenant_changed'::text, 'destination_agent_unavailable'::text, 'destination_tenant_changed'::text, 'destination_relationship_changed'::text, 'destination_session_unavailable'::text, 'payload_rejected'::text, 'whatsapp_window_unavailable'::text, 'whatsapp_window_expired'::text, 'provider_permanent_error'::text, 'attempts_exhausted'::text, 'age_exhausted'::text])))$legacy$;
    IF legacy_constraints IS NOT NULL THEN
        FOREACH legacy_constraint IN ARRAY legacy_constraints LOOP
            EXECUTE format('ALTER TABLE gateway_report_deliveries DROP CONSTRAINT %I', legacy_constraint);
        END LOOP;
        ALTER TABLE gateway_report_deliveries
            ADD CONSTRAINT gateway_report_deliveries_terminal_reason_check CHECK (terminal_reason IN (
                'source_agent_unavailable', 'source_tenant_changed',
                'destination_agent_unavailable', 'destination_tenant_changed',
                'destination_relationship_changed', 'destination_session_unavailable', 'payload_rejected',
                'whatsapp_window_unavailable', 'whatsapp_window_expired',
                'provider_permanent_error', 'attempts_exhausted', 'age_exhausted', 'dispatch_unconfirmed'
            ));
    END IF;
END $$;

-- Explicit legacy upgrade: replace only the catalog-proven v1 plan predicate, regardless of its name.
-- Other checks, rows, column types and table identity stay untouched; the bootstrap transaction keeps this atomic.
DO $$
DECLARE
    legacy_constraints TEXT[];
    legacy_constraint TEXT;
BEGIN
    SELECT array_agg(conname::text) INTO legacy_constraints
    FROM pg_constraint
    WHERE conrelid = 'gateway_report_deliveries'::regclass AND contype = 'c'
        AND pg_get_constraintdef(oid) = $legacy$CHECK (((im_plan IS NULL) OR ((((destination_kind)::text = 'im'::text) AND (jsonb_typeof(im_plan) = 'object'::text) AND ((im_plan ->> 'version'::text) = '1'::text) AND (jsonb_typeof((im_plan -> 'chunks'::text)) = 'array'::text) AND (jsonb_array_length((im_plan -> 'chunks'::text)) > 0) AND (next_chunk <= jsonb_array_length((im_plan -> 'chunks'::text)))) IS TRUE)))$legacy$;
    IF legacy_constraints IS NOT NULL THEN
        FOREACH legacy_constraint IN ARRAY legacy_constraints LOOP
            EXECUTE format('ALTER TABLE gateway_report_deliveries DROP CONSTRAINT %I', legacy_constraint);
        END LOOP;
        ALTER TABLE gateway_report_deliveries
            ADD CONSTRAINT ck_gateway_report_deliveries_im_plan CHECK (im_plan IS NULL OR (
                destination_kind = 'im' AND jsonb_typeof(im_plan) = 'object'
                AND im_plan->>'version' IN ('1','2') AND jsonb_typeof(im_plan->'chunks') = 'array'
                AND jsonb_array_length(im_plan->'chunks') > 0
                AND next_chunk <= jsonb_array_length(im_plan->'chunks')
            ) IS TRUE);
    END IF;
END $$;

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS idx_gateway_report_deliveries_due
    ON gateway_report_deliveries (available_at, id) WHERE delivered_at IS NULL AND terminal_at IS NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS idx_gateway_report_deliveries_tenant
    ON gateway_report_deliveries (tenant_id)$ddl$);
-- Serves the retention purge of delivered or terminal rows; a pending row is outside it.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_gateway_report_deliveries_finished_at
    ON gateway_report_deliveries ((COALESCE(delivered_at, terminal_at)))
    WHERE delivered_at IS NOT NULL OR terminal_at IS NOT NULL$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_gateway_messages_pending_queue
    ON gateway_messages (agent_id, conversation_id, created_at, id) WHERE status = 'pending'$ddl$);
-- Serve the ON DELETE SET NULL of reply bindings and the deletion of an agent's or a tenant's sent messages; the
-- agent_id lookup is already led by ix_gateway_messages_agent_created.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_gateway_messages_reply_binding_id
    ON gateway_messages (reply_binding_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_gateway_messages_sender_agent_id
    ON gateway_messages (sender_agent_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_gateway_messages_sender_user_id
    ON gateway_messages (sender_user_id)$ddl$);
-- Serves the NOT EXISTS delivered-row probes of claim_head, claim_ordinary_head and pending_dispatch_page.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_gateway_messages_delivered_lane
    ON gateway_messages (agent_id, conversation_id) WHERE status = 'delivered'$ddl$);
-- Serves the delivered_dispatch_page keyset walk, so a page reads bound delivered rows instead of every reply binding.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_gateway_messages_delivered_order
    ON gateway_messages (created_at, id) WHERE status = 'delivered' AND reply_binding_id IS NOT NULL$ddl$);
-- Serves the pending_dispatch_page keyset walk, which stops after one page of lane heads.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_gateway_messages_pending_order
    ON gateway_messages (created_at, id) WHERE status = 'pending'$ddl$);
-- Serves the newest-first agent listing of every status (gateway_message_dao.list_recent).
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_gateway_messages_agent_created
    ON gateway_messages (agent_id, created_at DESC NULLS LAST)$ddl$);
-- Serves the reads of a lane's newest message in any status (personal_burst_dao.next_created_at and
-- gateway_message_dao.latest_for_conversation).
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_gateway_messages_lane
    ON gateway_messages (agent_id, conversation_id, created_at, id)$ddl$);
-- Serves gateway_message_dao.reclaim_completed_before. Reclaiming clears result, so a reclaimed row leaves the index
-- and an idle batch reads only completed rows still inside the window or kept for a pending relay.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_gateway_messages_completed_at
    ON gateway_messages (completed_at) WHERE status = 'completed' AND result IS NOT NULL$ddl$);

-- Personal WhatsApp burst batching. A header is keyed by its gateway anchor and is removed ONLY with that gateway
-- (or its agent): its other ownership columns are retained logical references, never cascades, so a session,
-- receipt, connector or user removal cannot turn a batched pending gateway into an apparently legacy ready row.
CREATE TABLE IF NOT EXISTS personal_burst_batches (
    gateway_id UUID PRIMARY KEY REFERENCES gateway_messages(id) ON DELETE CASCADE,
    agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL,
    transcript_session_id UUID NOT NULL,
    reply_session_id UUID NOT NULL,
    sender_user_id UUID NOT NULL,
    config_id UUID NOT NULL,
    provider TEXT NOT NULL,
    account_id TEXT NOT NULL,
    auth_epoch UUID NOT NULL,
    generation UUID NOT NULL,
    peer_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','sealed','claimed','completed','cancelled')),
    first_at TIMESTAMPTZ NOT NULL,
    last_at TIMESTAMPTZ NOT NULL,
    ready_at TIMESTAMPTZ NOT NULL,
    member_count INTEGER NOT NULL CHECK (member_count >= 1),
    member_bytes INTEGER NOT NULL CHECK (member_bytes >= member_count),
    frozen_body TEXT,
    cancel_reason TEXT CHECK (cancel_reason IN ('route_stale','disconnected','ownership_lost','agent_unavailable',
                                                'members_lost','operator')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    sealed_at TIMESTAMPTZ,
    claimed_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    CHECK (first_at <= last_at AND first_at <= ready_at),
    CHECK ((state = 'cancelled') = (cancel_reason IS NOT NULL)),
    CHECK (state NOT IN ('sealed','claimed','completed') OR (frozen_body IS NOT NULL AND sealed_at IS NOT NULL)),
    CHECK (state NOT IN ('claimed','completed') OR claimed_at IS NOT NULL),
    CHECK (state NOT IN ('completed','cancelled') OR finished_at IS NOT NULL)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_personal_burst_batches_open
    ON personal_burst_batches (agent_id, transcript_session_id) WHERE state IN ('pending','sealed')$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_personal_burst_batches_due
    ON personal_burst_batches (ready_at, gateway_id) WHERE state IN ('pending','sealed')$ddl$);
-- Serves ON DELETE CASCADE from agents, which the two partial indexes above cannot.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_personal_burst_batches_agent_id
    ON personal_burst_batches (agent_id)$ddl$);

CREATE OR REPLACE FUNCTION protect_personal_burst_batch() RETURNS trigger AS $$
BEGIN
    IF ROW(NEW.gateway_id, NEW.agent_id, NEW.tenant_id, NEW.transcript_session_id, NEW.reply_session_id,
           NEW.sender_user_id, NEW.config_id, NEW.provider, NEW.account_id, NEW.auth_epoch, NEW.generation,
           NEW.peer_id, NEW.created_at) IS DISTINCT FROM
       ROW(OLD.gateway_id, OLD.agent_id, OLD.tenant_id, OLD.transcript_session_id, OLD.reply_session_id,
           OLD.sender_user_id, OLD.config_id, OLD.provider, OLD.account_id, OLD.auth_epoch, OLD.generation,
           OLD.peer_id, OLD.created_at) THEN
        RAISE EXCEPTION 'Personal burst scope is immutable' USING ERRCODE = '23514';
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state AND (OLD.state, NEW.state) NOT IN
       (('pending','sealed'),('pending','cancelled'),('sealed','claimed'),('sealed','cancelled'),
        ('claimed','completed')) THEN
        RAISE EXCEPTION 'Personal burst state is permanent' USING ERRCODE = '23514';
    END IF;
    IF OLD.state <> 'pending' AND ROW(NEW.first_at, NEW.last_at, NEW.ready_at, NEW.member_count, NEW.member_bytes)
       IS DISTINCT FROM ROW(OLD.first_at, OLD.last_at, OLD.ready_at, OLD.member_count, OLD.member_bytes) THEN
        RAISE EXCEPTION 'Personal burst membership is frozen' USING ERRCODE = '23514';
    END IF;
    IF OLD.frozen_body IS NOT NULL AND NEW.frozen_body IS DISTINCT FROM OLD.frozen_body THEN
        RAISE EXCEPTION 'Personal burst body is frozen' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

SELECT pg_temp.baseline_ensure_trigger('personal_burst_batches', 'personal_burst_batch_protected',
    $ddl$BEFORE UPDATE ON %s FOR EACH ROW EXECUTE FUNCTION protect_personal_burst_batch()$ddl$);

-- Static busy/rejection notice sources: completed gateway rows without a conversation, senders or content.
CREATE TABLE IF NOT EXISTS personal_busy_notices (
    id UUID PRIMARY KEY,
    gateway_id UUID NOT NULL UNIQUE REFERENCES gateway_messages(id) ON DELETE CASCADE,
    agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL,
    transcript_session_id UUID NOT NULL,
    reply_session_id UUID NOT NULL,
    sender_user_id UUID NOT NULL,
    config_id UUID NOT NULL,
    provider TEXT NOT NULL,
    account_id TEXT NOT NULL,
    auth_epoch UUID NOT NULL,
    generation UUID NOT NULL,
    peer_id TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('capacity','quota','oversize')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_personal_busy_notices_cooldown
    ON personal_busy_notices (transcript_session_id, config_id, created_at DESC)$ddl$);
-- Serves ON DELETE CASCADE from agents.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_personal_busy_notices_agent_id
    ON personal_busy_notices (agent_id)$ddl$);

-- One row per native receipt outcome. The identity is the EXISTING composite receipt key (no second dedupe
-- authority). Accepted members keep their original text and transcript link; rejections retain no body.
-- Deleting a receipt (connector removal) removes its outcome; the batch header stays and seals as cancelled.
CREATE TABLE IF NOT EXISTS personal_burst_inputs (
    id UUID PRIMARY KEY,
    config_id UUID NOT NULL,
    provider TEXT NOT NULL,
    event_key TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('accepted','capacity_rejected','oversize_rejected','quota_rejected')),
    batch_id UUID REFERENCES personal_burst_batches(gateway_id) ON DELETE CASCADE,
    ordinal INTEGER CHECK (ordinal >= 1),
    text TEXT CHECK (char_length(text) >= 1),
    text_bytes INTEGER CHECK (text_bytes >= 1),
    chat_message_id UUID REFERENCES chat_messages(id) ON DELETE SET NULL,
    notice_id UUID REFERENCES personal_busy_notices(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (config_id, provider, event_key)
        REFERENCES channel_event_receipts (config_id, provider, event_key) ON DELETE CASCADE,
    UNIQUE (config_id, provider, event_key),
    UNIQUE (batch_id, ordinal),
    CHECK (text_bytes IS NULL OR text_bytes = octet_length(text)),
    CHECK ((outcome = 'accepted') = (batch_id IS NOT NULL AND ordinal IS NOT NULL AND text IS NOT NULL
                                      AND text_bytes IS NOT NULL)),
    CHECK (outcome = 'accepted' OR (batch_id IS NULL AND ordinal IS NULL AND text IS NULL
                                    AND text_bytes IS NULL AND chat_message_id IS NULL)),
    CHECK (outcome <> 'accepted' OR notice_id IS NULL)
);
-- Serve ON DELETE SET NULL when chat messages or busy notices are deleted.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_personal_burst_inputs_chat_message_id
    ON personal_burst_inputs (chat_message_id) WHERE chat_message_id IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_personal_burst_inputs_notice_id
    ON personal_burst_inputs (notice_id) WHERE notice_id IS NOT NULL$ddl$);

CREATE OR REPLACE FUNCTION protect_personal_burst_input() RETURNS trigger AS $$
BEGIN
    IF ROW(NEW.id, NEW.config_id, NEW.provider, NEW.event_key, NEW.outcome, NEW.batch_id, NEW.ordinal, NEW.text,
           NEW.text_bytes, NEW.created_at) IS DISTINCT FROM
       ROW(OLD.id, OLD.config_id, OLD.provider, OLD.event_key, OLD.outcome, OLD.batch_id, OLD.ordinal, OLD.text,
           OLD.text_bytes, OLD.created_at) THEN
        RAISE EXCEPTION 'Personal burst outcome is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

SELECT pg_temp.baseline_ensure_trigger('personal_burst_inputs', 'personal_burst_input_protected',
    $ddl$BEFORE UPDATE ON %s FOR EACH ROW EXECUTE FUNCTION protect_personal_burst_input()$ddl$);

-- NULL ciphertext is a deletion tombstone: stale guest/storage copies must not resurrect it.
CREATE TABLE IF NOT EXISTS agent_mcp_servers (
    agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$'),
    definition_ciphertext TEXT CHECK (definition_ciphertext IS NULL OR definition_ciphertext <> ''),
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (agent_id, name)
);

CREATE TABLE IF NOT EXISTS gogcli_credential_states (
	id UUID DEFAULT gen_random_uuid() NOT NULL, 
	agent_id UUID NOT NULL, 
	encrypted_keyring_password TEXT, 
	encrypted_gog_data_archive TEXT, 
	account_hint VARCHAR(320), 
	status VARCHAR(32) DEFAULT 'unauthenticated' NOT NULL, 
	keyring_password_updated_at TIMESTAMP WITH TIME ZONE, 
	credential_snapshot_updated_at TIMESTAMP WITH TIME ZONE, 
	last_authenticated_at TIMESTAMP WITH TIME ZONE, 
	last_status_checked_at TIMESTAMP WITH TIME ZONE, 
	last_restored_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_gogcli_credential_states_agent_id ON gogcli_credential_states (agent_id)$ddl$);

CREATE TABLE IF NOT EXISTS notifications (
	id UUID NOT NULL, 
	user_id UUID, 
	agent_id UUID, 
	type VARCHAR(50) NOT NULL, 
	title VARCHAR(200) NOT NULL, 
	body TEXT NOT NULL, 
	link VARCHAR(500), 
	ref_id UUID, 
	sender_name VARCHAR(100), 
	is_read BOOLEAN NOT NULL, 
	archived_at TIMESTAMP WITH TIME ZONE,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_notifications_agent_id ON notifications (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_notifications_created_at ON notifications (created_at)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_notifications_user_id ON notifications (user_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_notifications_user_active ON notifications (user_id, created_at DESC, id DESC)
    WHERE archived_at IS NULL$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_notifications_user_archived ON notifications (user_id, created_at DESC, id DESC)
    WHERE archived_at IS NOT NULL$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_notifications_user_unread ON notifications (user_id, type)
    WHERE is_read IS FALSE AND archived_at IS NULL$ddl$);

CREATE TABLE IF NOT EXISTS broadcast_emails (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    broadcast_id UUID NOT NULL,
    user_id UUID NOT NULL,
    to_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    message_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed', 'cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 5),
    available_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    deliver_by TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT (now() + INTERVAL '24 hours'),
    claim_token UUID,
    lease_expires_at TIMESTAMP WITH TIME ZONE,
    last_error TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    settled_at TIMESTAMP WITH TIME ZONE,
    CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((status = 'pending') = (settled_at IS NULL)),
    UNIQUE (broadcast_id, user_id)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_broadcast_emails_due
    ON broadcast_emails (available_at, id) WHERE status = 'pending'$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_broadcast_emails_settled
    ON broadcast_emails (settled_at, id) WHERE status IN ('sent', 'failed', 'cancelled')$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_broadcast_emails_tenant ON broadcast_emails (tenant_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_broadcast_emails_scope ON broadcast_emails (tenant_id, broadcast_id)$ddl$);

-- Off-request OCR of scanned PDFs: the worker role claims one job under a lease, OCRs the stored original and writes
-- the markdown sidecar beside it. storage_key and sidecar_keys are storage keys, never bytes; the enqueuer orders the
-- candidate sidecar keys. An agent job carries agent_id only and an enterprise job tenant_id only. A job that settled
-- done records what it published: 'published' with the candidate key it wrote or verified byte for byte and the SHA-256
-- and size of those bytes (never the text), or 'occupied' when every candidate name held somebody else's file. A done
-- job with no publication predates this record: nothing proves where its text went, and a reader queues it again.
CREATE TABLE IF NOT EXISTS document_ocr_jobs (
    id UUID PRIMARY KEY,
    scope TEXT NOT NULL CHECK (scope IN ('agent', 'enterprise')),
    agent_id UUID REFERENCES agents(id) ON DELETE CASCADE,
    tenant_id UUID REFERENCES tenants(id) ON DELETE CASCADE,
    storage_key TEXT NOT NULL,
    sidecar_keys TEXT[] NOT NULL CHECK (cardinality(sidecar_keys) >= 1),
    filename TEXT NOT NULL,
    content_sha256 TEXT NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    size_bytes BIGINT NOT NULL CHECK (size_bytes >= 0),
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'running', 'done', 'empty', 'superseded', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    claim_token UUID,
    lease_expires_at TIMESTAMP WITH TIME ZONE,
    last_error TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    settled_at TIMESTAMP WITH TIME ZONE,
    publication TEXT CHECK (publication IN ('published', 'occupied')),
    output_key TEXT,
    output_sha256 TEXT CHECK (output_sha256 ~ '^[0-9a-f]{64}$'),
    output_size_bytes BIGINT CHECK (output_size_bytes > 0),
    CHECK ((scope = 'agent') = (agent_id IS NOT NULL)),
    CHECK ((scope = 'enterprise') = (tenant_id IS NOT NULL)),
    CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((state = 'running') = (claim_token IS NOT NULL)),
    CHECK ((state IN ('pending', 'running')) = (settled_at IS NULL)),
    CONSTRAINT ck_document_ocr_jobs_publication CHECK (
        (publication IS NULL OR state = 'done')
        AND ((publication IS NOT DISTINCT FROM 'published') = (output_key IS NOT NULL))
        AND ((output_key IS NULL) = (output_sha256 IS NULL))
        AND ((output_key IS NULL) = (output_size_bytes IS NULL))
        AND (output_key IS NULL OR output_key = ANY (sidecar_keys))
    )
);

-- Explicit legacy upgrade: jobs created before publications lack their four columns. One statement adds them with the
-- checks (matching the inline fresh definition, which also places them last) so every row is kept as it is, a done job
-- stays unpublished and so unverified, and reruns skip.
DO $$ BEGIN
	IF NOT EXISTS (
		SELECT 1 FROM information_schema.columns
		WHERE table_schema = current_schema() AND table_name = 'document_ocr_jobs' AND column_name = 'publication'
	) THEN
		ALTER TABLE document_ocr_jobs
			ADD COLUMN publication TEXT CHECK (publication IN ('published', 'occupied')),
			ADD COLUMN output_key TEXT,
			ADD COLUMN output_sha256 TEXT CHECK (output_sha256 ~ '^[0-9a-f]{64}$'),
			ADD COLUMN output_size_bytes BIGINT CHECK (output_size_bytes > 0),
			ADD CONSTRAINT ck_document_ocr_jobs_publication CHECK (
				(publication IS NULL OR state = 'done')
				AND ((publication IS NOT DISTINCT FROM 'published') = (output_key IS NOT NULL))
				AND ((output_key IS NULL) = (output_sha256 IS NULL))
				AND ((output_key IS NULL) = (output_size_bytes IS NULL))
				AND (output_key IS NULL OR output_key = ANY (sidecar_keys))
			);
	END IF;
END $$;

-- One active job per original: an enqueue of the same bytes under the same key is a no-op while it is pending or running.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_document_ocr_jobs_active
    ON document_ocr_jobs (storage_key, content_sha256) WHERE state IN ('pending', 'running')$ddl$);
-- The newest job for exactly these bytes under a key, in any state: what a read checks before it parses a PDF.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_document_ocr_jobs_input
    ON document_ocr_jobs (storage_key, content_sha256, created_at DESC, id DESC)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_document_ocr_jobs_due
    ON document_ocr_jobs (available_at, id) WHERE state = 'pending'$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_document_ocr_jobs_lease
    ON document_ocr_jobs (lease_expires_at, id) WHERE state = 'running'$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_document_ocr_jobs_settled
    ON document_ocr_jobs (settled_at, id) WHERE settled_at IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_document_ocr_jobs_agent ON document_ocr_jobs (agent_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_document_ocr_jobs_tenant ON document_ocr_jobs (tenant_id)$ddl$);
-- What an owner holds against its admission limit: the pending and running jobs of one agent, or of one company's
-- knowledge base. An owner is its scope and its id, because an agent's id and a company's id come from two tables and
-- may be equal. An enqueue counts them, so the count never reads the settled rows kept until the retention purge.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_document_ocr_jobs_outstanding_owner
    ON document_ocr_jobs (scope, (COALESCE(agent_id, tenant_id))) WHERE state IN ('pending', 'running')$ddl$);

-- The inference output of one OCR job, kept until the job settles so that a failed publish retries the write and never
-- the model. Keyed by the job alone and never looked up by digest, so it cannot become a shared OCR cache. The identity
-- columns say what the output is valid for: a claim whose original, owner, page cap or model options differ ignores it.
-- The job's settlements delete it in their own statement, and the cascade from the job is the backstop.
CREATE TABLE IF NOT EXISTS document_ocr_checkpoints (
    job_id UUID PRIMARY KEY REFERENCES document_ocr_jobs(id) ON DELETE CASCADE,
    content_sha256 TEXT NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    scope TEXT NOT NULL CHECK (scope IN ('agent', 'enterprise')),
    agent_id UUID,
    tenant_id UUID,
    max_pages INTEGER NOT NULL CHECK (max_pages >= 1),
    model_options TEXT NOT NULL CHECK (char_length(model_options) BETWEEN 1 AND 200),
    markdown TEXT NOT NULL CHECK (octet_length(markdown) BETWEEN 1 AND 1048576),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    CHECK ((scope = 'agent') = (agent_id IS NOT NULL)),
    CHECK ((scope = 'enterprise') = (tenant_id IS NOT NULL))
);

-- When each owner, an agent or a company's knowledge base, last had a job claimed. A claim serves the due job of the
-- owner served longest ago (one never served goes first), so a bulk import cannot keep every other owner waiting.
-- An owner is the job's scope and its agent_id or tenant_id: the two ids come from different tables and may be equal.
-- It has no foreign key on purpose: a claim holds its job row when it stamps its owner, and a key would make it wait
-- for the agent or tenant row, which the deletion of that owner holds while it waits for the job row. The retention
-- purge forgets the stamps older than its cutoff, deleted owners' too.
CREATE TABLE IF NOT EXISTS document_ocr_turns (
    scope TEXT NOT NULL CHECK (scope IN ('agent', 'enterprise')),
    owner_id UUID NOT NULL,
    served_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (scope, owner_id)
);

CREATE TABLE IF NOT EXISTS broadcast_submissions (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    sender_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL CHECK (char_length(idempotency_key) BETWEEN 1 AND 200),
    fingerprint TEXT NOT NULL,
    broadcast_id UUID NOT NULL UNIQUE,
    users_notified INTEGER NOT NULL DEFAULT 0 CHECK (users_notified >= 0),
    agents_notified INTEGER NOT NULL DEFAULT 0 CHECK (agents_notified >= 0),
    emails_sent INTEGER NOT NULL DEFAULT 0 CHECK (emails_sent >= 0),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, sender_id, idempotency_key)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_broadcast_submissions_sender ON broadcast_submissions (sender_id)$ddl$);

-- One row per committed broadcast, keyed or not, written in the fan-out transaction. The sender name is a
-- snapshot, so the row stays attributable after the sender is removed. clock_timestamp() stamps the insert
-- (end of the fan-out), not the request start.
CREATE TABLE IF NOT EXISTS broadcast_history (
    broadcast_id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    sender_id UUID REFERENCES users(id) ON DELETE SET NULL,
    sender_name TEXT NOT NULL,
    title VARCHAR(200) NOT NULL,
    body VARCHAR(1000) NOT NULL,
    send_email BOOLEAN NOT NULL,
    users_notified INTEGER NOT NULL CHECK (users_notified >= 0),
    agents_notified INTEGER NOT NULL CHECK (agents_notified >= 0),
    emails_sent INTEGER NOT NULL CHECK (emails_sent >= 0),
    published_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT clock_timestamp()
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_broadcast_history_tenant_published
    ON broadcast_history (tenant_id, published_at DESC, broadcast_id DESC)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_broadcast_history_sender ON broadcast_history (sender_id)$ddl$);

-- Accepted drafts and fixed recipient ordinals. Target IDs intentionally have no FK: deletion is a skipped slot.
CREATE TABLE IF NOT EXISTS broadcast_jobs (
    broadcast_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    sender_id UUID REFERENCES users(id) ON DELETE SET NULL,
    sender_scope_id UUID NOT NULL,
    sender_name VARCHAR(100) NOT NULL,
    idempotency_key TEXT NOT NULL CHECK (char_length(idempotency_key) BETWEEN 1 AND 200),
    title VARCHAR(200) NOT NULL,
    body VARCHAR(1000) NOT NULL,
    send_email BOOLEAN NOT NULL,
    accepted_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT clock_timestamp(),
    completed_at TIMESTAMP WITH TIME ZONE,
    users_total INTEGER NOT NULL DEFAULT 0 CHECK (users_total >= 0),
    agents_total INTEGER NOT NULL DEFAULT 0 CHECK (agents_total >= 0),
    cursor BIGINT NOT NULL DEFAULT 0 CHECK (cursor >= 0),
    users_notified INTEGER NOT NULL DEFAULT 0 CHECK (users_notified >= 0),
    agents_notified INTEGER NOT NULL DEFAULT 0 CHECK (agents_notified >= 0),
    skipped INTEGER NOT NULL DEFAULT 0 CHECK (skipped >= 0),
    emails_queued INTEGER NOT NULL DEFAULT 0 CHECK (emails_queued >= 0),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'completed')),
    UNIQUE (tenant_id, sender_scope_id, idempotency_key),
    CHECK (cursor = users_notified + agents_notified + skipped),
    CHECK (cursor <= users_total + agents_total),
    CHECK ((status = 'completed') = (completed_at IS NOT NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_broadcast_jobs_pending
    ON broadcast_jobs (accepted_at, broadcast_id) WHERE status <> 'completed'$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_broadcast_jobs_sender ON broadcast_jobs (sender_id)$ddl$);
CREATE TABLE IF NOT EXISTS broadcast_job_recipients (
    broadcast_id UUID NOT NULL REFERENCES broadcast_jobs(broadcast_id) ON DELETE CASCADE,
    ordinal BIGINT NOT NULL CHECK (ordinal > 0),
    kind TEXT NOT NULL CHECK (kind IN ('user', 'agent')),
    target_id UUID NOT NULL,
    to_email TEXT,
    notification_id UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    PRIMARY KEY (broadcast_id, ordinal),
    UNIQUE (broadcast_id, kind, target_id)
);

CREATE TABLE IF NOT EXISTS openclaw_update_notices (
	id UUID NOT NULL,
	request_id UUID NOT NULL,
	title VARCHAR(200) NOT NULL,
	body VARCHAR(1000) NOT NULL,
	mandatory BOOLEAN NOT NULL,
	recipients INTEGER NOT NULL DEFAULT 0,
	created_by UUID,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ux_openclaw_update_notices_request_id UNIQUE (request_id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_openclaw_update_notices_created_at ON openclaw_update_notices (created_at DESC, id DESC)$ddl$);

CREATE TABLE IF NOT EXISTS openclaw_update_runs (
	id UUID NOT NULL,
	notice_id UUID NOT NULL,
	agent_id UUID NOT NULL,
	requested_by UUID,
	state VARCHAR(20) NOT NULL,
	failure_code VARCHAR(64),
	journal JSONB NOT NULL DEFAULT '{}'::jsonb,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(notice_id) REFERENCES openclaw_update_notices (id),
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE,
	CONSTRAINT ck_openclaw_update_runs_state CHECK (state IN ('pending', 'cutover', 'succeeded', 'failed')),
	CONSTRAINT ck_openclaw_update_runs_failure CHECK ((state = 'failed') = (failure_code IS NOT NULL))
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_openclaw_update_runs_active_agent ON openclaw_update_runs (agent_id) WHERE state IN ('pending', 'cutover')$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_openclaw_update_runs_succeeded ON openclaw_update_runs (agent_id, notice_id) WHERE state = 'succeeded'$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_openclaw_update_runs_agent_created ON openclaw_update_runs (agent_id, created_at DESC)$ddl$);

CREATE TABLE IF NOT EXISTS published_pages (
	id UUID NOT NULL, 
	short_id VARCHAR(16) NOT NULL, 
	agent_id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	tenant_id UUID, 
	source_path VARCHAR(500) NOT NULL, 
	title VARCHAR(200) NOT NULL, 
	view_count INTEGER NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_published_pages_agent_id ON published_pages (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ix_published_pages_short_id ON published_pages (short_id)$ddl$);

-- The member Pages shelf pages newest first by (created_at, id); the id breaks timestamp ties.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_published_pages_agent_created ON published_pages (agent_id, created_at DESC, id DESC)$ddl$);

CREATE TABLE IF NOT EXISTS tasks (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	title VARCHAR(500) NOT NULL, 
	description TEXT, 
	type task_type_enum NOT NULL, 
	status task_status_enum NOT NULL, 
	priority task_priority_enum NOT NULL, 
	assignee VARCHAR(50) NOT NULL, 
	created_by UUID NOT NULL, 
	due_date TIMESTAMP WITH TIME ZONE, 
	supervision_target_user_id UUID, 
	supervision_target_name VARCHAR(100), 
	supervision_channel VARCHAR(50), 
	remind_schedule VARCHAR(100), 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	completed_at TIMESTAMP WITH TIME ZONE, 
	claim_token UUID, 
	lease_expires_at TIMESTAMP WITH TIME ZONE, 
	origin_session_id UUID REFERENCES chat_sessions(id) ON DELETE SET NULL, 
	origin_key VARCHAR(200), 
	PRIMARY KEY (id), 
	CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL)), 
	FOREIGN KEY(agent_id) REFERENCES agents (id), 
	FOREIGN KEY(created_by) REFERENCES users (id), 
	FOREIGN KEY(supervision_target_user_id) REFERENCES users (id)
);

-- Explicit legacy upgrade: tasks created before durable leases lack both columns. One statement adds
-- them with the check (matching the inline fresh definition) so rows are kept, unleased, and reruns skip.
DO $$ BEGIN
	IF NOT EXISTS (
		SELECT 1 FROM information_schema.columns
		WHERE table_schema = current_schema() AND table_name = 'tasks' AND column_name = 'claim_token'
	) THEN
		ALTER TABLE tasks
			ADD COLUMN claim_token UUID,
			ADD COLUMN lease_expires_at TIMESTAMP WITH TIME ZONE,
			ADD CONSTRAINT tasks_check CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL));
	END IF;
END $$;

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_tasks_lease_expires_at ON tasks (lease_expires_at) WHERE claim_token IS NOT NULL$ddl$);

-- Serves the goal supervisor's lease-ordered walk over live claims (`TaskDAO.list_live_claims`): its filter and order,
-- so a page is an index range scan with no sort.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_tasks_live_claims ON tasks (lease_expires_at, id) WHERE status = 'doing' AND claim_token IS NOT NULL$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_tasks_agent_created_id ON tasks (agent_id, created_at DESC, id DESC)$ddl$);

-- Serves task pages of one status (`TaskDAO.list_page_for_agent`), such as the open-task poll: its filter and order.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_tasks_agent_status_created_id ON tasks (agent_id, status, created_at DESC, id DESC)$ddl$);

-- Serves the done-task retention purge; a task marked done without completed_at is aged from updated_at.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_tasks_done_finished_at ON tasks ((COALESCE(completed_at, updated_at))) WHERE status = 'done'$ddl$);

-- Idempotency key of a task started from a chat (the same message never starts two); NULL for every other task.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ix_tasks_origin_key ON tasks (origin_key) WHERE origin_key IS NOT NULL$ddl$);
-- Serves ON DELETE SET NULL when chats are deleted.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_tasks_origin_session_id
    ON tasks (origin_session_id) WHERE origin_session_id IS NOT NULL$ddl$);

-- One row per accepted chat `/goal` command, keyed like the task a start creates. It is inserted in the transaction that
-- accepts the message, held by that process (claim_token + lease_expires_at), and records each step before the next:
-- the reply text (result), the task and claim token a start created, whether that start was dispatched (never twice),
-- and whether the reply was posted. A replay of the message or the recovery worker takes over an unfinished command
-- whose hold lapsed or was given back; every write is fenced on the token, which changes on each takeover.
CREATE TABLE IF NOT EXISTS chat_goal_operations (
	origin_key VARCHAR(200) NOT NULL,
	agent_id UUID NOT NULL,
	user_id UUID NOT NULL,
	session_id UUID NOT NULL,
	kind VARCHAR(10) NOT NULL,
	objective TEXT NOT NULL DEFAULT '',
	result TEXT,
	task_id UUID,
	start_token UUID,
	dispatched_at TIMESTAMP WITH TIME ZONE,
	replied_at TIMESTAMP WITH TIME ZONE,
	finished_at TIMESTAMP WITH TIME ZONE,
	claim_token UUID,
	lease_expires_at TIMESTAMP WITH TIME ZONE,
	attempts INTEGER NOT NULL DEFAULT 0,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (origin_key),
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE,
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE,
	FOREIGN KEY(session_id) REFERENCES chat_sessions (id) ON DELETE CASCADE,
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE SET NULL,
	CONSTRAINT ck_chat_goal_operations_kind CHECK (kind IN ('start', 'status', 'pause')),
	CONSTRAINT ck_chat_goal_operations_hold CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL)),
	CONSTRAINT ck_chat_goal_operations_start CHECK (start_token IS NULL OR kind = 'start')
);

-- The recovery worker scans unfinished commands oldest first.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_goal_operations_unfinished ON chat_goal_operations (created_at, origin_key) WHERE finished_at IS NULL$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_goal_operations_agent_id ON chat_goal_operations (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_goal_operations_user_id ON chat_goal_operations (user_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_goal_operations_session_id ON chat_goal_operations (session_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_goal_operations_task_id ON chat_goal_operations (task_id) WHERE task_id IS NOT NULL$ddl$);

-- The runs a `/goal pause` captured when it was accepted: each task with the claim token it ran under then (NULL for a
-- task set to doing by hand), in list order. A target is stopped and released only while its task still runs under
-- that token, so a run started later is never touched. state: pending (not stopped yet), stopping (the stop was sent
-- and its result is unknown), paused, unstopped (released, but the stop failed) or ended (the captured run had ended).
-- A deleted task leaves its target with no task_id and its title, which the outcome still names.
CREATE TABLE IF NOT EXISTS chat_goal_pause_targets (
	origin_key VARCHAR(200) NOT NULL,
	position INTEGER NOT NULL,
	task_id UUID,
	claim_token UUID,
	title VARCHAR(500) NOT NULL,
	state VARCHAR(10) NOT NULL DEFAULT 'pending',
	PRIMARY KEY (origin_key, position),
	FOREIGN KEY(origin_key) REFERENCES chat_goal_operations (origin_key) ON DELETE CASCADE,
	FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE SET NULL,
	CONSTRAINT ck_chat_goal_pause_targets_state CHECK (state IN ('pending', 'stopping', 'paused', 'unstopped', 'ended'))
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_goal_pause_targets_task_id ON chat_goal_pause_targets (task_id) WHERE task_id IS NOT NULL$ddl$);

-- One row per chat side question (`/btw`, `/side`), inserted in the transaction that accepts its message. An open row
-- (finished_at IS NULL) is asked once, by the process that accepted it; its answer and finished_at commit together, so
-- it is answered once. A row still open at expires_at lost its process and gets a fixed reply from the recovery pass.
-- In a web chat message_id is the stored question (and the row's own id) and answer_id the stored answer; a provider
-- chat stores no question, and answer_id is the gateway message that carries the reply. Readers that feed chat history
-- to an agent leave both messages out.
CREATE TABLE IF NOT EXISTS chat_side_questions (
	id UUID NOT NULL,
	agent_id UUID NOT NULL,
	user_id UUID NOT NULL,
	session_id UUID NOT NULL,
	reply_session_id UUID NOT NULL,
	message_id UUID,
	answer_id UUID NOT NULL,
	question TEXT NOT NULL,
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
	finished_at TIMESTAMP WITH TIME ZONE,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE,
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE,
	FOREIGN KEY(session_id) REFERENCES chat_sessions (id) ON DELETE CASCADE,
	FOREIGN KEY(reply_session_id) REFERENCES chat_sessions (id) ON DELETE CASCADE,
	FOREIGN KEY(message_id) REFERENCES chat_messages (id) ON DELETE CASCADE
);

-- A member has one open question per agent.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_side_questions_open ON chat_side_questions (agent_id, user_id) WHERE finished_at IS NULL$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_side_questions_expiry ON chat_side_questions (expires_at) WHERE finished_at IS NULL$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_side_questions_message_id ON chat_side_questions (message_id) WHERE message_id IS NOT NULL$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_side_questions_answer_id ON chat_side_questions (answer_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_side_questions_agent_id ON chat_side_questions (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_side_questions_user_id ON chat_side_questions (user_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_side_questions_session_id ON chat_side_questions (session_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_chat_side_questions_reply_session_id ON chat_side_questions (reply_session_id)$ddl$);
CREATE TABLE IF NOT EXISTS user_tenant_onboardings (
	id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	tenant_id UUID NOT NULL, 
	status VARCHAR(32) NOT NULL, 
	current_step VARCHAR(32) NOT NULL, 
	entry_mode VARCHAR(32) NOT NULL, 
	personal_assistant_agent_id UUID, 
	started_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	completed_at TIMESTAMP WITH TIME ZONE, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_user_tenant_onboarding UNIQUE (user_id, tenant_id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE, 
	FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE CASCADE, 
	FOREIGN KEY(personal_assistant_agent_id) REFERENCES agents (id) ON DELETE SET NULL
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_user_tenant_onboardings_user_id ON user_tenant_onboardings (user_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_user_tenant_onboardings_tenant_id ON user_tenant_onboardings (tenant_id)$ddl$);

-- Serves ON DELETE SET NULL when an agent is deleted.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_user_tenant_onboardings_personal_assistant_agent_id
    ON user_tenant_onboardings (personal_assistant_agent_id) WHERE personal_assistant_agent_id IS NOT NULL$ddl$);

CREATE TABLE IF NOT EXISTS workspace_edit_locks (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	path VARCHAR(500) NOT NULL, 
	user_id UUID NOT NULL, 
	session_id VARCHAR(200), 
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	heartbeat_count INTEGER NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_workspace_edit_locks_agent_path UNIQUE (agent_id, path), 
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE, 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_workspace_edit_locks_agent_id ON workspace_edit_locks (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_workspace_edit_locks_user_id ON workspace_edit_locks (user_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_workspace_edit_locks_expires_at ON workspace_edit_locks (expires_at)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_workspace_edit_locks_path ON workspace_edit_locks (path)$ddl$);

CREATE TABLE IF NOT EXISTS workspace_file_revisions (
	id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	path VARCHAR(500) NOT NULL, 
	operation VARCHAR(40) NOT NULL, 
	actor_type VARCHAR(20) NOT NULL, 
	actor_id UUID, 
	session_id VARCHAR(200), 
	before_content TEXT, 
	after_content TEXT, 
	content_hash VARCHAR(64) NOT NULL, 
	group_key VARCHAR(200), 
	content_omitted BOOLEAN NOT NULL DEFAULT false, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE
);

-- Explicit legacy upgrade: historical revisions kept their content.
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute WHERE attrelid = 'workspace_file_revisions'::regclass AND attname = 'content_omitted'
    ) THEN
        ALTER TABLE workspace_file_revisions ADD COLUMN content_omitted BOOLEAN NOT NULL DEFAULT false;
    END IF;
END $$;

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_workspace_file_revisions_agent_id ON workspace_file_revisions (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_workspace_file_revisions_path ON workspace_file_revisions (path)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_workspace_file_revisions_created_at ON workspace_file_revisions (created_at)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_workspace_file_revisions_group_key ON workspace_file_revisions (group_key)$ddl$);

-- Serves the retention purge's probe for a newer revision of the same file.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_workspace_file_revisions_file_created
	ON workspace_file_revisions (agent_id, path, created_at DESC, id DESC)$ddl$);

CREATE TABLE IF NOT EXISTS task_logs (
	id UUID NOT NULL, 
	task_id UUID NOT NULL, 
	content TEXT NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(task_id) REFERENCES tasks (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_task_logs_task_created_id ON task_logs (task_id, created_at, id)$ddl$);

CREATE TABLE IF NOT EXISTS trigger_executions (
	id UUID NOT NULL, 
	trigger_id UUID NOT NULL, 
	agent_id UUID NOT NULL, 
	source VARCHAR(32) NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	idempotency_key VARCHAR(255) NOT NULL, 
	payload JSONB NOT NULL, 
	payload_text TEXT NOT NULL, 
	lease_owner VARCHAR(128), 
	lease_expires_at TIMESTAMP WITH TIME ZONE, 
	scheduled_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	started_at TIMESTAMP WITH TIME ZONE, 
	finished_at TIMESTAMP WITH TIME ZONE, 
	last_error TEXT, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_trigger_execution_idempotency UNIQUE (trigger_id, idempotency_key), 
	FOREIGN KEY(trigger_id) REFERENCES agent_triggers (id) ON DELETE CASCADE, 
	FOREIGN KEY(agent_id) REFERENCES agents (id) ON DELETE CASCADE
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_trigger_executions_status_scheduled ON trigger_executions (status, scheduled_at)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_trigger_executions_claimable ON trigger_executions (scheduled_at, id) WHERE status IN ('pending', 'processing')$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_trigger_executions_agent_id ON trigger_executions (agent_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_trigger_executions_trigger_id ON trigger_executions (trigger_id)$ddl$);

-- Serves a trigger's execution history (`TriggerExecutionDAO.list_history_for_trigger`), read backwards: newest first.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_trigger_executions_trigger_created_id ON trigger_executions (trigger_id, created_at, id)$ddl$);

-- Serves the hourly limit on an agent's on_message executions (trigger_execution_dao.try_enqueue): its recent ones by
-- creation time.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_trigger_executions_on_message_recent ON trigger_executions (agent_id, created_at) WHERE source = 'on_message'$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_trigger_executions_finished_at ON trigger_executions (finished_at) WHERE status IN ('completed', 'failed')$ddl$);

-- A plan with zero recipients is still a snapshot, not permission to plan a different audience after a crash.
-- A scheduled OKR collection execution has its recipients planned once, even when there are none; a retry never plans
-- again. Each recipient is one delivery, named by kind and id, never by display name; both leave with the execution.
CREATE TABLE IF NOT EXISTS okr_collection_plans (
	execution_id UUID PRIMARY KEY REFERENCES trigger_executions (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS okr_collection_deliveries (
	id UUID NOT NULL,
	execution_id UUID NOT NULL,
	target_kind VARCHAR(16) NOT NULL,
	target_id UUID NOT NULL,
	position INTEGER NOT NULL,
	status VARCHAR(16) NOT NULL DEFAULT 'pending',
	attempts INTEGER NOT NULL DEFAULT 0,
	claim_token VARCHAR(128),
	detail TEXT,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_okr_collection_delivery_target UNIQUE (execution_id, target_kind, target_id),
	CONSTRAINT ck_okr_collection_delivery_kind CHECK (target_kind IN ('member', 'agent')),
	CONSTRAINT ck_okr_collection_delivery_status CHECK (
		status IN ('pending', 'sending', 'sent', 'ineligible', 'failed', 'uncertain')
	),
	CONSTRAINT ck_okr_collection_delivery_attempts CHECK (attempts >= 0),
	FOREIGN KEY(execution_id) REFERENCES okr_collection_plans (execution_id) ON DELETE CASCADE
);

-- A manual daily collection that carries an Idempotency-Key. Its identity is the company and the key the admin sent, so
-- a repeat of the request finds it and a new key (or none) is a new collection; its day and its audience are frozen
-- when it is created, even when nobody is on it, and a retry never changes either. Its owner is a lease of its own
-- that the engine hands back or lets lapse, never the lease of a trigger execution: nothing here refers to one, so a
-- scheduled firing can neither authorize a manual send nor be touched by it. Each recipient is one delivery, named by
-- kind and id, never by display name; a claim token marks a delivery that was ever tried, and everything leaves with
-- the company or the OKR agent.
CREATE TABLE IF NOT EXISTS okr_manual_collections (
	id UUID PRIMARY KEY,
	tenant_id UUID NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
	idempotency_key VARCHAR(200) NOT NULL,
	okr_agent_id UUID NOT NULL REFERENCES agents (id) ON DELETE CASCADE,
	report_date DATE NOT NULL,
	lease_token VARCHAR(128),
	lease_expires_at TIMESTAMP WITH TIME ZONE,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT uq_okr_manual_collection_key UNIQUE (tenant_id, idempotency_key),
	CONSTRAINT ck_okr_manual_collection_key CHECK (btrim(idempotency_key) <> ''),
	CONSTRAINT ck_okr_manual_collection_lease CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL))
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_okr_manual_collections_agent ON okr_manual_collections (okr_agent_id)$ddl$);

CREATE TABLE IF NOT EXISTS okr_manual_collection_deliveries (
	id UUID PRIMARY KEY,
	collection_id UUID NOT NULL REFERENCES okr_manual_collections (id) ON DELETE CASCADE,
	target_kind VARCHAR(16) NOT NULL,
	target_id UUID NOT NULL,
	position INTEGER NOT NULL,
	status VARCHAR(16) NOT NULL DEFAULT 'pending',
	attempts INTEGER NOT NULL DEFAULT 0,
	claim_token VARCHAR(128),
	detail TEXT,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT uq_okr_manual_delivery_target UNIQUE (collection_id, target_kind, target_id),
	CONSTRAINT uq_okr_manual_delivery_position UNIQUE (collection_id, position),
	CONSTRAINT ck_okr_manual_delivery_kind CHECK (target_kind IN ('member', 'agent')),
	CONSTRAINT ck_okr_manual_delivery_status CHECK (
		status IN ('pending', 'sending', 'sent', 'ineligible', 'failed', 'uncertain')
	),
	CONSTRAINT ck_okr_manual_delivery_attempts CHECK (attempts >= 0),
	CONSTRAINT ck_okr_manual_delivery_claim CHECK ((claim_token IS NULL) = (attempts = 0))
);

CREATE TABLE IF NOT EXISTS tavily_api_keys (
	id UUID NOT NULL,
	tenant_id UUID,
	label VARCHAR(200) NOT NULL,
	key_ciphertext TEXT NOT NULL,
	key_fingerprint VARCHAR(64) NOT NULL,
	position INTEGER NOT NULL,
	status VARCHAR(20) NOT NULL DEFAULT 'active',
	exhausted_until TIMESTAMP WITH TIME ZONE,
	last_error TEXT,
	last_used_at TIMESTAMP WITH TIME ZONE,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_tavily_api_keys_fingerprint UNIQUE (key_fingerprint)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_tavily_api_keys_position ON tavily_api_keys (position)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_tavily_api_keys_label ON tavily_api_keys (lower(label))$ddl$);

CREATE TABLE IF NOT EXISTS tavily_key_ring_state (
	id SMALLINT NOT NULL DEFAULT 1,
	current_key_id UUID,
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_tavily_key_ring_state_singleton CHECK (id = 1)
);

INSERT INTO tavily_key_ring_state (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS web_search_events (
	id UUID NOT NULL,
	occurred_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	agent_id UUID,
	tenant_id UUID,
	kind VARCHAR(20) NOT NULL,
	billed BOOLEAN NOT NULL DEFAULT true,
	method VARCHAR(10) NOT NULL,
	http_status INTEGER NOT NULL,
	status_class VARCHAR(20) NOT NULL,
	latency_ms INTEGER NOT NULL,
	key_id UUID,
	query_hash VARCHAR(64) NOT NULL,
	query_normalized VARCHAR(500) NOT NULL DEFAULT '',
	query_char_len INTEGER NOT NULL DEFAULT 0,
	depth VARCHAR(20),
	output_type VARCHAR(40),
	primary_domain VARCHAR(255),
	result_count INTEGER,
	error_class VARCHAR(40),
	request_bytes INTEGER,
	response_bytes INTEGER,
	export_state VARCHAR(20) NOT NULL DEFAULT 'skipped',
	export_claimed_at TIMESTAMP WITH TIME ZONE,
	exported_at TIMESTAMP WITH TIME ZONE,
	schema_version INTEGER NOT NULL DEFAULT 1,
	PRIMARY KEY (id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_web_search_events_occurred_tenant
	ON web_search_events (occurred_at DESC, tenant_id)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_web_search_events_tenant_occurred
	ON web_search_events (tenant_id, occurred_at DESC)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_web_search_events_hash_occurred
	ON web_search_events (query_hash, occurred_at DESC)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_web_search_events_export_pending
	ON web_search_events (export_state, occurred_at)
	WHERE export_state IN ('pending', 'exporting')$ddl$);

CREATE TABLE IF NOT EXISTS web_search_export_payloads (
	event_id UUID NOT NULL,
	raw_query TEXT NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (event_id)
);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_web_search_export_payloads_created_at
	ON web_search_export_payloads (created_at)$ddl$);

SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_users_id_tenant ON users (id, tenant_id)$ddl$);
CREATE TABLE IF NOT EXISTS local_departments (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name VARCHAR(100) NOT NULL CHECK (name = btrim(name) AND length(name) > 0),
    description TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (id, tenant_id)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_local_departments_tenant_name
    ON local_departments (tenant_id, lower(name))$ddl$);
CREATE TABLE IF NOT EXISTS local_department_memberships (
    user_id UUID NOT NULL,
    tenant_id UUID NOT NULL,
    department_id UUID NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, department_id),
    FOREIGN KEY (user_id, tenant_id) REFERENCES users(id, tenant_id) ON DELETE CASCADE,
    FOREIGN KEY (department_id, tenant_id) REFERENCES local_departments(id, tenant_id) ON DELETE CASCADE
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_local_department_memberships_department
    ON local_department_memberships (tenant_id, department_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_agent_permissions_department
    ON agent_permissions (agent_id, scope_id) WHERE scope_type = 'department'$ddl$);

CREATE TABLE IF NOT EXISTS agent_schedule_manual_runs (
    id UUID PRIMARY KEY,
    schedule_id UUID NOT NULL REFERENCES agent_schedules(id) ON DELETE CASCADE,
    agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    requester_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    instruction TEXT NOT NULL,
    idempotency_key VARCHAR(200),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    outcome TEXT CHECK (outcome IN ('success', 'failure', 'cancelled', 'unknown')),
    lease_token UUID,
    lease_expires_at TIMESTAMPTZ,
    start_count INTEGER NOT NULL DEFAULT 0,
    start_lease UUID,
    UNIQUE (requester_id, schedule_id, idempotency_key),
    CHECK (idempotency_key IS NULL OR length(btrim(idempotency_key)) > 0),
    CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((finished_at IS NULL) = (outcome IS NULL)),
    CHECK (finished_at IS NULL OR lease_token IS NULL),
    CONSTRAINT ck_agent_schedule_manual_runs_start_budget CHECK (
        start_count >= 0 AND (start_lease IS NULL OR start_count > 0) AND (started_at IS NULL) = (start_count = 0)
    )
);

-- Explicit legacy upgrade: a manual run started before starts were counted has used one. A rerun finds the column and
-- skips.
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'agent_schedule_manual_runs' AND column_name = 'start_count'
    ) THEN
        ALTER TABLE agent_schedule_manual_runs
            ADD COLUMN start_count INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN start_lease UUID;
        UPDATE agent_schedule_manual_runs SET start_count = 1 WHERE started_at IS NOT NULL;
        ALTER TABLE agent_schedule_manual_runs ADD CONSTRAINT ck_agent_schedule_manual_runs_start_budget CHECK (
            start_count >= 0 AND (start_lease IS NULL OR start_count > 0) AND (started_at IS NULL) = (start_count = 0)
        );
    END IF;
END $$;
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_schedule_manual_runs_pending
    ON agent_schedule_manual_runs (lease_expires_at, created_at, id) WHERE finished_at IS NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_schedule_manual_runs_schedule
    ON agent_schedule_manual_runs (schedule_id)$ddl$);
-- Serves ON DELETE CASCADE from agents.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_schedule_manual_runs_agent_id
    ON agent_schedule_manual_runs (agent_id)$ddl$);

CREATE TABLE IF NOT EXISTS agent_deletion_requests (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    requester_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    agent_id UUID NOT NULL,
    agent_name VARCHAR(100) NOT NULL,
    agent_creator_id UUID NOT NULL,
    reason TEXT NOT NULL CHECK (btrim(reason) <> '' AND char_length(reason) <= 1000),
    status VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','executed','cancelled')),
    cancel_reason VARCHAR(24)
        CHECK (cancel_reason IN ('withdrawn','owner_changed','tenant_changed','agent_gone')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at TIMESTAMPTZ,
    CHECK ((status = 'pending' AND resolved_at IS NULL AND cancel_reason IS NULL)
        OR (status = 'executed' AND resolved_at IS NOT NULL AND cancel_reason IS NULL)
        OR (status = 'cancelled' AND resolved_at IS NOT NULL AND cancel_reason IS NOT NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_agent_deletion_pending_agent
    ON agent_deletion_requests(agent_id) WHERE status = 'pending'$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_deletion_requests_tenant
    ON agent_deletion_requests(tenant_id, status, created_at DESC, id DESC)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_deletion_requests_requester
    ON agent_deletion_requests(requester_id, created_at DESC, id DESC)$ddl$);

CREATE TABLE IF NOT EXISTS agent_deletion_request_views (
    request_id UUID NOT NULL REFERENCES agent_deletion_requests(id) ON DELETE CASCADE,
    reviewer_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    viewed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (request_id, reviewer_id)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_deletion_request_views_reviewer
    ON agent_deletion_request_views(reviewer_id)$ddl$);

CREATE TABLE IF NOT EXISTS agent_deletion_request_approvals (
    request_id UUID NOT NULL REFERENCES agent_deletion_requests(id) ON DELETE CASCADE,
    reviewer_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    approved_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (request_id, reviewer_id)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_agent_deletion_request_approvals_reviewer
    ON agent_deletion_request_approvals(reviewer_id)$ddl$);

-- Cache invalidation replay: transaction-captured, coalesced intent (cache-only section).
CREATE TABLE IF NOT EXISTS cache_invalidations (
    cache_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('acl_bump', 'acl_drop', 'version', 'delete')),
    revision UUID NOT NULL,
    available_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    lease_token UUID,
    lease_expires_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_cache_invalidations_available
    ON cache_invalidations (available_at, cache_key)$ddl$);

-- Authentication email durable delivery (auth-email-only).
CREATE TABLE IF NOT EXISTS auth_email_jobs (
    id UUID PRIMARY KEY,
    identity_id UUID NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('verification','password_reset')),
    expires_at TIMESTAMPTZ NOT NULL,
    payload BYTEA,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claim_token UUID,
    lease_expires_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    settled_at TIMESTAMPTZ,
    CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((status='pending' AND payload IS NOT NULL AND settled_at IS NULL)
        OR (status<>'pending' AND payload IS NULL AND settled_at IS NOT NULL AND claim_token IS NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_auth_email_jobs_due
    ON auth_email_jobs(available_at,id) WHERE status='pending'$ddl$);

-- Winning, immutable media descriptors share the native event acceptance transaction.
CREATE TABLE IF NOT EXISTS channel_event_media (
    config_id UUID NOT NULL,
    provider TEXT NOT NULL,
    event_key TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0 AND ordinal < 10),
    gateway_message_id UUID NOT NULL,
    stored_file JSONB NOT NULL CHECK (jsonb_typeof(stored_file) = 'object'),
    PRIMARY KEY (config_id, provider, event_key, ordinal),
    FOREIGN KEY (config_id, provider, event_key)
        REFERENCES channel_event_receipts(config_id, provider, event_key) ON DELETE CASCADE
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_channel_event_media_message ON channel_event_media(gateway_message_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_channel_event_media_storage_key ON channel_event_media((stored_file->>'storage_key'))$ddl$);

-- Discord slash-command attachments, recorded before the deferral so a restart can finish intake without a webhook.
-- 'recorded' waits for Discord's acknowledgement and alone keeps the sealed interaction token; 'deferred' was
-- acknowledged and holds each confirmed file in `media`. A settled row keeps only identity, phase and reason, and
-- deleting the channel deletes its rows. Old receipts are never copied here.
CREATE TABLE IF NOT EXISTS discord_interaction_intakes (
    id UUID PRIMARY KEY,
    config_id UUID NOT NULL REFERENCES channel_configs(id) ON DELETE CASCADE,
    agent_id UUID NOT NULL,
    event_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    application_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    interaction_id TEXT NOT NULL CHECK (interaction_id ~ '^[0-9]{1,20}$'),
    phase TEXT NOT NULL DEFAULT 'recorded'
        CHECK (phase IN ('recorded', 'deferred', 'accepted', 'refused', 'expired', 'failed')),
    interaction_token TEXT,
    event JSONB CHECK (jsonb_typeof(event) = 'object'),
    media JSONB NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(media) = 'array'),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claim_token UUID,
    lease_expires_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ NOT NULL,
    reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    settled_at TIMESTAMPTZ,
    UNIQUE (config_id, event_key),
    CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((phase = 'recorded') = (interaction_token IS NOT NULL)),
    CHECK ((phase IN ('recorded', 'deferred') AND event IS NOT NULL AND settled_at IS NULL)
        OR (phase NOT IN ('recorded', 'deferred') AND event IS NULL AND media = '[]' AND claim_token IS NULL
            AND settled_at IS NOT NULL AND reason IS NOT NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_discord_interaction_intakes_due
    ON discord_interaction_intakes (available_at, id) WHERE phase IN ('recorded', 'deferred')$ddl$);

-- DingTalk media messages (picture, voice, video, file, rich text), recorded before the stream acknowledges them: DingTalk
-- does not send a bot message again, so a restart must be able to finish the download from this row alone. The row holds
-- the message's descriptors, its fingerprint and the identity of its source (the channel, the agent and the DingTalk app
-- key), never an app secret: a worker reads the channel's credentials when it claims the row. A secret rotated under the
-- same app key keeps the work; another app key, another agent or a channel off the stream settles it as
-- `channel_changed`. `media` holds each file's confirmed outcome in provider order. A settled row keeps only identity,
-- phase and reason, and deleting the channel deletes its rows. Old receipts are never copied here.
CREATE TABLE IF NOT EXISTS dingtalk_media_intakes (
    id UUID PRIMARY KEY,
    config_id UUID NOT NULL REFERENCES channel_configs(id) ON DELETE CASCADE,
    agent_id UUID NOT NULL,
    event_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    account_id TEXT NOT NULL CHECK (account_id <> ''),
    phase TEXT NOT NULL DEFAULT 'pending' CHECK (phase IN ('pending', 'accepted', 'expired', 'failed')),
    event JSONB CHECK (jsonb_typeof(event) = 'object'),
    media JSONB NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(media) = 'array'),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claim_token UUID,
    lease_expires_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ NOT NULL,
    reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    settled_at TIMESTAMPTZ,
    UNIQUE (config_id, event_key),
    CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((phase = 'pending' AND event IS NOT NULL AND settled_at IS NULL)
        OR (phase <> 'pending' AND event IS NULL AND media = '[]' AND claim_token IS NULL
            AND settled_at IS NOT NULL AND reason IS NOT NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_dingtalk_media_intakes_due
    ON dingtalk_media_intakes (available_at, id) WHERE phase = 'pending'$ddl$);
-- Private outbound media commands retain uncertainty across connector restarts.
CREATE TABLE IF NOT EXISTS zalo_personal_media_sends (
    command_id UUID PRIMARY KEY,
    config_id UUID NOT NULL,
    auth_epoch UUID NOT NULL,
    generation UUID NOT NULL,
    account_id TEXT NOT NULL CHECK (account_id ~ '^[0-9]{1,64}$'),
    peer_id TEXT NOT NULL CHECK (peer_id ~ '^[0-9]{1,64}$'),
    file JSONB NOT NULL CHECK (jsonb_typeof(file) = 'object'),
    message_id TEXT,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending','dispatch_started','accepted','rejected','uncertain','cancelled')),
    claim_token UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    dispatched_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_zalo_personal_media_sends_pending
    ON zalo_personal_media_sends(config_id,created_at,command_id) WHERE state='pending'$ddl$);
-- Serves the retention purge of finished sends; a pending or dispatch_started row has no finished_at and is outside it.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_zalo_personal_media_sends_finished_at
    ON zalo_personal_media_sends (finished_at) WHERE finished_at IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_zalo_personal_media_sends_message
    ON zalo_personal_media_sends(account_id,message_id) WHERE message_id IS NOT NULL$ddl$);
-- Serves `reaped`, the drain check `has_unsettled` and `pending_media`; only sends in flight are in it.
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_zalo_personal_media_sends_in_flight
    ON zalo_personal_media_sends (config_id, claim_token) WHERE state='dispatch_started'$ddl$);
-- Kanban boards of a company (tenants.boards_enabled turns the feature on); version moves on every write to a board or anything on it.
-- key names the board's tickets (ROAD-12); last_ticket_number is the highest number given out, so a deleted ticket's is not used again.
CREATE TABLE IF NOT EXISTS boards (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name VARCHAR(100) NOT NULL CHECK (name = btrim(name) AND length(name) > 0),
    key TEXT NOT NULL CHECK (key ~ '^[A-Z]{1,5}[0-9]*$'),
    last_ticket_number INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    created_by UUID REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_boards_id_tenant UNIQUE (id, tenant_id)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_boards_tenant_name
    ON boards (tenant_id, lower(name))$ddl$);
-- The people on a board, as board admins or plain members; an organization admin reaches every board without a row here.
CREATE TABLE IF NOT EXISTS board_members (
    board_id UUID NOT NULL,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('admin', 'member')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (board_id, user_id),
    FOREIGN KEY (board_id, tenant_id) REFERENCES boards(id, tenant_id) ON DELETE CASCADE
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_members_user
    ON board_members (user_id)$ddl$);
-- The columns of a board, left to right by position, a fractional key that sorts bytewise (COLLATE "C") between its neighbours.
CREATE TABLE IF NOT EXISTS board_columns (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    board_id UUID NOT NULL,
    name VARCHAR(100) NOT NULL CHECK (name = btrim(name) AND length(name) > 0),
    position TEXT COLLATE "C" NOT NULL CHECK (position ~ '^[0-9A-Za-z]+$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (board_id, tenant_id) REFERENCES boards(id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT uq_board_columns_id_board UNIQUE (id, board_id),
    CONSTRAINT uq_board_columns_board_position UNIQUE (board_id, position) DEFERRABLE INITIALLY IMMEDIATE
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_board_columns_board_name
    ON board_columns (board_id, lower(name))$ddl$);
-- The tickets of a board, ordered inside their column by position; the client picks the id, so a retried create is one row.
-- The column key has no delete action: a column that still holds tickets cannot be deleted, while deleting the board takes both.
CREATE TABLE IF NOT EXISTS board_tickets (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    board_id UUID NOT NULL,
    column_id UUID NOT NULL,
    number INTEGER NOT NULL CHECK (number > 0),
    type TEXT NOT NULL DEFAULT 'task' CHECK (type IN ('task', 'bug', 'story')),
    priority TEXT NOT NULL DEFAULT 'medium' CHECK (priority IN ('highest', 'high', 'medium', 'low', 'lowest')),
    title VARCHAR(200) NOT NULL CHECK (title = btrim(title) AND length(title) > 0),
    description TEXT NOT NULL DEFAULT '' CHECK (char_length(description) <= 10000),
    position TEXT COLLATE "C" NOT NULL CHECK (position ~ '^[0-9A-Za-z]+$'),
    version INTEGER NOT NULL DEFAULT 1,
    author_id UUID REFERENCES users(id) ON DELETE SET NULL,
    author_name VARCHAR(200) NOT NULL,
    assignee_id UUID REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (board_id, tenant_id) REFERENCES boards(id, tenant_id) ON DELETE CASCADE,
    FOREIGN KEY (column_id, board_id) REFERENCES board_columns(id, board_id),
    CONSTRAINT uq_board_tickets_column_position UNIQUE (column_id, position) DEFERRABLE INITIALLY IMMEDIATE
);
-- Explicit legacy upgrade: boards and tickets from before tickets had keys, types and priorities. One block adds the
-- columns, gives each board of a company the key app/services/board_keys.py makes from its name (the oldest board first)
-- and numbers the tickets of a board in the order they were written. Versions and updated_at stay as they were. A rerun
-- finds the column in the catalog and takes no lock.
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'boards'::regclass AND attname = 'key' AND attnum > 0 AND NOT attisdropped
    ) THEN
        ALTER TABLE boards
            ADD COLUMN key TEXT CHECK (key ~ '^[A-Z]{1,5}[0-9]*$'),
            ADD COLUMN last_ticket_number INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE board_tickets
            ADD COLUMN number INTEGER CHECK (number > 0),
            ADD COLUMN type TEXT NOT NULL DEFAULT 'task' CHECK (type IN ('task', 'bug', 'story')),
            ADD COLUMN priority TEXT NOT NULL DEFAULT 'medium'
                CHECK (priority IN ('highest', 'high', 'medium', 'low', 'lowest'));
        -- chr(273) and chr(272) are the Vietnamese d with a stroke, which NFKD leaves whole.
        WITH named AS (
            SELECT id, tenant_id, created_at, COALESCE(NULLIF(upper(left(regexp_replace(
                translate(normalize(name, NFKD), chr(273) || chr(272), 'dd') COLLATE "C", '[^A-Za-z]', '', 'g'
            ), 4)), ''), 'BOARD') AS prefix
            FROM boards
        ), ranked AS (
            SELECT id, prefix, row_number() OVER (PARTITION BY tenant_id, prefix ORDER BY created_at, id) AS place
            FROM named
        )
        UPDATE boards AS b SET key = r.prefix || CASE WHEN r.place > 1 THEN r.place::text ELSE '' END
        FROM ranked AS r WHERE r.id = b.id;
        WITH ranked AS (
            SELECT id, row_number() OVER (PARTITION BY board_id ORDER BY created_at, id) AS place FROM board_tickets
        )
        UPDATE board_tickets AS t SET number = r.place FROM ranked AS r WHERE r.id = t.id;
        UPDATE boards AS b SET last_ticket_number = n.total
        FROM (SELECT board_id, count(*) AS total FROM board_tickets GROUP BY board_id) AS n WHERE n.board_id = b.id;
        ALTER TABLE boards ALTER COLUMN key SET NOT NULL;
        ALTER TABLE board_tickets ALTER COLUMN number SET NOT NULL;
    END IF;
END $$;
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_boards_tenant_key
    ON boards (tenant_id, key)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_board_tickets_board_number
    ON board_tickets (board_id, number)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_tickets_column_page
    ON board_tickets (column_id, position, id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_tickets_tenant_board
    ON board_tickets (tenant_id, board_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_tickets_assignee
    ON board_tickets (assignee_id) WHERE assignee_id IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_tickets_author
    ON board_tickets (author_id) WHERE author_id IS NOT NULL$ddl$);
-- Comments on a ticket, written by a person or by an agent run; the author name is copied so it outlives the author.
CREATE TABLE IF NOT EXISTS board_comments (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    board_id UUID NOT NULL,
    ticket_id UUID NOT NULL REFERENCES board_tickets(id) ON DELETE CASCADE,
    author_kind TEXT NOT NULL CHECK (author_kind IN ('user', 'agent')),
    author_user_id UUID REFERENCES users(id) ON DELETE SET NULL,
    author_agent_id UUID REFERENCES agents(id) ON DELETE SET NULL,
    author_name VARCHAR(200) NOT NULL,
    body TEXT NOT NULL CHECK (char_length(body) BETWEEN 1 AND 4000),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    edited_at TIMESTAMPTZ,
    FOREIGN KEY (board_id, tenant_id) REFERENCES boards(id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT ck_board_comments_author CHECK ((author_kind = 'user' AND author_agent_id IS NULL)
        OR (author_kind = 'agent' AND author_user_id IS NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_comments_ticket
    ON board_comments (ticket_id, created_at, id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_comments_tenant_board
    ON board_comments (tenant_id, board_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_comments_author_user
    ON board_comments (author_user_id) WHERE author_user_id IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_comments_author_agent
    ON board_comments (author_agent_id) WHERE author_agent_id IS NOT NULL$ddl$);
-- One row per @ mention in a ticket description or a comment: the structured reference, the notification dedupe key and the
-- grant an agent run works under. source_id is the comment, or the ticket for a mention in its description (generated: insert
-- ticket_id and comment_id, never source_id).
CREATE TABLE IF NOT EXISTS board_mentions (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    board_id UUID NOT NULL,
    ticket_id UUID NOT NULL REFERENCES board_tickets(id) ON DELETE CASCADE,
    comment_id UUID REFERENCES board_comments(id) ON DELETE CASCADE,
    source_id UUID GENERATED ALWAYS AS (COALESCE(comment_id, ticket_id)) STORED,
    target_kind TEXT NOT NULL CHECK (target_kind IN ('user', 'agent')),
    target_id UUID NOT NULL,
    created_by UUID REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (board_id, tenant_id) REFERENCES boards(id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT uq_board_mentions_source_target UNIQUE (source_id, target_kind, target_id)
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_mentions_ticket
    ON board_mentions (ticket_id, target_kind, target_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_mentions_comment
    ON board_mentions (comment_id) WHERE comment_id IS NOT NULL$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_mentions_tenant_board
    ON board_mentions (tenant_id, board_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_mentions_creator
    ON board_mentions (created_by) WHERE created_by IS NOT NULL$ddl$);
-- Outbox of the agent runs an @ mention starts: claimed with a lease by the worker, one active row per mention source and agent.
CREATE TABLE IF NOT EXISTS board_agent_dispatches (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    board_id UUID NOT NULL,
    ticket_id UUID NOT NULL REFERENCES board_tickets(id) ON DELETE CASCADE,
    source_id UUID NOT NULL,
    agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    created_by UUID REFERENCES users(id) ON DELETE SET NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'running', 'done', 'skipped', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claim_token UUID,
    lease_expires_at TIMESTAMPTZ,
    effects JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(effects) = 'object'),
    detail TEXT NOT NULL DEFAULT '' CHECK (char_length(detail) <= 500),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    FOREIGN KEY (board_id, tenant_id) REFERENCES boards(id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT ck_board_agent_dispatches_lease CHECK ((claim_token IS NULL) = (lease_expires_at IS NULL)),
    CONSTRAINT ck_board_agent_dispatches_claim CHECK ((state = 'running') = (claim_token IS NOT NULL)),
    CONSTRAINT ck_board_agent_dispatches_finished CHECK ((state IN ('pending', 'running')) = (finished_at IS NULL))
);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS ux_board_agent_dispatches_active
    ON board_agent_dispatches (source_id, agent_id) WHERE state IN ('pending', 'running')$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_agent_dispatches_due
    ON board_agent_dispatches ((COALESCE(lease_expires_at, available_at))) WHERE state IN ('pending', 'running')$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_agent_dispatches_agent
    ON board_agent_dispatches (agent_id, created_at)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_agent_dispatches_ticket
    ON board_agent_dispatches (ticket_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_agent_dispatches_tenant_board
    ON board_agent_dispatches (tenant_id, board_id)$ddl$);
SELECT pg_temp.baseline_ensure_index($ddl$CREATE INDEX IF NOT EXISTS ix_board_agent_dispatches_creator
    ON board_agent_dispatches (created_by) WHERE created_by IS NOT NULL$ddl$);

-- An absent/invalid due or correction receipt yields NULL, never a deadline inferred from the decision.
-- A SQL function keeps the legacy admissions upgrade independent of rule/view column dependencies.
CREATE OR REPLACE FUNCTION organization_billing_clocks()
RETURNS TABLE(tenant_id uuid, invoice_id uuid, base_deadline timestamptz, deadline timestamptz, held boolean)
LANGUAGE sql STABLE AS $clock$
SELECT c.tenant_id,c.invoice_id,c.base_deadline,
    CASE WHEN c.base_deadline IS NOT NULL THEN
        CASE WHEN f.action='reject' THEN
            CASE WHEN cn.id IS NOT NULL THEN greatest(c.base_deadline,cn.created_at + interval '168 hours') END
        ELSE c.base_deadline END
    END AS deadline,
    coalesce(f.action IS NULL AND f.submitted_at < c.base_deadline,false) AS held
FROM (
    SELECT e.tenant_id,i.id AS invoice_id,
        CASE WHEN n.id IS NOT NULL THEN greatest(e.paid_through,i.available_at,n.created_at) + interval '168 hours' END AS base_deadline
    FROM organization_billing_enrollments e
    JOIN tenants t ON t.id=e.tenant_id AND t.is_active AND NOT t.is_system AND NOT t.is_default_end_user_org
    JOIN organization_admission_requests ar ON ar.id=e.admission_id AND ar.provisioned_tenant_id=e.tenant_id
        AND ar.accepted_renewal_terms_version=e.terms_version AND ar.status='approved' AND ar.billing=e.billing
    JOIN organization_billing_invoices i ON i.tenant_id=e.tenant_id AND i.term_sequence=e.paid_sequence+1
        AND i.period_start=e.paid_through AND i.billing=e.billing AND i.paid_at IS NULL
    LEFT JOIN (notifications n JOIN users u ON u.id=n.user_id AND u.role='org_admin' AND u.is_active
               JOIN identities a ON a.id=u.identity_id AND a.is_active)
      ON n.id=i.due_notice_id AND n.ref_id=i.id AND u.tenant_id=e.tenant_id AND n.archived_at IS NULL
         AND n.type IN ('system','organization_renewal_due')
) c
LEFT JOIN organization_billing_attempts f ON f.invoice_id=c.invoice_id AND f.number=1
LEFT JOIN (notifications cn JOIN users cu ON cu.id=cn.user_id AND cu.role='org_admin' AND cu.is_active
           JOIN identities ca ON ca.id=cu.identity_id AND ca.is_active)
    ON cn.id=f.decision_notice_id AND cn.ref_id=c.invoice_id AND cu.tenant_id=c.tenant_id
       AND cn.archived_at IS NULL AND cn.type='organization_renewal_rejected';
$clock$;

-- Rename existing enum values in place: the configured Bot account index follows the value's OID.
-- A database predating Bot must add its label in a committed transaction before enabling it.
DO $$
DECLARE
    personal_legacy BOOLEAN := pg_input_is_valid('zalo', 'channel_type_enum');
    bot_legacy BOOLEAN := pg_input_is_valid('zalo-bot', 'channel_type_enum');
BEGIN
    IF personal_legacy THEN
        ALTER TYPE channel_type_enum RENAME VALUE 'zalo' TO 'zalo_personal';
    ELSIF NOT pg_input_is_valid('zalo_personal', 'channel_type_enum') THEN
        ALTER TYPE channel_type_enum ADD VALUE 'zalo_personal';
    END IF;
    IF bot_legacy THEN
        ALTER TYPE channel_type_enum RENAME VALUE 'zalo-bot' TO 'zalo_bot';
    END IF;
    IF pg_input_is_valid('zalo_bot', 'channel_type_enum') THEN
        PERFORM pg_temp.baseline_ensure_index($ddl$CREATE UNIQUE INDEX IF NOT EXISTS uq_channel_configs_zalo_bot_account
            ON channel_configs (app_id) WHERE channel_type = 'zalo_bot' AND is_configured$ddl$);
    END IF;
    IF personal_legacy OR bot_legacy THEN
        -- Only web sessions may have OpenClaw reply bindings. Don't silently revoke an unexpected binding.
        IF EXISTS (SELECT 1 FROM chat_sessions s JOIN openclaw_reply_bindings b ON b.session_id = s.id
                   WHERE s.source_channel IN ('zalo', 'zalo-bot')) THEN
            RAISE EXCEPTION 'A Zalo session has an unexpected OpenClaw reply binding' USING ERRCODE = '23514';
        END IF;
        UPDATE chat_sessions
        SET source_channel = CASE source_channel WHEN 'zalo' THEN 'zalo_personal' ELSE 'zalo_bot' END
        WHERE source_channel IN ('zalo', 'zalo-bot');
    END IF;
END $$;

-- Retired indexes: other indexes of their tables serve the same lookups. DROP INDEX locks the whole table until this
-- run commits, so these calls stay the last statements of the file.
SELECT pg_temp.baseline_drop_index('ix_chat_messages_conversation_id');
SELECT pg_temp.baseline_drop_index('ix_chat_messages_agent_id');
SELECT pg_temp.baseline_drop_index('ix_chat_sessions_agent_id');
SELECT pg_temp.baseline_drop_index('ix_chat_sessions_is_primary');
SELECT pg_temp.baseline_drop_index('ix_whatsapp_personal_agent');

COMMIT;
