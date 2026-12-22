# web-a/src/components

**Generated:** 2026-11-01
**Commit:** a591022e
**Branch:** 2026November

Parent: `../../AGENTS.md`. Screens: `../pages/AGENTS.md`. HTTP: `../lib/AGENTS.md`. Nav/shell detail: `layout/AGENTS.md`; primitives: `ui/AGENTS.md`.

## OVERVIEW

Shared admin primitives, domain widgets/forms, shells, navigation and brand. Keep screen-specific composition in `pages/`; extract here when reused.

## WHERE TO LOOK

| Family | Files / responsibility |
|--------|------------------------|
| Primitives | `ui/AGENTS.md`: styled controls, back/refresh controls and select-options helper |
| Shells | `layout/admin-shell.tsx`: protected nav + `Outlet`; `layout/auth-shell.tsx`: forgot/reset chrome (login has its own) |
| Navigation | `layout/nav-icon.tsx`: active/inactive assets; `layout/section-rail.tsx`: route links or local selection |
| Notifications | `layout/admin-shell.tsx`: shared Notifications nav tile and unread badge |
| Company UI | `companies/create-company-form.tsx`: company + plan + genesis OA; `companies/company-plan-badge.tsx`: Pro/Max/Ultra badge (every company has a tier); `companies/company-status-icon.tsx`: active/disabled state; `companies/company-picker.tsx`: `useCompanyPicker` + `CompanyPicker`, the one bounded company selector (search, load more, selection resolved by id and pinned when off the loaded pages) for Users, Models, Tools, Analytics and Upgrade signals |
| Pictures | `ui/avatar.tsx` shows one; `avatar-editor.tsx`: `AvatarEditor` chooses, positions (`../lib/avatar-crop.ts`), saves and removes one. Its callbacks resolve to whether the change was stored and report to the user themselves; a refusal keeps the dialog and its draft open. `builtin-avatar-picker.tsx` offers the engine's drawings inside it. The three files are the same in `web-e`: change them together. `person-avatar-editor.tsx` (`PersonAvatarEditor`, only here) is both for a person, on Settings and the user page: it toasts, then refreshes the signed-in user when it is their own picture and every read that shows a person (`personReads`; add a new one there) |
| User rows | `users/user-card.tsx`: linked row with the person's avatar, toggle action and slots; page owns role/toggle policy |
| Agent transfer | `users/transfer-agents.tsx`: `TransferAgents` dialog rendered in a `UserCard` slot by `pages/users-departments.tsx` |
| Agent daily messages | `users/agent-daily-messages.tsx`: `AgentDailyMessages` usage/limit and reset-time display; guarded reset dialog on user detail |
| Boards | `boards/`, the `/boards` page parts (`pages/boards.tsx` composes them): `board-create-form.tsx`, `board-list.tsx` + `board-row.tsx`, `board-rename-dialog.tsx`, `board-delete-dialog.tsx` (`onRemoved` lets the list place focus), `board-admins-dialog.tsx` (draft `Set` of user ids, one full-set save) with `board-candidate-list.tsx` (300 ms debounced search, Load more) and `board-person-option.tsx`, `board-name-field.tsx` (`boardNameTaken`; `pending` makes the input read-only so it keeps focus) and `board-dialog.tsx` (`BoardDialogContent`, the shared Radix shell). Board names are user data and never translated; the limit and usage numbers always come from the engine. The board view (`pages/board.tsx`): `board-body.tsx` (column row, the drag-and-drop monitor and auto-scroll, ticket sheet, `useBoardPoll`/`useBoardMoves`), `board-column.tsx` (one column's infinite ticket read) over `board-ticket-list.tsx` (the board's only `useVirtualizer`: at most 40 cards mounted, drop line and slots), `board-card.tsx` + `board-move-menu.tsx` (keyboard move with a live-region announcement and focus kept on the card), `board-ticket-composer.tsx`, `board-ticket-sheet.tsx` + `board-ticket-detail.tsx`, `-fields`, `-assignee`, `-comments`, `-delete` and `board-comment*.tsx` on `board-sheet.tsx` (`BoardSheetContent`, the Radix Dialog sheet), `mention-composer.tsx` (combobox; Enter and Tab pick only once the debounced search answers the typed text) + `mention-text.tsx`, `board-settings.tsx` (tabs: `board-members.tsx`, `board-member-candidates.tsx`, `board-columns-settings.tsx` + `board-column-row.tsx`), `boards-turned-off.tsx` (the notice both pages show), `board-view-context.ts`, `escape-cancels.ts`, `board-request-failure.tsx`, `board-role-badge.tsx`. Ticket, comment and column text is user data: React text with `white-space: pre-wrap`, never translated or rendered as HTML |
| Capacity | `capacity/`: shared by the payment page, the review detail and Users. `capacity-labels.ts` (status/kind/tier labels, `capacityActionClass`), `capacity-status-badge.tsx`, `capacity-order-details.tsx` (the order's quote, period, amounts and evidence summary), `copy-field.tsx` (value + Copy button + status text; `copyValue` for the raw amount), `capacity-payment-actions.tsx` (`CapacityEvidenceForm`: Finish with a client-checked file; `CapacityCancelOrder`: inline confirmation; both show translated copy for the evidence/cancel refusals through `lib/capacity-errors.ts`) |
| Payment evidence | `payment-evidence-preview.tsx`: `PaymentEvidencePreview` takes `load(signal)` (a Bearer bytes loader such as `fetchCapacityEvidence` / `fetchOrganizationAdmissionEvidence`), a stable `loadKey` (a new key remounts and refetches; a new `load` function alone does not) and `{filename, content_type}`. The bytes become an object URL, revoked on unmount; images show inline, PDF as "Open PDF" (new tab; the blob page inherits the production CSP, whose `object-src 'none'` can stop a PDF viewer in some browsers) plus "Download PDF" (same blob URL, `download` = evidence filename) so the file is always reachable; other types render nothing; `BinaryLimitError` and 404 have their own messages; Retry remounts it. Used by the capacity order and review pages and by the organization admission review. |
| Renewal receipts | `organization-renewal-receipts.tsx`: `RenewalReceiptHistory` leads every page with the latest attempt and reads one older window at a time (Retry on failure); the pressed button is replaced by the new page, so focus moves to the page indicator after Older, Newer and Retry. `ReceiptDownload` resets the case on 401/403 and refreshes it on 404. `organization-renewal-decision.tsx`: `RenewalDecisionForm` names the `attempt` the decision applies to. |
| Route errors | `route-error-boundary.tsx`: `RouteErrorBoundary`, the layout-route error boundary inside `AdminShell`; alert copy for a failed download vs a page error, never error details. Its Try again is a plain `<button>` styled with `buttonVariants`, like `App`'s root error, because both sit in the entry chunk |
| Brand | `brand/maraclaw-logo.tsx`: `MaraClawLogo`; `brand/maraclaw-mark.tsx`: public SVG mark |
| Theme | `theme-toggle.tsx`: `useTheme` control; provider/storage live in `../hooks/use-theme.tsx` |

## PRIMITIVES AND BRAND

- `ui/` is the existing `web-e` subset, not a full shadcn catalog: no accordion, sheet or textarea. Check local exports before using a primitive.
- Preserve Button `destructive`, Badge `success|warning|destructive`, and PasswordField `hideLeadingIcon`; merge classes through `cn` from `@/lib/utils`.
- Package `components.json` maps components/UI aliases here; primitives use the shared CSS variables in `src/index.css` (CSS-first Tailwind v4).
- Match the `web-e` brand source: `MaraClawLogo`, `public/maraclaw-mark.svg` and warm OKLCH tokens. Do not fork the mark.

## SHELLS AND NAVIGATION

- `AdminShell` owns desktop sidebar/mobile navigation, `platformAdminOnly` visibility and force-password-change link locking; route guards remain in `routes/`.
- Preserve the `bg-card/70` sidebar and footer avatar + name + email + theme + Sign out. Shared chrome changes belong here, not in individual pages.
- `AuthShell` accepts title, description and footer; forgot/reset use it, but login deliberately owns its chrome.
- `NavIcon` uses `public/nav-icons/` active/inactive SVG pairs and reduced-motion handling. `SectionRail` uses `NavLink` when `to` exists, otherwise selection buttons; pages own query-string tabs.

## DOMAIN FORMS AND ROWS

- `CreateCompanyForm` uses RHF + `createCompanySchema` (`lib/company-form-schema.ts`), `noValidate`, `useId()`, lowercase trimmed emails and minimum-six-character passwords; preserve its 409/403 error handling. It validates `onTouched` and on submit: Create company stays actionable for invalid drafts so `handleSubmit` exposes errors and focuses the first invalid control. Disable it only while submitting to prevent duplicates. Company name and org admin email errors use stable ids and `aria-describedby`, like the phone/password errors.
- Its required Phone number shares the first row with Company name from `sm` (stacked below): a native `Select` (aria-label "Country code", `phoneCountryOptions(locale)`, default Vietnam +84, restored by `reset()`) beside an `Input type="tel"`. Submit sends `toE164(country, number)` as `phone` (compact E.164).
- Its required Plan is a fieldset of three native radios (`Controller`, no default, "Choose a plan" when missing) after Company name; ids come from `OrganizationPlanIdValues`, names from `capacityTierLabels`, and each shows price, included accounts and agents from the public catalog (`organizationPlansOptions`). If the catalog fails, the radios keep only their names and creation is not blocked. `createCompany` always sends `tier`.
- Its requests go through `companies-api.ts`; retain the `useSessionCurrent()` post-await fence before errors, reset or `onCreated`. The caller owns query invalidation.
- `UserCard` takes `canToggle`, pending state and callbacks; keep the overlay link `z-10` and actions `z-20`. The card carries `data-user-anchor` (user id) and its link calls `onOpen(offset)` with the card's viewport offset, which the Users page stores for the return from user detail.
- `TransferAgents` renders nothing unless `canTransferMemberAgents(user, source)` (active non-PA `org_admin`, same tenant, end-user source), no `mustChangePassword`, and `source.tenant_id`. Its dialog uses Radix Dialog directly, not a `ui/` primitive; `onOpen` tells the windowed roster the dialog opened, so the row stays mounted until focus is back on its trigger.
- Transfer submit stays disabled until source detail and every-cursor recipient list are loaded and settled; source is re-checked against the viewer and selected agents against the fresh non-system list. Recipients must pass `isAgentTransferTarget`; errors map through `agentLifecycleError`. Mutations come from `hooks/agent-transfer-options.ts` via `useSessionMutation`.
- `AgentDailyMessages` renders only when the agent has `daily_messages`. Its reset dialog requires `canResetAgentDailyMessages(user, owner)` and no password-change lock; the trigger is disabled below the limit. Pending reset blocks dialog close and repeat submission; retain its error/success announcements and session-owned mutation.
- Keep company form/status UI in `companies/`, user rows, transfer and daily messages in `users/`, shared shells in `layout/`, marks in `brand/`, and reusable primitives in `ui/`.
