# web-e - end-user web UI

**Generated:** 2026-11-16
**Commit:** 86583502
**Branch:** 2026November

Parent: [monorepo router](../AGENTS.md). Prefer the deepest guide below; engine routes/tests remain behavior truth.

## OVERVIEW

Public landing (`/`), member auth/org funnel, and workspace (`/app/*`). React 19 + Vite 8 + React Router + Tailwind v4; TanStack Query is workspace-only, RHF/Zod serve auth forms. Operator UI belongs in `web-a`.

## WHERE TO LOOK

| Task | Source / guide |
|------|----------------|
| SPA assembly | `src/main.tsx`, `src/App.tsx` |
| Routes and gates | [routes/AGENTS.md](./src/routes/AGENTS.md) |
| Landing, organization payment, auth, invitation join and transfer | [pages/AGENTS.md](./src/pages/AGENTS.md) |
| Member screens, admissions, agent tabs | [pages/app/AGENTS.md](./src/pages/app/AGENTS.md) |
| Component families, chrome, brand, primitives | [components/AGENTS.md](./src/components/AGENTS.md), then its chat/layout/sections/ui guides |
| HTTP, sockets, tickets, domain clients | [lib/AGENTS.md](./src/lib/AGENTS.md), then [lib/chat/AGENTS.md](./src/lib/chat/AGENTS.md) |
| Member DTO adapters and admission schemas | [lib/types/AGENTS.md](./src/lib/types/AGENTS.md) |
| Query options, session scopes, funnel and chat hooks | [hooks/AGENTS.md](./src/hooks/AGENTS.md) |
| Session ownership | `src/lib/auth-session.ts`, `auth-session-controller.ts`; `src/hooks/auth-provider.tsx`, `session-workspace.ts`, `session-query-scope.ts` |
| Admission access gating | `src/lib/admission-access.ts`, `src/hooks/use-admission-access.ts`, `src/components/layout/admission-access-gate.tsx` |
| Boards (rail flag, list, board shell, settings) | `src/lib/workspace-access.ts` (what the tenant read opens), `src/lib/boards-*.ts`, `src/lib/board-*.ts`, `src/hooks/board-*.ts` and `use-board-*.ts`, `src/components/boards/`, `src/pages/app/boards.tsx` and `board.tsx`. web-a owns board create/rename/delete and board admins, so web-e shows none. The ticket view (virtualized per-column lists, drag, version poll, ticket window, mention combobox) imports `@tanstack/react-virtual` and `@atlaskit/pragmatic-drag-and-drop*` only from files the lazy `board.tsx` chunk reaches. The minified bundle strips package names, so prove chunk membership with markers (`observeElementRect`, `pdnd`) in `dist/assets/*.js`, not `grep atlaskit` |
| Node and browser checks | [tests/AGENTS.md](./tests/AGENTS.md), [e2e/AGENTS.md](./e2e/AGENTS.md) |
| Theme and shared styles | `index.html`, `src/hooks/theme-provider.tsx`, `src/index.css` |
| Language, translations and locale formatting | `src/hooks/translation-provider.tsx`, `src/hooks/use-translation.ts`, `src/lib/i18n/`; contract in the hooks guide |
| Production / verification | `Dockerfile`, `docker/Caddyfile`, `package.json`, `../.github/workflows/frontend-ci.yml` |

## RUNTIME CONTRACTS

- `main.tsx`: ThemeProvider wraps TranslationProvider, which wraps App. `App.tsx`: RootErrorBoundary (reloads on Try again) wraps AuthProvider, AppRouter, and Toaster; route-level failures stop earlier at `RouteErrorBoundary` (routes guide). `main.tsx` reloads once per URL on `vite:preloadError` for stale deploys, deciding a task later and skipping a failure only a speculative route preload saw (`isSpeculativeImportFailure`). Never add QueryClient here or in main; AppShell is the only QueryClientProvider.
- The entry chunk holds the providers, router, session store and route error boundary. Pages, layouts, the Vietnamese catalog and the auth client (with zod and the generated schemas) load through `retryingLazy`/`retryingImport`. CI caps the entry and its modulepreloads with `bundle-budget.json` (`../.github/scripts/check-bundle-budget.mjs`), plus the static import closure of each module under `routeGzipBytes` (`AppShell`, the agents list) read from `dist/.vite/manifest.json`; `tests/entry-imports.test.ts` fails when zod, the generated contracts or the auth client become static imports of `main.tsx`, and when framer-motion becomes a static import of `AppShell`.
- Route composition and password, organization, admission and onboarding gate ordering live in the routes guide. Keep route changes paired with the corresponding gates and workspace navigation.
- Organization creation is a public, paid flow with no session: the landing pricing form requests a server price quote (`POST /api/organization-admissions/quote`, stores nothing), keeps it in sessionStorage `maraclaw-organization-quote` (parsed with the generated schema; malformed or expired quotes are dropped) and navigates to the public `/organization-payment` route, which shows the transfer amount and bank details and sends the quote token with the receipt file (`POST /api/organization-admissions`). A platform admin approves later. The route stays outside `/app` and never uses AppShell.
- Member auth uses server-enforced member-audience routes and DTOs. `auth-storage.ts` owns localStorage `maraclaw-enduser-token`, never the admin token; logout is local, not an API call. SSO state uses sessionStorage.
- Capture the current session owner for async work; discard stale completions after logout, replacement, or tenant switch. Use session-scoped workspace query/mutation hooks; AppShell creates a per-owner QueryClient and cancels/clears retired-owner work.
- Join is invitation-driven: `/join` previews a code, then accepts it or continues in the default organization. Transfer requires an invitation code plus password, loads a quote and may force an explicit paid or free choice. Results are an immediate join (access token), a pending/approved admission, or a payment-review transfer request. Pending outcomes keep the source session and link to `/app/admissions/:id` or `/app/admissions/transfers/:id`; approved admissions enter the target only through the switch/replacement session flow.
- Keep the FOUC script (`public/theme-init.js`, loaded synchronously from `index.html` because the image CSP blocks inline scripts) and ThemeProvider aligned: `maraclaw-theme`, system/light/dark resolution, and theme-color `#faf8f5` / `#1c1612`. ThemeToggle uses the provider, not another theme store.

## CONVENTIONS AND BOUNDARIES

- Prefer `@/` imports (`@/*` maps to `src/*` in Vite and TS). Kebab-case files, named PascalCase component exports; App remains the default-export component. Import concrete files; no new barrels beyond existing ones.
- Tailwind v4 is CSS-first: `src/index.css` owns `@theme inline`, `:root`, `.dark`; no `tailwind.config.*` or PostCSS setup. Shared visual conventions live in the components guide.
- Lint is Oxlint (`.oxlintrc.json`), not ESLint/Prettier. TS uses `verbatimModuleSyntax` (`import type`) and `erasableSyntaxOnly` (no enums).
- Engine I/O goes through `src/lib/http.ts`, never page-level fetch. Add a focused `lib/*-api.ts` for new domains rather than growing `workspace-api.ts`; the latter is now a facade that re-exports the agents, work, onboarding, channels and schedule clients.
- `src/lib/engine-contracts.generated.ts` is generated from `../engine/contracts/api-contract.json`. Regenerate it with `npm run contracts:generate`; never hand-edit it.
- Chat attempts mint fresh HTTP-authenticated single-use tickets; JWTs stay in headers, never socket/file URLs. Files-tab previews and all native downloads mint per action/mount; redemption URLs stay relative/same-origin. Chat attachment previews alone use authenticated metadata/bytes through `http.ts`, with fresh access/version checks on every opening and an owner-scoped bounded memory cache. Detailed lifetimes and stale-preview rules: lib guide.
- No member admin screens or `/api/admin/*`; no LLM provider/model names, pickers, key or subscription controls. Org admins manage these in `web-a` `/models`, including Grok/ChatGPT subscriptions; members inherit the company pool.
- Directory retains People and Org Departments; provider organization sync and the Synced view are retired. Keep org department summaries separate from custom-list agent department grants. Grants are `use`, not `manage`; department creation/membership stays in web-a Users. Member rename/permission rules: workspace and lib guides.
- Landing features 12 of 22 engine role templates. Channel claims must follow engine truth, not badge copy; sections guide records incomplete WhatsApp/Discord/Atlassian support and absent Email/Google Workspace channel types.
- Static assets live in `public/`; no `src/assets/`. `public/icons.svg` is unused; workspace rails use `public/nav-icons/`.

## ENVIRONMENT AND SERVING

- Public `VITE_*` only, never secrets. Empty `VITE_API_BASE_URL` means same-origin; never use `http://0.0.0.0:8000`.
- Vite serves :5173 (`host: true`); `/api`, `/ws` (websocket), `/p`, `/f` proxy to `VITE_DEV_API_PROXY` or `http://127.0.0.1:8000`. Production proxies these to `maraclaw-engine:8000`, body limit 51MiB (50 MiB file plus multipart framing), and rewrites root WeCom domain-verification files (`/WW_verify_<token>.txt`) to `/api/wecom-verify/<filename>`; keep that Caddyfile pattern in step with the engine's `_VERIFY_FILENAME_RE`.
- Docker builds with Node 26.15.1 and serves via Caddy (`caddy:2.11.9-alpine`) running as non-root uid 101 on :8080, health `GET /healthz`, SPA fallback. `/theme-init.js` and `/fonts/fonts.css` (`@early`) are served `no-cache` so browsers revalidate them; never give these fixed-name files the 7-day `@static` cache. Never long-cache `index.html`, run as root, or switch to port 80.
- Fonts are self-hosted in `public/fonts/` and loaded through `/fonts/fonts.css`, compatible with CSP `font-src 'self' data:`; preserve the upstream licenses and Unicode subsets. External APIs require `connect-src` edits. Local Office parsing uses only `script-src 'wasm-unsafe-eval'` and `worker-src 'self' blob:`; never add JavaScript `unsafe-eval`, data workers or remote viewer/font hosts. Reset/verify email links prefer engine CORS-allowlisted Origin/Referer, otherwise configured `PUBLIC_BASE_URL`.

## COMMANDS AND CHECKS

Run from `web-e/` (no root npm workspace):
```bash
npm ci
npm run dev
npm run contracts:generate   # rewrite src/lib/engine-contracts.generated.ts from the engine contract
npm run contracts:check      # same generator with --check; fails when the file is stale
npm run lint
npx tsc -b
npm test           # tsc -p tsconfig.tests.json && node --test tests/*.test.ts
npm run build      # tsc -b && vite build -> dist/
npm run preview
npm run test:e2e    # Playwright; requires Chromium
docker build -t maraclaw-web-e .
docker run --rm -p 8080:8080 maraclaw-web-e
```

`npm test` uses TypeScript checks plus Node's test runner, not Vitest/Jest. Frontend CI runs `contracts:check`, lint, `tsc -b`, `npm test`, build and Docker build, then `../.github/scripts/smoke-caddy-image.sh` boots the image and checks `/healthz` and the cache headers.
Playwright `test:e2e` runs in the workflow's independent `browser` matrix across four parallel shards after installing Chromium and its system dependencies, with two workers per shard, a 90-minute job timeout and shard-specific failure artifacts. `playwright.config.ts` uses `testDir: './e2e'` with a build + preview webServer at `http://127.0.0.1:4173`; CI timeouts are 60 seconds per test, 10 seconds per assertion and 180 seconds for server startup (local: 30, 5 and 60 seconds). Test layout and conventions: [tests/AGENTS.md](./tests/AGENTS.md), [e2e/AGENTS.md](./e2e/AGENTS.md).
