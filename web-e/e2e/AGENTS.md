# web-e/e2e

Scope: browser scenarios and explicitly imported fixtures, data modules and case registrars. Discover the current set with `ls e2e/*.spec.ts` (Playwright runs these), `ls e2e/*-fixture.ts`, `ls e2e/*-data.ts` and `ls e2e/*-cases.ts`.

## How to run

From `web-e/`, as declared in `package.json`:
```bash
npm run test:e2e
```
- Script expands to `playwright test`; configuration: `../playwright.config.ts`.
- Configured server command: `npm run build && npm run preview -- --host 127.0.0.1 --port 4173`.
- `testDir: './e2e'`; project `chromium` uses `Desktop Chrome` with the bundled full Chromium channel (`channel: 'chromium'`), including its new headless mode. The installed headless shell exited prematurely in a direct lifetime probe; preserve the full-browser selection when overriding test configuration.
- `baseURL` is `http://127.0.0.1:4173`; existing server reuse only outside CI.
- `fullyParallel: true`; CI forbids focused tests and enables one retry; local retries: zero.
- Trace mode: `on-first-retry`, not an always-on local trace.

## What CI runs

- `../../.github/workflows/frontend-ci.yml` selects the `web-e` package.
- Its Unit tests step executes `npm test`, whose runtime glob is `tests/*.test.ts`.
- Its independent `browser` matrix runs four parallel shards (`shard: [1, 2, 3, 4]`, `fail-fast: false`) with a 90-minute timeout per job. Each installs locked dependencies and Chromium with system dependencies, then runs `npm run test:e2e -- --workers=2 --shard=${{ matrix.shard }}/4 --reporter=line,html`. Failed shards upload `playwright-report/` and `test-results/` as `web-e-playwright-${{ matrix.shard }}`.
- CI timeouts are 60 seconds per test, 10 seconds per assertion and 180 seconds for server startup; local timeouts remain 30, 5 and 60 seconds, respectively.

## Conventions

- Scenario filenames: kebab-case `*.spec.ts`; import `test`/`expect` from `@playwright/test`.
- No conftest-style auto setup, global setup module or shared extended `test` instance.
- Fixtures are ordinary explicit imports, one per domain, named `*-fixture.ts`; plain scenario data lives in `*-data.ts`. Read the fixture a spec imports before adding a route handler.
- `session-fencing-fixture.ts`: shared `prepareWorkspace`, synthetic identities, cross-tab writes and deferred creation barriers.
- `boards-fixture.ts`: `prepareBoards(page, options)` composes `prepareWorkspace`, serves `GET /api/tenants/me` as a company with `boards_enabled` (`enabled`) and the `/api/boards*` routes from mutable `state` (boards, members, candidates, columns, `tickets` held per column so deleting one without `move_to` answers 409 `column_not_empty`; `refuse(call)` swaps in a refusal, `handle(call)` answers a request itself first) and returns `{ state, calls }`. Rail specs for other features need no Boards label: the entry shows only when the tenant read says `boards_enabled: true`.
- `board-view-fixture.ts`: `prepareBoardView(page, tickets, state?)` puts `ticketWorld` behind `handle`: engine-like versions, order, moves, patches, comments and mention search over its own copies of the tickets; `world.bump(id, change)` is someone else changing the board; `holdMentionSearch(page, q)` (register it after `prepareBoardView`) holds one mention search answer until `release()`. `board-view.spec.ts` covers the board view (keyboard and pointer moves, the 1,000-ticket window, poll, mentions, sheet); the poll cases drive `page.clock`.
- The workspace bell reads `GET /api/notifications/unread-counts` (`{ all, tool, approval, social, broadcast }`), never the scalar `unread-count`: a fixture that serves the shell answers that path, and `notifications-fixture.ts` computes each category from its rows.
- Most domain fixtures compose that helper; preserve strict synthetic HTTP and WebSocket routing.
- Files that export a `register…Tests()` function (for example `*-cases.ts`, `selected-notification-moves.ts`) are case registrars. The owning `*.spec.ts` invokes them at top level; they are not independent specs.
- Screenshot evidence uses `testInfo.outputPath(...)`, not a shared fixed output filename.
- `chat-receipt-visual.spec.ts`: widths 390/1440/1920, light/dark, controlled clock and reduced motion.
- `agent-lifecycle-fixture.ts` exports `routeAgentAction(page, action, answer)`, which intercepts POST `/start`, `/stop` or `/start-new-container` of the fixture agent and returns the call count and request bodies. `agent-runtime-loss.browser.mjs` is an owned-browser script, not a Playwright spec (it needs `BROWSER_SKILL_ROOT` and `CHROMIUM_EXECUTABLE`); it answers POST `/start` and `/start-new-container` with 202 and the pre-start agent, as the engine does.
- `openclaw-update-pages-fixture.ts`: `routeNoticePages` serves the notice page endpoint `size` agents at a time (`held` delays a cursor, `failing` answers it 503), `recordCalls` logs the page requests in browser order and its `beacon` is a request no earlier one can overtake, so absence of a poll is asserted after `page.clock.fastForward`.
- `chat-stream-fixture.ts`: frame control for live replies. `installFrameClock` before `goto`, `holdFrames` once the chat has settled, `paintFrame` for one frame, and `handled` as an ordered barrier proving earlier socket frames were accepted. `sendChunk` takes an optional `base_seq` and `sendReplacement` sends a `replace` snapshot, for the dropped-frame cases.
- `upload-policy-fixture.ts`: `routeUploads` answers chat uploads with a callback (`'drop'` loses the response after acceptance) and returns the attempts (`upload_id`, `agent_id`, file name read from the multipart body by `uploadForm`); `idempotentEngine` replays the first answer for a repeated identity and saves a suffixed copy for a new one. `chat-upload-identity-cases.ts` registers the identity, edited-draft, socket-retry, navigation and disconnect-before-submission cases from `chat-submission-fencing.spec.ts`.
- `okr-outreach-fixture.ts` serves an OKR page (`role`, `enabled` and a `sync` answer are options) whose Nudge answer is a callback and whose gap preview is computed from `state.gaps` (`total` counts them all, twenty are listed; `preview` replaces the answer, `hold` keeps a read in transit after its answer was copied). `calls` logs the preview, sync and nudge requests in browser order, `violations` any read of the full members-without-okr answer, the directory or relationship pages, and `beacon()` proves an absent read was never sent. `okr-outreach-cases.ts` registers the button, feedback, click-guard and session-isolation cases, invoked from `community-workspace.spec.ts`; `okr-gap-preview.spec.ts` covers the bounded preview, who may read it, the sync refresh, failed and over-bound answers, a held read across a session replacement, and a nudge that names no one. `people` also serves the OKR agent's People page (`state.people`, add and remove logged in `calls`) and `holdSettings` keeps the settings read in transit so the preview starts offline; `okr-gap-preview-states.spec.ts` covers the loading and offline-paused status (never a zero count) and the refresh after a relationship add or remove or a sync, including a first read still in flight, reaching the People page by a client-side route change so the query cache survives.
- `org-departments-fixture.ts`: `prepareOrgDepartments` serves the Directory and agent-creation department routes. Option pages are `GET /api/departments/options/page` (`optionsPageSize` 20) from the mutable `departments` list: `optionPages` logs the query strings in browser order, `refusedOptionPages` what the engine would refuse (a tenant, a blank or untrimmed search, a cursor of another search), `unpagedRequests` any read of the unpaged `/api/departments/options` and `privilegedRequests` any of the admin list; `manyDepartments`, `optionsRequest` and `optionsPage` build and answer pages. `org-department-search-cases.ts` registers the Directory paging, search and rename cases from `org-departments.spec.ts`; `agent-new-department-search.spec.ts` covers the agent-creation choices and their retained selection, the Create reason for a search that matches nothing (English and Vietnamese, via `LANGUAGE_STORAGE_KEY`) and Enter in the search never submitting the form (counted through a `submit` listener, not a network wait).
- `agent-approvals-fixture.ts`: `prepareApprovals` / `routeApprovals` serve a creator's Permissions page and the engine's approval routes from a mutable row list (keyset pages over `(created_at, id)`; `calls` in browser order, `legacy` for any whole-history read, `violations` for off-contract requests, and `clean()` asserts both are empty). `holdPage` delays an answer that was read (and copied) on arrival, so it can be stale, `holdResolve` keeps a decision in transit (nothing is stored until it is let go), `failNextPage`, `refuseNextResolve(status, reason)` and `loseNextResolve(applied)` script failures, `external` changes the list as another reviewer. it also exports the list locators (`entry`, `decide`, `pager`, `filter`, `toast`). `agent-approvals.spec.ts` covers paging, filters, outcomes, retries and agent switching, `agent-approvals-decisions.spec.ts` decisions, locks and recovery, and `agent-approvals-visual.spec.ts` the 390 and 1440 light and dark captures.

## Invariants for new tests

- Keep state per scenario; parallel execution must not depend on another spec's storage or routes.
- Seed synthetic storage and intercept network traffic before navigating into the scenario.
- Assert unexpected endpoint/method/body/auth combinations; never silently contact a live backend.
- Use deferred request/release barriers for races; release held responses and close peer pages in `finally`.
- Exercise late-response behavior after session replacement, same-token reissue and cross-tab change where relevant.
- Prefer accessible-role/name locators; retain keyboard, focus and expanded-state assertions.
- Preserve the existing viewport/theme matrix when extending a visual scenario.
- Assert behavior before taking screenshots; keep artifacts scenario-owned through `testInfo`.
