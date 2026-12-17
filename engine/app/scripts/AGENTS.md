# app/scripts

One-off modules. Run from `engine/`: `uv run python -m app.scripts.bootstrap_db`.

## Invocation

- Work behind `main()` / `if __name__ == "__main__"`. Import must not start I/O.
- Use `app.db` (`init_pool` / `connection_ctx`), not a private engine.

## Schema

- `bootstrap_db.py` applies `scripts/schema_baseline.sql` to fresh databases and the supported legacy shapes below. It backfills legacy trigger due times in the same transaction when the baseline adds that column.
- Re-runs rely on idempotent `IF NOT EXISTS` SQL and guarded `DO` blocks. A missing baseline is fatal; the pool is closed in `finally`.
- One run is one transaction (`_apply_once`): `statement_timeout` is lifted, then `pg_advisory_xact_lock` is taken **first** (replicas queue here with no bound), then the transaction-local `lock_timeout` (`set_config(..., true)`, 5 s) bounds every wait on the schema itself. Do not use plain `SET`, a session-level advisory lock, or set the bound before the lock is held: a queued replica would fail while its peer is still building the schema.
- `55P03` (lock timeout) and `40P01` (deadlock) roll the whole transaction back and retry it, up to 5 attempts with a growing pause, then the error propagates and the process exits non-zero. Every other SQL error (unique violation on dirty data, syntax, privileges, `57014`) is fatal on the first attempt. `tests/test_bootstrap_runner.py` pins the order and the classification; `tests/test_bootstrap_postgres.py` proves a foreign lock fails within the bound with nothing applied.
- This **is** the schema runner. There is no Alembic.
- All current definitions, including force-change and org departments, live only in the baseline.
- Dirty databases are unsupported; duplicate identity memberships must fail unique-index creation, not skip it.

## Supported Legacy Upgrades

- The first upgrade is the guarded `DO` block after `CREATE TABLE tasks` that adds `claim_token`, `lease_expires_at` and `tasks_check` to pre-lease tables (rows kept, unleased; rerun skips).

- The second is the guarded `DO` block after `CREATE TABLE organization_admission_requests`: when `organization_name` is missing it adds that column plus `provisioned_at`, `provisioned_tenant_id`, `provisioned_admin_user_id` and the named checks `ck_organization_admission_name` / `ck_organization_admission_provisioned` in one `ALTER` (rows kept with a NULL name and never provisioned; rerun skips; `tests/test_bootstrap_postgres.py` proves it matches the fresh definition).

- The third is the guarded `DO` block after `CREATE TABLE approval_requests`: when `execution_args` is missing it adds that nullable `JSONB` column (the private full tool-argument object replayed after approval; rows kept with NULL, which keeps the old `details`-based replay; rerun skips; the same test module proves it matches the fresh definition).

- The approval-outcome upgrade is the guarded `DO` block right after the third: when `execution_outcome` is missing it adds that nullable `VARCHAR(16)` column with the named checks `ck_approval_requests_execution_outcome` (four values) and `ck_approval_requests_execution_decided` (only an approval has one) in one `ALTER` (rows kept with NULL, which the engine reads as `unknown` for an approval and as nothing otherwise; the fresh table places it before `execution_args`, so only the check-by-name and column definitions match; rerun skips; `tests/test_bootstrap_postgres.py` proves the upgrade and that a second bootstrap keeps every outcome).
- The fourth is the guarded `DO` block after `CREATE TABLE gateway_messages`: when `reply_binding_id` is missing it adds that nullable `UUID` column referencing `openclaw_reply_bindings(id) ON DELETE SET NULL` (rows kept unbound, never inferred; rerun skips; the same test module proves the column and foreign key match the fresh definition and that the gateway DAO works again).

- The gateway retry-state upgrade is the guarded `DO` block right after the fourth: when `dispatch_attempts` is missing it adds that `INTEGER NOT NULL DEFAULT 0` column, the nullable `next_attempt_at` and the named checks `ck_gateway_messages_dispatch_attempts` and `ck_gateway_messages_retry_wait` in one `ALTER` (rows kept with no attempts and no wait; a rerun skips and keeps outstanding waits; `tests/test_bootstrap_postgres.py` proves the definition matches the fresh one and the checks hold).

- The fifth is the guarded `DO` block after `CREATE TABLE chat_history_changes`: when `recorded_at` is missing it adds that `TIMESTAMPTZ NOT NULL DEFAULT now()` column (stable default, so no table rewrite; legacy rows read the upgrade time and become purgeable `CHAT_HISTORY_RETENTION_DAYS` later; rerun skips; `tests/test_bootstrap_postgres.py` proves the definition matches the fresh one and the table filenode is unchanged), followed by `ix_chat_history_changes_recorded_at` (operator pre-build for large installs: `../../docs/chat-history.md`).

- The sixth is the guarded `DO` block after `CREATE TABLE users`: when `membership_generation` is missing it adds that `INTEGER NOT NULL DEFAULT 0` column (the revocation counter behind the `mgen` token claim; active rows stay at 0 and rows that are already inactive are set to 1 in that same block, so no pre-upgrade token revives them on reactivation; only the run that creates the column marks rows, so a rerun never resets a generation; `tests/test_bootstrap_postgres.py` proves rows and `updated_at` are kept, the definition matches the fresh one and a rerun is a no-op).

- The seventh upgrade ensures `telegram` and `zalo_personal` are available on older `channel_type_enum` types. Bootstrap renames the previous `zalo` and `zalo-bot` labels in place, replaces only recognized sender-link checks, and updates matching provider names on links and sessions. Scope fields used to authenticate encrypted credentials and link codes or deduplicate receipts keep their original namespaces. `tests/test_zalo_rename_postgres.py` exercises preserved rows and lock rollback. A database that never had Bot support needs a separately committed enum label before starting the upgraded engine with Bot enabled; see [Bot setup](../../docs/zalo-bot.md#configure-an-agent).

- The eighth upgrade replaces only the catalog-proven legacy v1 `gateway_report_deliveries.im_plan` check with the named `ck_gateway_report_deliveries_im_plan` check accepting versions 1 and 2. It matches the complete PostgreSQL constraint definition, regardless of its name, preserving every other clause, unrelated checks, rows and table/column types; a conflicting new constraint name fails the bootstrap transaction. Fresh schemas use the same named check, and reruns skip the upgrade. `tests/test_bootstrap_postgres.py` proves fresh file plans, populated legacy upgrade, v1/text and v2/file writes, invalid rejection, custom-check preservation and rerun identity.

- The workspace usage upgrade keeps measurements, makes `measured_at` nullable, and adds nullable `walk_failed_at` and `remeasure_requested_at`. Stored measurements do not enter the priority queue until a new measurement request or failed walk is recorded.
- The trigger upgrade adds nullable `agent_triggers.next_due_at` and its due index, then computes exact due times for enabled rows in batches using `AgentTriggerDAO.reschedule`, all in the same transaction. Raw SQL refuses this legacy shape and points to the Python runner. Reruns do not backfill; overdue triggers can become eligible on the next worker tick.
- The gateway delivery upgrade adds `failure_detail` and its checks, uses the upgrade time as `created_at` for old rows so pending jobs get a full retry window, and replaces only the catalog-matched historic terminal-reason checks (the original nine reasons, and the twelve before `dispatch_unconfirmed`) to accept the current failure reasons.
- The workspace file revision upgrade adds `content_omitted` with a constant false default. Existing revision content is kept.
- The primary workspace ID upgrade adds `agents.primary_workspace_id` with a per-row abbreviated UUID default and a unique index. Existing agent data is kept; reruns do not reassign IDs or lock `agents` against writers. The first upgrade rewrites `agents`; schedule it in a maintenance window for large installations.

- The workspace mirror upgrade replaces only a check on `agent_workspace_mirror_entries.skip_reason` that does not accept `refused`, found in the catalog by its predicate (a rerun matches nothing and locks nothing), with the named `agent_workspace_mirror_entries_skip_reason_check` accepting `too_large` and `refused`. Rows are kept. `tests/test_bootstrap_postgres.py` proves the populated legacy upgrade, the fresh definition, the accepted and rejected reasons and the rerun.
- The OCR publication upgrade is the guarded `DO` block after `CREATE TABLE document_ocr_jobs`: when `publication` is missing it adds `publication`, `output_key`, `output_sha256` and `output_size_bytes` with their checks and the named `ck_document_ocr_jobs_publication` in one `ALTER` (rows kept; a `done` job keeps no publication, is never backfilled from a sidecar name and is queued again by the next read; a rerun skips and locks nothing). `tests/test_document_ocr_postgres.py` proves the populated legacy shape, the fresh definition, the unchanged filenode and the rerun.
- The transfer cleanup upgrade adds `company_transfer_runtime_cleanup.next_attempt_at` with `TIMESTAMPTZ NOT NULL DEFAULT now()` before building the due index. Pending rows become due immediately, completed rows stay completed, and reruns preserve scheduled retries (`tests/test_company_transfer_cleanup_upgrade_postgres.py`).
- The channel config upgrade adds `channel_configs.login_generation` with `TEXT NOT NULL DEFAULT ''`. Existing WeChat logins keep their credentials and use the empty generation until the next QR confirmation. Reruns preserve the new generation (`tests/test_wechat_poll_postgres.py`).
- The deletion history upgrade is the guarded `DO` block after `CREATE TABLE agent_deletion_history`: when `agent_deletion_cleanup` still has the `task_history` text column it adds `history_pieces` and `history_bytes`, cuts the text of every job that is not `completed` into `agent_deletion_history` pieces of at most 65,536 UTF-8 bytes numbered from 1, sets the totals, adds the named `ck_agent_deletion_cleanup_history` and drops the column, all in the bootstrap transaction. An outstanding job keeps its history byte for byte; a completed job keeps none (its archive holds it); a rerun finds no column and leaves the pieces of every job created since alone. Stop older engine processes that can delete agents before bootstrapping: their enqueue names the dropped column, fails and rolls the deletion back. Let outstanding cleanups finish first where possible: a `.pending` directory an older release left in `_archived/` has no claim and is refused until an operator writes its claim by hand (`../../docs/guest-containers.md`, Durable Deletion Cleanup). `tests/test_agent_deletion_history_schema_postgres.py` proves the populated legacy shape (a text over two pieces, a completed job), the fresh definition's refusals (a repeated, orphan, zero, empty or oversized piece, totals that disagree) and that a baseline rerun keeps jobs and pieces.

- The approval upgrade adds nullable `execution_outcome` with checks restricting evidence to approved requests. Older approvals read as unknown, not successful. It does not dispatch tools or alter private arguments.
- The message watch upgrade adds observation columns to `agent_triggers` without fabricating observations for existing rows. The first successful scan establishes the baseline. Rerunning bootstrap preserves queued executions, observations and manual OKR delivery plans.

For large histories, prebuild `ix_approval_requests_agent_page`, `ix_approval_requests_agent_pending_page`, `ix_approval_requests_page` and `ix_trigger_executions_on_message_recent` using the baseline definitions with `CREATE INDEX CONCURRENTLY` outside the bootstrap transaction, or allow time for index creation in the maintenance window.

Before upgrading a database that lacks `agent_triggers.next_due_at`, take a backup and stop older engine processes that can write triggers. Start the upgraded engine with the normal Docker launcher (or run `uv run python -m app.scripts.bootstrap_db` from `engine/` before starting upgraded processes). Do not resume old writers after bootstrap: they can create triggers without due times. An upgrade can hold locks while building indexes and backfilling; schedule a maintenance window.

No other upgrade path or historical backfill; add none without a blocked bootstrap and a preserved-rows PostgreSQL test.

## Avoid

- Do not put daemons here; role-gated loops start from `app.runtime.lifecycle.Runtime.start()`.
- Do not mention `create_all` or model import lists - those paths are gone.
