import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { hashKey, QueryClient, QueryObserver } from '@tanstack/react-query'

import { createSessionQueryScope } from '../src/hooks/session-query-scope.ts'
import { admissionAccessOptions } from '../src/lib/admission-access.ts'
import { agentExistenceOptions, agentOptions } from '../src/lib/agents-query.ts'
import { myTenantOptions } from '../src/lib/auth-api.ts'
import { authSession } from '../src/lib/auth-session.ts'
import { onboardingStatusOptions } from '../src/lib/onboarding-api.ts'
import { prefetchAgentChat } from '../src/lib/workspace-prefetch.ts'

const agentId = '5458ec51-a954-4306-8626-68e16921d95f'
const tenantId = 'tenant-a'
const agent = {
  id: agentId, name: 'Assistant', role_description: 'Assistant', status: 'running', creator_id: agentId,
  autonomy_policy: {}, tokens_used_today: 0, tokens_used_month: 0, created_at: '2026-10-25T08:00:00Z',
}
const tenant = { id: tenantId, name: 'Company', slug: 'company', is_default_end_user_org: false }
const onboarded = {
  exists: true, status: 'completed', current_step: 'completed', entry_mode: null,
  personal_assistant_agent_id: null, completed_at: '2026-10-25T08:00:00Z',
}
const answers: Readonly<Record<string, unknown>> = {
  '/api/tenants/me': tenant,
  '/api/company-admissions/mine/page': { items: [], next_cursor: null },
  '/api/onboarding/status': onboarded,
  '/api/agents/page': { items: [agent], next_cursor: null, has_more: false },
  [`/api/agents/${agentId}`]: agent,
}
// Exactly the gates' reads: no OpenClaw update check, session POST, history page or socket ticket.
const gateReads = [
  `GET /api/agents/${agentId}`,
  'GET /api/agents/page?limit=1',
  'GET /api/company-admissions/mine/page',
  'GET /api/onboarding/status',
  'GET /api/tenants/me',
]
const drain = () => new Promise<void>((resolve) => { setImmediate(resolve) })

function workspace() {
  authSession.adoptStoredSession(authSession.capture())
  // AppShell's defaults: the 30 s stale time the gates read with comes from the client, for them and the prefetch alike.
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: 30_000, retry: 1, refetchOnWindowFocus: false } } })
  return { client, scope: createSessionQueryScope(authSession, authSession.capture(), client) }
}

/** Answers every read only on `release`, and records each request as it starts. */
function heldApi(t: TestContext) {
  const started: string[] = []
  const held: (() => void)[] = []
  t.mock.method(globalThis, 'fetch', (input: string, init?: RequestInit) => {
    const url = new URL(input, 'https://fixture.test')
    const limit = url.pathname === '/api/agents/page' ? `?limit=${url.searchParams.get('limit')}` : ''
    started.push(`${init?.method ?? 'GET'} ${url.pathname}${limit}`)
    const answer = Promise.withResolvers<Response>()
    held.push(() => answer.resolve(Response.json(answers[url.pathname])))
    return answer.promise
  })
  return { started, release: () => { for (const answer of held.splice(0)) answer() } }
}

test('Given a cold link into agent chat, one call starts both route chunks and every gate read before any is answered, and the gates reuse them', async (t) => {
  // Given
  const { client, scope } = workspace()
  t.after(() => client.clear())
  const api = heldApi(t)
  let preloads = 0
  // When
  prefetchAgentChat(scope, { agentId, tenantId, preloadRoutes: () => { preloads++ } })
  await drain()
  // Then
  assert.equal(preloads, 1)
  assert.deepEqual([...api.started].sort(), gateReads)
  api.release()
  const [organization, pending, onboarding, existence, loaded] = await Promise.all([
    client.query(myTenantOptions()), client.query(admissionAccessOptions(scope.owner, tenantId)),
    client.query(onboardingStatusOptions()), client.query(agentExistenceOptions()), client.query(agentOptions(agentId, true)),
  ])
  assert.deepEqual(organization, tenant)
  assert.equal(pending, false)
  assert.equal(onboarding.status, 'completed')
  assert.deepEqual(existence.items.map((item) => item.id), [agentId])
  assert.equal(loaded.id, agentId)
  // When the gates mount their own observers on that client, Then they read the fresh entries without asking again
  const observers = [
    new QueryObserver(client, myTenantOptions()), new QueryObserver(client, admissionAccessOptions(scope.owner, tenantId)),
    new QueryObserver(client, onboardingStatusOptions()), new QueryObserver(client, agentExistenceOptions()),
    new QueryObserver(client, agentOptions(agentId, true)),
  ]
  const unsubscribes = observers.map((observer) => observer.subscribe(() => undefined))
  t.after(() => { for (const unsubscribe of unsubscribes) unsubscribe() })
  assert.deepEqual(observers.map((observer) => observer.getCurrentResult().status), observers.map(() => 'success'))
  assert.equal(api.started.length, gateReads.length)
})

test('Given a prefetched read that fails, nothing rejects unhandled and the gate reads again with its own observer', async (t) => {
  // Given an admission check whose first answer is an outage
  const { client, scope } = workspace()
  t.after(() => client.clear())
  let checks = 0
  t.mock.method(globalThis, 'fetch', async (input: string) => {
    const path = new URL(input, 'https://fixture.test').pathname
    if (path === '/api/company-admissions/mine/page' && ++checks === 1) return Response.json({ detail: 'Unavailable' }, { status: 503 })
    return Response.json(answers[path])
  })
  const options = admissionAccessOptions(scope.owner, tenantId)
  const failed = new Promise<void>((resolve) => {
    const unsubscribe = client.getQueryCache().subscribe((event) => {
      if (event.type === 'updated' && event.action.type === 'error' && event.query.queryHash === hashKey(options.queryKey)) {
        unsubscribe()
        resolve()
      }
    })
  })
  prefetchAgentChat(scope, { agentId, tenantId, preloadRoutes: () => undefined })
  await failed
  // When AdmissionAccessGate mounts its observer
  const observer = new QueryObserver(client, options)
  const answered = new Promise<boolean | undefined>((resolve) => {
    const unsubscribe = observer.subscribe((result) => {
      if (result.status !== 'success') return
      unsubscribe()
      resolve(result.data)
    })
  })
  // Then it decides from its own fresh read
  assert.equal(await answered, false)
  assert.equal(checks, 2)
})

test('Given the owner changes while prefetched reads are pending, their late answers never reach the cache', async (t) => {
  // Given
  const { client, scope } = workspace()
  const unsubscribe = scope.subscribe()
  t.after(() => { unsubscribe(); client.clear() })
  const api = heldApi(t)
  prefetchAgentChat(scope, { agentId, tenantId, preloadRoutes: () => undefined })
  await drain()
  assert.equal(api.started.length, gateReads.length)
  // When another sign-in replaces the owner, and the old reads are answered afterwards
  authSession.adoptStoredSession(authSession.capture())
  assert.equal(client.getQueryCache().getAll().length, 0)
  api.release()
  await drain()
  // Then nothing was stored, and the retired workspace starts no further reads
  assert.equal(client.getQueryCache().getAll().filter((query) => query.state.data !== undefined).length, 0)
  prefetchAgentChat(scope, { agentId, tenantId, preloadRoutes: () => undefined })
  await drain()
  assert.equal(api.started.length, gateReads.length)
})
