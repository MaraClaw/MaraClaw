# hooks/ - providers, query options and workspace scopes

Scope: auth/theme/translation context lifetimes, session-fenced query adapters, query-option factories, and the invitation, transfer, chat-history and agent-lifecycle hooks built on them.

## Files

### Providers

- `auth-provider.tsx`: `AuthProvider`, external auth-store subscription and context action wiring. It imports `lib/auth-api.ts` on demand (`retryingImport`), so the stored-session check and `login` wait for that chunk; a failed download fails the check like a failed request. The check (`lib/auth-session-controller.ts`) expires the session only on a current 401 or member-audience rejection. Any other failure keeps the token: a validated identity stays, and an unvalidated one stays `loading` with no identity and is checked again (2 s doubling to 30 s, cancelled by `cancelRefresh`).
- `theme-provider.tsx`: `ThemeProvider`, stored/system theme resolution and document updates.
- `translation-provider.tsx`: `TranslationProvider`, persisted language, HTML `lang`, translation callbacks and locale-aware date/number formatting.

### Query-option factories

- `notification-options.ts`: `notificationKeys`, `notificationListOptions`, `canLoadMoreNotifications`, `notificationUnreadOptions` (one shared unread snapshot query, each caller selecting its category) and mutation options for read, read-all, archive and restore, plus selected read/unread/archive/restore variants.
- `openclaw-update-options.ts`: `agentUpdateKey`, `upgradeMutationKey`, `updateDetailPageKey`, `agentUpdateOptions`, `updateDetailPageOptions`, `upgradeOpenClawOptions`; per-agent and notice-page update polling, upgrade mutation and related invalidation.
- `agent-lifecycle-options.ts`, `agent-setup-options.ts`: lifecycle and setup keys, polling query options, optional-MCP and setup retry mutations.
- `agent-skills-options.ts`: `installedAgentSkillsOptions`; installed skills for chat mentions, keyed `['files', agentId, { view: 'installed-skills' }]`, so every `['files', agentId]` invalidation (Files saves, uploads, deletes, restores, catalog installs) refetches the inventory. `clawhubSearchOptions` keys the ClawHub search on the trimmed term (two characters minimum, matching the engine's 422), forwards TanStack's `signal` so a superseded search is cancelled, and `retryClawhubSearch` keeps the shared one retry except after a 429, which surfaces at once and is never retried.
- `onboarding-options.ts`: `assistantOnboardingOptions`; `startOnboarding`, `createAgent` (`POST /api/agents/`) and `completeOnboarding` as one scoped mutation taking the `AgentCreate` body; no synchronous start outcome.
- `board-options.ts`: board mutation factories taking `(client, tenant, boardId)`: add/remove person, create/rename/move/delete column. People writes refresh that board's members and every candidate search; column writes refresh its columns; `boards_disabled` flips the cached status off, a 404 refreshes the tenant's boards and `invalid_after_column` its columns.
- `board-ticket-options.ts`: ticket and comment mutation factories taking `(client, tenant, boardId, versions)`. Moves, creates and deletes edit the column caches first and restore them on refusal; a 409 `ticket_version_conflict` adopts the server's ticket; every write cancels the `/version` poll and column reads first, and a move or a save also the read of its ticket. A create carries `description`, `mentions`, the chosen `assignee` (only its id goes to the server; the optimistic card shows the person), `type` and `priority` only when given, so a title-only create still sends exactly `id`, `column_id` and `title`; its optimistic card has `number` 0, which shows no key. `use-board-moves.ts` runs menu and drop moves and the ticket window's status change (announces through the live region, holds the focus request; a caller passing a `MoveReport` gets the outcome instead of a focus request; it awaits `mutateAsync`, because callbacks passed to `mutate` are dropped once a second move starts), `use-board-poll.ts` is the poll, `use-stable-callback.ts` keeps handler identity fixed so memoized cards do not re-render.

### Workspace scope utilities and hooks

- `session-query-scope.ts`: `RetiredWorkspaceError`, `createSessionQueryScope`, `SessionQueryScope`, `fenceMutationOptions`; captured owner/client execution and callback fences.
- `session-workspace.ts`: `WorkspaceSessionContext`, `useWorkspaceSession`, `useQuery`, `useMutation`, `useInfiniteQuery`; scoped TanStack adapters.

### Context consumers and composed hooks

- `use-auth.ts`: `AuthContextValue`, `AuthContext`, `useAuth`; typed auth context and required-provider access.
- `use-admission-access.ts`: `useAdmissionAccess`; pending-admission query exposing `workspaceAllowed`.
- `use-invitation-link.ts`, `use-invitation-preview.ts`, `use-joined-workspace.ts`, `use-transfer-funnel.ts`: invitation code intake, preview, joined-workspace entry and transfer quote/choice/payment state.
- `use-chat-history.ts`, `use-chat-scroll.ts`: cursor-paged chat history, measured transcript windowing, pinned rows and scroll anchoring.
- `use-agent-expiry.ts`, `use-agent-lifecycle.ts`, `use-agent-setup.ts`: expiry timer, lifecycle status/MCP retry and setup status/retry.
- `use-debounced-value.ts`: `useDebouncedValue(value)` and `SEARCH_DEBOUNCE_MS` (300 ms); a string once it has held still, an empty string at once. The ClawHub search (`pages/app/agent-skills.tsx`), the People search (`pages/app/directory.tsx`) and the org department search (`components/org-departments.tsx`) and `use-search-choices.ts` use it; the input always shows what was typed.
- `use-search-choices.ts`: `useSearchChoices(queryFor, enabled = true)`; the options of a select the engine searches and pages: a debounced search over the infinite-query options `queryFor(term)` returns, `listed` (what the search lists, each id once), `options` (`listed` plus the chosen one when the search does not list it), `selected`, `unavailable` (nothing chosen and nothing listed) and `select(id)`. `use-org-department-choices.ts` is `useOrgDepartmentChoices(enabled)`, the agent-creation department choices over `orgDepartmentOptionsQuery`; `components/agent-handover.tsx` uses it over `permissionCandidatesQuery`.
- `use-notification-selection.ts`: selected loaded notification rows per owner/view/category.
- `use-openclaw-update.ts`: `useOpenClawUpdate`; update query, scoped upgrade-mutation count and work gate.
- `use-theme.ts`: `Theme`, `ResolvedTheme`, `ThemeContext`, `useTheme`; theme contract and required-provider access.
- `use-translation.ts`: `TranslationContextValue`, `TranslationContext`, `useTranslation`; language, typed `t`, dynamic `owned`, `formatDate` and `formatNumber`.

## Invariants

- `AuthProvider.login` validates its owner before and after the request; returns token/multi-tenant results without installing them.
  `applySession` remains a separate context action; unexpected login responses throw `ApiError(500)`.
- `useAuth`, `useTheme`, `useTranslation` and `useWorkspaceSession` throw when their respective context is absent.
  Option factories return options, not hook results; workspace adapters bind them to `scope.client`.
- `scope.run` asserts currency before and after awaited work; `scope.effect` skips retired-owner callbacks.
  `fenceMutationOptions` wraps mutation/onMutate execution and success/error/settled callbacks separately.
- Workspace mutation wrappers also fence `mutate` and `mutateAsync`.
  Infinite-query wrappers fence manual next-page, previous-page and refetch actions as well as the query function.
- Notification lists start without a cursor, request 50 rows and advance only with the returned next cursor.
  `canLoadMoreNotifications` offers the next page only while the list's first-page reload has not failed (`isRefetchError`): a failed reload keeps the old pages, whose cursor a mutation may have made stale. A failed next page keeps its retry.
  Only `notificationUnreadOptions` polls (every 30,000 ms through `queryPollInterval`, focus refetch `'always'` so a poll stopped while hidden restarts). Its key `['notifications','unread']` holds the engine's per-category snapshot and each observer (`select`) reads its category, so the bell and the Inbox make one recurring request per tab: every update of a query restarts all its observers' intervals. Category belongs in the list key only; never compute one category's count from others (social and broadcast overlap).
- Every notification mutation factory, single or selected, uses mutation scope `notifications-read`.
  Success cancels the `notifications` prefix and trims cached traversals to their first page, then invalidates the family with `refetchType: 'active'` (in that order: `setQueryData` clears the invalidated flag). Only the snapshot and the list on screen reread; a cached view the user left stays stale and reloads just its first page when shown again (history back, returning to the Inbox).
- `use-notification-selection.ts` scopes selected loaded rows to the current owner/view/category and caps selection at 200. Selection identity fences late read completions; context identity fences load-more completions.
- `useAdmissionAccess` uses `admissionAccessOptions` (`lib/admission-access.ts`): key `['company-admissions','workspace-access', tenantId]`, never retries, and polls every 30,000 ms through `queryPollInterval` only while a pending admission exists (focus refetches only then). `workspaceAllowed` needs an organization and a successful `false`, so missing-organization, loading and error states do not open the workspace.
- `useInvitationLink` reads `#code=` (256 chars max) or router state `invitationCode` once, then replaces the URL to clear both. `useInvitationPreview` aborts on edit or unmount and drops completions from a retired owner.
- `useJoinedWorkspace`: a pending result is a no-op; an approved admission calls `switchTenant` for its target; an immediate join uses its own token. Then `refreshReplacement`, a success toast and `/app`.
- `useTransferFunnel` loads the quote under an abort controller and owner check. `submit` stages a selection when `explicit_choice_required`, otherwise executes. Execution is single-flight and blocked unless `source_eligible` with no held admission or payment; a payment-review result stores `payment`, an admission result stores `admission` then enters.
- `useChatHistory` reads the latest window and keeps merged pages under `chatHistoryKey`. `loadEarlier` is single-flight, aborts on target change, and a cursor that fails to advance surfaces as an error.
- `useChatScroll` anchors on the first visible `[data-chat-entry]` across prepends and sticks to the bottom within 80 px. Earlier-page loading arms at `scrollTop` 160 or less and re-arms after scrolling past it; scope changes reset it.
- Transcript row heights come from `ResizeObserver`; `lib/chat/transcript-window.ts` builds the viewport window. Pending, rejected and focused rows stay pinned; row/list registration and focus callbacks belong to `ChatTranscript`. Scope changes clear heights and focus along with the scroll snapshot.
- Agent lifecycle polls every 1,500 ms while setup, start, upgrade (`pending`/`cutover`) or an optional MCP is active, otherwise 30,000 ms. Setup polls 1,500 ms only while active. Both need `canManage` and an agent ID, use stale time 0 and never retry. Every poll runs through `queryPollInterval` (`lib/poll-policy.ts`): it backs off after each consecutive failed read up to 60 s, waits at least the failed response's `Retry-After`, and stops while the page is hidden (no `refetchIntervalInBackground`). Focus and reconnect refetch at once, which also restarts an interval stopped while hidden; a poll without a stale query needs `refetchOnWindowFocus: 'always'`. A setup poll that leaves active, or a lifecycle poll whose `start.state` leaves `pending`, whose `runtime.recorded_status` changes, or whose `runtime.loss` appears, clears or changes `detected_at`, invalidates `['agent', id]` and `['agents']` through the shared `refreshAgent`, so an engine-queued first start updates the agent record without a reload. `lifecycleStartBlock` (`lib/agent-lifecycle-policy.ts`) returns `'starting'` while the lifecycle `start.state` is `pending` and `next_retry_at` is set (`startInProgress`); a pending start with `next_retry_at` null is parked (`configuration_failed` or `ownership_conflict`), does not block, and a new Start re-arms it (the engine runs the user's start with `due_only=False`). `POST /api/agents/:id/start` answers 202, so this poll is what flips the agent to running or shows the recorded failure; nothing else polls. `useAgentExpiry` chunks timers to 2,147,483,647 ms and invalidates agent and lifecycle queries at expiry.
- Single-agent update polling: 1,500 ms for `isActiveUpdate(run)`, otherwise 30,000 ms, through `queryPollInterval` like the lifecycle and setup polls. The notice detail page reads one cursor page at a time (`updateDetailPageOptions`, key `['openclaw-update-detail', noticeId, cursor]`): only the page on screen has an observer, and it polls every 1,500 ms only while one of its agents has an active run. A page shown again refetches (`staleTime: 0`) and focus refetch is `'always'`. `refreshAgent` invalidates every cached page by the key prefix.
  Query enabled only for a nonempty agent ID; stale time 0, always refetch on mount and refetch on focus.
  Newly observed terminal runs refresh agent/list/detail queries; upgrade success installs its run before invalidation.
- Theme toggling chooses explicit light/dark opposite the resolved theme; it does not cycle back to system.
  Invalid stored values resolve to the system preference; media-listener cleanup removes the change handler.
- Translation locale is `en` or `vi`, persisted in localStorage `maraclaw-language`; absent, invalid or unreadable storage defaults to `en`. Restricted storage still permits an in-memory switch. The provider updates `<html lang>` and formats with `en-US` / `vi-VN`; `lib/i18n/translation.ts` owns parsing, interpolation and storage, and `lib/i18n/catalog.ts` aggregates Vietnamese strings.
- Vietnamese strings are their own chunk (`lib/i18n/catalog.ts`, imported only by `loadVietnamese()` in `lib/i18n/translation.ts`; everywhere else imports `TranslationKey`/`vietnamese` as types). Until `loadVietnamese()` resolves, `isTranslationKey` is false and `vi` lookups return the English key, so non-React callers and tests must `await loadVietnamese()` first. `TranslationProvider` renders nothing while a stored `vi` locale loads (no English flash); a failed load falls back to English for that page and keeps the stored `vi`. `setLocale('vi')` loads before re-rendering, keeps the current language on failure, and the latest switch wins. English visitors never request the chunk.

## Gotchas

- Scope subscription cleanup only unsubscribes; it does not clear a still-current client during StrictMode rehearsal.
  Actual owner retirement cancels queries and clears the captured client.
- `useOpenClawUpdate` feeds cached data to its gate only after a post-mount fetch or while the cached run is active.
