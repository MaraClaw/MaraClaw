# docs

Operational and reference docs live here. Keep them source-backed; this is not a place for live secrets, generated runtime data, or speculative architecture notes.

## Topics

| Topic | Location | Notes |
|---|---|---|
| Admin APIs (platform + tenant) | `admin-apis.md` | Full inventory of `platform_admin` / `org_admin` HTTP APIs, genesis bootstrap, `must_change_password`, role matrix for `web-a` |
| Channels | `channels.md` | Transport/maturity per IM product. **Cloud API WhatsApp**: signed webhook, per-message admission, 24-hour reply window from the signed inbound timestamp. **Personal QR WhatsApp**: self-chat text/original media, durable burst collection, `WHATSAPP_PERSONAL_BURST_*` limits. Bridge contract: `../connectors/whatsapp/AGENTS.md` |
| Personal Zalo | `channels.md` (Telegram bot and Zalo personal; session maintenance and files) | QR setup, encrypted session restore, bounded recovery, sender linking and private files. Bridge ownership: `../connectors/zalo_personal/AGENTS.md`; wire contract: `../connectors/zalo_personal/README.md`. Personal-account SDK, separate from the Official Account API |
| Shared OpenClaw runtime | `shared-openclaw-runtime.md` | One FIFO human lane per (agent, user) on canonical per-user sessions, parallel lanes, lock order, FIFO head dispatch, destination contracts, guest session identity and isolation config, upgrade notes, focused verification |
| Gateway reports | `gateway-report-delivery.md` | Native terminal settlement and independent `/gateway/report`, durable agent and IM destinations, chunk checkpoints, provider backoff, delivery-ambiguity limits, Personal QR expiry |
| Guest containers | `guest-containers.md` | Engine-side ownership/replacement, readiness deadlines, bootstrap handshake, tier guest limits (applied on create and resume), aggregate admission, workspace disk quota, resource-pressure episodes; policy, not live-host validation |
| AWS deployment and pricing | `aws-deployment-pricing.md` | Why guests need EC2 Docker hosts rather than Fargate, per-agent cost on AWS, margin model behind the agent-priced terms; dated research, not enforced behavior (terms: `organization-pricing.md`) |
| gogcli keyring | `gogcli-keyring-password.md` | Password file path, permissions, rotation and security notes |
| gogcli OAuth | `gogcli-oauth-handoff.md` | Website/backend/OpenClaw handoff and credential snapshot lifecycle |
| OpenClaw image helpers | Guest image project `docker/openclaw/AGENTS.md` | Entrypoint/CMD chain, pins, keyring file rule; the guest image recipe, build and publish live in the sibling guest image project, outside this monorepo |
| OpenClaw upgrades | `openclaw-updates.md` | Global notices, per-agent worker cutover/rollback, work and write gates, HTTP contract |
| Managed storage quota | `managed-storage-quota.md` | Per-agent S3, GCS or R2 byte ledger: scope and exclusive prefix ownership, reservation/settle protocol, ambiguous outcomes, tree delete, transfer preflight, 413/507/503 contract, open retirement decision |
| Google Cloud Storage | `gcs-storage.md` | `STORAGE_BACKEND=gcs`: bucket, IAM and credentials setup, the `GCS_*` settings, signed URLs or the engine's own stream, generation-pinned reads and writes, noncurrent-version and soft-delete retention, Docker launcher forwarding; what stays S3-only (`S3_*`, `scripts/s3_lifecycle.py`, the search analytics exporter) |
| Cloudflare R2 | `cloudflare-r2-storage.md` | `STORAGE_BACKEND=cloudflare-r2`: bucket-scoped S3 API credentials, `R2_*` settings, jurisdiction endpoints, signed URLs, copy and delete conditions, retention |
| Workspace mirror and share links | `workspace-mirror.md` | S3, GCS or R2 mode two-way mirror of guest files: scope, decision and conflict rules, freezes, mass-delete guard, generation marker, quota behaviour, locks, limits; public share links (`POST /api/gateway/file-links`, `GET /f/{token}/{filename}`) and the seeded skill |
| Agent state snapshots | `agent-state-snapshots.md` | S3, GCS or R2 mode recovery point of the OpenClaw state the mirror does not cover: coverage, digest and quiescence checks, lock order, key layout and held markers, restore and failure classes, deletion/transfer prefix delete, SSE requirement, lifecycle rule |
| Kanban boards | `boards.md` | Per-company boards: the platform-admin switch and tier caps (Pro 2, Max 3, Ultra 5), the bootstrap upgrade that adds the column to existing databases, access matrix, routes and typed codes, fractional ordering and versions, mentions, and the durable agent dispatch that runs an `@agent` mention as a one-shot with four board tools |
| Web search analytics | `web-search-analytics.md` | `web_search_events` capture/export; never log raw `q` / URL / body |
| Product contracts | `chat-attachments.md`, `chat-history.md`, `company-admissions.md`, `broadcast-email-delivery.md`, `member-timezone.md`, `system-alerts.md` | One feature each; read the matching file before changing that API or table |
| PostgreSQL connection pools | `database-pooling.md`, `database-pool-metrics.md`, `pgbouncer.md` | Deployment budgets, role sizing, alert queries and optional transaction pooling. Check `../app/db/AGENTS.md` for connection ownership. |
| Stress tests | `stress-tests/` | Application pool-size sweep and separate chat-turn SQL stress test (recorded 2026-11-12 result, disposable-PostgreSQL reproduction and regression runner); start with its `README.md` |
| Refactoring packets | `refactoring/` | July 2026 briefs (stale metrics). Org-sync references are historical: provider directory sync is retired. `psycopg-migration.md` is **historical dual-stack**. |

Offline API contracts are documented in `../contracts/README.md`, not here.

## Update Triggers

- Admin API docs should track `app/api/admin.py`, `tenants.py`, `enterprise.py`, `users.py`, `organization.py`, `tools.py`, `skills.py`, `auth.py` (login/password force-change), `app/services/platform_admin_seeder.py`, `app/services/tenant_provisioning.py`, and admin gates in `app/core/security.py` when roles, genesis bootstrap, or routes change.
- Channel docs should track `app/api/whatsapp.py`, `app/api/whatsapp_personal.py`, `app/services/channels/` (`whatsapp_window.py`, `whatsapp_personal_*.py`, `personal_burst_*.py`) and the `WHATSAPP_PERSONAL_BURST_*` settings.
- Zalo operational docs should track `../app/api/zalo_personal.py`, `../app/services/channels/zalo_personal_supervisor.py`, the `zalo_personal_*.py` control/protocol/media modules in that package, `ZALO_PERSONAL_*` settings and `../connectors/zalo_personal/README.md`. Keep API setup/relink/disconnect, connector recovery and bridge credential-ACK/file limits consistent.
- Shared-runtime and gateway docs should track `app/services/openclaw_shared_dispatch.py`, `openclaw_human_lane.py`, `openclaw_native_claims.py`, `openclaw_routing.py`, `openclaw_dispatch_retry.py`, `openclaw_gateway_rpc.py`, `openclaw_gateway_delivery.py`, `openclaw_gateway_config.py`, `openclaw_gateway_stream.py`, `response_identity.py`, `openclaw_dispatch_reconciler.py`, `shared_chat.py`, `gateway_report_relay.py`, `gateway_report_relay_expiry.py`, `connectors/openclaw-dispatcher/gateway-rpc.mjs`, `app/api/gateway.py`, and, for the Task goals and Chat goals sections, `task_lease.py`, `task_executor.py`, `task_goal_supervisor.py`, `chat_goal_command.py`, `chat_goal.py`, `chat_goal_pause.py`, `chat_goal_reply.py`, `chat_goal_status.py`, `chat_goal_web.py` and `chat_goal_worker.py`.
- Guest-container docs should track `app/services/guest_*.py`, `agent_start_*.py`, `agent_workspace_quota*.py`, `agent_resource_pressure*.py`, `app/api/admin_resource_pressure.py` and the tier limits in `app/records/organization_plan.py`.
- OpenClaw upgrade docs should track `app/api/openclaw_updates.py`, `app/services/openclaw_update_*.py`, `app/dao/openclaw_update_dao.py` and the work seams in `openclaw_routing.py` / `openclaw_gateway_delivery.py`.
- Managed storage quota docs should track `app/services/storage_runtime/quota_*.py`, `facade.py`, `app/dao/agent_storage_dao.py`, `app/db/pool.py` (`durable_pool`), `app/services/company_transfer_disposition.py` and the `agent_storage_*` tables.
- GCS storage docs should track `app/services/storage_runtime/gcs*.py`, `scripts/gcs_lifecycle.py`, the `gcs` case in `facade.py`, the `GCS_*` settings in `app/config.py` and `.env.example`, and the env forwarding in `start-from-docker.sh`.
- Workspace-mirror docs should track `app/services/workspace_mirror*.py`, `agent_materialize.py`, the skill replacement in `storage_runtime/` (`skill_install.py`, `skill_replacement.py`, `skill_journal.py`, `skill_local.py`), `file_share_links.py`, `file_share_tokens.py`, `app/api/file_shares.py`, the `/file-links` route in `app/api/gateway.py`, `list_files_flat`, `presign_download_url` and `object_failures.py` in `storage_runtime/`, `agent_template/skills/file-share-links/SKILL.md`, `skill_seeder.py` and the `WORKSPACE_MIRROR_*` and `FILE_SHARE_LINK_TTL_SECONDS` settings.
- The section on copies of a company's keys in `company-admissions.md` should track `app/services/company_transfer_credentials.py`, `company_transfer_copies.py` and `guest_secret_*.py`.
- State-snapshot docs should track `app/services/agent_state_snapshot*.py`, the restore call in `AgentManager._apply_guest_state`, the `restored` skip in `agent_materialize.py`, the prefix delete in `agent_deletion_cleanup.py` and `company_transfer_cleanup.py`, `scripts/s3_lifecycle.py` and the `AGENT_STATE_SNAPSHOT_*` settings.
- Boards docs should track `app/api/boards.py`, `board_members.py`, `board_mentions.py`, `board_tickets.py`, `app/services/board_*.py`, `app/dao/board_*.py`, `app/core/domain/boards.py`, `board_limit` in `app/records/organization_plan.py`, the board tables in `scripts/schema_baseline.sql` and `app/services/tool_definitions/board.py`.
- Search-analytics docs should track `app/services/tavily/`, `app/api/admin_search_analytics.py`, `app/api/tavily_proxy.py`, and `WEB_SEARCH_ANALYTICS_*` env vars.
- Chat-history docs should track `app/services/chat_history.py`, `app/dao/chat_dao.py` (`purge_history_changes`), `app/services/chat_history_retention_worker.py`, the `chat_history_changes` journal in `scripts/schema_baseline.sql` and `CHAT_HISTORY_RETENTION_DAYS`.
- gogcli credential docs should track `app/services/gogcli_runtime.py` and the guest image project's `Dockerfile.openclaw` and `docker/openclaw/` scripts.
- Stress-test workloads and probes in `stress-tests/container/` copy SQL and lock order from `app/dao/chat_dao.py`, `gateway_message_dao.py`, `gateway_message_delivery_dao.py`, `user_dao.py`, `app/services/chat_submissions.py`, `openclaw_native_claims.py` and `openclaw_gateway_delivery.py`; update the `-after` workloads and probes when those change, and keep the `-before` workloads as the pre-fix record.
- Refactoring packets should name concrete modules, test blockers, and verification status; retire stale blockers when CI/tests move.

## Rules

- Keep docs tied to real files, commands, env vars, or observed behavior in this repo.
- Update docs when runner behavior changes in `start-from-docker.sh`, `entrypoint.sh`, or OpenClaw Docker scripts.
- Prefer concise operational notes over broad design essays; `../AGENTS.md` carries engine commands and hierarchy.
- Credential docs may describe paths and rotation, but must not include live tokens, OAuth refresh secrets, keyring passwords, or customer data.
- Schema-affecting docs must say whether a change is fresh-baseline only (no existing-database upgrade is supplied) or a supported legacy upgrade (`../app/scripts/AGENTS.md`); for an upgrade, give any operator pre-build steps (`chat-history.md`).

## Avoid

- Do not store generated reports, logs, browser captures, local `.docker-data`, or temp artifacts here.
- Do not document an integration as supported unless the linked code path and startup/runtime command still exist.
- Do not copy real-looking values from `.env.example` into prose without marking them as examples and checking exposure risk.
