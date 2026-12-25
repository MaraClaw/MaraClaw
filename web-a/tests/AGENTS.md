# web-a/tests

Scope: Node contract tests plus standalone synthetic browser QA, harnesses and fixtures, all flat in this directory.
The file set changes often; list the directory instead of trusting any inventory.

## How to run

From `web-a/`, as declared in `package.json`:
```bash
npm test
```
- Exact script: `tsc -p tsconfig.tests.json && node --test tests/*.test.ts`.
- `../tsconfig.tests.json` includes `tests` and extends `../tsconfig.app.json`.
- TS/TSX helpers, fixtures and type proofs (`api-request.types.ts`) are typechecked; `.mjs` browser files are neither typechecked by this config nor selected by the Node test glob.
- `npm test` never starts a browser, Vite or the engine. `npm run test:e2e` separately runs the selected portable specs in `../e2e/`; no npm script invokes any `*.browser.mjs`.
- Generated contracts are checked separately by `npm run contracts:check`, not by this suite.

## What CI runs

- `../../.github/workflows/frontend-ci.yml`, `web-a` matrix entry: `contracts:check`, then Unit tests (`npm test`) on Node `26.15.1`.
- Board view Node tests (`board-*.test.ts`, `boards-query.test.ts`) mirror web-e's: pure helpers, client calls against a mocked `globalThis.fetch` (`board-ticket-fixture.ts` `serve()`) and query/mutation options on a real `QueryClient`; `boards-query.test.ts` pins the `['admin-boards', tenant, ...]` key prefix.
- The separate `admin-browser` job runs `npm run test:e2e` for company validation/submission, company deletion (a deleted company is not fetched again), payment aliases, admin access, avatars (`e2e/avatars.spec.ts`; `api.avatars = syntheticAvatars([...])` from `synthetic-avatars.ts` serves the picture addresses and records reads and writes, without it an image request fails the test), the company runtime measurement status and managed storage charges, the windowed Users roster, the paged department directory, the Boards page with the company Boards switch and the board view (`e2e/board-view.spec.ts`; its `board-view-fixture.ts` builds `boardView(tickets)` for `api.boards`, whose `view` hook in `synthetic-boards.ts` answers columns, tickets, comments, versions and mentions; `holdMentionSearch(page, q)`, `nextPoll(page, calls)` moves an installed clock on until the board reads its version again (one fixed `runFor` can run out before the page has the last answer), `holdLaterPages(page)` (a column's pages after its first), `holdTicketMove(page)` and `holdTicketCreate(page)` hold their answers until `release()`, and `pick(field, option)` chooses from a select by pointer) with `e2e/board-ticket-window.spec.ts` for the ticket window (details, status, type and priority saves, conflicts, background reads, focus, the phone layout). The dev server runs React StrictMode, which aborts each column's first page read once, so the 1,000-ticket scenario counts only reads the page did not abandon. Legacy standalone browser QA files remain outside CI; browser evidence from those files does not imply CI execution.

## Conventions

- Runnable Node cases: kebab-case `*.test.ts`, `node:test`, `node:assert/strict`, explicit relative `.ts` imports.
- No auto-loaded conftest/setup module. Shared helpers require explicit imports:
  - `helpers.ts`: `MemoryStorage`, `createFixture` (session policy + storage), `adminUser`, `tokenResponse`, `storageTarget`, `DeferredBodyResponse`.
  - `admin-audit-fixtures.ts`: `ownAuditSession` with owned synthetic-window/session teardown; audit records.
  - `admission-fixtures.ts`, `agent-lifecycle-fixtures.ts`, `transfer-review-fixtures.ts`: records parsed with the production schemas.
  - `capacity-fixtures.ts`: capacity orders and overviews parsed with the production schemas; `capacity-api.test.ts` stubs `window.localStorage` to sign in for the multipart and binary paths (they use the default admin session).
  - `organization-renewal-fixtures.ts`: renewal invoices and attempts; `renewalAttemptAt(number)` (same number, same id) and `renewalDetailPage(attempts, { before, limit })` build server-shaped detail windows for the API and options tests and for `e2e/organization-renewal.spec.ts`.
  - `poll-fixture.ts` (port of web-e's: `pageVisibility`, `pollInterval`, `focusRefetch`, `throttled`, `assertBackedOff`; `queryFn` also accepts `skipToken`) and `poll-expectations.ts` (`assertFixedPoll`: one option factory's cadence, back-off, Retry-After, hidden pause and focus resume on a stubbed API and the mocked `Date`). `grok-subscription-poll.test.ts` loads TanStack after defining `window`, because only a browser schedules refetch intervals; it drives a real observer with mock timers.
  - `roster-export-fixtures.ts`: owned session and download-document doubles for roster export.
  - `company-deletion-authorization-fixture.tsx`: browser-only React mounting fixture.
- Ownership tests (`http-ownership`, `mutation-ownership`, `query-ownership`, `session-*`, `*-session`) pin the session contracts: a retired owner's success, failure or 401 has no effect; a current 401 clears credentials and notifies auth. Extend them when touching `src/lib/session-policy.ts`, `http.ts` or `src/hooks/session-*`.
- `entry-imports.test.ts` walks the static imports of `src/main.tsx` and fails when zod, react-query, framer-motion, date-fns, tailwind-merge, the auth client or the shell enter the entry chunk; a second walk from `AdminShell` fails when framer-motion returns to the shell.
- Review/transfer/deletion query tests assert that disabled gates send no request and that decisions are guarded before any POST.
- The `.browser.mjs` suffix does not mean runnable. Read the header and imports first:
  - Executable entrypoints run scenarios at top level and have a header or README usage.
  - Support modules export fixtures, harnesses, cases or evidence helpers, including some named `*-fixture.browser.mjs`, `*-harness.browser.mjs`, `*-states.browser.mjs`, `*-actions.browser.mjs`, `*-browser-harness.mjs`, `*-owned-browser.mjs`, `*-cases.mjs`, `*-scenarios.mjs` and `*-evidence.mjs`.
  - A support module is shared by several entrypoints (for example the departments harness serves both departments and withdrawn-admission checks); change it with every importer in mind.

### Documented browser usage, not npm scripts

From `web-a/`; commands below come from `../README.md` or the executable's own header:
```bash
node tests/admin-audit.browser.mjs
node tests/tools.browser.mjs
node tests/notifications.browser.mjs
node tests/chatgpt-subscription.browser.mjs
ADMISSIONS_ARTIFACTS=/persistent/evidence node tests/admission-approvals.browser.mjs
```
- Entrypoints whose header documents no usage have no endorsed invocation; do not infer a wildcard runner or run fixture/harness modules as checks.
- Harnesses that load the browser skill's `omowright.mjs` take optional `BROWSER_SKILL_ROOT` and `CHROMIUM_EXECUTABLE` (an existing browser) and guard any set `OMO_BROWSER_ENGINE`; never bypass the guard. Pass the browser its profile through `profileArgs` and read its port with `devToolsPort` (`owned-chromium.mjs`): on macOS omowright refuses `--user-data-dir` and makes its own profile.
- Pages report a failed request in an error toast (`[data-sonner-toast][data-type="error"]`), not in a `role="alert"` box, and a synthetic session needs GUID ids or the console never leaves its loading screen.

### Artifacts and ownership

- Each suite names its own output variable (`ADMIN_AUDIT_ARTIFACTS`, `TOOLS_ARTIFACTS`, `ADMISSIONS_ARTIFACTS`, and similar). Admissions requires one outside disposable work; the others fall back to a temporary directory, and some of those join `process.env.TMPDIR`, so it must be set. Receipts and manifests record scenarios, screenshots and owned-resource cleanup.
- `company-deletion-artifacts/` is existing evidence, not a runner or automatically selected fixture directory.
- Keep new generated evidence out of source unless intentionally requested; retain owned-resource cleanup receipts.

## Invariants for new tests

- Keep Node test cases at root; adding a browser file does not add CI coverage.
- Reuse explicit storage/session fixtures; restore globals, logout owned sessions and clear query clients in context teardown.
- Assert wire parameters/schema errors, cancellation and stale-result isolation using captured requests and deferred responses.
- Browser scenarios must intercept synthetic traffic before it reaches a live API or Vite backend proxy.
- Release held barriers, drain pending requests and close owned pages/browser/Vite in cleanup, including failure paths.
- Preserve existing role, viewport, theme and keyboard/focus coverage when extending a browser scenario.
- Do not bypass browser-engine guards, install browsers implicitly or reuse personal profiles/credentials.
