# layout/ — workspace + marketing chrome

**Generated:** 2026-11-01 · Parent: `web-e/AGENTS.md`

## OVERVIEW

Workspace + marketing chrome.

## WHERE TO LOOK

| File | Role |
|------|------|
| `app-shell.tsx` | **Only** `QueryClientProvider` in the SPA (`staleTime` 30s, `retry` 1, no focus refetch). Workspace rail: Agents / Clawbook / Boards / OKR / Directory / Inbox / Settings (`lib/workspace-access.ts` decides what shows and what opens: Boards needs a non-default org and `boards_enabled === true`, OKR and Directory a non-default org, and a loading or failed tenant read hides all three; a gated path that is not open redirects to `/app/agents`); Admissions is an Inbox category. Desktop aside (footer: the member's picture, display name and email, theme, Sign out) + mobile top strip. Inbox badge: `notificationUnreadOptions('all')`; `hooks/notification-options.ts` owns the 30s poll of the unread snapshot (`unreadNotificationCounts` from `lib/notifications-api.ts`), the same query the Inbox count reads. Until `useAdmissionAccess` confirms workspace access, both rails show only the items `isAdmissionAccessPath` allows (Inbox, Settings) and the mobile logo links to `/app/notifications`. `<main>` renders `AdmissionAccessGate` once the tenant query loads. When the owner's workspace opens on `/app/agents/:id/chat` with no forced password change, it calls `prefetchAgentChat` (`lib/workspace-prefetch.ts`) once with the router's `preloadChatRoutes`. |
| `admission-access-gate.tsx` | Two separate gates. `AdmissionAccessGate` (in AppShell): access paths pass; otherwise it shows a checking status, an error alert with Retry access check, or redirects to `/app/notifications` when a pending admission exists. `AdmissionInboxGate` wraps notification content inside `NotificationsPage` with OnboardingGate when workspace access is allowed. The Category selector stays outside this gate so category changes preserve its DOM node and focus. Inbox Admissions always remains outside onboarding. Both read `hooks/use-admission-access.ts`. |
| `agent-layout.tsx` | `SectionRail` tabs around the agent outlet; no header, Back button or access explanation (the workspace rail returns to Agents). `Outlet` context `{ agent }`. The Activity tab is hidden unless `access_level` is `manage`. Sections in the tenant's `hidden_agent_sections` (`['tenant','me']`, AppShell's cache entry) leave the rail and their routes redirect to the first visible tab via `lib/agent-section-visibility.ts`; loading or failed tenant data hides nothing, and this is visibility only, not enforcement. Management gates live in `pages/app/agent-settings.tsx` (manage access or creator) and `agent-tools.tsx`, `agent-files.tsx`, `agent-pages.tsx` (manage access). Start/stop controls are in `agent-settings.tsx`, not this layout. |
| `agent-update-gate.tsx` | AgentLayout fallback when the OpenClaw update gate blocks the outlet; shows update/check status, retry on error and a link to agent Settings. Settings stays accessible through the gate. |
| `section-rail.tsx` | Shared icon rail. Route `to` (agent tabs) or `onSelect` (directory `?tab=`). Items are `w-20` on phones, so several show at once, and fill the rail from `md`; the current one is scrolled into view through `lib/reveal-in-rail.ts`, as in the AppShell mobile strip. Smaller than the workspace rail — do not merge. |
| `onboarding-gate.tsx` | First-run: no agents + status not `completed` + not skipped → `/app/onboarding`. Skip key `maraclaw-onboarding-skipped` (`wasOnboardingSkipped` in workspace-api). |
| `site-header.tsx` / `site-footer.tsx` | Marketing chrome only. Header `navItems` omit `#enterprise`; footer has it. Known hash mismatch — do not fix one side only. The optional `linksToLanding` prop prefixes the hash links with `/` for public pages other than landing (`/organization-payment`). |
| `nav-icon.tsx` | Rail icons from `public/nav-icons/{name}.svg` + `{name}-inactive.svg`. Add both when extending `NavIconName`, and draw what the feature does. Both files share one drawing: active is a copper tile with a cream glyph and a gold accent, inactive a translucent tile with a `#8D7566` line glyph and a `#C75A22` accent. An `<img>` cannot see the `.dark` class, so keep the inactive colors readable (3:1) on both themes. `clawbook`, `boards` (`kanban`), `people` (`users`), `activity`, `tools` and `settings` are the same drawings in `web-a`. |

## CONVENTIONS

- QueryClient lives here. Do **not** put one in `App.tsx` or `main.tsx`.
- Marketing / auth pages must **not** import `AppShell`.
- Brand via `@/components/brand/maraclaw-logo` — do not fork.
- New workspace dest: `nav[]` in `app-shell` + `NavIconName` + both SVGs. Live route first.
- New agent dest: `tabs[]` in `agent-layout` (not workspace `nav[]`) + nested route.

## ANTI-PATTERNS

- A second `QueryClient` / extra `QueryClientProvider`.
- Inventing rail items for engine features that are not live `/app` routes.
- Moving agent tabs into the workspace rail (or workspace items into `SectionRail`).
- Syncing header `#enterprise` (or dropping footer) without intent.
- Importing `SiteHeader` / `SiteFooter` inside `/app`.
