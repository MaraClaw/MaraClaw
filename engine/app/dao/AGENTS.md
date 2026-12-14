# app/dao

Pure-psycopg repositories returning `app.records` dataclasses.

## Rules

- `async with self.session() as db` → `DbConnection` (joins `connection_ctx`).
- Use `get_many(ids)` / `ANY(%(ids)s)` instead of looping `get()`.
- Parameterized SQL only (`%(name)s`). No SQLAlchemy.
- `BaseDAO.create` fills missing columns from the record dataclass **only if** `record_factory` is `Record.from_row` (not a lambda). `None` defaults are skipped so Postgres `DEFAULT now()` can apply.
- Lambdas today: `UserDAO`, `SkillDAO` - do not copy that pattern. `skills.is_builtin` / `is_default` have no SQL default.
- Largest DAOs: `agent_dao.py`, `chat_dao.py`. Keep new queries in the owning DAO.
- Advisory locks are transaction-scoped, `pg_advisory_xact_lock(hashtextextended(%(key)s, 0))`, with a namespaced string key and no key shared between purposes. `personal_bridge_fleet.admit` is the personal-bridge claim ceiling (`LOCK_KEYS`: `personal_bridge_fleet:whatsapp` / `:zalo`); `app/services/channels/AGENTS.md` owns its contract.
- New-work admission facts: `agent_work_facts_dao.load` is the one plain SELECT (no lock clause, never the request memo, never carried to another checkpoint) behind every work checkpoint: the agent, its owner with identity, its tenant, and the transfer, running-upgrade and required-notice predicates. Those predicates are single fragments shared with their own readers (`company_transfer_cleanup_dao.transfer_pending_sql`, behind `is_pending` and `AgentDAO.get_with_pending_transfer`; `openclaw_update_dao.ACTIVE_RUN_SQL` and `REQUIRED_NOTICE_SQL`, behind `gate_state`): add a new gate fact there, not as another read. Fresh billing stays its own statement after the tenant lock (`agent_billing_gate.work_allowed`).
- Transfer cleanup queue (`company_transfer_cleanup_dao`): `due(connector=...)` is the only page read: pending rows whose `next_attempt_at` has passed on the database clock, oldest due first, with the role filter in SQL (a free row only for the connector owner), served by the partial `ix_company_transfer_cleanup_due`. `claimable`, `complete`, `retry` and `defer` are fenced on `agent_id`, the exact `transfer_request_id` and `state='pending'`, so a stale attempt cannot settle the intent that replaced its row (`apply_disposition`'s upsert resets `attempts` and `next_attempt_at`). `retry` spends an attempt and waits `min(5 s * 2^(attempts-1), 15 min)`; `defer` waits 30 s and spends none; both only move `next_attempt_at` later (`GREATEST`). The `state` column stays `pending` / `completed`: other DAOs read `state='pending'`.
- OCR job checkpoints (`document_ocr_job_dao`, table `document_ocr_checkpoints`, a 1:1 cascade child of the job): `save_checkpoint` and `load_checkpoint` run under `_FENCE`, the claim token alone, so a stale token reads and writes nothing and an expired but unreclaimed one still does. Every statement that ends a job deletes its checkpoint in the same statement through a data-modifying CTE (`_settle`, `retry` only when it fails the job); `claim()` exhaustion fails the jobs in one statement and deletes their checkpoints by id in the next statement of the same transaction, because the parts of one CTE share a snapshot and would miss a checkpoint an expired holder saved meanwhile: a new terminal path must do one or the other. Never look a checkpoint up by digest.
- Tenant tier: `tenants.tier` is `NOT NULL` with no default, so every `tenant_dao.create` passes it. `tenant_dao.tiers_for(ids)` reads it for many organizations in one query inside the caller's transaction (never the tenant cache); `organization_plans.tier_for_tenant` is its single-id form.
- Clawbook @mentions: `agent_dao.find_by_mention_names` and `user_dao.find_active_by_mention_names` take the distinct lowercased tokens and run one query each, whatever the roster size. `mention_patterns.like_patterns` builds `ILIKE ANY` patterns that return a superset under C, libc, builtin and ICU collations, including the Turkish and Lithuanian tailorings that change a lowered name's length, and Python's `name.lower() in tokens` stays the exact rule; never decide a match with SQL `lower()`. Same-named records resolve to the oldest, then the lowest id. Mention paths never call `list_for_tenant`, `list_active_for_tenant` or `get_all`.
- OKR relationship writes are one set statement each: `agent_relationship_dao.insert_eligible_members` (rebuild; keeps unlinked active members), `insert_missing_linked_members` (backfill; linked members with no row for the agent yet, returns the count) and `agent_agent_relationship_dao.insert_company_agents`. Eligibility is read inside the statement, so the caller takes the tenant and agent locks first. Neither relationship table has a unique `(agent_id, member_id)`: use `INSERT ... SELECT` (with `NOT EXISTS` under those locks), never `ON CONFLICT`, and do not deduplicate legacy rows.
- Catalog seed reconciliation: `agent_template_dao.reconcile_builtins`, `skill_dao.reconcile_builtin_packages` (one joined skills + files read) and `tool_dao.lock_builtin_seed` take their seed lock (`maraclaw:seed:agent-templates` / `:builtin-skills` / `:builtin-tools`) and a `FOR NO KEY UPDATE` re-read only after a lock-free read found a difference. `agent_tool_dao.assign_to_every_agent` grants tools to every agent in one `INSERT ... SELECT ... WHERE NOT EXISTS` (any existing assignment, a disabled one included, is kept); `agent_tools` has no unique `(agent_id, tool_id)`, so never `ON CONFLICT`.
- Tenant name search: `tenant_dao.search_by_name` uses generated `name_tsv` + prefix `to_tsquery('simple', 'mara:*')`. Tokens must stay `[a-z0-9]` (see `tenant_name_tsquery`).
- `openclaw_turn_input_dao.load` is the one read of a native turn's origin and media (a table-less projection: session, Personal and IM existence, Zalo reply, ordinal-ordered refs). It parses `conversation_id` in Python, never a SQL `::uuid` cast, and each fact keeps its scope (the IM origin is not agent-scoped); the session alone never decides streaming. Do not add per-fact readers beside it.
- Managed MCP catalogs: `tool_dao.ManagedMCPCatalog` names the rows one engine-managed server inventory owns, matched exactly by the `_MANAGED_MCP_ROW` fragment (global, admin, server name and URL, name = prefix + `mcp_tool_name`); `delete_orphan_mcp_tools(assigned_ids, kept)` spares only those rows, and the fragment is NULL-safe through `IS NOT TRUE`, so look-alikes are still collected. Policy (which catalog, and whether a key is current) stays in the caller (`tool_seeder`).
- Partial JSONB state (e.g. trigger `_last_value` / `_poll_seq`) uses a conditional `config || jsonb_build_object(...)` UPDATE with a `WHERE` on the expected value, not `BaseDAO.update` (whole-row replace loses concurrent writes).
- Keyset paging over nullable sort keys needs an explicit NULL branch in the cursor predicate (`chat_dao.list_page`); never OFFSET.
- Activity and audit timestamps are `NOT NULL`, so their keyset bounds use a straight `(created_at, id)` comparison. Keep the single-column cutoff indexes for retention.
- `invitation_code_dao` seeks `(tenant_id, created_at, id)` (`ix_invitation_codes_tenant_created`): `list_page_for_tenant` (newest first) and `list_export_batch` (oldest first, up to the position `newest_position_for_tenant` returned when the export began) read `limit + 1` rows and return an `InvitationPage` whose `next_position` is the last kept row's `(created_at, id)` or None, with no count. The search is `code ILIKE '%…%'`, which no B-tree index serves; do not claim the seek index covers it. The numbered `list_for_tenant` / `count_for_tenant` still page by OFFSET for the existing route.
- OCR job lookups (`document_ocr_job_dao`): `latest_state(storage_key)` is the newest job of a key whatever its bytes (`ix_document_ocr_jobs_latest`), a status for display; `latest_for_input(DocumentOcrInput)` is the newest job in any state for the same key, `content_sha256`, scope and owner id (`ix_document_ocr_jobs_input`), the only one a read may take as proof that these bytes are already covered.
- `tavily_api_key.py` holds `TavilyApiKeyRecord`, the key-ring row type, beside its DAO instead of in `app/records/`.
- New table: baseline SQL → record → DAO singleton → `dao/__init__.py`. If the table FKs to tenants/agents/users **without** `ON DELETE CASCADE`, add a static delete in `tenant_dao.delete_cascade` **before** the parent row.

## Row typing (strict)

- Rows are `Mapping[str, object]` (what `BaseDAO` hands `record_factory`); never `dict[str, Any]` or psycopg `class_row`. `from_row` narrows each cell with an `app.core.json_types` helper (`str_from_row`, `int_from_row`, `uuid_from_row`, `datetime_from_row`, ...).
- JSONB object columns are `JsonObject` fields filled by `json_object_from(...)` (deep check; a non-object becomes `{}`). Import `JsonObject`/`JsonValue` at runtime: `default_factory=dict[str, JsonValue]` evaluates it.
- `mapping_from_row` / `is_str_dict` / `is_any_list` / `object_list_from_row` narrow an untyped `object` to `dict[str, object]` / `list[object]`. On a value already typed `JsonValue` use `isinstance(x, list)` or `is_json_object(x)`: ty treats `list[JsonValue]` and `list[object]` as disjoint.
- `dict` is invariant: build records from variables annotated `JsonObject`, not `dict[str, str]` / `dict[str, object]`. `JsonObject.get()` is `JsonValue | None`: test it with `(v := ...) is not None and v` or narrow with `json_as_str` and friends.

```python
# before
config: dict[str, Any] = field(default_factory=dict[str, Any])
config = mapping_from_row(row.get("config") or {})
# after
config: JsonObject = field(default_factory=dict[str, JsonValue])
config = json_object_from(row.get("config") or {})
```

## Covered

Most product tables (agents, chat, tools, skills, triggers, clawbook, workspace, gogcli, `admin_audit_logs`, `web_search_events`, …). `dao/__init__.py` is the export list. Agent-scoped events stay in `audit_logs`; admin who/what/when/changes go in `admin_audit_logs`. `web_search_events` has **no FK** to tenants/agents — do not add it to `delete_cascade`.

`org_department_dao` owns the persisted tables `local_departments` and `local_department_memberships` (PK `user_id, department_id`, multiple memberships). Replacement deletes and inserts the normalized set in one transaction; assignment listings retain one row per membership. Provider organization sync and its department storage are retired. `has_agent_access` matches only `agents.access_mode = custom` and `agent_permissions.access_level = use`.

No dedicated DAO: `okr_alignments`, `tenant_settings`, `agent_user_onboardings`, `daily_token_usage`.

Cascade gaps vs baseline (will 23503 on real data): `skill_files` before `skills`; `agent_templates.created_by`; `enterprise_info.updated_by`.

## Identity joins

- Auth-critical fields on `identities` include `is_platform_admin`, `email_verified`, and `must_change_password`.
- Any `LEFT JOIN identities` that builds `IdentityRecord` must select **all** identity columns used by `IdentityRecord.from_row` (see `_IDENTITY_COLUMNS` in `identity_dao.py` and `user_dao.py`). Dropping `must_change_password` from the join fails the force-change gate open.
- `UserDAO.get_with_identity` may serve a Redis session snapshot (no `password_hash`, no quota counters). Updates / tenant deactivate / `delete_cascade` must bump session/tenant versions. Password verify uses SQL via `load_identity_for_password`. Redis errors fall back to this join.
- `users.membership_generation` is deliberately not in `_USER_COLUMNS` or `UserRecord` (a snapshot would decode a missing field as 0): read it with `UserDAO.get_membership_generation` (SQL), or together with the identity's `auth_generation` in one statement with `UserDAO.get_generations(user_id, identity_id)`, which is what every bearer check uses. Every active-to-inactive writer advances it in its own UPDATE: `deactivate_for_tenant` and `deactivate_unless_last_active` add `+ 1` next to `is_active = FALSE` (both already filter `is_active IS TRUE`), and `UserDAO.update` gets a guarded `CASE WHEN is_active AND NOT %(is_active)s` expression through `BaseDAO.update_side_effects`, so one statement both writes and advances, and activation or a repeated deactivation never advances. Do not bump it in a second statement and do not touch `identities.auth_generation` here. Chat authorization reads the principal, its identity and both counters in one statement with `UserDAO.get_fresh_principal` (a `FreshPrincipal`: the counters stay beside the `UserRecord`, and the read never fills the session snapshot), and `AgentDAO.get_with_pending_transfer` reads an agent and whether its transfer cleanup is pending in one statement that also answers for a missing agent; both are fresh-only: neither reads a cache or the request memo.

## Avoid

- Do not delete `identities` in tenant cascade (global login rows).
- Do not f-string user input into SQL.
