# components/ - family router

**Generated:** 2026-11-01
**Commit:** a591022e
**Branch:** 2026November

Parent: [web-e/AGENTS.md](../../AGENTS.md). Shared components span landing, auth, and member workspace; route and session contracts remain in the package guide.

## WHERE TO LOOK

| Family / task | Source and local contract |
|---------------|---------------------------|
| `auth/` | `auth-shell.tsx` provides auth chrome; `sso-buttons.tsx` starts provider authorization; `admission-pending.tsx` shows pending admission status and links to the request; `invitation-code.tsx` validates a code and shows the destination; `transfer-choice.tsx` is the paid/free confirmation dialog. Flows: [pages guide](../pages/AGENTS.md). |
| `brand/` | `maraclaw-logo.tsx` exports MaraClawLogo; static counterpart is `public/maraclaw-mark.svg`. |
| `boards/` | Board list and board page parts: `board-body.tsx` (columns, poll, drop monitor), `board-column.tsx`, `board-ticket-list.tsx` (virtualized rows, the column's drop target), `board-card.tsx`, `board-move-menu.tsx` (the keyboard way to move a card), `board-ticket-sheet.tsx` with its detail, fields, assignee, delete and comment parts, `mention-composer.tsx` (ARIA combobox; Enter and Tab pick only once the debounced search answers the typed text), `mention-text.tsx`, `board-view-context.ts`, `board-settings.tsx` (Sheet with Members / Add people / Columns tabs), `board-members.tsx`, `board-member-candidates.tsx`, `board-columns-settings.tsx`, `board-column-row.tsx`, `board-role-badge.tsx`, `board-request-failure.tsx`, `escape-cancels.ts` (Escape cancels an open inline form before it closes the Sheet). Behavior: [workspace guide](../pages/app/AGENTS.md), I/O: [lib guide](../lib/AGENTS.md). Never import them from `main.tsx`, `app-shell.tsx`, `nav-icon.tsx` or `routes/index.tsx`: they stay in the lazy page chunks. |
| `chat/` | Message bodies, attachment preview/download, history control and the skill-mention composer: [chat/AGENTS.md](./chat/AGENTS.md). Socket lifecycle belongs in `lib/chat/`, not here. |
| `layout/` | Workspace/agent rails, gates (onboarding, admission access, agent update), marketing header/footer: [layout/AGENTS.md](./layout/AGENTS.md). |
| `sections/` | Landing blocks and local copy arrays: [sections/AGENTS.md](./sections/AGENTS.md). Read its role/channel truth before copy changes. |
| `ui/` | Hand-maintained shadcn-style primitives; [ui/AGENTS.md](./ui/AGENTS.md) owns variants, native Select behavior, and Radix conventions. Config: `web-e/components.json`. |
| Directory and grants | `directory-people.tsx`, `org-departments.tsx` (search box, 20 a page, Load more), `org-department-card.tsx`, `agent-department-access.tsx`; behavior: [workspace guide](../pages/app/AGENTS.md), I/O: [lib guide](../lib/AGENTS.md). |
| Permissions approvals | `agent-approvals.tsx` (status filter, decisions and their locks) and `agent-approval-page.tsx` (one cursor page, stored-outcome notices); behavior: [workspace guide](../pages/app/AGENTS.md), I/O: `lib/agent-approvals-api.ts`. |
| Agent creation | `agent-create-form.tsx` (`AgentCreateForm`) is the RHF + Zod form shared by `/app/agents/new` and `/app/onboarding`; the page supplies defaults, submit label, `pending` and `onSubmit(AgentCreate)`. Fields: Name, Template, Role, an editable Soul textarea, Visibility. Template starts on Default (the engine's default soul, `GET /api/agents/default-soul`); choosing a template sets Role from that template's `**Role**` line and replaces the Soul text with the default soul carrying its Personality, Work Style and Boundaries sections (`lib/agent-soul.ts`). Name and Role are written over every `{{agent_name}}` / `{{role_description}}` in the seeded soul and over the `# Soul - ` title and first `**Name**` / `**Role**` lines; `draftSoul` remembers those spans, `renameSoul` rewrites them on each Name/Role edit (empty restores the placeholder) and `editSoul` shifts them through soul edits, dropping a span the member edits inside. Other soul edits survive. `{{creator_name}}` (signed-in display name) and `{{created_at}}` (local `YYYY-MM-DD`) are filled in the browser; placeholders typed by the member stay for the engine. The body carries Role as `role_description` and the editor text as `soul`; gogcli is always on (`gogcli_enabled: true`), with no toggle. The Department choice is `agent-create-department-field.tsx` (search box, paged select, Load more, retry that keeps focus) over `hooks/use-org-department-choices`, which keeps the chosen department apart from the loaded pages. Enter in the search box is swallowed there so it never submits the form (Create and Enter in other fields still do), and a settled non-blank search that lists nothing with no department chosen gives Create the reason "Change or clear the search to continue." (the empty list keeps "Choose another visibility to continue."). |
| Agent status cards | `agent-lifecycle-status.tsx`, `agent-setup-status.tsx`, `agent-openclaw-upgrade.tsx`, `openclaw-update-card.tsx`, `agent-deletion-request.tsx`, `agent-access-explanation.tsx`; lifecycle, setup, upgrade and deletion cards render hook results from the [hooks guide](../hooks/AGENTS.md) in agent Settings; the access explanation shows on agent list cards only (agent sections have no header); the update card shows in the update gate and detail page. `agent-runtime-loss-notice.tsx` is the runtime-loss dialog: its recovery button (Start, or Start a new container) reads "Starting..." (or "Starting a new container...") and is disabled while the lifecycle start is in progress, whichever of the two routes began it, and it lists the recorded start failure (`startFailureMessage`) and, while in progress, the accepted-start line (`startProgressMessage`). |
| Channels and timezone | `whatsapp-channel-card.tsx` (wraps `whatsapp-personal-card.tsx`; the personal QR session stays view-local) for the channels tab; `timezone-select.tsx` for schedules and the Settings timezone card. |
| OKR helpers | `okr-reports.tsx` provides reports, the Nudge missing OKRs button with its feedback (a session-scoped mutation plus a click guard), the missing-OKR preview (total plus up to twenty names, read only when the viewer is an org admin and OKR is enabled, shows a loading status, never a zero, until its first answer; refreshed through `refreshOkrGaps` after Sync relationships, after a nudge settles and after a relationship change on the agent People page; the nudge itself names no one) and key-result UI; permissions/API contracts stay with workspace and lib guides. |
| Route errors | `route-error-boundary.tsx` (`RouteErrorBoundary`): the layout-route error boundary placed by `routes/index.tsx`; alert copy for a failed download vs a page error, never error details. It stays in the entry chunk, so it uses a native button rather than `ui/button` (whose chunk would join the initial download). |
| Copy field | `copy-field.tsx` (`CopyField`): a label/value pair with a Copy button and a status announcement; the optional `copyValue` is what lands on the clipboard (the organization payment page copies the raw amount). |
| Motion and theme | `motion.tsx` exports Reveal/Stagger/StaggerItem; `theme-toggle.tsx` consumes `useTheme`. |

## SHARED BRAND AND CHROME

- MaraClaw is the product; OpenClaw is runtime heritage. Reuse MaraClawLogo and the static mark as monorepo sources; do not fork logos per surface/package.
- Landing uses SiteHeader/SiteFooter, auth uses AuthShell, workspace uses AppShell/AgentLayout. Keep these surfaces separate; navigation/gate details belong to the layout guide.
- Header/footer hash asymmetry is documented in layout/sections guides. Footer Security/Privacy/Terms links currently all target `#contact`; do not assume separate legal routes exist.
- Assets use `public/`; workspace icon pairs and rail registration belong to the layout guide.

## EXISTING VISUAL CONVENTIONS

- `src/index.css` owns the warm OKLCH palette (primary hue about 38-42), including `--surface`, `--hero-glow-*`, `--mock-bg`, and `--cta-bg`; reuse existing semantic tokens.
- Shared utilities: `container-page` (max 72rem), `text-gradient`, `glow-orb`, `section-band`, `shadow-card`, `shadow-elevated`. Display type is `font-display` (Instrument Sans).
- Primitive styling lives in `ui/`, marketing composition/copy in `sections/`; follow those deepest guides rather than duplicating their rules here.
- Reveal/Stagger and `lib/motion.ts` are marketing-only, not workspace-tab wrappers. Existing wrappers honor reduced motion; raw framer-motion in Hero/AuthShell must retain their reduced-motion paths.

## ACCESSIBILITY AND BEHAVIOR

- Preserve icon-only control names (ThemeToggle/mobile-menu `aria-label`), decorative `aria-hidden` icons, visible keyboard focus, and Sheet title/description semantics already used by chrome.
- AuthShell's heading ID and form `aria-labelledby` must stay paired; MaraClawLogo retains its accessible title and instance-specific SVG IDs.
- Reuse UI primitives without bypassing their keyboard behavior; follow package naming/import rules and provider ownership rather than adding new local conventions.
