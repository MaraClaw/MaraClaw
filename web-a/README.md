# MaraClaw Admin (`web-a`)

Operator console for **platform admins** and **tenant admins** (org admins).  
Talks to the FastAPI backend in `../engine` - see [`engine/docs/admin-apis.md`](../engine/docs/admin-apis.md).

## Stack

| Layer | Choice |
|-------|--------|
| UI | React 19 + TypeScript |
| Build | Vite 8 |
| Styling | Tailwind CSS v4 (`@tailwindcss/vite`) + `tailwind-merge` + CVA + `clsx` |
| Primitives | Radix UI (dialog, dropdown, select, tabs, checkbox, switch, …) |
| Icons / motion | `lucide-react`, `framer-motion` |
| Routing | `react-router-dom` |
| Data | `@tanstack/react-query`, `@tanstack/react-table` |
| Forms | `react-hook-form` + `@hookform/resolvers` + `zod` |
| Charts | `recharts` |
| Toasts | `sonner` |
| Dates | `date-fns` |

Brand tokens and mark align with `web-e` (shared warm OKLCH palette + `public/maraclaw-mark.svg`).

## Develop

```bash
cd web-a
npm install
npm run dev
# → http://localhost:5174
```

Dev server proxies `/api` → `http://127.0.0.1:8000` (override with `VITE_DEV_API_PROXY`).  
Optional public API base: copy `.env.example` → `.env` and set `VITE_API_BASE_URL`.

## Build

```bash
npm run build
npm run preview
npm run lint
```

## Docker (production)

Multi-stage image: **Node.js 26** builds the Vite SPA; **Caddy 2.11.9 (alpine)** serves `dist` on port **8080**.

```bash
# From web-a/
docker build -t maraclaw-web-a .

# Optional: bake a public API origin into the client (prefer same-origin /api proxy instead)
docker build -t maraclaw-web-a \
  --build-arg VITE_API_BASE_URL=https://api.example.com \
  .

# Join the edge network the engine launcher created (alias maraclaw-engine there); start the engine first.
docker run --rm --network maraclaw_network_edge -p 8080:8080 maraclaw-web-a
# open http://localhost:8080
# health: http://localhost:8080/healthz
```

Notes:

- Image runs as non-root (`caddy` user, uid 101), SPA fallback for React Router.
- `VITE_AUTH_BYPASS` is ignored in production builds (`import.meta.env.DEV` only).
- Caddy proxies same-origin `/api/` → `http://maraclaw-engine:8000` without stripping `/api`. Run this container on the edge network only (`--network maraclaw_network_edge`, created by either launcher), where the engine has alias `maraclaw-engine`; agent guests never join it, and the engine trusts `X-Forwarded-For` only from its addresses. Caddy resolves `maraclaw-engine` per connection, so requests get 502 until the engine launcher has attached the engine there: start the engine first.

## Structure

```
web-a/
├── index.html
├── vite.config.ts          # @ alias, React + Tailwind, /api proxy, :5174
├── components.json         # shadcn new-york / zinc / CSS vars
├── .env.example
├── public/                 # favicon + brand mark
└── src/
    ├── main.tsx            # ThemeProvider → App
    ├── App.tsx             # QueryClient + router + toaster
    ├── index.css           # Tailwind v4 + design tokens
    ├── routes/             # BrowserRouter routes
    ├── pages/              # Route screens (scaffold placeholders)
    ├── components/
    │   ├── ui/             # Button, Card, Badge, Separator, …
    │   ├── layout/         # AdminShell (sidebar)
    │   └── brand/
    ├── hooks/              # theme
    └── lib/                # cn(), api base helpers
```

## Auth

- Login page: `/login` → `POST /api/auth/login`
- Forgot password: `/forgot-password` → `POST /api/auth/forgot-password` (requires engine SMTP)
- Reset password: `/reset-password?token=…` → `POST /api/auth/reset-password`  
  Engine email links use `{public_base_url}/reset-password?token=…` - point that base URL at this admin app when operators should land here.
- Change password (signed in): `/settings#change-password` → `PUT /api/auth/me/password`; legacy `/account` redirects to Settings
- Session: Bearer JWT in `localStorage` (`maraclaw-admin-token`), restored via `GET /api/auth/me`
- Allowed roles: `platform_admin`, `org_admin` (and `identity.is_platform_admin`)
- Multi-tenant accounts get an organization picker after credentials
- Protected routes redirect anonymous users to `/login`

## Status

Shell + **login/session** shipped. Feature screens remain placeholders wired to API hints.

## Recent Activity

Open **Activity** in desktop or mobile navigation, or visit `/activity`. Platform admins can filter by exact action, tenant UUID, and actor UUID. Organization admins can filter by exact action only; the API derives the organization from the signed-in session.

This is best-effort operational history, not a complete compliance ledger. The view requests up to 100 recent matching events (the API client accepts limits from 1 to 500), newest first, with nullable actor, target, tenant, IP, and timestamp fields. Expand an event to inspect its changes and details. Filters are applied on submit; Refresh activity reloads the current filter. Password-change requirements block this route like the other protected operational screens.

The standalone browser check uses synthetic wire responses, an ephemeral Vite port, and disposable browser contexts, without changing a backend store:

```bash
node tests/admin-audit.browser.mjs
```

It covers both admin roles, desktop/mobile navigation, filter cancellation, nullable/details rendering, failure recovery, password gates, and session replacement. Each run prints its unique temporary artifact directory; set `ADMIN_AUDIT_ARTIFACTS` to choose an owned output directory instead. `receipt.json` records scenarios, screenshots, and owned-resource cleanup. It runs separately from `npm test`.

## Selected browser regression gate

From `web-a/`, use the installed `@playwright/test` and an already installed Chromium:

```bash
npm run test:e2e
# Optional existing browser binary and owned output directory:
CHROMIUM_EXECUTABLE=/path/to/chromium PLAYWRIGHT_OUTPUT_DIR=/owned/evidence npm run test:e2e
```

`playwright.config.ts` explicitly selects `e2e/company-form.spec.ts`, `payment-navigation.spec.ts` and `admin-access.spec.ts`. These cover actionable invalid company submission, associated errors/focus, normalized valid submission with pending duplicate prevention, Payments current state and phone rail visibility on both detail aliases, and platform/org-admin, member, anonymous and password-change access gates. Each runs on desktop/phone in light/dark. The company schema, API normalization and session fences remain unchanged; invalid drafts can now submit for validation, and only an in-flight submit disables Create company.

The gate starts Vite on an ephemeral port with its own cache, seeds synthetic auth and HTTP interception before navigation, rejects unexpected calls, and blocks the backend proxy. External font CSS is replaced with an empty offline response. No engine, browser skill, personal profile or local absolute path is required. Browser contexts and Vite/cache resources close on success and failure. Local test outputs default to a unique temporary directory; set `PLAYWRIGHT_OUTPUT_DIR` to retain evidence in a chosen location. Failed tests retain a trace and screenshot.

The `admin-browser` job in `../.github/workflows/frontend-ci.yml` installs locked npm dependencies plus Chromium/system dependencies, runs this selected gate, and uploads failure artifacts for 14 days. Existing standalone `.browser.mjs` entrypoints remain separate; never execute their support modules with a wildcard.

## Related

| Package | Role |
|---------|------|
| `engine/` | Backend API source of truth |
| `web-e/` | End-user UI: public landing + member workspace |
