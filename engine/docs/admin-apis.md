# Admin APIs - Platform admin & Tenant admin

**Audience:** Agents and humans building `web-a` (admin console), reviewing RBAC, or wiring clients against the engine.  
**Source of truth:** FastAPI routers under `engine/app/api/`, mounted with `API_PREFIX=/api` (`engine/app/config.py`, `engine/app/main.py`).  
**Generated from codebase review:** 2026-08-13 (branch work). Re-check routers if routes drift.

In product language:

| Product term | Code role | Scope |
|--------------|-----------|--------|
| **Platform admin** | `platform_admin` | Cross-tenant; platform metrics/settings; no company-admission override |
| **Tenant admin** | `org_admin` | Company admin for the caller’s `tenant_id` |

Also accepted in some gates: `identity.is_platform_admin` elevates like `platform_admin` when that role is allowed.

---

## Auth model

Password login accepts `{ login_identifier, password, tenant_id? }`. The wire key
`login_identifier` is retained, but its value is trimmed and validated as an email
address at the HTTP boundary. Email lookup is case-insensitive; phone numbers and
account handles are not password-login identifiers. Registration requires only
`email` and `password`, with optional `display_name` defaulting to the email local
part. Account responses, profile edits, and availability checks have no username
field.

Fresh schemas omit `identities.username` and its index. An existing nullable
column is left untouched and is neither read nor written by the engine; no live
database migration is required by this source change. Existing session-cache
payloads ignore the removed field without a cache wipe. Provider IDs and external
service handles remain independent. Presentation-only aliases such as chat
`username` and task `creator_username` contain display names, email addresses, or
a neutral label, never an account handle. Messaging tools retain the `username`
argument as an email/display-name alias, require an unambiguous match, and keep
the caller's exact tenant scope (including no tenant).

| Mechanism | Location | Behavior |
|-----------|----------|----------|
| Bearer JWT | `get_current_user` | `Authorization: Bearer <token>` |
| Shared admin | `get_current_admin` (`app/core/security.py`) | Requires `platform_admin` **or** `org_admin` (or identity platform flag) |
| Exact roles | `require_role("…")` | Exact match; identity platform flag counts if `platform_admin` is listed |
| Hierarchy | `ROLE_HIERARCHY` | `member` < `agent_admin` < `org_admin` < `platform_admin` |

### Member auth audience

The engine selects the member audience from `/api/member/auth`, never from `Origin`,
`Referer`, or a JWT audience claim. These routes share the existing credential,
verification, registration, SSO, password-change and session-generation behavior:

| Method | Member path | Response |
|--------|-------------|----------|
| `POST` | `/api/member/auth/login` | `MemberTokenResponse` or `MultiTenantResponse` |
| `POST` | `/api/member/auth/register/init` | `MemberRegisterInitResponse` (201) |
| `POST` | `/api/member/auth/verify-email` | `MemberTokenResponse` |
| `POST` | `/api/member/auth/{provider}/callback` | `MemberTokenResponse` or `MultiTenantResponse` |
| `GET`, `PATCH` | `/api/member/auth/me` | `MemberAuthUser` |
| `POST` | `/api/member/auth/{provider}/bind`, `/unbind` | `MemberAuthUser` |

SSO state is server-issued and single-use. Anonymous `GET /api/auth/{provider}/authorize?redirect_uri=&intent=sign_in|bind`
(`redirect_uri` 1..2048) returns `{authorization_url, state}` and stores `{provider, redirect_uri, intent}` in Redis for 600 seconds;
a client-supplied `state` is ignored. The code step of `/callback` (`{code, state}`) and `/bind` (`{provider_type, code, state}`)
each consume it atomically (`GETDEL`), require the same provider and the matching intent, and exchange the code with the stored
redirect URI. Missing, replayed, expired, forged, cross-intent or cross-provider state is **400**; Redis unavailability is **503**
and never falls back. The tenant-selection step (`{pending_token, tenant_id}`, no `state`) redeems its pending token atomically and
only for the provider and audience that cached it (**400** otherwise). Browsers keep the state in `sessionStorage` and refuse a
callback whose stored state is missing or differs from the URL's.

`org_admin`, `agent_admin`, and `member` are eligible. A platform-admin membership
or `identity.is_platform_admin` rejects member sign-in with **403**:
`{"detail":{"code":"member_audience_rejected","message":"Platform operators sign in on the admin console."}}`.
Correct credentials are checked before this password-login rejection; an incorrect
password remains **401**. Eligibility is checked before session issuance or OAuth
pending-token caching, including redemption of a previously cached OAuth step.
Known operator identities are rejected before registration admission or identity-link
side effects. Eligible multi-company selection, tenantless onboarding and forced
password changes retain their existing behavior. Member `GET /me` remains available
while a password change is required; member profile writes retain the force-change gate.

Member user and identity DTOs project domain records independently and never expose
`is_platform_admin`, including nested token fields. Shared `/api/auth/*` and `/api/sso/*`
retain their existing operator access and JSON contracts. The broad public model remains
named `AuthUser`, not `AdminAuthUser`, because it is also used by shared auth, SSO and
user APIs rather than exclusively by the admin console.

Password changes (`PUT /api/auth/me/password`), tenant switching
(`POST /api/auth/switch-tenant`) and QR scan status (`GET /api/sso/session/{sid}/status`)
remain shared. Before installing a token from these flows, member clients must refresh
through `GET /api/member/auth/me` and accept only a successful member projection.
Password recovery, verification resend, OAuth authorization and provider discovery
also remain shared; they do not issue a member user DTO. This is a route-level sign-in
boundary, not a new JWT claim or a replacement for resource authorization.

### Genesis admin bootstrap

| Account | How created | First-login rule |
|---------|-------------|------------------|
| **Platform admin** | Startup uses genesis PA credentials already in the database. If those are missing, env vars `PLATFORM_ADMIN_EMAIL` + `PLATFORM_ADMIN_PASSWORD` seed or repair them. Fail-closed if the env vars are also missing. | Must change password after first successful login (`identity.must_change_password`) |
| **Genesis org admin** | KABERs: startup uses `KABERS_ORG_ADMIN_EMAIL` + `KABERS_ORG_ADMIN_PASSWORD` if its genesis admin is missing. Other companies: platform admin creates one via `POST /api/tenants` or `POST /api/admin/companies` with `tier` + `phone` + `admin_email` + `admin_password`. | Must change password after first successful login |
| **Additional platform admin** | Genesis platform admin only: `POST /api/admin/platform-admins` | Must change password after first successful login |
| **Additional org admin** | Genesis org admin only: `POST /api/users/org-admins` (or `PATCH /api/users/{id}/role`) | New accounts must change password after first login |

Open registration never elevates to `platform_admin`. Bootstrap never elevates an existing email unless `PLATFORM_ADMIN_PASSWORD` verifies against that identity, then forces password change. Genesis platform admin membership is the **MaraClaw** system org. Genesis is stored on `users.is_genesis` and cannot be moved by role change, assign-user, or join.

For a missing KABERs genesis org admin, both default-org env vars are required: the email must be valid and unused, and the password must be nonblank and 6–128 characters. Bootstrap fails closed on invalid credentials or a taken email. An existing genesis admin is left unchanged; env credentials do not rotate the password or re-enable the account. Bootstrap does not claim an email domain for KABERs. System organization seeding is fresh-database-only; no existing-organization migration is provided.

While `must_change_password` is true, login still issues a token, but `get_current_user`, chat-ticket issuance, file download, tenant join, and admin gates return **403** until `PUT /api/auth/me/password` (or a password reset) clears the flag. WebSocket chat closes with **4003** if that requirement arises after ticket issuance. New password must differ from the current password. `GET /api/auth/me` and password change use `get_authenticated_user` and remain available. Tenant creation is platform-admin only (`POST /api/tenants` or `POST /api/admin/companies`). Platform settings expose invitation-code and SSO-domain redirect toggles only.

Chat clients request `POST /api/auth/chat-ticket` with Bearer authentication and JSON `{agent_id, session_id?}`. The **200** response `{ticket, session_id}` has `Cache-Control: no-store`; an omitted session resolves or creates the authorized primary web session. Connect to `/ws/chat/{agent_id}?ticket=...&session_id=...&lang=...` using that exact session. JWT query authentication is not supported. Tickets are single-use, expire unredeemed after 60 seconds, and cannot extend the issuing JWT's expiry. Invalid, replayed, or mismatched tickets close with **4002** (obtain another ticket); expired authentication or an inactive principal closes with **4001**, and denied authorization closes with **4003**. Redis failure returns **503** during issuance or closes the socket with **1011**. Principal and session authorization are checked freshly at redemption and on every inbound message; the original JWT deadline also bounds idle sockets and in-flight work. Adding `heartbeat=1` (only that exact value) opts the socket in to keepalive: after `connected` the engine sends `{"type":"heartbeat"}` with no payload every 10 seconds. No reply is expected and the frame costs no database, Redis or authorization work. It does not extend the authentication deadline, so 4001 still fires on time. A heartbeat send that fails or takes longer than 5 seconds stops only the sender; the socket stays open.

Fresh-only installations use `POST /api/auth/register/init` for password registration and `POST /api/auth/{provider}/callback` for OAuth registration/login. The obsolete `/api/auth/register`, `/api/auth/register/sso`, and `/api/auth/email-hint` routes are unavailable (404). Registration/token responses expose `needs_org_confirm` and optional `suggested_org`; `needs_company_setup` has been removed. The inert `allow_self_create_company` setting is no longer exposed or writable.

Password-reset and verify links prefer the requesting frontend `Origin` (or Referer origin) when it is listed in `CORS_ORIGINS` — so `web-a` (`:5174`) and `web-e` (`:5173`) each receive their own links. Unknown origins are ignored; fallback is `PUBLIC_BASE_URL` (the end-user site, `web-e`).

`PUBLIC_BASE_URL` is deployment-owned and loaded through `Settings` from the environment or `.env`. Request hosts are never a fallback. Without a configured base, webhook-URL endpoints, SSO redirects (including stored tenant domains), and invitation emails return **503** with a configuration error. SSO enablement still updates its flag but does not assign a domain. Published pages retain relative `/p/<id>` links with a configuration note, and webhook-trigger creation returns an error without creating a trigger. Without either a configured base or an allowlisted frontend origin, verification mail is skipped and logged while registration succeeds; forgot-password keeps its generic response. `PUT /api/enterprise/system-settings/platform` rejects any `public_base_url` key with **422**; configure `PUBLIC_BASE_URL` in the deployment instead.

Published pages (`POST /api/pages/`, public `GET /p/<id>`) serve an HTML workspace file of at most `PUBLISHED_PAGE_MAX_BYTES` (default 5 MiB, at most 64 MiB). Publishing a larger file is **413** with the path and the limit in `detail` and creates no page; a published source that has since grown past the limit answers **413** on `GET /p/<id>` and counts no view. `GET /p/<id>` sends an `ETag` with `Cache-Control: no-cache`, so a browser asks again on every view: a page that has not changed answers **304** without a body, which counts as a view like any other. The page title is taken from the first 64 KiB of the file. The member Pages tab reads the published list in pages (`GET /api/pages/page?agent_id=&limit=&cursor=`, newest first, opaque agent-bound cursor); `GET /api/pages/list` still returns the whole list.

Base path for most routes: **`/api`**.

Self-prefixed exceptions (no double-prefix): `okr` → `/api/okr`, plus a few public/websocket routers (see `app/api/AGENTS.md`).

---

## A. Platform-admin only

### A1. Platform company console - `/api/admin/*`

**Router:** `app/api/admin.py`  
**Auth:** `require_role("platform_admin")` on every route.

| Method | Path | Request | Response / notes |
|--------|------|---------|------------------|
| `GET` | `/api/admin/companies` | Query: `q?` (max 200) | `CompanyStats[]` (bare array, unpaged) including `user_count`, `active_user_count`, `inactive_user_count`, `agent_count` and `tier` (`pro\|max\|ultra`, always present: the company's `tenants.tier`) and `phone` (the company's contact number from `tenants.phone`, compact E.164; `null` for the seeded MaraClaw and KABERs). Empty `q` lists newest-first. Non-empty `q` is prefix full-text search on `name` + `slug` (`mara` matches `MaraClaw`), ranked, limited to 50; input with no `[a-z0-9]` token (for example CJK only) matches nothing. Stats come from set-based queries (users and agents aggregated separately), not a per-company loop. |
| `GET` | `/api/admin/companies/page` | Query: `q?` (max 200), `limit` (1..200, default 50), `cursor?` | `{ items: CompanyStats[], next_cursor: string \| null }` keyset-paged on `created_at DESC, id DESC`; the cursor is opaque and signed, decoded only after the platform-admin check (**400** malformed/forged). With `q` the result is the ranked top 50 with `next_cursor: null`; sending `cursor` with `q` is **400**. |
| `GET` | `/api/admin/companies/options` | Query: `q?` (max 200), `limit` (1..200, default 50), `cursor?` | `{ items: CompanyOption[], next_cursor: string \| null }`: the `/companies/page` selection without stats (`id`, `name`, `slug`, `is_active`, `sso_enabled`, `sso_domain`, `is_system`, `is_default_end_user_org`, `created_at`, `can_disable`), for pickers. Same keyset, signed cursor, limit clamp, ranked top-50 search with `next_cursor: null`, and **400** rules. Never reads every company; a picker resolves a selected id outside the loaded pages with `GET /api/tenants/{id}`. |
| `GET` | `/api/admin/companies/{company_id}/stats` | - | One `CompanyStats`; **404** when the company does not exist. |
| `POST` | `/api/admin/companies` | `{ name: string(1–200, trimmed), tier: "pro"\|"max"\|"ultra", phone: string (international number starting with `+`, stored as compact E.164, for example `"+84912345678"`), admin_email: email, admin_password: string(6–128), admin_display_name?: string }` | **201** `{ company: CompanyStats, org_admin_email, must_change_password: true }` - creates tenant + genesis org admin (initial password must be changed on first login) with the chosen `tier` stored on the tenant (`tenants.tier`) and the contact `phone` (`tenants.phone`), all in one transaction. A missing or unknown `tier` is **422**; a missing or invalid `phone` (not a valid international number, for example `"0912345678"` without `+`) is **422** `Enter a valid phone number`; the audit entry records them in `changes.tier` and `changes.phone`. Claims the admin email host as the company default email domain (`techadmin@marathon.vn` → `marathon.vn`). **409** if the email or that domain is already claimed. |
| `PUT` | `/api/admin/companies/{company_id}/toggle` | `{ is_active: boolean }` | `{ ok, is_active, restored_members, inactive_members }` - desired state, re-read under the tenant lock. Repeating the current state changes nothing, returns zero restoration counts, and writes no `company_toggle` audit. **400** for disabling MaraClaw/KABERs (`is_system` or `is_default_end_user_org`). Disable records only the memberships it deactivates (not `platform_admin`), stops agents, and turns off triggers/schedules. Enable restores only those marked memberships, org admins first within free account slots, then consumes every mark. `inactive_members` counts marked members left out for lack of slots; previously inactive members stay inactive. Individual activation, explicit deactivation (even already inactive), or a tenant move clears a member's mark. Agents/automations stay stopped. The provenance table is fresh-baseline only; no additional guarded upgrade is supplied. |
| `POST` | `/api/admin/companies/{tenant_id}/tier/preview` | `{ target_tier: "pro"\|"max"\|"ultra" }` | `CompanyTierPreview`: current/target tiers; accounts and agents (`used, included, extras, limit, over_included, over_limit`); per-account limit and over-limit owners; observed owned running guests; `guest_observation_available`; next capacity renewal at target-tier unit prices. Existing orders keep their recorded tier. Docker observation runs once after releasing the database connection; incomplete observations set the availability flag false. System companies return **409** `system_company_tier_fixed`; missing company **404**. **Router:** `app/api/admin_company_tier.py`. |
| `PATCH` | `/api/admin/companies/{tenant_id}/tier` | `{ expected_tier, target_tier }` | `{ tenant_id, previous_tier, tier, changed, closed_pressure_episodes }`. Locks and reads the persisted tier; stale expectation returns **409** `company_tier_changed`, including on retries after another change. System company **409** `system_company_tier_fixed`. A change bumps the tenant cache, audits `company_tier_update` with before/after tier, and closes open pressure episodes with `closed_reason=tier_changed` in the same transaction. Stale samples cannot reopen old-tier episodes. No guest is stopped or updated: its limits change only on a later stop/resume or replacement. **Router:** `app/api/admin_company_tier.py`. |
| `GET` | `/api/admin/companies/{company_id}/runtime` | Query: `limit` (clamped 1..200, default 50), `cursor?` | `CompanyRuntimePageOut`: `{ company_id, as_of, items, next_cursor, observation_available }`. Ascending agent-id keyset pages; signed cursors bind purpose and company (**400** for forged, malformed, companies-list or other-company cursors). Each item contains recorded status/container, runtime loss, pending start and retry metadata, upgrade-in-progress, the workspace measurement, the managed-storage charge, shared policy blocking codes, and observed Docker state. `workspace` is `null` while the agent has no usage row, else `{ used_bytes, limit_bytes, measured_at, over_since, walk_failed_at, remeasure_requested_at }`: `measured_at` is `null` for an agent never measured (its zero sizes are placeholders); `walk_failed_at` is the start of the latest attempt whose directory walk passed its deadline and `remeasure_requested_at` the moment a request path handed its re-measure to the quota worker, each `null` once a stored measurement started at or after it. A failed walk never changes the sizes or `over_since` ([guest-containers.md](guest-containers.md)). `managed_storage` is `null` unless `STORAGE_BACKEND` is `s3`, `cloudflare-r2` or `gcs` (local storage has no ledger), else `{ charged_bytes, pending_keys, pending_bytes, unknown_keys, unknown_bytes }`, all zero for an agent with nothing recorded: `charged_bytes` is the agent's whole charge, `pending_*` counts the keys whose provider call is unresolved and still expected to answer (a delete included) and `unknown_*` the keys whose outcome is unknown (each stays charged and blocked), every key at the larger of its committed and reserved bytes, so the two sets never overlap and a delete of a key never written is a zero-byte key. One ledger statement reads it for the displayed agents only (never the extra cursor row), before the Docker inspect, so a missing or busy Docker never hides it; it names no object path, operation or provider detail, calls no storage provider and changes no charge ([managed-storage-quota.md](managed-storage-quota.md)). Observation is `observed`, `missing`, `foreign` (ownership label differs), or `unavailable`; Docker status distinguishes restarting/exited/created/dead. Restart count and OOM flag are explicitly since the last start. Fixed batched database reads finish before one bounded Docker inspect; unavailable Docker still returns recorded data. This read never mutates guests and does not change per-agent lifecycle permissions. Org admins and members **403**; missing company **404**. **Router:** `app/api/admin_company_runtime.py`, mounted without the request-wide CRUD connection. |
| `GET` | `/api/admin/companies/{company_id}/agent-sections` | - | `{ sections: string[], hidden_sections: string[] }`: `sections` is always the 13 canonical agent page section ids in order (`chat, files, skills, tools, mcp, tasks, schedules, activity, channels, people, access, pages, settings`); `hidden_sections` are the ones hidden from the company's members (canonical order). A company that has never saved a choice hides `files, channels, people, access, pages` (`DEFAULT_HIDDEN_AGENT_SECTIONS`). A saved list that hides every current section leaves Chat visible. **404** when the company does not exist. |
| `PUT` | `/api/admin/companies/{company_id}/agent-sections` | `{ hidden_sections: string[] }` | Replaces the hidden list and returns the same `{ sections, hidden_sections }` shape; duplicates collapse and the result is canonical order, `[]` shows everything. **422** for an unknown id or when every section would be hidden (one must stay visible); **404** when the company does not exist. Stored in `tenants.im_config["hidden_agent_sections"]` (no schema change); members read it as `TenantOut.hidden_agent_sections`. Visibility only: the agent section APIs themselves are not gated by it. Writes an admin audit entry `company_agent_sections_update` (`changes.hidden_sections` before/after). |
| `GET` | `/api/admin/metrics/timeseries` | Query: `start_date`, `end_date` (datetime) | Daily series: companies, users, tokens, cache, sessions, DAU/WAU/MAU, cache hit rate |
| `GET` | `/api/admin/companies/{company_id}/boards` | - | `{ enabled: boolean }`: whether Kanban boards are on for the company (off until a platform admin turns them on). **404** when the company does not exist. |
| `PUT` | `/api/admin/companies/{company_id}/boards` | `{ enabled: boolean }` | Sets the switch and returns `{ enabled }`. Turning it off keeps every board; every board route except `GET /api/boards` then answers **403** `boards_disabled`. Writes admin audit `tenant.boards_toggle` (`changes.boards_enabled` before/after), also when the value is unchanged. **404** when the company does not exist. Bootstrap adds the column to an existing database ([boards.md](boards.md)). |
| `GET` | `/api/admin/metrics/leaderboards` | - | `{ top_companies[], top_agents[] }` (top 20 by tokens + cache stats) |
| `GET` | `/api/admin/metrics/enhanced` | - | avg tokens/session 30d, 7d retention, channel distribution, tool category top10, churn warnings |
| `POST` | `/api/admin/platform-admins` | `{ admin_email, admin_password, admin_display_name? }` | **201** `{ user_id, admin_email, must_change_password: true }` - **genesis platform admin only**. Duplicate email → **409**. |
| `GET` | `/api/admin/platform-admins` | - | Platform admin list with `is_genesis` / `is_active` |
| `PATCH` | `/api/admin/platform-admins/{user_id}/active` | `{ is_active }` | Genesis PA only. Cannot target self or genesis. Deactivating the last active PA is blocked. |
| `GET` | `/api/admin/audit-logs` | Query: `tenant_id?`, `actor_id?`, `action?`, `limit=100` | Admin action trail: actor, action, time, `changes` before/after |
| `GET` | `/api/admin/audit-logs/page` | Query: `tenant_id?`, `actor_id?`, `action?`, `start_at?`, `end_at?`, `limit=100`, `cursor?` | `{ items, next_cursor }`; deterministic older-event seek pagination. Page size clamped to 1-500. |
| `GET` | `/api/admin/platform-settings` | - | `{ invitation_code_enabled, sso_custom_domain_redirect_enabled }` |
| `PUT` | `/api/admin/platform-settings` | Same fields optional | Updated `PlatformSettingsOut` |
| `GET` | `/api/admin/tavily-keys` | - | Stored Tavily key ring (id, label, fingerprint, status, position). Never returns ciphertext. **Router:** `app/api/admin_tavily.py`. |
| `POST` | `/api/admin/tavily-keys` | `{ label, api_key }` | **201** add a key. Missing/blank `label` or `api_key` → **422**. Duplicate secret → **409** `detail.code` `tavily_key_already_stored`; duplicate label, ignoring case → **409** `detail.code` `tavily_key_label_taken`. Appends to the rotation cycle. |
| `DELETE` | `/api/admin/tavily-keys/{key_id}` | - | Remove a key and retarget the cursor. **404** if missing. |
| `GET` | `/api/admin/search-analytics/summary` | Query: `start?`, `end?`, `tenant_id?` | Platform-only. Omit `tenant_id` for **entire system**; pass it to scope one org. Adds `scope: system\|org`. Counts, kind mix, unique orgs/agents, unattributed. Default last 7 days, max 90. No raw queries. **Router:** `app/api/admin_search_analytics.py`. |
| `GET` | `/api/admin/search-analytics/timeseries` | Query: `start?`, `end?`, `tenant_id?` | Daily volume + errors. Same system vs org rule. |
| `GET` | `/api/admin/search-analytics/orgs` | Query: `start?`, `end?`, `limit=20` | Top tenants by search volume (system-wide upsell list). |
| `GET` | `/api/admin/search-analytics/trending` | Query: `start?`, `end?`, `tenant_id?`, `scope?`, `limit=50` | Omit `tenant_id` for system-wide trends (ranked by companies then hits). Pass `tenant_id` for one org. Never returns raw text. |
| `GET` | `/api/admin/search-analytics/export-status` | - | Number of `pending` and `exporting` events and the capture/export settings (`capture_enabled`, `export_enabled`, `include_raw`, `bucket`, `prefix`). |
| `GET` | `/api/admin/resource-pressure/summary` | Query: `since?`, `until?` (bound episode `started_at`: at or after / before), `tenant_id?`, `tier?` (`pro\|max\|ultra`, tier when the episode opened), `resource?` (`memory\|cpu\|workspace_disk\|managed_storage`) | Platform-only (org admins **403**). Bare array, one row per organization with matching episodes, most recently seen first: `{ tenant_id, tenant_name, current_tier, episode_counts: { memory, cpu, workspace_disk, managed_storage }, oom_count, pressure_seconds, max_peak_ratio, agents_affected, last_seen_at, suggested_tier }`. `episode_counts` counts threshold episodes only; OOM kills are in `oom_count`. `pressure_seconds` sums each threshold episode's first-to-last sample span (a lower bound). `current_tier` is the organization's tier (`tenants.tier`, never null). `suggested_tier` is the smallest higher tier that keeps the observed peaks under the threshold, from episodes recorded under `current_tier` only; null at the top tier, when none fits, when the peaks already fit `current_tier`'s own limits (a guest still on an older tier's limits). **400** when `until` is not after `since`. Semantics: [guest-containers.md](guest-containers.md#resource-pressure-episodes). **Router:** `app/api/admin_resource_pressure.py`. |
| `GET` | `/api/admin/resource-pressure/summary/page` | Query: the summary filters plus `limit` (1..100, default 20), `cursor?` | Platform-only (org admins **403**). `{ items, next_cursor, total_companies, total_upgrades }`. `items` are the `/summary` rows of the next `limit` organizations, newest `last_seen_at` first (ties by tenant id); each row still counts every matching episode of its organization, because the page limits organizations and never episodes. `next_cursor` is opaque, at most 512 characters and null on the last page; it carries only a position, so repeat the filters with it (**400** before any read when it is malformed or is an `/episodes` cursor). `total_companies` counts the organizations the filters match and `total_upgrades` those with a `suggested_tier`, whichever page their row is on. A company that records activity between two requests moves to the front of the order, so it can be missing from the pages still to come until the list is reloaded. The unpaged `/summary` stays for existing callers. **Router:** `app/api/admin_resource_pressure.py`. |
| `GET` | `/api/admin/resource-pressure/episodes` | Query: the summary filters plus `agent_id?`, `kind?` (`threshold\|oom_kill`), `open_only=false`, `limit` (1..200, default 50), `cursor?` | `{ items, next_cursor }`, newest `started_at` first (ties by id). The cursor is opaque and carries only a position: repeat the filters with it (**400** when malformed). Item: `{ id, tenant_id, tenant_name, agent_id, agent_name, tier, resource, kind, limit_value, peak_value, peak_ratio, threshold_ratio, started_at, last_seen_at, ended_at, sample_count, detail }`. Values are bytes, except `cpu` in millicpus. `ended_at` is null while the episode is open. `agent_name` is the name when recorded and rows outlive the agent. `detail` is a JSON object: `tier_limit` (memory, cpu), `dir_bytes` and `layer_bytes` (workspace_disk), `charged_bytes` (managed_storage), `exit_code`, `restart_count` and `tier_limit` (OOM kills), and `closed_reason` once the engine closed it. |
| `GET` | `/api/admin/resource-pressure/export.csv` | Query: the same filters as `/episodes`, no `limit` or `cursor` | `text/csv` attachment `resource-pressure-episodes.csv` (`Cache-Control: no-store`) with every matching episode, newest first, streamed in pages of 500. Columns: `id, tenant_id, tenant_name, agent_id, agent_name, tier, resource, kind, limit_value, peak_value, peak_ratio, threshold_ratio, started_at, last_seen_at, ended_at, sample_count, detail` (`detail` is compact JSON). Tenant and agent names that start like a spreadsheet formula get a leading `'`. |
| `POST` | `/api/admin/resource-pressure/export-ticket` | Bearer; Query: the same filters as `/episodes` | Platform-only (org admins **403**). **200** `{ ticket, expires_in }` (`expires_in` 60, `Cache-Control: no-store`): a single-use credential for a plain browser download. It binds the administrator, both revocation generations of the session (`gen` and `mgen`), the session's expiry and exactly these filters (`agent_id`, `kind` and `open_only` included), and lives 60 seconds in Redis under its own key namespace as a hash of the ticket; no CSV and no JWT is stored. **503** when Redis cannot store it. |
| `GET` | `/api/admin/resource-pressure/download` | Query: `ticket` (1..128 characters); no Bearer | The CSV `/export.csv` serves, for the filters captured at issue only: other query parameters never widen them. The ticket is spent in one atomic read-and-delete across workers, so a replayed, expired or unknown one is **400** (**503** when Redis is unavailable). The administrator is read again from the database before the first byte: logout everywhere, a revoked or deactivated membership, a disabled identity, a removed membership, a changed company, a pending password change and a lost platform-admin role end it (**401** or **403**, ticket still spent). Pages of 500 are read one at a time, with no database connection held while the browser reads, and reading stops when the client disconnects. Same attachment name, `no-store` and `nosniff` headers as `/export.csv`. Neither pressure route sits behind the request-wide CRUD connection. |

### A2. Tenants - platform-only pieces

**Router:** `app/api/tenants.py`

| Method | Path | Auth | Request | Response / notes |
|--------|------|------|---------|------------------|
| `GET` | `/api/tenants/` | platform_admin | - | `TenantOut[]` all tenants |
| `POST` | `/api/tenants/` | platform_admin | `{ name, tier, phone, admin_email, admin_password, admin_display_name? }` | **201** `{ tenant: TenantOut, org_admin_email, must_change_password: true }` - creates tenant (with its `tier` and `phone`) + genesis org admin, as `POST /api/admin/companies` does (required `tier` and `phone`: missing, unknown or invalid → **422**; `TenantOut` does not carry the phone). Duplicate admin email → **409**. Replaces `POST /api/tenants/self-create`. |
| `PUT` | `/api/tenants/{tenant_id}/assign-user/{user_id}` | platform_admin | Query: `role` ∈ `agent_admin` \| `member` (default `member`) | `{ status, user_id, tenant_id, role }`. Same-company role changes only; company changes return **409** and require admission approval. Cannot assign `org_admin`, reassign genesis, or demote the last active admin. Clears `identity.is_platform_admin` when demoting a PA. |
| `POST` | `/api/tenants/{tenant_id}/genesis-org-admin` | genesis platform_admin | `{ admin_email, admin_password, admin_display_name? }` | **201** attach a genesis OA when the tenant has none. **409** if one already exists or the email is taken. |

**SSO note:** On `PUT /api/tenants/{tenant_id}`, platform admins **cannot** set `sso_enabled` / `sso_domain` (stripped server-side). SSO is managed by the company’s own org admin via Enterprise settings / identity providers.

### A3. Organization plans and admissions - `/api/organization-*`, `/api/admin/organization-admissions*`

**Routers:** `app/api/organization_admissions.py` (audited: plans, quote, review) and `app/api/organization_admission_evidence.py` (unaudited multipart submit and the evidence download, modelled on `capacity_evidence.py`). The flow, pricing, token and refusal codes are in [organization-pricing.md](organization-pricing.md#admission-contract).

| Method | Path | Auth | Request | Response / notes |
|--------|------|------|---------|------------------|
| `GET` | `/api/organization-plans` | public | - | `{ plans: [{ id: pro\|max\|ultra, name, currency: "USD", monthly_price_usd, included_accounts, additional_account_monthly_usd, max_agents_per_account, storage_limit_bytes, max_file_size_bytes, daily_messages_per_agent, guest_memory_bytes, guest_millicpus, guest_cpu_shares, guest_pids_limit, workspace_disk_bytes }] }`, whole USD. Pro 49/5/6/2, Max 149/15/5/5, Ultra 399/40/4/10. `max_agents_per_account` is the numeric `OrganizationAgentLimit` enum (2, 5 or 10) and `daily_messages_per_agent` the numeric `OrganizationDailyAgentMessageLimit` enum (100, 200 or 500); enforcement uses the linked tier's values (see `organization-pricing.md`). The last five fields are numeric enums too: Pro 2147483648/1500/1024/512/3221225472, Max 3221225472/2000/1536/768/5368709120, Ultra 4294967296/3000/2048/1024/8589934592 (guest memory bytes, millicpus, CPU shares, PIDs, workspace disk bytes). Guests get them when created or resumed, and the disk figure is a measured soft quota (see [guest-containers.md](guest-containers.md#guest-limits)). Human accounts include the org admin; model charges are billed separately. |
| `POST` | `/api/organization-admissions/quote` | public | `{ organization_name, email, phone, tier, billing: monthly\|annual }` | **200** `{ organization_name, email, phone, tier, billing, plan, amount_usd, usd_vnd_rate, amount_vnd, recipient: { bank_name, account_number, branch_name }, reference, expires_at, quote_token }`. `amount_usd` is the first period only (monthly fee, or the annual price), `amount_vnd = ceil(amount_usd x rate / 1000) x 1000`, `reference` is `MO` + 8 base32 characters, `expires_at` is seven days out, `quote_token` is an HMAC-signed token binding every other field. `organization_name` is trimmed, 1..200, no control characters; email is trimmed and lower-cased; `phone` is an international number starting with `+`, stored as compact E.164 (`"+84 912 345 678"` → `"+84912345678"`); any missing or invalid field → **422**. **409** `{ detail: { code, message } }` with `payments_not_configured`, `admission_already_pending`, `email_registered` or `domain_claimed`; **503** when no active genesis platform administrator exists. Nothing is stored. |
| `POST` | `/api/organization-admissions` | public | `multipart/form-data`: `quote_token` (form field), `file` (PNG, JPEG, WebP or PDF, ≤ 10 MiB) | **202** `{ status: "pending", reference }`. Everything except the evidence comes from the verified token. **400** `quote_invalid`, **410** `quote_expired`, **413** / **415** for the file, **429** `too_many_requests` (more than 5 submissions per client IP per clock hour), **409** `admission_already_pending` / `email_registered` / `domain_claimed` (re-checked) / `quote_already_used` (the reference belongs to a request that is no longer pending), **503** with no active genesis platform administrator. The evidence is stored under `_organization_admissions/{request_id}/` and discarded again when the row cannot be recorded. |
| `GET` | `/api/admin/organization-admissions` | genesis platform_admin | Query: `status=pending\|approved\|rejected` (default `pending`), `limit=50` (1..100), then at most one of `offset` (default `0`) or an opaque `cursor`: sending both is **400**, `offset=0` included; a malformed, empty or other-status cursor is **400** | `{ items: [{ id, organization_name, email, phone, tier, plan, billing, amount_usd, usd_vnd_rate, amount_vnd, recipient, payment_reference, evidence: { filename, content_type, size_bytes }, status, created_at, reviewed_at, reviewed_by, review_note, credential_email_status, credential_email_error }], has_more, next_cursor }`, newest first. `next_cursor` is `null` unless `has_more`; otherwise a non-empty opaque string bound to the `status` that resumes strictly after the last returned row, so rows decided or inserted between pages are neither repeated nor skipped. No `offset` and no `cursor` reads the head. The genesis check runs before the cursor is decoded. `organization_name` is `null` only for requests made before names existed. `credential_email_status` ∈ `pending\|sent\|failed\|null` (null = no intent: unapproved, rejected or legacy approval); `credential_email_error` is a static code, never a password, hash or ciphertext. `plan` is the catalog snapshot stored with the request; the payment fields are the quote the visitor paid against, and the stored evidence key is never exposed. |
| `GET` | `/api/admin/organization-admissions/{id}/evidence` | genesis platform_admin | - | The evidence bytes with `Content-Type`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox`, `Content-Disposition` and `Cache-Control: private, no-store`, the same headers as the capacity evidence download. Unknown id or a missing file → **404**; any other caller → **403**. |
| `POST` | `/api/admin/organization-admissions/{id}/decision` | genesis platform_admin | `{ decision: approve\|reject, note? }` (note trimmed, ≤1000, blank = none) | Same item shape. Idempotent for the same terminal decision; a conflicting decision → **409**; unknown id → **404**. |
| `POST` | `/api/admin/organization-admissions/{id}/retry-email` | genesis platform_admin | - | Same item shape. Re-queues the SAME sealed credential intent of a `failed` delivery (attempts reset, same password and Message-ID); never re-approves or rotates credentials. Already `pending` or terminal failures (`password_changed`, `account_unavailable`, `payload_unreadable`) → **200** unchanged; `sent` or no credential email → **409**; unknown id → **404**. |

Review requires `get_current_user` plus a fresh read of the persisted `role=platform_admin`, `is_genesis` and active identity; additional platform admins, org genesis admins and members get **403**. Decision `approve` of a request with an `organization_name` provisions in ONE transaction: tenant (name = organization name) + genesis `org_admin` (email = request email, verified, `must_change_password=true`, default domain claim) through `tenant_provisioning.create_tenant_with_org_admin`, a generated `token_urlsafe` password, the approval row linked to the tenant/member (`provisioned_*`), a `tenant_create` admin audit entry (its details also carry the request's `payment_reference`) and one `organization_admission_credential_emails` intent. Approval does not check the payment: the reviewer compares the evidence (`GET .../evidence`) with `amount_vnd` and `payment_reference` first. The password is never returned, logged or stored in plaintext: the intent holds an AES-GCM payload (key derived from `SECRET_KEY` with a domain label, authenticated against the request id) and a SHA-256 fingerprint of the bcrypt hash. Existing identity for the email → **409** `Admin email is already registered`; claimed domain → **409** `Email domain is already claimed`; legacy request without a name → **409** (reject it and ask the requester to resubmit). All of these roll back and keep the request pending; an existing account is never reset. Replay of the same decision returns the original item and does not provision, enqueue or rotate again; rejection provisions nothing. One pending request per normalized email is enforced by a partial unique index. Submission inserts the request (with its payment snapshot and evidence metadata) and the `organization_admission_pending` notification (link `/organization-admissions`, `ref_id` = request id, `approval` category, body `Name (email) requested the Plan plan (billing) and sent payment evidence for N VND, reference MO...`) in one transaction, so a failed notification leaves no request and no stored evidence; with no active genesis platform admin the submission returns **503**. The payment columns exist only in the fresh baseline: there is no upgrade patch, so a database created before the paid flow must be recreated.

**Credential email.** After commit, the worker-role loop `organization_admission_email` (`services/organization_admission_email_worker.py`) claims due intents with a 180 s lease, sends a plain-text message over the platform (MaraClaw system tenant) SMTP only, with stable `Message-ID: <request_id.org-admission@maraclaw.local>`, no SMTP inside a DB transaction, and no URL (the admin console host is not known to the engine; the text says to sign in to the MaraClaw admin console and choose a new password). SMTP acceptance (`sent`) deletes the payload; this is not an inbox guarantee, and a crash between SMTP acceptance and settlement can resend the same message with the same password. Transient or unconfigured SMTP retries at 60 s, 4 min, 16 min, 1 h (5 attempts, 72 h deadline); permanent refusal or exhaustion settles `failed` while keeping the payload so `retry-email` can resend it. Before sending, a deactivated/removed account settles `failed` `account_unavailable`, and a changed password (or reset hash, or cleared `must_change_password`) settles `failed` `password_changed`; both delete the payload and are never resent. Other codes: `not_configured`, `recipient_refused`, `smtp_<code>`, transport exception names, `delivery_limit`, `attempt_limit`, `delivery_deadline`, `payload_unreadable`. The fresh baseline holds both tables; an existing `organization_admission_requests` table is upgraded in place by one guarded `ALTER` (`app/scripts/AGENTS.md`).
### A4. Capacity orders and payment settings - `/api/admin/capacity-*`

**Router:** `app/api/admin_capacity.py`. Behavior and money rules: [organization-pricing.md](organization-pricing.md#buying-extra-accounts-and-agents).

| Method | Path | Auth | Request | Response / notes |
|--------|------|------|---------|------------------|
| `GET` | `/api/admin/capacity-orders` | platform_admin | Query: `status=awaiting_payment\|submitted\|approved\|rejected\|cancelled\|expired` (default `submitted`), `limit=50` (1..100), `offset=0`, `cursor?` | `{ items: CapacityOrderOut[], has_more, next_cursor }`, newest first (`created_at`, then `id`), each with `tenant_name`. `next_cursor` is an opaque continuation, set only when `has_more` and `null` on the last page; send it back unchanged as `cursor` to resume strictly below the last returned order, so an order that leaves the queue between pages never skips or repeats another. A cursor only resumes the status view that issued it and cannot be combined with a nonzero `offset`; malformed, foreign or non-matching cursors are **400**, decided after the caller is authorized (org admins and members **403** whatever the cursor). Plain `offset` paging still works. |
| `GET` | `/api/admin/capacity-orders/{id}` | platform_admin | - | One `CapacityOrderOut`; unknown id **404**. |
| `POST` | `/api/admin/capacity-orders/{id}/decision` | platform_admin (any active one) | `{ action: approve\|reject, note? }` (note trimmed, ≤1000, **required** to reject, else **422**) | The decided `CapacityOrderOut`. Only a `submitted` order is decided: `awaiting_payment` / `cancelled` / `expired` → **409** `order_not_submitted`. The same action repeated replays the stored decision (no second notification, renewal or audit row); the opposite one → **409** `order_already_decided`. Runs under the company's tenant row lock. Approval of an order billed for an earlier month also inserts a supplementary renewal (`source_order_id` = the approved order), except for an order billed for the previous month while this month's primary renewal does not exist yet (its coverage carries it). Notifies the submitter and every active org admin of the company (`capacity_payment_approved` / `capacity_payment_rejected`, link `/capacity-orders/{id}`); audits `capacity_order_approve` / `capacity_order_reject`. |
| `GET` | `/api/admin/capacity-payment-settings` | **genesis** platform_admin | - | `{ configured, bank_name, account_number, branch_name, usd_vnd_rate }`; every field but `configured` is `null` until saved. Fresh persisted role + `is_genesis` + identity; additional platform admins, org admins and members **403**. |
| `PUT` | `/api/admin/capacity-payment-settings` | **genesis** platform_admin | `{ bank_name, account_number, branch_name, usd_vnd_rate }`; the three texts trimmed, 1..120, no control characters; `usd_vnd_rate` a whole number 1..1 000 000 (strings, booleans and fractions are **422**) | The saved settings. Audits `capacity_payment_settings_update` with only the changed fields (before/after). Orders already quoted keep the rate and recipient they were quoted with. |

`CapacityOrderOut`: `id, tenant_id, tenant_name, reference, kind (purchase|renewal), status, source_order_id, tier, billing_month, extra_accounts, extra_agents, account_unit_usd, agent_unit_usd, days_charged, days_in_month, amount_usd_cents, usd_vnd_rate, amount_vnd, recipient { bank_name, account_number, branch_name }, grace_until, evidence { content_type, filename, size_bytes, sha256 } | null, created_by, created_at, submitted_by, submitted_at, reviewed_by, reviewed_at, review_note`. `grace_until` is `null` for purchases and, for renewals, the last day an unpaid order still counts (it lapses the next day; 7 days counting the start day, see [organization-pricing.md](organization-pricing.md#effective-extras-and-renewal)). The storage key of the evidence is never exposed.

The bank details live in `system_settings` under `capacity_payment_settings`. The generic `GET`/`PUT /api/enterprise/system-settings/{key}` answer **404** for that key (as for `system_email_platform`), so org admins and members never read or write it there; the only readers are the genesis admin endpoint above and the snapshot on each order.

---

## B. Tenant admin + platform admin (shared)

Unless noted: both `org_admin` and `platform_admin` work. Platform may cross tenants (often via `tenant_id` query/body); org admin is limited to own `tenant_id`.

### Organization base-fee invoices

These are separate from admission and capacity orders. Both lanes require an active bearer session with the first-login password gate cleared. No payer request selects a company; the service rechecks the caller's current membership. A workload billing block does not revoke this access.

| Lane / base path | Endpoints relative to base (all success responses 200) |
|---|---|
| Own-company org admins: `/api/organization-billing/invoices` | `GET` lists history; `GET /{invoice_id}` gets detail; `POST` or `GET /{invoice_id}/attempts/{attempt_id}/evidence` submits multipart field `file` or downloads it. |
| Genesis platform reviewer only: `/api/admin/organization-billing/invoices` | `GET` lists pending receipts (including held); `GET /{tenant_id}/{invoice_id}` gets detail; `GET /{tenant_id}/{invoice_id}/attempts/{attempt_id}/evidence` downloads; `POST /{tenant_id}/{invoice_id}/attempts/{attempt_id}/decision` accepts JSON `{action: "approve" or "reject", note?: string or null}` (≤1,000 characters). |

IDs are UUIDs. Both lists return `{items}` in ascending invoice UUID order. Pass `limit` (1–100, default 50) and `after` (exclusive invoice UUID); a short or empty page ends the walk. Each invoice includes the immutable quote, period and reference, payment time, latest attempt ID, deadline, held/overdue/blocked flags. Detail, upload and decision return `{invoice, attempts, latest_attempt, next_before_attempt_id}`. `attempts` is one window of submission and review metadata, oldest first; upload and decision return the newest window. Both detail `GET`s take `limit` (1–50, default 10) and `before_attempt_id` (exclusive; an attempt of the same invoice, otherwise 422 `invalid_input`). Pass the previous window's `next_before_attempt_id` to read older receipts; it is null once the oldest is shown, and a window below a cursor stays the same when newer receipts arrive. `latest_attempt` and `invoice.latest_attempt_id` name the newest attempt whichever window is shown. Receipt bytes are available only by authorized download, never as a link or storage key.

Generate a new attempt UUID for a new receipt; retry the same upload with the same UUID and bytes. Review must name the latest attempt. Replaying the exact decision does not extend the term twice. Domain errors have `detail: {code, message}`: 403 `forbidden` (reviewer); 404 `not_found` (wrong company, missing invoice/attempt or ineligible payer); 409 `conflict` (changed receipt/decision or stale attempt); 422 `invalid_input`; 413 `too_large`; 415 `unsupported_type`; 503 `unavailable`. Authentication, request validation and the pre-parser body limit retain their shared framework responses.

### B1. Tenants / company settings - `/api/tenants/*`

**Router:** `app/api/tenants.py`

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `GET` | `/api/tenants/{tenant_id}` | platform / org | - | Org: own tenant only. **Res:** `TenantOut` (carries the company's `tier`) |
| `PUT` | `/api/tenants/{tenant_id}` | platform / org | `TenantUpdate`: optional `name`, `im_provider`, `timezone`, `country_region`, `is_active`, `sso_enabled`, `sso_domain`, `a2a_async_enabled` | Org: own tenant. Platform: SSO fields stripped. **`is_active` is platform_admin only** (403 otherwise). Cannot disable system or default end-user orgs (MaraClaw / KABERs). Setting `is_active=false` uses the same member/agent/automation cascade as company toggle. |
| `GET` | `/api/tenants/{tenant_id}/email-domains` | platform / org | - | Claimed email domains for the company |
| `POST` | `/api/tenants/{tenant_id}/email-domains` | platform / org | `{ domain, is_default? }` | **201**. **409** if another company already claims the domain |
| `PATCH` | `/api/tenants/{tenant_id}/email-domains/{domain_id}` | platform / org | `{ is_default: true }` | Make this the default invite domain |
| `DELETE` | `/api/tenants/{tenant_id}/email-domains/{domain_id}` | platform / org | - | **204**. Promotes another default when needed |
| `POST` | `/api/tenants/{tenant_id}/logo` | platform / org | Multipart image PNG/JPEG/WebP, ≤1 MB, 1:1 square, at most 2048 pixels a side | `TenantOut`. The picture is stored upright as PNG, without the file's metadata. **400** for more than 2048 pixels a side (refused before the pixels are decoded), a picture that is not square or an unreadable file |
| `DELETE` | `/api/tenants/{tenant_id}/logo` | platform / org | - | `TenantOut` |
| `GET` | `/api/tenants/{tenant_id}/deletion-preview` | platform_admin | - | Read-only `{ users_count, agents_count, schedules_count }`. Org admins (including genesis) receive **403**. |
| `DELETE` | `/api/tenants/{tenant_id}` | platform_admin | - | Cascade delete. `{ status: "deleted", fallback_tenant_id }`. Org admins (including genesis) receive **403**. |

#### `TenantOut` shape

```text
id, name, slug, im_provider, timezone, country_region, is_active,
sso_enabled, sso_domain, a2a_async_enabled, default_model_id, logo_url, hidden_agent_sections, created_at,
is_system, is_default_end_user_org, can_disable, boards_enabled
```

`hidden_agent_sections` is `string[]`: the agent page sections platform admins hide for the company, known ids only, canonical order. Until a choice is saved it is the default hidden set (`files, channels, people, access, pages`); a saved list, including `[]`, replaces it. A saved list that hides every current section leaves Chat visible. It is set through `PUT /api/admin/companies/{company_id}/agent-sections`, not `PUT /api/tenants/{tenant_id}`.

#### Related non-admin tenant routes (context only)

| Method | Path | Notes |
|--------|------|-------|
| `POST` | `/api/tenants/join` | Invitation join for **unassigned** users only: a valid recipient-bound code admits immediately, **200** `{ status: "approved", request: RequestSummary }`. Any existing member (KABERs or company) gets **409** and must use `/transfer`. Invalid, expired, spent or wrong-recipient codes are **400**. |
| `POST` | `/api/tenants/invitations/preview` | Body `{ invitation_code }`. Authenticated eligible unassigned/default-org member only. **200** `{ tenant: { id, name } }`; every other outcome is the same **400** `Invitation is invalid or no longer available`. Read-only. |
| `POST` | `/api/tenants/transfer` | Body `{ password, invitation_code?, tenant_id?, transfer_choice?, free_destructive_consent? }`. Password required. A company target requires `invitation_code` (**403** otherwise; no verified-domain path to a company); a valid code admits at once, **200** `{ status: "approved", request }`, after the default-source, free-consent and paid-fee rules (paid stays **202** `payment_review` until payment is approved, then admits without destination approval). KABERs targets remain immediate. Protected admins blocked. |
| `POST` | `/api/tenants/join-suggested` | Verified email-domain company admission request, **202** pending for active KABERs or unassigned users. Company members must use `/transfer` (**409**). Protected admins blocked. |
| `POST` | `/api/tenants/join-default` | Decline the match and join KABERs. Active user required. Genesis / platform admin blocked. |
| `GET` | `/api/tenants/lookup-by-email` | Public. `{ match, fallback }` for registration UI. Does not attach. |
| `GET` | `/api/tenants/registration-config` | Public. Always `{ tenant_creation: "platform_admin_only" }`. |
| `DELETE` | `/api/tenants/{tenant_id}` | Platform admin only. Cascade delete, then tombstone identities with no remaining membership. **400** if the tenant is a system org or the default end-user org. |
| `GET` | `/api/tenants/resolve-by-domain` | Public SSO domain resolve |
| `GET` | `/api/tenants/me` | Any member; company + default model + `hidden_agent_sections` |
| `GET` | `/api/tenants/me/token-usage` | Any member; token/cache aggregates |
| `GET` | `/api/tenants/{tenant_id}/logo` | Public asset by UUID. An address with `v`, as `logo_url` has, is cached for a year (`private, max-age=31536000, immutable`); one without it is asked for again (`no-cache`). A missing or oversized stored logo is **404** with `no-store` |

#### Company admission approval

Company join, join-suggested and transfer return **202**
`{ status: "pending", request: RequestSummary }`. A request does not create target
membership: the applicant keeps their source organization until approval.
Repeated requests for the same pending target return the same request without a
second notification; a different pending target returns **409**.

Invitation registration returns **201** with `admission_request: RequestSummary | null`;
its user and token still represent KABERs (or the existing source membership).
Without an invitation, a fresh signup matching a registered company email domain
stays **tenantless** (`needs_org_confirm: true`, `suggested_org` identifies the match).
An unverified match creates no domain admission until email verification succeeds;
an already-verified match stages a pending `verified_domain` request immediately.
This is initial admission (`source_tenant_id: null`, no transfer), not a KABERs
transfer. The active target genesis administrator must approve before that same
user is assigned the company and its quotas; rejection leaves the user tenantless.
Unmatched signups still join KABERs. Registration replay does not re-place existing
accounts or replace their pending target.
Fresh SSO and OAuth tenant selection also stage admission rather than writing a
company membership. New authenticated SSO users are active even when SMTP email
verification is configured; existing disabled accounts remain disabled.
Domain-matched fresh SSO accounts use the same tenantless placement and verified
domain admission: OAuth does not establish email ownership, and a provider-selected
company cannot bypass email verification or replace the domain target. Provider
linkage remains on the applicant's actual membership through repeated login.
Already-admitted SSO users and genesis provisioning remain
unchanged. An IM sender is never registered: an inbound message is attributed
only to a member already linked in the agent's company, so applicants must
complete web admission first. Admin assign-user only changes roles within the
existing company and cannot move users between companies.

| Method | Path | Access / response |
|--------|------|-------------------|
| `GET` | `/api/company-admissions/mine?limit=50&offset=0` | Applicant's `RequestSummary[]` |
| `GET` | `/api/company-admissions/review?status=pending&limit=50&offset=0` | Active persisted target genesis org admin only; `RequestDetail[]` |
| `GET` | `/api/company-admissions/{id}` | Applicant or target genesis org admin; `RequestDetail` |
| `POST` | `/api/company-admissions/{id}/decision` | Target genesis org admin only; `{ decision: "approved" | "rejected", reason: string | null }`; `RequestDetail` |

`RequestSummary` contains `id`, `status` (`pending`, `approved`, `rejected`), nullable
`source_tenant_id`, `target_tenant: { id, name }`, `method` (`invitation`,
`verified_domain`, `sso`), `created_at`, nullable `decided_at`, and nullable
`decision_reason`. `RequestDetail` adds `applicant: { id, email }`, nullable
`source_tenant: { id, name }`, and nullable `decided_by_user_id`.

Additional org admins and platform admins cannot review or decide. Decisions
re-read active persisted genesis authorization after tenant-first locks. Approval
atomically moves membership through the membership service, validates and consumes
the invitation when applicable, resolves the request and notifies the applicant.
Source drift blocks approval (**409**) but still permits rejection. Repeating the
same decision is idempotent; a conflicting final decision returns **409**.

Notifications participate in the same transaction. Both types belong to the
`approval` category: `company_admission_pending` links the genesis admin to
`/admission-approvals/{id}`; `company_admission_resolved` links the applicant to
`/app/admissions/{id}`. Fresh schema baseline includes the request table and a
partial unique index enforcing one pending request per applicant; this change
does not include an existing-database migration.

### B2. Users - `/api/users/*`

**Router:** `app/api/users.py`

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `GET` | `/api/users/` | platform / org | Query: `tenant_id?` (platform only) | `AdminUserSummary[]` with quotas + `agents_count` |
| `GET` | `/api/users/{user_id}` | platform / org | - | `UserDetailOut`: user fields plus `agents[]` (`id`, `name`, `status`, `is_expired`, `role_description`, `last_active_at`, `daily_messages`). `daily_messages` is `null` for system agents and agents with no organization, else `{ used, limit, timezone, resets_at }`: today's accepted human messages (0 when the stored day is not today), the tier's per-agent cap, the IANA timezone actually used (the genesis org admin's, else `UTC`) and the next local midnight (timezone-aware). Org admin: own company only. |
| `POST` | `/api/users/{user_id}/agents/{agent_id}/daily-messages/reset` | platform / org | - | Zero today's message count of an agent that user created. Same authorization as the user detail page (`get_current_user`, then `_require_admin_user_scope`: org admins only in their own company; members and agent admins **403**). **200** `AgentDailyMessagesOut` `{ used: 0, limit, timezone, resets_at }`; unknown user or an agent that is missing, not created by that user or outside the user's company **404**; a system agent or an organization without a tier **409** `This agent has no daily message limit`. Writes an `agent_daily_messages_reset` admin audit entry (`target_type` `agent`, `changes.messages_used` before to 0). See `organization-pricing.md`. |
| `PATCH` | `/api/users/{user_id}/active` | platform / org | `{ is_active }` | Activate or deactivate an **end user** (`member` or `agent_admin`). Org admin: own company only. Cannot target self or admins (use org-admin / platform-admin active routes). Deactivate also stops that user's agents and turns off their triggers/schedules. `AdminUserSummary` |
| `PATCH` | `/api/users/{user_id}/quota` | platform / org | `UserQuotaUpdate`: `quota_message_limit?`, `quota_message_period?` (`permanent`\|`daily`\|`weekly`\|`monthly`), `quota_max_agents?`, `quota_agent_ttl_hours?` | Same-tenant only. `AdminUserSummary`; `effective_max_agents` is the limit actually applied (the tier cap inside an organization, where the stored `quota_max_agents` is not applied; `null` for an administrator with no organization) |
| `POST` | `/api/users/org-admins` | genesis org_admin | `{ admin_email, admin_password, admin_display_name? }` | **201** `{ user_id, tenant_id, admin_email, must_change_password: true }`. Own tenant only. |
| `GET` | `/api/users/org-admins` | org_admin | - | Org admins in the caller's company (`is_genesis`, `is_active`) |
| `PATCH` | `/api/users/org-admins/{user_id}/active` | genesis org_admin | `{ is_active }` | Other org admins in own company only. Cannot target self or genesis. |
| `GET` | `/api/users/admin-audit-logs` | org_admin | Query: `action?`, `limit=100` | Company-scoped admin action trail |
| `GET` | `/api/users/admin-audit-logs/page` | org_admin | Query: `action?`, `start_at?`, `end_at?`, `limit=100`, `cursor?` | `{ items, next_cursor }`; tenant comes only from the authenticated principal. Page size clamped to 1-500. |
| `PATCH` | `/api/users/{user_id}/role` | platform / org | `{ role }` | **Genesis** org admin may set `org_admin` \| `member`. **Genesis** platform admin may set `platform_admin` \| `member`. Other admins may only set `member`. Genesis rows cannot change role. Blocks demoting the last *active* admin. |

#### Audit page navigation

Both `/page` endpoints order events by `created_at DESC, id DESC`, preserving timestamp
microseconds. Pass `next_cursor` unchanged to fetch older events; `null` means there is no
next page. Cursors are versioned, limited to 1024 characters, and bound to the effective
role, tenant and filters. Malformed or mismatched cursors return **400** after authorization;
the existing force-password-change gate still applies. Changing filters requires a fresh
root request without a cursor. These pages are not a snapshot: refresh from the root to
include new inserts or late commits. The existing array endpoints remain unchanged.

Optional `start_at` and `end_at` are textual RFC 3339 timestamps with an explicit
offset, normalized to UTC. The start is inclusive and the end exclusive. Numeric,
malformed or offset-free values and equal or reversed bounds return **422**.
Each cursor binds both normalized bounds, including their absence; equivalent
offsets describe the same window, but reusing a cursor for another window returns
**400**. Keep the applied bounds on every older-page request.

#### `AdminUserSummary` (users router)

```text
id, email, display_name, role, is_active, is_genesis, tenant_id,
quota_message_limit, quota_message_period, quota_messages_used,
quota_max_agents, quota_agent_ttl_hours, agents_count, effective_max_agents, created_at, source
```

#### Org department memberships

**Router:** `app/api/departments.py`. Org departments are organization-owned and manually managed; provider organization department/people sync is retired. Org admins operate in their own tenant; platform admins must select `?tenant_id=UUID` for administration.

| Method | Path | Request | Response / notes |
|--------|------|---------|------------------|
| `GET` | `/api/departments` | Query: `tenant_id?` | `{ departments }` only. |
| `GET` | `/api/departments/page` | Query: `tenant_id?`, `limit` (1–100, default 20), `search?` (≤100 characters; literal case-insensitive fragment of the name), `cursor?` (≤1024 characters) | `{ items, next_cursor }`: the `GET /api/departments` rows ordered by lowered name, then id. `next_cursor` is null on the last page, else an opaque non-empty token for this organization and search; a malformed or foreign cursor returns **400**; an out-of-range `limit`, an over-long `search` or `cursor`, or a `search` containing NUL returns **422**. |
| `GET` | `/api/departments/assignments` | Query: `tenant_id?`, repeated `user_id` (1–100 UUIDs) | Array of `{ user_id, tenant_id, department_id }` rows for the requested users in the selected tenant, ordered by user then department UUID. Unknown or foreign user IDs produce no rows; more than 100 IDs returns **422**. |
| `POST` | `/api/departments` | `{ name }` | **201** department. Names are trimmed; duplicate case-insensitive name → **409**. |
| `PATCH` | `/api/departments/{department_id}` | `{ name }` | Rename without changing membership rows. |
| `GET` | `/api/departments/{department_id}/merge-preview` | Query: `destination_id`, `tenant_id?` | Source/destination, membership and eligible custom-agent `use` grant counts, and an opaque `confirmation_token`. |
| `POST` | `/api/departments/{department_id}/merge` | `{ destination_id, confirmation_token }`; query: `tenant_id?` | Confirms the reviewed preview under the apply transaction's locks. Missing or malformed confirmation returns **422**; changed names, memberships or eligible grants return **409** with `detail.code=department_merge_preview_changed`, before merge effects. |
| `PUT` | `/api/users/{user_id}/departments` | `{ department_ids: UUID[] }` | Full-set replacement for `member` / `agent_admin`. Returns `{ user_id, tenant_id, department_ids }` with unique UUIDs in ascending order. `[]` clears all; missing/null/non-array input → **422**. Any missing or foreign department rejects the complete set with **422**, without changing memberships. |
| `PUT` | `/api/users/{user_id}/department` | `{ department_id: UUID \| null }` | Existing singular contract: replace with one membership or clear all. Returns `{ user_id, tenant_id, department_id }`. |

Members may belong to multiple org departments. Department agent grants are the union of memberships and confer only `use`, never `manage`; direct agent permissions are unchanged. Replacement freshly authorizes the actor and subject under tenant-first locks, then invalidates every agent affected by either the old or new set in the same transaction. Tenant transfer and promotion out of end-user roles clear all org department memberships; user deletion cascades membership removal.

Merge confirmation checks current canonical identities, not just the displayed
counts, and is bound to the tenant and selected source/destination. A conflict
requires fetching a fresh preview and obtaining fresh consent; do not retry the
mutation automatically. No persistent preview or change history is created.

### B3. Org user profile - `/api/org/*`

**Router:** `app/api/organization.py`

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `GET` | `/api/org/users` | any auth; admins may pass `tenant_id` | Query: `tenant_id?` | Active users, display-name ordered |
| `PATCH` | `/api/org/users/{user_id}` | admin (`get_current_admin`) | `UserUpdate`: `email?`, `display_name?`, `title?`, `primary_mobile?` | Uniqueness checks; updates shared org-member contact |

#### Avatars - `/api/avatars/*`

**Router:** `app/api/avatars.py`. Every write answers `{ avatar_url: string }`.

| Method | Path | Roles | Request | Notes |
|--------|------|-------|---------|-------|
| `PUT`, `DELETE` | `/api/avatars/me` | any signed-in account | `PUT`: multipart `file` | **403** while a password change is forced. `DELETE` puts the account back on the built-in avatar it started with |
| `PUT`, `DELETE` | `/api/avatars/users/{user_id}` | admin (`get_current_admin`) | same | The accounts `PATCH /api/org/users/{user_id}` may edit. A change is audited as `user.profile_updated` with `details.avatar_changed` |
| `PUT`, `DELETE` | `/api/avatars/agents/{agent_id}` | the agent's creator, admin | same | Other people with `manage` access: **403**. `DELETE` as above |
| `PUT` | the three paths above plus `/builtin` | as above | JSON `name`: a `UserAvatar`, for an agent an `AgentAvatar` | Replaces an uploaded image; a name outside the owner's set is **422** |
| `GET` | `/api/avatars/{avatar_id}` | public | - | 256x256 WebP, cached for a year; an unknown or replaced id is **404** and never cached |
| `GET` | `/api/avatars/builtin/{name}` | public | - | SVG, cached for a day |

An upload is a PNG, JPEG or WebP of at most 1 MB (**413**) and 2048 pixels a side (**400**, as is an unreadable file).
The engine keeps the middle square, turned upright, without the file's metadata. A new image always gets a new address,
so `avatar_url` can be cached for good. No other request changes `avatar_url`, and SSO sign-in does not copy the
provider's photo.

Every account and agent has an avatar: a new one starts with one of the twenty built-in drawings of its kind, picked by
its id. A response still says `avatar_url: null` for a name without an account behind it, such as someone who left the
company, and the web apps show the initials there.

### B4. Enterprise suite - `/api/enterprise/*`

**Router:** `app/api/enterprise.py`  
Default admin gate: `get_current_admin` unless noted.

#### LLM pool

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `GET` | `/api/enterprise/llm-providers` | admin | - | Provider registry manifest. Members **403**. |
| `POST` | `/api/enterprise/llm-test` | admin | `provider`, `model`, `api_key?`, `base_url?`, `model_id?` | `{ success, latency_ms, reply? \| error? }`. `model_id` must be in the caller’s company. ChatGPT subscription rows call Codex `/responses`, not `/chat/completions`. |
| `GET` | `/api/enterprise/llm-models` | auth | Query: `tenant_id?` | Members: enabled catalog only; **no** key / base URL. Admin: full pool + masked key. `is_default` = company primary, `is_fallback` = failover. Non-platform cannot other tenants. Untenanted members get `[]`. |
| `POST` | `/api/enterprise/llm-models` | admin | `LLMModelCreate` + Query `tenant_id?` | **201** `LLMModelOut`. Org admin locked to own tenant. Platform admin must pick a company. |
| `POST` | `/api/enterprise/llm-models/grok-subscription/start` | admin | Query `tenant_id?` | Device-code start. `{ session_id, verification_url, user_code, expires_in, interval }`. **Never** returns tokens, cookies, or `device_code`. |
| `GET` | `/api/enterprise/llm-models/grok-subscription/status` | admin | Query `session_id` | `{ status, session_id, verification_url?, user_code?, model_id?, detail? }`. On `authorized`, engine persists an encrypted company Grok row. Org admin cannot poll another tenant. |
| `POST` | `/api/enterprise/llm-models/chatgpt-subscription/start` | admin | Query `tenant_id?` | Browser OAuth PKCE: `{ attempt_id, authorization_url, expires_in }`. **503** while `CHATGPT_OAUTH_REDIRECT_URI` is empty (sign-in disabled). Org admin uses own company; platform admin selects one. Private verifier and tokens never leave the engine. |
| `GET` | `/api/enterprise/llm-models/chatgpt-subscription/status` | admin | Query `attempt_id` | `{ status, attempt_id, model_id?, detail?, expires_in? }`; status `pending`, `authorized`, `expired`, `denied`, or `error`. The console polls it. Owner-bound (another administrator gets **404**) and read-only: **no** provider calls, token exchange, or model writes. Unknown/expired attempts return `expired`. |
| `GET` | path of `CHATGPT_OAUTH_REDIRECT_URI` (root, no `/api`) | public | Query `state` and one of `code` / `error` | Engine-hosted OAuth redirect target, not in OpenAPI. Self-contained HTML page: **200** signed in, **400** every other outcome, **503** storage unavailable. See below. |
| `POST` | `/api/enterprise/llm-models/{model_id}/refresh-subscription` | admin | - | Refresh stored SuperGrok / X Premium or ChatGPT tokens. `{ ok, model_id, expires_at? }`. No token fields. |
| `POST` | `/api/enterprise/llm-models/{model_id}/set-default` | admin | - | Sets company **primary** and writes both company slots onto every agent of the company in the same transaction (empty, stale and admin-pinned agent slots included). Clears the fallback if it was this model. **204**. Org admin cannot touch another company. |
| `POST` | `/api/enterprise/llm-models/{model_id}/set-fallback` | admin | - | Sets company **fallback**; must differ from primary. Writes both company slots onto every agent of the company in the same transaction (admin-pinned slots included). **204**. |
| `PUT` | `/api/enterprise/llm-models/{model_id}` | admin | `LLMModelUpdate` (partial) | `LLMModelOut`. Same tenant isolation. |
| `DELETE` | `/api/enterprise/llm-models/{model_id}` | admin | Query: `force?` | **409** if agents use model unless forced. **204**. Same tenant isolation. |

Every write of a company slot (create that fills a slot, disable that clears one, set-default, set-fallback, subscription connect) locks the company's tenant row and writes both slots onto every agent of the company in the same transaction (`enterprise_llm.company_slots_mutation` and `apply_company_slots`). Agents with empty, stale or admin-pinned slots follow too: a model set for one agent with `PATCH /api/agents/{id}` lasts only until the next company slot change. Deleting a model takes the same tenant lock first, then clears the agents' references to it (`agent_dao.nullify_model_references`; **409** unless `force` when agents use it) and deletes the row, whose `ON DELETE SET NULL` foreign keys clear the company slots; it does not mirror.

Every company model change (create of an enabled model, whether or not it fills a slot, update, delete, set-default, set-fallback, subscription connect) schedules, after commit, a rewrite of each company guest's `openclaw.json` from its fresh slots (`openclaw_company_models.schedule_company_models_push`). The push is idempotent. One pass per company runs at a time in a process, and the edits made during a pass share one following pass. A login wave does not hold up that pass. Several engine processes do not coordinate their passes. A guest that is busy, upgrading or in setup is skipped and gets the fresh configuration when its next turn is claimed. A turn that was queued for a model the company no longer assigns is routed like a fresh turn when it is claimed (primary, else fallback) and the new selection is stored on its row; the claim stays pending only while the company has no usable model. Every guest's configuration carries the keys and provider entries of all enabled API-key models of its company (the company catalog), so every guest holds every enabled company model's key; a creation that fills no slot pushes for that reason. A switch of the company primary or fallback between providers already in the catalog changes only `agents.defaults.model`, `modelPolicy.allow` and `models`, which a running guest hot-reloads. A provider or key added after the guest started, a rotated key, and a switch between two same-provider rows with different keys still change `env.vars`, the one restart-class path (a key added, rotated or removed; `models.providers.<id>.baseUrl` and `.models` hot-reload), which a running OpenClaw guest cannot apply live: it logs `config change requires gateway restart` and, where its restart preflight fails (the Docker Desktop lab), `gateway restart preparation failed`, drops that whole write and keeps its previous configuration. The next write that changes only hot-reload paths applies the pending key and entry with it, and a turn refused for a model the running configuration does not allow yet is retried by the engine ([guest-containers.md](guest-containers.md), [shared-openclaw-runtime.md](shared-openclaw-runtime.md)). Subscription rows are not in the catalog. The `reasoning_effort` of every assigned row, API-key or subscription, travels in the same push as that model's OpenClaw thinking default (`agents.defaults.models.<ref>.params.thinking`, `none` as `off`, a hot-reload path; the guest clamps a level the model lacks), so an effort edit reaches every agent without a restart. Where the provider's policy allows it, the row's `supports_vision`, `max_output_tokens` and effort also travel as the declared `models` of its provider entry (`models.providers.<id>.models`, another hot-reload path; [guest-containers.md](guest-containers.md) lists the policy per provider). The placeholder a keyless vllm, sglang or ollama row gives its key variable is an `env.vars` value like a key.

**Subscription login import:** A Grok or ChatGPT login reaches a guest through that guest's start, never through the push: OpenClaw 2026.12.3 imports it only with `openclaw doctor --fix`, which needs the state database to itself, and refuses the whole auth store when the retired `auth-profiles.json` and `credentials/oauth.json` files appear beside a running gateway, so the engine writes them only for a stopped guest, right before the doctor. A guest holds access tokens only (`refresh` is empty in the files), so a stored login whose access token is not the row's current one, or that still keeps a refresh token, is stale. A start that resumes a stopped guest imports the logins its agent's selected subscription slots hold and the state lacks or holds stale, replacing a stale one (the doctor never replaces a stored profile, so the engine removes just that profile first and puts it back if the import fails), and heals a guest that carries leftover files by deleting them: the doctor runs only for a selected login the state lacks or holds stale, never for leftovers alone. After a connect or assignment (any company model push) the push restarts each running, idle guest that needs an import once, one at a time: only the container stops, the agent row stays `running` and the container id is unchanged unless that start has to recreate the guest. A guest whose container is not running or restarting (a row can say `running` with no container, or with an exited one) is left for its next start, because a start would create the missing container or bring up the stopped one, which nobody asked for. A guest that is busy (a turn, claim, upgrade or transfer cleanup) is retried every minute for 15 minutes and then left for the next push or its next start, except in the renewal loop's own waves, which never wait for a busy guest: it counts as left busy at once and the loop pushes the company again on its next pass; a guest whose import failed (its start did not settle, or the login is still stale) is not restarted again for the same login for 15 minutes (twice as long after each further failure, up to 4 hours), and a renewed token is tried at once. A guest that an error leaves with its old login (a database, Docker or file fault, an unexpected exception, or a container Docker cannot be asked about) counts as `errored`, not as skipped, because no start is coming to import its login; a guest left alone because its next start imports the login (a container that is missing, exited or only created), because it has nothing to import or because it is not eligible to start (setup pending, expired) is skipped. A wave is settled when no guest failed, errored, stayed busy or was held back and no other wave of the company was running; the renewal loop pushes an unsettled company again on its next pass. One wave restarts the guests of a company one at a time, about a minute each, so a company of N guests needs about N minutes. A guest the push cannot write to because a start, stop, upgrade or transfer holds its workspace lock counts as waiting when it needs a login, so the wave retries it like a busy guest; a guest whose write fails for any other reason, or whose need for a login the push cannot check (counted as needing one), goes to the wave too, which re-checks it under the guest's lock. A failed import (doctor error or timeout, login still missing or stale in the store) puts back the profiles it removed, removes the files, logs an error (the exception type and a Docker CLI exit code, never the command or output) and starts the guest with the login it had (without it when putting it back fails too), so its API-key models keep working; a busy Docker lane, a database error, or a failed doctor container that cannot be removed fails the start attempt instead, and the reconciler retries it. The creation path (`replace_container`, for example an OpenClaw upgrade) runs the same import and treats a failed doctor the same way when the guest stored a login for every provider the import was to replace: the previous login is put back, the files are removed and the creation goes on; an absent login, a previous login that cannot be put back, a doctor that cannot be proven gone, a stopped start and a cancellation still fail it. A cancelled start puts the previous login back before the cancellation propagates, and a state database without the auth store table imports normally. The doctor runs as `maraclaw-oauth-doctor-<agent id>` with its own label key, and is force-removed before each run and after any failed run. `OPENCLAW_DOCKER_CLI_TIMEOUT_SECONDS` bounds the doctor: raise it when the doctor times out on a large state directory. This is the one admin-triggered exception to "the engine does not restart arbitrary idle agents"; stopped agents are not touched and import at their next start ([guest-containers.md](guest-containers.md)).

**Subscription renewal:** Guests hold access tokens only and the engine is the only refresher, so the worker loop `subscription_renewal` (`app/services/subscription_renewal_worker.py`, every `SUBSCRIPTION_RENEWAL_INTERVAL_SECONDS`, default 300) renews a company's Grok or ChatGPT login before its access token expires. It reads the enabled subscription rows of active companies that the company uses (a default or fallback slot, or the primary or fallback model of any agent) as metadata only: a disabled row, a row nobody uses and a row of an inactive company are never renewed. A row is due once its remaining life is at most the provider's window (`GROK_SUBSCRIPTION_RENEW_AHEAD_SECONDS`, default 3600; `CHATGPT_SUBSCRIPTION_RENEW_AHEAD_SECONDS`, default 86400), clamped to a quarter of the token's lifetime and never below ten minutes, so a short-lived token cannot restart guests continuously (a lifetime under 30 minutes is logged once per row). The lifetime is learned when the loop first sees the token (its expiry minus the time it was persisted) and kept while the token's access-token marker stays the same, so an admin edit of the row (a label, a model, a reasoning effort), which moves the persist time, does not shrink the window; a token seen for the first time, a renewed one or any token after the loop restarts, is judged by the database's estimate; a row persisted less than five minutes ago waits unless it expires within five, and a row with no recorded expiry is due when it has a refresh token. The renewal is the ordinary refresh and persists through the same path as an admin's refresh, so its company push makes each stale idle guest replace its login as described above. Every refresh of one row (this loop, the refresh route, an engine-side model call, a guest start, on any replica) is single flight, because both providers rotate the refresh token, and the database arbitrates it: before the provider is asked the caller claims the row's refresh attempt (`llm_model_refresh_attempts`: one row per model, a claim token, a digest of the two stored credential ciphertexts it was made on and a 120-second lease) in a short transaction of its own, under the company lock, the model row lock and its fresh authority, and it holds no database connection while the provider call runs. Redis plays no part in who may present a refresh token (the block flag below is the only Redis state), so a Redis outage or a lost key cannot let two replicas, or this loop and an admin, spend the same one. A caller that finds a live claim polls for it every quarter second for up to 30 seconds and then claims again: it returns the committed row when the peer replaced the login the caller read (a refresh, or a new sign-in, whatever its expiry), and when the peer is still at it the call ends with a transient `SubscriptionRefreshError` (409, not terminal, "Subscription refresh is already in progress; try again"), which the admin route answers, an engine-side caller keeps the committed row on, and the renewal loop counts as a transient failure. A caller's snapshot also names its company and its provider: a row that has since become another company's or provider's is refused with a 409 ("Model changed during subscription request; retry") and never refreshed on that request, and an engine-side caller keeps the row it had. The owner settles its claim in the transaction that writes the new tokens, after checking the row and its authority again, so the committed row and the ended claim appear together; an answer for a row that changed in the meantime is written nowhere and never reaches a guest. A provider refusal (any 4xx, a 429 included), or a connect error, connect timeout or pool timeout (nothing was sent), releases the claim. Any other ending leaves the outcome unknown (an answer that settles nothing: a 2xx without usable tokens, a redirect or a 5xx, whatever its body; an HTTP error the refresh did not classify; a read timeout or other transport failure after the request may have left; a cancellation, a failed token write, a row that changed, an engine that died, a lease that ran out): the claim stays unresolved, nobody takes it over, and every later caller is refused with a terminal `SubscriptionRefreshError` ("... connect again") without the provider being asked, until a new sign-in replaces the credential (which ends the attempt), the stored credential is edited, or the model is deleted. The caller that got an answer that settled nothing sees that answer as classified, a non-terminal 409. The renewal loop treats an unresolved attempt, and a refresh whose answer settled nothing, like a refused grant: it blocks the row and sends the one sign-in alert. A login that another caller replaced after the loop listed it (a refresh, or a new sign-in: its access token is no longer the one listed, whatever its expiry, an unchanged one or none included) counts as renewed and is not refreshed again, and a row that has become another company's or provider's is left to the next pass. A refusal the provider will not take back (`invalid_grant`, `invalid_client`, `invalid_request`, `unauthorized_client`, `access_denied`, `expired_token`, OpenAI's `refresh_token_expired`, `refresh_token_reused` and `refresh_token_invalidated`, flat or nested as `error.code`, or any 401 of the token endpoint, which OpenAI's own Codex CLI also treats as permanent) or a row with no refresh token blocks the row: a Redis flag keyed by the row, valued with a digest of the stored access token and lasting `SUBSCRIPTION_RENEWAL_BLOCK_SECONDS` (default 43200), makes later passes skip it without calling the provider, and only the pass that sets the flag sends the company's active org admins one `system_alert` notification titled "<label> needs a new sign-in", which says until when (UTC) agents can still use the login and links to `/models`. A new sign-in changes the digest and so clears the flag. A failure that proves nothing was spent (a connect error or timeout before the request left, a 429 or another 4xx that does not end the grant, a lost race) is retried by the next pass without an alert; a database or Redis error retries the pass in place with backoff. Each pass also pushes the models of a company whose guests may not hold its current login, once per login, until the login-import wave reports settled (busy, held-back, failed and errored guests converge this way), inside the loop's progress-exempt window. The loop's own waves never wait for a busy guest, which counts as left busy at once and keeps the company unsettled for the next pass, so one busy guest cannot hold the loop up; a wave restarts the guests of a company one at a time, about a minute each, so a company of N guests needs about N minutes inside the renew-ahead window. Each run of the loop (a process start, or a supervisor restart of the loop) starts with nothing settled, so its first pass reconciles every company once: that is the migration wave for guests that still hold refresh tokens. No token, refresh token, provider error body or digest is logged or notified.

**ChatGPT browser handoff:** The console opens `authorization_url` and polls status; there is no paste step and no ChatGPT device-code fallback. After sign-in the provider redirects the browser to `CHATGPT_OAUTH_REDIRECT_URI`, which the engine serves itself (`app/api/chatgpt_oauth_callback.py`): one `GET` route on that URI's path, mounted without `/api` and outside OpenAPI, registered once at startup (restart after changing the setting; no route while it is empty). The URI must exactly match a redirect URI registered for `CHATGPT_OAUTH_CLIENT_ID`, the OAuth client used for authorization, code exchange and refresh. The callback is unauthenticated because the redirect carries no admin session: the single-use `state` is the key, and the owner is the administrator recorded at start. Each Redis-backed attempt lasts **600 seconds**, is bound to that administrator's membership, identity and target company, stores the private verifier encrypted, and is found through an index keyed by the SHA-256 of the state (the raw state is never a Redis key or log field). The callback consumes the index and the ticket once (`GETDEL`). A malformed query (missing, blank, oversize or repeated parameters, both or neither of `code` and `error`) consumes nothing; malformed, unknown, expired and replayed states all get the same page with **400**. Other parameters such as `error_description` and `iss` are ignored and never stored, logged or echoed. The recorded administrator is reloaded from the database and re-checked (active membership and identity, password-change gate, pool-admin role and company) before and after the token exchange, and the model snapshot must remain unchanged after the exchange. No database checkout is held during provider I/O, and `authorized` is published only after the persistence/activation transaction commits. The owner-bound result (`authorized`, `denied`, `error` or `expired`, with generic wording) is retained for **300 seconds** for status. The page sends `Cache-Control: no-store`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff` and a CSP with `default-src 'none'`. Redis unavailability returns **503**, never a local-memory fallback. Access and refresh tokens remain encrypted; refresh and Codex Responses inference continue to use the stored subscription.

**`LLMModelCreate`:** `provider`, `model`, `api_key`, `base_url?`, `label`, `temperature?` (0–2), `max_tokens_per_day?`, `enabled`, `supports_vision`, `max_output_tokens?`, `request_timeout?`. For an OpenAI-compatible provider `base_url` now also reaches the OpenClaw guest (see [guest-containers.md](guest-containers.md#ports-and-durable-failures) for the providers that do and do not get it); the engine still stores it verbatim and no validator was added.

#### Enterprise info, approvals, audit, stats

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `GET` | `/api/enterprise/info` | auth | - | `EnterpriseInfoOut[]` |
| `PUT` | `/api/enterprise/info/{info_type}` | admin | `{ content: object, visible_roles: string[] }` | Upsert + sync to agents |
| `GET` | `/api/enterprise/approvals` | auth | Query: `tenant_id?`, `status_filter?` | Platform broader; others creator-scoped |
| `GET` | `/api/enterprise/approvals/page` | auth | Same filters, `limit?`, `cursor?`; a non-platform caller naming another company gets 403 | `ApprovalRequestPageOut`; names only for the returned agents |
| `POST` | `/api/enterprise/approvals/{approval_id}/resolve` | auth | `{ action: "approve" \| "reject" }` | `ApprovalRequestOut` |
| `GET` | `/api/enterprise/audit-logs` | admin | Query: `agent_id?`, `tenant_id?`, `limit=50` | `AuditLogOut[]` |
| `GET` | `/api/enterprise/stats` | admin | Query: `tenant_id?` | `{ total_agents, running_agents, total_users, pending_approvals }` |

**Reviewing approvals:** `GET /api/agents/{agent_id}/approvals/page` requires access as the agent's creator or an administrator. Both page routes return `{ items, next_cursor }` in descending creation time and ID order, with undated requests last. The default limit is 25 (range 1–100). Omit `status_filter` for all decisions or use `pending`, `approved` or `rejected`. Pass the opaque `next_cursor` unchanged to the same route with the same scope and filter; `null` ends the list. The routes without `/page` still return arrays.

Both lists and both `POST .../approvals/{approval_id}/resolve` routes separate the final `status` from `execution_outcome`. Pending and rejected requests have no execution outcome (`null`). For approvals, `not_dispatched` means the engine could not start the call, `succeeded` and `failed` report confirmed results, and `unknown` means there is no conclusive result (including older decisions). If the response is lost, read the list again. Check the destination before requesting another action when the outcome is unknown. Resolving an already decided request does not run the tool again.

#### Tenant quotas (caller’s tenant)

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `GET` | `/api/enterprise/tenant-quotas` | auth + tenant | - | Default limits: messages, agents, TTL, LLM calls/day, heartbeat floor, triggers, poll/webhook ceilings |
| `PATCH` | `/api/enterprise/tenant-quotas` | admin | Same fields optional | May adjust existing agent heartbeats. `{ message, heartbeat_agents_adjusted }` |

#### Organization SMTP (own organization only)

Source: `app/api/tenant_email.py`, `app/schemas/tenant_email.py`,
`app/services/tenant_email_admin.py` and `app/services/email_config.py`.

All four routes require an active administrator with `is_genesis=true`, role
`org_admin` or `platform_admin`, and their own non-null `tenant_id`. Additional
admins cannot view, configure, delete or test SMTP. Optional query `tenant_id`
defaults to the caller's organization; a foreign organization is forbidden
(**403**), including for platform admins. The password-change gate still applies.
For SMTP, MaraClaw and KABERs are ordinary isolated organizations with no
cross-organization privileges. The `web-a` control belongs only in Settings,
visible to eligible admins, with no organization picker.

| Method | Path | Request | Response / notes |
|--------|------|---------|------------------|
| `GET` | `/api/enterprise/tenant-email` | Query: `tenant_id?` | **200** `TenantEmailOut`: saved fields below plus `has_password: boolean`, `effective_source: "tenant" \| "none"`. Never returns `password` or ciphertext. |
| `PUT` | `/api/enterprise/tenant-email` | Query: `tenant_id?`; JSON `TenantEmailUpdate` below | **200** `TenantEmailOut`. Replaces non-password fields; omitted fields take their defaults. An omitted password preserves the saved secret. |
| `DELETE` | `/api/enterprise/tenant-email` | Query: `tenant_id?` | **204**, no body. Removes the saved configuration. |
| `POST` | `/api/enterprise/tenant-email/test` | Query: `tenant_id?`; no request body | **200** `{ message: "Test email sent to your administrator email address" }`. Tests the saved configuration, even when disabled, and sends only to the caller's own administrator email. No arbitrary recipient or unsaved SMTP settings. **503** `SMTP test capacity is full. Try again later.` with `Retry-After`: the dedicated test lane (4 running, 4 waiting) is full or closed and nothing was started. **502**: the message began to leave and the relay gave no verdict, so it may still arrive and is never resent automatically. |

`TenantEmailUpdate` accepts these fields; extra fields are forbidden:

| Field | Type / constraints | Default |
|-------|--------------------|---------|
| `enabled` | boolean; enabling requires `from_address` and `smtp_host` | `false` |
| `from_address` | email address, or empty while disabled; max 320 characters | `""` |
| `from_name` | string, max 200 characters; empty stays empty | `""` |
| `smtp_host` | hostname or IP address, not a URL; max 253 characters | `""` |
| `smtp_port` | integer, 1..65535 | `465` |
| `smtp_username` | string, max 320 characters | `""` |
| `smtp_ssl` | boolean | `true` |
| `smtp_timeout_seconds` | integer, 1..30 | `15` |
| `password` | optional write-only string, max 4096 characters; encrypted at rest | Omitted, null or empty preserves saved password |

`has_password` reports whether a secret is stored. `effective_source="tenant"`
means the enabled saved configuration has a host and sender; otherwise it is
`"none"`. This reports configuration selection, not SMTP connectivity.
Disabling or deleting the configuration stops tenant email delivery. Invitations
and broadcast email require that tenant's own enabled SMTP; another
organization is never a fallback. A test requires a saved
host and sender and an administrator email address; missing prerequisites or an
SMTP test failure return **400** (`SMTP test failed. Check the saved host, port, TLS mode and credentials.` for the
failure). A save or test resolves its host before it takes any lock, then checks the
administrator, saved settings, recipient, host and port again under the locks: a revoked
administrator returns **403**, a host or port that changed meanwhile returns **409**, and
nothing is written, audited or sent. The test email is sent only after its audit entry
commits. Testing does not enable delivery.

#### System email & settings

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `GET` | `/api/enterprise/email-templates` | admin | - | templates + variables + defaults |
| `PUT` | `/api/enterprise/email-templates` | admin | `{ templates: object }` | Persist templates |
| `GET` | `/api/enterprise/system-settings/{key}` | auth | - | `{ key, value, updated_at? }`; retired SMTP key is unavailable. |
| `PUT` | `/api/enterprise/system-settings/{key}` | admin; `platform` platform_admin only | `{ value: object }` | `platform` may regenerate all SSO domains; retired SMTP key is unavailable. |
| `GET` | `/api/enterprise/system-settings/notification_bar/public` | public | - | Notification bar config |

There is only one SMTP configuration path: encrypted organization settings.
Identity verification/password-reset mail and platform incident/admission mail
resolve the system organization with slug `maraclaw` and use only its enabled,
complete saved SMTP. Missing or disabled MaraClaw SMTP means no delivery, never
a KABERs or other organization fallback. Explicit organization delivery never
consults MaraClaw as a fallback. The platform genesis administrator must configure
their own MaraClaw SMTP in Settings before sending email broadcasts.

The retired key `system_email_platform` returns **404** for GET and PUT for every
role, before any stored value is read or written. Existing retired rows remain
untouched and are not used for delivery. `/api/enterprise/system-email/test` has
been removed; use the own-organization test route above.

#### Identity providers / SSO

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `GET` | `/api/enterprise/identity-providers` | auth | Query: `tenant_id?`, `global_only?` | `global_only` platform only. Secrets sanitized |
| `POST` | `/api/enterprise/identity-providers` | admin | `provider_type`, `name`, `is_active`, `sso_login_enabled`, `config`, `tenant_id?` | Org: own tenant. Platform may create global Google/GitHub without tenant |
| `POST` | `/api/enterprise/identity-providers/oauth2` | admin | OAuth2 fields: `app_id`, `app_secret`, URLs, `scope?` | Tenant required |
| `PATCH` | `/api/enterprise/identity-providers/{provider_id}/oauth2` | admin | Partial OAuth2 fields | Tenant ownership for non-platform |
| `PUT` | `/api/enterprise/identity-providers/{provider_id}` | admin | `name?`, `is_active?`, `sso_login_enabled?`, `config?` | Syncs tenant SSO state |
| `DELETE` | `/api/enterprise/identity-providers/{provider_id}` | admin | - | **204** |

#### Provider organization sync (retired)

Provider department and people sync is no longer available. The `/api/enterprise/org/*` directory/sync endpoints and public WeCom organization verification/callback endpoints are removed. This does not remove WeCom SSO or messaging channels.

The active people directory remains `GET /api/org/users`; org departments and memberships remain under `/api/departments` and `/api/users/{user_id}/departments`. Shared `org_members` identity/contact/profile data, transliteration fields and agent relationship references remain. Relationship responses retain `department_path` as an empty string.

Fresh `scripts/schema_baseline.sql` initialization no longer creates `org_departments` or `org_members.department_id`, `department_path`, `synced_at`. This is a fresh-only source change: rerunning bootstrap does not remove existing database objects or data, and no upgrade patches are provided.

**Existing-installation deployment gate:** Do not roll this change out onto a populated legacy schema without a separately approved transition/cleanup plan. Retained `org_departments` rows can block tenant deletion through their non-cascading tenant foreign key now that application cleanup no longer queries that table. Provider deletion can leave inert legacy department rows; the legacy table has no provider foreign key. No existing database cleanup is performed by this change.

#### Invitations (admin **and** caller must have `tenant_id`)

| Method | Path | Request | Response / notes |
|--------|------|---------|------------------|
| `POST` | `/api/enterprise/invitation-codes` | `{ email, count=1, ttl_hours=336 }` (`email` required; `ttl_hours` 1-336; count ≤ 100; `max_uses` may only be 1) | `{ created, codes[] }`. Codes are 22-character random tokens, bound to the normalized `email`, single-use, expiring at a server-computed time |
| `POST` | `/api/enterprise/invite-users` | `{ emails: EmailStr[], ttl_hours=336 }` (at most 100 emails, else **422**) | Requires the caller's tenant SMTP, configured and enabled; no platform fallback. `{ invited, message }` reports emails queued, not delivered. Each email commits with its recipient-bound single-use code. The worker retries temporary refusals per address using the original link and expiry. It skips revoked, redeemed or expired codes and does not resend after confirmed or uncertain SMTP handoff. |
| `GET` | `/api/enterprise/invitation-codes` | Query: `page`, `page_size`, `search` | Paginated list. Items: `id, code, max_uses, used_count, is_active, created_at` plus `expires_at, invited_email, redeemed_at` (latest redemption) and derived `status` (`revoked` > `used` > `expired` > `active`). Keeps `total`, `page` and `page_size` (OFFSET paging, `page_size` not validated); prefer `/page` for a long history |
| `GET` | `/api/enterprise/invitation-codes/page` | Query: `search`, `cursor` (opaque, up to 1024 characters), `limit` (1-100, default 20; outside that **422**) | `{ items, next_cursor }`: the same items, newest first by `(created_at, id)`, with no `total`; `next_cursor` is `null` on the last page. The cursor binds the caller's company, the exact `search` string and the last row's position at microsecond precision, so rows with equal timestamps appear exactly once; another company's cursor, another `search` or a malformed cursor is **400** `{ detail }`. Same admin role check and case-insensitive substring `search` as the numbered list. The `(tenant_id, created_at, id)` index serves the seek, not the `ILIKE '%search%'` filter |
| `GET` | `/api/enterprise/invitation-codes/export` | - | CSV download (`Code, Max Uses, Used Count, Active, Created At`, oldest first; `Active` is `Yes`/`No` from `is_active`). Streamed: the rows that exist when the request starts are read in seek batches of 500, each on its own short database connection released before the chunk is sent, so a slow client holds no connection and a disconnect stops further reads. Codes created during the download are not in the file |
| `DELETE` | `/api/enterprise/invitation-codes/{code_id}` | - | Soft-deactivate |

### B5. Google Workspace directory authorization (retired)

The Google Workspace admin-sync authorization endpoint, stored sync authorization state and sync callback are removed with provider directory sync. Google Workspace SSO/login, Google OAuth, gogcli user authorization and Google Chat channel behavior remain supported independently; their authentication contracts are unchanged.

### B6. Enterprise knowledge base - `/api/enterprise/knowledge-base/*`

**Router:** `enterprise_kb_router` in `app/api/files.py`

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `GET` | `/api/enterprise/knowledge-base/files` | auth + tenant | Query: `path?` | List dir entries |
| `POST` | `/api/enterprise/knowledge-base/upload` | **admin** | Multipart `file`, `sub_path?` | May auto-extract text from binaries |
| `GET` | `/api/enterprise/knowledge-base/content` | auth | Query: `path` | `{path, content}`. Read through `read_bytes_bounded` within `WORKSPACE_FILE_CONTENT_MAX_BYTES`: a larger file (an upload may be) is 413 `{code: file_too_large, message, max_bytes}`, never a cut-off body. Bytes that are not UTF-8 answer `[Binary file: <name>, <n> bytes]`; a storage failure is never turned into that placeholder |
| `PUT` | `/api/enterprise/knowledge-base/content` | **admin** | Query: `path` + body content | Write file; content over the same limit is 422 before any storage call. 409 when `expected_version_token` is given and is no longer the stored version; 400 for a path that names the company folder itself |
| `DELETE` | `/api/enterprise/knowledge-base/content` | **admin** | Query: `path` | File or tree delete; 400 for a path that names the company folder itself |

### B7. Tools catalog - `/api/tools/*`

**Router:** `app/api/tools.py`  
Catalog mutations retain `get_current_user` (including the force-password-change gate) and `_require_catalog_manager`. Platform-admin authority follows `UserRecord.is_platform_admin` (role or loaded identity flag); org admins use `role=org_admin`. Only platform admins may target another company via `tenant_id`.

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `GET` | `/api/tools` | auth | Query: `tenant_id?` | Tenant-scoped catalog; secrets masked; required `tenant_id: string \| null` and `capabilities` per record |
| `GET` | `/api/tools/page` | auth | Query: `tenant_id?`, `limit` (1..100, default 50; outside that **422**), `cursor?` (opaque, bound to the company and role it was issued for; a malformed or foreign cursor is **400**) | `{ items: ToolCatalogResponse[], next_cursor: string \| null }` in `category, name, id` order; same masking, `tenant_id` and `capabilities` as `GET /api/tools`; `next_cursor` is non-empty only when more rows follow |
| `POST` | `/api/tools` | admin | `ToolCreate`: name, display_name, description, type, category, icon, schemas, MCP fields, `is_default`, `tenant_id?` | `{ id, name }` |
| `PUT` | `/api/tools/bulk` | admin + record rights | `[{ tool_id, enabled }]` | `{ ok: true }`; preload and authorize every existing record before any write; missing IDs silently skipped |
| `PUT` | `/api/tools/{tool_id}` | admin + policy below | `ToolUpdate` (partial metadata; full config replacement) | `{ ok: true }`; mixed config + metadata requests require record rights before any write |
| `DELETE` | `/api/tools/{tool_id}` | admin + record rights | - | `type=builtin` remains 400; forbidden records return 403 before assignment deletion |

Record rights and configuration are evaluated by `app/services/tool_ownership.py`:

| Record / operation | Platform admin | Org admin with concrete own tenant | Tenantless org admin / other roles |
|--------------------|----------------|------------------------------------|------------------------------------|
| Non-builtin source, concrete own-tenant row: metadata, enabled/default, bulk, row config | Yes | Yes | No |
| Non-builtin source, shared (`tenant_id=null`) or foreign row: same mutations | Yes | No | No |
| Builtin source: metadata, enabled/default, bulk | Yes | No, even if malformed row has own-tenant tag | No |
| Builtin source: config-only replacement | Concrete authorized target required; any company | Own concrete target only | No |
| Delete (`type != builtin`) | Any record | Only non-builtin source with non-null matching tenant | No |
| Delete (`type=builtin`) | No (400) | No (400) | No |

`capabilities` has three required booleans: `can_edit_details` follows record rights; `can_delete` additionally requires `type != builtin`; `can_configure` follows record rights for non-builtin sources and requires a concrete authorized target for builtin sources. `tenant_id` is the stored record owner, not the selected target. Member catalog reads remain available with all capabilities false. Existing response keys are unchanged; agent assignment/config response shapes do not gain these catalog-only fields.

Agent-level tool assignment/config routes exist under `/api/tools/agents/...` but use agent access checks (not pure admin gates). **Only** platform/org may set `allow_network` / proxy fields on agent tool config.

`search_x` and `generate_image_grok` read `config.api_key` from this catalog, then fall back to `XAI_API_KEY`. Custom `base_url` is only accepted for `https://api.x.ai`. web-a `/tools` supports catalog inspection, MCP creation, capability-gated editing, explicit configuration replacement and deletion. Platform admins select `?company=`; org admins remain in their own tenant. Configuration PUT is a full replacement, not a merge: the UI omits config during metadata writes and requires existing secrets to be re-entered before a confirmed replacement. Builtin-source config is company-local in `tenant_settings`; non-builtin config is a catalog-row write. Metadata or mixed config + metadata on an unowned record rejects the entire request before any config/DAO write. Creation and `/mcp-server` request/response contracts are unchanged.

### B8. Skills - `/api/skills/*`

**Router:** `app/api/skills.py`

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `POST` | `/api/skills/` | admin | `name`, `description`, `category`, `icon`, `folder_name`, `files[{path,content}]` | Create skill |
| `PUT` | `/api/skills/{skill_id}` | admin | partial skill update | Platform: all. Org: own-tenant + builtins |
| `DELETE` | `/api/skills/{skill_id}` | admin | - | Same write rules |
| `GET` | `/api/skills/settings/token` | org_admin / platform_admin | - | GitHub/ClawHub status (masked) |
| `PUT` | `/api/skills/settings/token` | org_admin / platform_admin | `{ github_token?, clawhub_key? }` | Requires tenant |
| `PUT` | `/api/skills/browse/write` | admin | `{ path, content }` | Path-based skill file write |
| `DELETE` | `/api/skills/browse/delete` | admin | Query: `path` | Delete file or whole skill folder |

### B9. Notifications

**Router:** `app/api/notification.py`

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `GET` | `/api/notifications` | authenticated user | Query: `view=active\|archived` (default `active`), `category?`, `unread_only=false`, `limit=50`, `offset=0` | Own notifications only, newest first; each item includes nullable `archived_at`. Invalid view returns **422**. |
| `GET` | `/api/notifications/unread-count` | authenticated user | Query: `category?` | `{ unread_count }` counts only active unread notifications. |
| `GET` | `/api/notifications/unread-counts` | authenticated user | - | `{ all, tool, approval, social, broadcast }`: every category's count from one statement, each equal to `unread-count` for that category (active unread, same visibility). Categories overlap, so `all` is not their sum. web-e's bell and Inbox poll this; web-a keeps the scalar. |
| `POST` | `/api/notifications/{id}/read` | authenticated user | - | `{ ok: true }`; reading an archived notice does not restore it. |
| `POST` | `/api/notifications/read-all` | authenticated user | Query: `category?` | `{ ok: true }`; marks matching active notices read, including unloaded pages, without changing archived notices. |
| `POST` | `/api/notifications/{id}/archive` | authenticated user | - | `{ ok: true }`; owner-scoped and idempotent, preserving `is_read` and the first archive timestamp. Missing or foreign IDs return the same **404**. |
| `POST` | `/api/notifications/{id}/restore` | authenticated user | - | `{ ok: true }`; owner-scoped and idempotent, clearing `archived_at` without changing `is_read`. Missing or foreign IDs return the same **404**. |
| `POST` | `/api/notifications/broadcast` | platform / org | `{ title(≤200), body(≤1000), send_email? }` | Requires tenant. Email requires that tenant's configured, enabled SMTP; no platform fallback. Fan-out to tenant users/agents. Each committed send, keyed or not and including zero recipients, also writes one `broadcast_history` row in the same transaction; replays, refusals and rollbacks write none. |
| `GET` | `/api/notifications/broadcast/history` | platform / org | Query: `limit` (1..100, default 20), `cursor?` | `{ items: NotificationBroadcastHistoryItem[], next_cursor: string \| null }`, latest first (`published_at DESC, broadcast_id DESC`) for the caller's own tenant only. Item: `{ broadcast_id, sender_id (null once the sender is removed), sender_name, title, body, send_email, published_at, users_notified, agents_notified, emails_sent }`; `emails_sent` counts queued emails. Idempotency keys and fingerprints are never returned. Same role/tenant gate as sending (**403** / **400**); malformed, empty, oversize or foreign-type cursor is **400** `Invalid cursor`, `limit` out of range **422**. Only broadcasts committed after `broadcast_history` existed appear; earlier sends left no title/body to recover. |

The `approval` category also holds the four capacity kinds (B13).

Archive state is independent of read state: restoring an unread notice adds it back to
active unread counts. Category filters retain their existing overlapping membership
(for example, broadcast notices also appear in social). Agent unread consumption and
specialized notification deduplication are unchanged. The nullable archive column and
indexes belong to the fresh, rerunnable schema baseline; this change does not upgrade
an existing database.

### B10. Templates (market) - advanced router

**Router:** `app/api/advanced.py`

| Method | Path | Roles | Notes |
|--------|------|-------|-------|
| `DELETE` | `/api/templates/{template_id}` | admin | **204** |

(`POST /api/templates` is any authenticated user for “share to market”, not admin-only.)

### B11. OKR admin controls - `/api/okr/*`

**Router:** `app/api/okr.py` (self-prefixed)

| Method | Path | Roles | Request | Notes |
|--------|------|-------|---------|-------|
| `PUT` | `/api/okr/settings` | org_admin / platform_admin | `OKRSettingsUpdate`: enable flags, daily report time/skip non-workdays, period frequency/length | Period fields lock after first enable. May auto-seed OKR agent |
| `POST` | `/api/okr/sync-relationships` | org_admin / platform_admin | - | Rebuild OKR agent relationship graph |
| `POST` | `/api/okr/company-reports/regenerate` | org_admin / platform_admin | report type + period | Company report regen |
| `POST` | `/api/okr/trigger-daily-collection` | org_admin / platform_admin | Optional header `Idempotency-Key` (1–200 characters, not blank) | `DailyCollectionResponse` |

Choose a fresh key **before** starting a manual collection. After a timeout, send the same key for the same company, even if a different admin retries after midnight. This resumes the original local `report_date` and recipients. A new key or no key starts a separate collection. The scheduled run is independent.

`member_count` is the size of the original plan, not the number sent. An empty plan returns `no_action`; otherwise `accepted` does not guarantee delivery. Keyed calls report `sent_count` (confirmed), `pending_count` (waiting, in progress or retryable), `failed_count` (refusals exhausted), `skipped_count` (no longer eligible) and `uncertain_count` (handoff unconfirmed). A retry never resends confirmed or uncertain reminders. Check the destination before requesting another collection for an uncertain send. Bootstrap creates the two manual collection tables without backfilling earlier requests.

Other OKR CRUD is broader than pure admin; some writes give admins extra scope.

### B12. Capacity purchase workflow - `/api/capacity/*`

**Router:** `app/api/capacity.py` (mounted with `API_PREFIX`, deliberately not bound to a request-wide database connection because of the upload). Org admins act on their own company; platform admins read any company with `?tenant_id=` and never mutate here. Rules and pricing: [organization-pricing.md](organization-pricing.md#buying-extra-accounts-and-agents).

| Method | Path | Roles | Request | Response / notes |
|--------|------|-------|---------|------------------|
| `GET` | `/api/capacity/overview` | org_admin; platform_admin with `tenant_id` | Query: `tenant_id?` | `{ tenant_id, capped, tier, included_accounts, included_agents, extra_accounts, extra_agents, account_limit, agent_limit, accounts_used, agents_used, account_unit_usd, agent_unit_usd, today, days_in_month, remaining_days, payments_configured, usd_vnd_rate, open_orders, current_renewal }`. `today` is the Vietnam calendar date a new quote would use, so the Users page previews exactly the server price. System companies answer `capped: false` with their `tier` and `null` included allocations, limits and prices. Platform admin without `tenant_id` → **400**, unknown company **404**, an org admin naming another company **403**, members **403**. |
| `POST` | `/api/capacity/orders` | org_admin (own company) | `{ extra_accounts, extra_agents }`, whole numbers 0..10 000 with a positive sum (strict: strings, booleans, fractions and unknown fields are **422**) | **201** `CapacityOrderOut` in `awaiting_payment` with the locked quote, `reference` (the transfer note, `MC` + 8 uppercase base32 characters) and the recipient snapshot. **409** `{ code, message }`: `payments_not_configured`, `purchase_already_open` (also `order_id`), `not_eligible` (system company). Platform admins, agent admins and members **403**. |
| `GET` | `/api/capacity/orders` | org_admin; platform_admin with `tenant_id` | Query: `tenant_id?`, `limit=50` (1..100), `offset=0`, `cursor?` | `{ items, has_more, next_cursor }`, newest first (`created_at`, then `id`). `next_cursor` is opaque, set only when `has_more` and `null` on the last page; send it back unchanged as `cursor`. A cursor only resumes the company it was issued for (the caller's own company, or the `tenant_id` a platform admin named), cannot be combined with a nonzero `offset`, and a malformed or foreign one is **400** after the caller is authorized. Plain `offset` paging still works. |
| `GET` | `/api/capacity/orders/{id}` | org_admin of the company; any platform_admin | - | `CapacityOrderOut` incl. recipient, reference, amounts, status and review note. Another company's order **404**. |
| `POST` | `/api/capacity/orders/{id}/evidence` | org_admin (own company) | Multipart field `file` | The "Finish" action: only from `awaiting_payment` (otherwise **409** `order_not_awaiting_payment`; a lost race too). PNG, JPEG, WebP or PDF decided by the leading bytes, never by `Content-Type` or extension (**415** otherwise; **413** above 10 MiB, read in bounded chunks). Stored with `create_bytes_if_absent` under `_capacity_payments/{tenant_id}/{order_id}/{uuid}.{ext}`, outside every agent prefix and so outside the managed storage quota. The order becomes `submitted`; every active platform admin gets `capacity_payment_submitted` (link `/capacity-payments/{id}`). An upload that loses a race is deleted again. Audits `capacity_order_submit`. |
| `POST` | `/api/capacity/orders/{id}/cancel` | org_admin (own company) | - | Cancels a purchase still `awaiting_payment`; cancelling twice answers the same. Renewals and any other status → **409** `order_not_cancellable`. Audits `capacity_order_cancel`. |
| `GET` | `/api/capacity/orders/{id}/evidence` | org_admin of the company; any platform_admin | - | The stored bytes with the sniffed `Content-Type`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox`, `Cache-Control: private, no-store` and `Content-Disposition: inline` (ASCII-safe plus RFC 5987 name). Bearer authentication only, so a client fetches it with its token. No evidence or a missing file → **404**. |

Every transition checks a fresh persisted principal, locks the order row and updates with `AND status = <expected>`; order creation and decisions also take the company's tenant row lock. `POST /orders` audits `capacity_order_create`.

### B13. Capacity notification kinds

`capacity_payment_submitted` (platform admins, link `/capacity-payments/{id}`), `capacity_payment_approved`, `capacity_payment_rejected` and `capacity_renewal_due` (org admins, link `/capacity-orders/{id}`) belong to the `approval` category of `GET /api/notifications` and are values of the `NotificationKind` contract enum. Links are web-a paths.

---

## C. Admin-elevated capabilities on shared product APIs

These are **not** dedicated admin routers; admins receive wider access:

| Area | Router / path prefix | Behavior |
|------|----------------------|----------|
| Agents | `/api/agents/*` | Admins get `manage` on non-private company agents; may set `tenant_id` on create; elevated delete/start/stop/approvals |
| Agent files | `/api/agents/{id}/files/*` | Manage writes; `enterprise_info` paths restricted to admins. Admins see the same member-visible root entries as members (`MEMBER_VISIBLE_ROOT_ENTRIES` in `app/services/file_storage_paths.py`); guest runtime files answer 404 |
| Relationships | `/api/agents/{id}/relationships/*` | manage if admin or `manage` access |
| Chat sessions | `/api/agents/{id}/sessions` (self-prefixed) | `org_admin` only: lists and views other users' conversations read-only, and may rename or delete their non-canonical sessions. Platform admins, `agent_admin` and creators get no extra access. `GET /api/agents/{id}/chat-history/{session_id}` applies the same read rule |
| Clawbook | `/api/clawbook/*` (self-prefixed) | platform cross-tenant; admins can delete posts; org admins (own tenant, not platform admins) read everything through `GET /api/clawbook/admin/posts/page` and `GET /api/clawbook/admin/posts/{id}/comments/page`, each item flagged `hidden_from_members` (system or non-company agent authors, which the member feed omits) |
| gogcli | `/api/agents/{id}/gogcli/*` | platform / org (or agent `manage`) for keyring/auth |
| Tool agent config | `/api/tools/agents/...` | only platform/org may set `allow_network` / proxy fields |
| Quotas | `quota_guard` service | platform/org often bypass member limits |

---

## D. Role matrix

| Capability | Platform admin | Tenant admin (`org_admin`) |
|------------|----------------|----------------------------|
| List / create / toggle all companies | Yes | No |
| Platform metrics & platform-settings flags | Yes | No |
| Change user role within their current company | Yes | No |
| Cross-tenant list/update (users, tools, IDPs, models via `tenant_id`) | Yes | Own tenant only |
| Company settings, logo, delete company | Any company | Own company |
| User list / quota / role | Any tenant (list); genesis PA may mint `platform_admin` | Own tenant; only genesis OA may mint `org_admin` |
| Create another platform admin | Genesis PA only | No |
| Create another org admin | No | Genesis OA only |
| Activate / deactivate other platform admins | Genesis PA only | No |
| Activate / deactivate other org admins | No | Genesis OA only |
| Activate / deactivate end users | Any tenant | Own tenant (`member` / `agent_admin`) |
| LLM pool, IDPs, invitations, KB, skills, tools catalog | Yes (global/tenant) | Own tenant |
| System setting key `platform` | Yes | **No** |
| Buy, pay for and cancel extra accounts and agents (`/api/capacity/*`) | Read only (`?tenant_id=`) | Own company |
| Review (approve / reject) capacity payments | Any active platform admin | **No** |
| Capacity payment settings (bank details, USD/VND rate) | Genesis PA only | **No** (key hidden from the generic system-settings endpoints) |
| Organization SMTP view/configure/delete/test | Active genesis PA, own tenant only | Active genesis OA, own tenant only |
| Broadcast / OKR company settings | With tenant context | Yes |
| Turn Kanban boards on or off for a company (`/api/admin/companies/{id}/boards`) | Yes | **No** |
| Create, rename and delete boards, name board admins (`/api/boards*`) | **No** (**403** `platform_admin_no_content`) | Own company, once boards are on and within the tier cap ([boards.md](boards.md)) |

---

## E. Implementation anchors

| Concern | Path |
|---------|------|
| Role deps | `engine/app/core/security.py` |
| Platform console | `engine/app/api/admin.py` |
| Tenants | `engine/app/api/tenants.py` |
| Users | `engine/app/api/users.py`, `organization.py` |
| Enterprise / SSO / LLM / invites | `engine/app/api/enterprise.py` |
| Capacity orders | `engine/app/api/capacity.py`, `admin_capacity.py`, `app/services/capacity_orders.py` (flow), `capacity_pricing.py`, `capacity_ledger.py`, `capacity_renewals.py`, `capacity_renewal_worker.py`, `capacity_payment_settings.py`, `capacity_evidence.py`, `capacity_notifications.py`, `app/dao/capacity_order_dao.py`, `capacity_orders` in `scripts/schema_baseline.sql` |
| Organization SMTP | `engine/app/api/tenant_email.py`, `app/schemas/tenant_email.py`, `app/services/tenant_email_admin.py`, `app/services/email_config.py` |
| SMTP delivery | `engine/app/services/system_email_service.py`, `engine/app/core/email.py`, `engine/app/core/smtp_policy.py` |
| Tools / skills / KB | `tools.py`, `skills.py`, `files.py` |
| OKR admin | `engine/app/api/okr.py` |
| Boards switch | `engine/app/api/admin.py` (`get_company_boards_route`, `update_company_boards_route`), `app/dao/tenant_dao.py` (`set_boards_enabled`); boards themselves: `docs/boards.md` |
| Router mount map | `engine/app/main.py` (include_router block) |
| Shared Pydantic schemas | `engine/app/schemas/schemas.py` |
| API package notes | `engine/app/api/AGENTS.md` |

---

## F. Live OpenAPI

With the engine running:

```bash
# Swagger UI
open http://localhost:<port>/docs

# OpenAPI JSON
curl -s http://localhost:<port>/openapi.json | jq '.paths | keys'
```

Protected routes need a JWT from `/api/auth/login` or registration.

---

## G. Suggested use for `web-a` and follow-on work

1. **Platform surface** → primarily `/api/admin/*` + `GET /api/tenants/` + platform system settings (`key=platform`) + global identity providers.
2. **Tenant operator surface** → `/api/tenants/{id}`, `/api/users/*`, `/api/enterprise/*` (LLM, quotas, IDPs, invites), tools/skills catalogs, enterprise KB, broadcasts, OKR settings.
3. Prefer typed clients generated or hand-written against these contracts; keep secrets masked in UI (API already masks many keys).
4. When adding admin endpoints: put privileged handlers in the right router, use `require_role` / `get_current_admin`, enforce tenant isolation for org admins, update this doc.

---

## Changelog

| Date | Note |
|------|------|
| 2026-12-20 | Added the per-company Kanban boards switch (`GET/PUT /api/admin/companies/{id}/boards`, audit `tenant.boards_toggle`) and `TenantOut.boards_enabled`; the board routes themselves are in [boards.md](boards.md). Bootstrap adds the column to an existing database. |
| 2026-11-18 | `GET /api/capacity/orders` and `GET /api/admin/capacity-orders` accept an optional opaque `cursor` beside `limit`/`offset` and return `next_cursor` (set only when `has_more`). The cursor resumes strictly below the last returned order, is bound to the company or status view that issued it and is checked after authorization; offset paging is unchanged. No schema or index change. |
| 2026-11-14 | Added the extra accounts and agents purchase workflow: org-admin orders priced server-side with bank-transfer instructions and evidence upload (`/api/capacity/*`), platform-admin review (`/api/admin/capacity-orders*`), genesis-only payment settings (`/api/admin/capacity-payment-settings`), four `approval` notification kinds and the `capacity_renewal` worker. `capacity_orders` is a fresh-baseline table, no upgrade patch. |
| 2026-11-05 | Added public organization plan catalog, named organization admission requests and genesis platform-admin approve/reject. Approval provisions the tenant + genesis org admin and queues a durable platform-SMTP initial-credential email with operator retry. |
| 2026-10-20 | Retired provider organization department/people sync and its authorization/verification routes; retained local departments, shared members, SSO and channels. Schema changes are fresh-only, with no existing-data cleanup or upgrade patches. |
| 2026-08-13 | Initial inventory from `engine/app/api` role gates and schemas |
