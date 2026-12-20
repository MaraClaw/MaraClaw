# app

Backend application boundary. Nested `AGENTS.md` files own local contracts.

## Entry Points

- `main.py` - `app.main:app`, middleware, router mounts, `/api/health` (pool ping), `/api/version`; `/api/ready` and `/api/live` come from `runtime/readiness.py`; `/api/metrics` (only while `METRICS_TOKEN` is set) from `api/metrics.py`.
- `main.py` imports `lifespan()` from `runtime/lifecycle.py`: pool initialization, role-gated bootstrap, then realtime/worker/connector work. Ownership/readiness/shutdown: `runtime/AGENTS.md`.
- `config.py` is the only pydantic-settings surface. New env vars need `.env.example` (includes `PLATFORM_ADMIN_EMAIL` / `PLATFORM_ADMIN_PASSWORD`).
- `db/` is the live data layer. Persistence: `records/` dataclasses + `dao/` SQL. There is no `app/models/` or `app/database.py`.
- `templates/` is a **third** template tree: fallback `HEARTBEAT.md` + `reflections.md` loaded in `services/agent_workspace.py`; `write_missing_agent_files`, invoked from `agent_manager` and `agent_setup`, writes missing workspace files. Not `agent_template/` (scaffold) and not `agent_templates/` (role catalog).

## Local Rules

- Preserve `PROCESS_ROLE` side-effect gating; every process still mounts HTTP routers. `process_roles.py` strips/lowercases/validates roles in Python and Docker `entrypoint.sh` before its case-sensitive predicate. `Bootstrap` runs schema bootstrap; failure aborts unless `ALLOW_MIGRATION_FAILURE=true` explicitly allows continuation.
- Schema is **not** applied in lifespan. Use `python -m app.scripts.bootstrap_db`.
- Bootstrap role order matters: **`ensure_system_orgs()`** (MaraClaw + KABERs, including missing KABERs genesis org admin) → **`ensure_platform_admin()`** → tools/templates/skills → agent seeders. KABERs is the default end-user org. System org and platform admin seeds are required.
- New companies + genesis org admin: `services/tenant_provisioning.py` (called from `POST /api/tenants/`, `POST /api/admin/companies` and the organization admission approval). The tier is a required argument stored in `tenants.tier` (`NOT NULL`, no default; the only source of truth). The contact `phone` (E.164) is also required and stored in `tenants.phone` (nullable only for the seeded system organizations). Not self-serve.
- Reset/verify email links: `services/frontend_origin.py` (CORS-allowlisted Origin/Referer, else `PUBLIC_BASE_URL`).
- `runtime/diagnostics.py` `log_bwrap_startup_status()` is warn-only.
- Guest sandbox proxy: `SANDBOX_*_PROXY` only. See `services/sandbox/AGENTS.md`.
- Inbound office parse: `services/document_parser/` (local docling in an isolated child; scanned-PDF OCR is a queued job, `../docs/document-ocr.md`). Outbound HTML/MD/CSV: `services/document_conversion/`.
- Org departments: `services/org_departments.py` + `api/departments.py`, not `templates/`. Provider organization sync is retired; shared member profiles and relationships remain.
- Kanban boards: `api/boards.py` + `services/board_access.py` (the one access rule) + `services/boards.py` (CRUD and the tier limit); the platform admin's switch is `tenants.boards_enabled` (`PUT /api/admin/companies/{id}/boards`). Details in `api/AGENTS.md` (Boards).
- Background work: `app.core.logging.new_trace_id()` before related logs.
- Multi-write paths: `async with connection_ctx():` so DAOs share one commit. Short CRUD HTTP routers bind `bind_crud_connection`; the self-prefixed agent setup router stays unbound because its service owns explicit transactions and flock-before-row-lock ordering.
- Connector managers: lifespan `start_all` after the pool. Do not call `start_all` from routes.

## Avoid

- Do not use `create_all` or Alembic. Put schema definitions in `../scripts/schema_baseline.sql`. Initialization supports fresh installs and only the explicit legacy upgrades in `scripts/AGENTS.md`.
- Use `app.core.logging`; `logging.getLogger` is restricted to `core/logging/intercept.py`.
- Do not inherit process `HTTP_PROXY` into sandbox guests.
