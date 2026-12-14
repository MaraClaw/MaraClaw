# lib/ - engine clients

**Generated:** 2026-11-01 · Parent: `web-e/AGENTS.md`

## OVERVIEW

Engine HTTP/WS/storage layer. Pages never `fetch()`. New domain → new `*-api.ts`. Chat transport and transcript logic: [chat/AGENTS.md](./chat/AGENTS.md).

## STRUCTURE

| File | Owns |
|------|------|
| `api.ts` | `getApiBaseUrl` / `apiUrl` / `wsUrl`. Empty `VITE_API_BASE_URL` = same-origin. Rejects hostname `0.0.0.0`. |
| `http.ts` | Only fetch wrapper: `apiRequest`, `apiFormRequest`, `apiBinaryRequest`, `ApiError`, `formatApiDetail`, `userFacingRequestError`. Bearer unless `token` overridden. Owner fences cover headers/body awaits; current-owner 401 expires that session. JSON 204 → `undefined`. Binary previews stream with a 20 MiB cap, no-store and no redirects. A 429 or 503 `Retry-After` (seconds or HTTP-date, via `parseRetryAfter`; invalid values ignored) rides on `ApiError.retryAfterMs`; other statuses, including 401/403, never carry one. Every request has a deadline (`AbortSignal.timeout` joined to the caller's signal) covering headers and body: `DEFAULT_REQUEST_TIMEOUT_MS` (90 s, under the proxy's 120 s), binary reads `transferTimeoutMs(MAX_PREVIEW_BYTES)`, uploads pass `timeoutMs: transferTimeoutMs(file.size)`. Precedence: `StaleSessionError`, then the caller's abort reason, then `RequestTimeoutError` (shown and retryable; `userFacingRequestError` returns its translated message; never expires the session). Tests inject `deadline` through `createHttpClient(session, overrides)`. |
| `auth-storage.ts` | localStorage `maraclaw-enduser-token` |
| `retrying-import.ts` | `retryingImport` (one shared import; a rejection is forgotten so the next call imports again; used by `loadVietnamese` and `AuthProvider`'s auth client) and `retryingLazy` + `ChunkLoadError` for routed pages (see the routes guide). A route's `preload()` shares the route's pending import; a preload failure no rendered route was waiting for is swallowed and reported by `isSpeculativeImportFailure`, so `main.tsx` does not reload for it. |
| `workspace-prefetch.ts` | `prefetchAgentChat`: on a cold `/app/agents/:id/chat` link, AppShell starts the agent layout and chat chunks and the gates' reads (`myTenantOptions`, `admissionAccessOptions`, `onboardingStatusOptions`, `agentExistenceOptions`, `agentOptions`) in one call, on the owner's client, fenced by `scope.run`, through `queryClient.query(...).catch(noop)`. The gates still decide from their own queries. Never add the OpenClaw update check (its gate needs a fetch after mount), the session POST, history or the socket ticket. |
| `backoff.ts` | `jitteredBackoff`: half to all of a capped exponential delay; shared by the chat socket's reconnect and polling. |
| `poll-policy.ts` | `nextPollDelay`: the healthy cadence, then a jittered doubling backoff per consecutive failure, at least the server's `Retry-After`, never above `POLL_CEILING_MS` (60 s); `false` while the document is hidden. `queryPollInterval` adapts it to TanStack's `refetchInterval` (failure streak counted from `errorUpdateCount`, because `retry: false` keeps TanStack's own count at 1; `Retry-After` from the last `ApiError`). Visibility and randomness are injectable. |
| `poll-loop.ts` | `startPollLoop`: the same policy for timer loops outside TanStack (the busy-turn chat history refresh, the 2 s personal WhatsApp status and channel link code reads, where a failed read still ends the poll until the member refreshes). One request at a time, failures back off, idle while hidden, resumes at once when visible; a rejecting tick is a failed request. A hung `apiRequest` ends at its deadline, so the loop is never stuck running. |
| `engine-contracts.generated.ts` | Generated from `../engine/contracts/api-contract.json` by `npm run contracts:generate` (`contracts:check` in CI). Never hand-edit; adapters in `types/*` and `*-api.ts` import from it. |
| `auth-api.ts` | `/api/member/auth/*` for member login/register/SSO/current user; shared `/api/auth/*` for password/tickets/tenant selection and `/api/tenants/*` for join/switch/transfer. `joinDefaultOrg` and `transferOrg` live here; `lookupOrgByEmail` / `joinSuggestedOrg` are unused by pages. Public calls pass `token: null`. Not in the entry chunk: `AuthProvider` imports it on demand (`retryingImport`) for the stored-session check and login, so zod and the generated schemas download with it; the entry's session store, controller and provider use only the zod-free `types/auth-guards.ts`. |
| `invitations-api.ts` | `previewInvitation` (`POST /api/tenants/invitations/preview`, destination tenant only) and `joinInvitation` (`POST /api/tenants/join`); owner-fenced, the preview also signal-fenced. |
| `types/auth.ts` | Generated member DTO adapters: `UserOut`, `TokenResponse`, `RegisterInitResponse`, `MultiTenantResponse`, `JoinOrgResponse` (immediate token, pending or approved admission). Its structural guards (`isTokenResponse`, `sessionMustChangePassword`, …) live in the zod-free `types/auth-guards.ts`. Audience eligibility is enforced by the server. |
| `company-admissions-api.ts`, `types/company-admissions.ts` | Zod-parsed applicant request summaries/details from `/api/company-admissions/mine` (plus `/mine/page` for cursor pages) and `/:id`, with withdrawal; owner/signal-fenced. Pending join/transfer/register responses reuse the summary schema without installing target membership. |
| `admission-access.ts` | `hasPendingAdmission` walks pending admission pages (100 each) for a pending, non-transfer request from the current tenant; `admissionAccessOptions` polls it every 30 s while one is pending; `isAdmissionAccessPath` lists the routes a restricted session may open. |
| `agents-query.ts`, `agent-deletion-query.ts`, `schedule-run-query.ts` | Polled query options on `queryPollInterval`: `agentOptions` (30 s in chat or while a runtime loss shows, 404 retried briefly), `agentDeletionRequestsOptions` (30 s), `scheduleRunOptions` (2 s while a run is active; cancelling, lost access or a 403/404 stops it). |
| `company-transfers-api.ts`, `types/company-transfers.ts`, `format-money.ts` | Transfer quote (`/api/company-admissions/transfer-quote`), own transfer list/detail/withdraw under `/transfers`, and the paid/free choice, quote and payment-review schemas. `formatMoney` renders minor units. |
| `organization-admissions-api.ts` | Public organization creation (token `null`): `fetchOrganizationPlans`, `requestOrganizationQuote` (`POST /api/organization-admissions/quote`, stores nothing) and `submitOrganizationAdmission(quoteToken, file)` (multipart `POST /api/organization-admissions` through `apiFormRequest`; the generated acknowledgment schema parses the 202). `organizationQuoteFormSchema` is the landing form (phone country + national number → E.164, `billing`); `organizationRefusalCode` reads the `{code}` of an `ApiError` detail. |
| `organization-plans-api.ts` | `fetchOrganizationPlans` and `OrganizationPlan`, split out so the landing pricing section never pulls `libphonenumber-js/max`; the admission form (`organization-admission-form.tsx`) loads as a lazy chunk with `phone.ts`. |
| `organization-quote-storage.ts` | sessionStorage `maraclaw-organization-quote`: `storeOrganizationQuote`, `clearOrganizationQuote`, `readOrganizationQuote` (generated quote schema; drops malformed and expired quotes). |
| `organization-admission-errors.ts` | `organizationAdmissionErrorKey` (fixed translated message for 409 codes, 413, 415, 429), `isOrganizationQuoteLapsed` (400/410), and the receipt rules (`RECEIPT_ACCEPT`, `RECEIPT_MAX_BYTES`, `receiptFileProblem`). |
| `phone.ts` | Phone country options, `toE164` and `formatPhone` (international display, raw fallback) on `libphonenumber-js`. |
| `sso-storage.ts` | sessionStorage `maraclaw-sso-state` / `provider` / `intent`; stores the state `authorizeProvider` returns (server-issued, intent `sign_in` or `bind`), with owner-fenced consumption |
| `auth-highlights.ts` | AuthShell copy for forgot/reset/verify/sso. Login/register inline their own. |
| `workspace-api.ts` | Facade plus leftovers. Defines session create/rename/delete, files, skills, tools, relationships, approvals, metrics and revisions. Re-exports `agents-api.ts` (agents, permissions), `agent-work-api.ts` (tasks, focus, triggers), `onboarding-api.ts` (incl. `ONBOARDING_SKIP_KEY`), `channels-api.ts` (`CHANNEL_FIELDS`/`CHANNELS`) and `schedules-api.ts`; notifications live in `notifications-api.ts`. `mintFileDownloadTicket` uses Bearer-authenticated POST; `fileTicketUrl` builds a relative, same-origin redemption URL (does **not** use `apiUrl`). |
| `notifications-api.ts` | Zod-parsed notification pages and unread counts; single, all and selected read/unread/archive/restore requests under `/api/notifications`. Defines `unreadNotificationCounts` (`GET /api/notifications/unread-counts`, generated schema: every category's count in one read); web-e never calls the scalar `unread-count`. |
| `chat-sessions-api.ts`, `chat-sessions-query.ts` | Generated-schema parsing of `GET /api/agents/:id/sessions/page` (`scope`, `limit` 50, opaque `cursor`; the caller's own conversation leads the first page only; writability comes from `SessionOut.writable`) and the single-session lookup `GET /api/agents/:id/sessions/:sessionId`. Keys: chat `['sessions', agentId, scope]` (infinite; `all` is requested only for role `org_admin`, else `mine`), URL-opened lookup `['sessions', agentId, 'item', sessionId]`; `distinctSessions` drops ids a later page repeats. |
| `chat-history-api.ts`, `chat-history-query.ts` | Zod-parsed `GET /api/agents/:id/sessions/:id/messages/page` (50 rows, cursor; `has_more` must match `next_cursor`). Latest polls send the held revision and message boundary for unchanged, bounded delta, or reset replies. Deltas retain the earlier-page cursor; resets replace the retained range. Earlier pages are cached per revision/cursor and prepended; a cursor that fails to advance throws `ChatHistoryCursorError`. Retention past 500 rows checkpoints the latest page; a range still over budget afterwards is not re-checkpointed until a commit changes it (identity-keyed `WeakSet`), and failed or stale pages settle nothing. Merge rules: `chat/history.ts`. `workspace-api.listSessionMessages` (`limit=200`, no cursor) is unused. |
| `activity-api.ts` | Manager activity pages from `/api/agents/:id/activity/page` (limit 1-200, cursor, `action_type`, `no-store`). |
| `agent-lifecycle-api.ts`, `agent-lifecycle-policy.ts`, `agent-setup-api.ts`, `agent-deletion-api.ts` | Lifecycle status and optional-MCP retry, setup status/retry, expiry and deletion-request policy, and `/api/agent-deletion-requests`. |
| `agent-runtime-loss.ts` | Runtime-loss recovery: `runtimeLossRecovery` per loss reason and `classifyStartNewContainerError`. `success` is null for every recovery (both start routes answer 202, so an accepted start announces nothing; the dialog shows the pending start from the lifecycle `start` state, and a failure after the 202 reads from `start.last_failure_code`); `503 guest_start_unavailable` from start-new-container (the start could not be taken up) maps to the `start_failed` message; `409 guest_start_cancelled` and `503 guest_start_deferred` are not mapped because the engine no longer answers them, so a stray one reads as the generic failure; `stopAnsweredBusy` detects a Stop answered 409 `agent_workspace_busy`. |
| `agent-skills-api.ts` | `listInstalledAgentSkills`: one `GET /api/agents/:id/files/installed-skills` (generated `InstalledSkillInventorySchema`), never a listing per folder. The engine applies the `skills/` rules (`SKILL.md`, else `skill.md`, entry point or flat `*.md`, hidden names skipped) and answers a missing folder with no items, so every error (404 included) stays an error; items are sorted with `localeCompare`. Owner- and signal-fenced. |
| `upload-policy-api.ts`, `whatsapp-api.ts`, `whatsapp-personal-session.ts` | `GET /api/chat/upload-policy` limits; WhatsApp channel and personal-QR calls; a view-local personal session whose secrets never enter a query cache. |
| `schedules-api.ts` | Zod-parsed schedule CRUD, manual runs, run receipts/cancellation and history, including cursor-paginated outcome filters. |
| `schedule-editor.ts` | `ScheduleDraft`, default draft values and changed-field patches via `scheduleChanges`. |
| `schedule-time.ts` | IANA timezone validation and next-run formatting in the schedule's timezone. |
| `openclaw-updates-api.ts` | Zod-parsed update notice details, per-agent update status and upgrade requests. |
| `openclaw-update-policy.ts` | `openclawUpdateRoute` (`updates/:noticeId`), notice/settings paths and OpenClaw update work/outlet gates. |
| `agent-section-visibility.ts` | `visibleAgentTabs` (company-hidden sections plus the manage-only Activity rule) and `hiddenSectionRedirect` (first visible tab path when the URL is inside a hidden section, else null) for `agent-layout.tsx`. |
| `trigger-executions-api.ts` | Owner/signal-fenced, Zod-parsed cursor pages from `/api/agents/:agentId/triggers/:triggerId/executions`. |
| `trigger-executions-query.ts` | Trigger execution visibility checks and session-scoped infinite-query options. |
| `gogcli-api.ts`, `pages-api.ts` | Agent Google sign-in (`/gogcli`) and workspace HTML publishing (`/api/pages`, public `/p/{id}`), respectively. |
| `clawbook-api.ts` | `/api/clawbook/*`; Zod-parsed keyset pages for posts and comments (`/posts/page`, `/posts/:id/comments/page`), opaque cursors. |
| `clawbook-query.ts` | Clawbook post/comment infinite-query options, id dedupe, and the publish mutation that truncates the feed to page one before refetching it. |
| `okr-api.ts` | `/api/okr/*` |
| `directory-api.ts` | People directory: `/api/org/users`. Provider organization directory/sync is retired. Not org departments. |
| `org-departments-api.ts` | Own-tenant org department summaries via `/api/departments/options`; org-admin name-only `PATCH /api/departments/:id`. Zod-parsed, separate from the people directory and agent grants. |
| `agent-departments-api.ts` | `GET /api/agents/:id/permissions/departments` for the permissions tab. |
| `chat/ws-client.ts` | `connectAgentChat` calls `issueChatTicket` in `auth-api.ts` for a fresh bearer-authenticated ticket per attempt, then `WS /ws/chat/{agentId}?ticket=&lang=&session_id=&heartbeat=1`. Reconnect backoff, 25 s liveness deadline, 15 s per-attempt connect deadline, `offline` and `suspended` states reported through `onConnectionState`, `retry()`. Stops on 4001/4003. No JWT in the socket URL. |
| `chat/live-stream.ts` | Live text reducer keyed by gateway `turn_id`, with monotonic `seq`, replacement snapshots and bounded completed-turn tracking. Ignore chunks from another active or completed turn. A foreign `done` still adds history but preserves the active stream; matching final content is authoritative. Assistant `done.message_id` is a different identifier. Chunks are accepted synchronously (`latest()`) and published once per animation frame (`getSnapshot()`); `clear`/`reset` publish at once. |
| `attachment-preview-api.ts`, `attachment-cache.ts`, `attachment-request.ts`, `office-preview.ts` | Chat-only metadata/bytes preview; metadata reauthorizes every opening before cached display. A single owner-object/agent/path/version LRU holds at most 64 MiB, 20 MiB per entry; retirement/denial/version change evicts. Query deduplicates requests but stores no binary results. View-local object URLs are revoked; PDF/Office workers receive copies. Lazy local DOCX/XLSX/PPTX viewers disable hyperlinks, external fonts and optional engines; archive admission is 32 MiB/entry, 64 MiB total, 2000 entries, with bounded worker/load time and owned-viewer destruction. Legacy Office stays download-only. |
| `file-download.ts` | Files-tab preview state/reducer; ignores stale request events and permits one re-mint after an image error. |
| `relative-time.ts` | `relativeTime` formats timestamps with `Intl.RelativeTimeFormat`. |
| `utils.ts` | `cn()` |
| `motion.ts` | Landing tokens only (`easeOut`, `fadeUp`, …). `springSnappy` unused. `/app` does not import this. |

## WHERE TO LOOK

- Join, transfer, admission or tenant switch: `invitations-api.ts`, `company-transfers-api.ts`, `company-admissions-api.ts`, `auth-api.ts`, then `types/*`.
- Agent files, sessions, skills, tools or channels: the `workspace-api.ts` facade, or the concrete `agents-api.ts` / `agent-work-api.ts` / `channels-api.ts` it re-exports.
- Google sign-in and published pages: `gogcli-api.ts` and `pages-api.ts`. Clawbook, OKR and directory use their own clients.
- Chat socket: `chat/ws-client.ts`. Chat history, skill mentions, transcripts: `chat-history-*.ts` and the `chat/` guide.

## CONVENTIONS

- Engine I/O only through this dir. `apiRequest` / `apiFormRequest` — never page-level `fetch()`.
- New tenant/domain → new `*-api.ts`. Do **not** grow `workspace-api.ts`.
- Public auth endpoints pass `token: null`.
- Chat WS is not React Query. Single-use tickets only in the query string; bearer JWT stays in HTTP headers.
- Files-tab previews and all native downloads mint a fresh 60-second, single-use ticket per action/mount. `fileTicketUrl` stays relative and same-origin; do not route through `apiUrl`. Session JWTs stay in headers, never URLs. Files-tab image errors may re-mint once; ignore stale results after selection changes/unmount. Chat attachment previews are the authenticated no-store metadata/bytes exception above, not ticket redemptions; never persist binary data, tickets or JWT URLs.
- `motion.ts` is landing-only.

## ANTI-PATTERNS

- Adding a new domain into `workspace-api.ts` (Clawbook/OKR/directory/agent-departments already split).
- Using `directory-api.ts` for org department grants, or `agent-departments-api.ts` for the people directory.
- `fetch()` in pages; wrapping chat WS in Query.
- Using `apiUrl` for `fileTicketUrl`, caching/reusing ticket URLs, or fetching download bodies through `apiRequest` (native browser navigation follows S3 redirects).
- Importing `motion.ts` from `/app`.
- A second fetch wrapper beside `http.ts`.
