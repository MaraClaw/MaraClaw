import assert from 'node:assert/strict'
import { test } from 'node:test'
import { QueryClient } from '@tanstack/react-query'

import { clawhubSearchOptions, retryClawhubSearch } from '../src/hooks/agent-skills-options.ts'
import { listInstalledAgentSkills } from '../src/lib/agent-skills-api.ts'
import { authSession } from '../src/lib/auth-session.ts'
import { ApiError, StaleSessionError } from '../src/lib/http.ts'
import { searchClawhub } from '../src/lib/workspace-api.ts'
import { assertForwardsCancellation } from './cancellation-fixture.ts'
import { DiscoveryBodyResponse } from './discovery-fixture.ts'
import { throttled } from './poll-fixture.ts'

const inventoryPath = '/api/agents/agent-a/files/installed-skills'
const inventory = (items: readonly { readonly name: string; readonly path: string }[]) => Response.json({ items })

test('installed skills come from one inventory request and keep the picker\'s locale order', async (t) => {
  // Given: the engine answers in code point order, where "Zeta" sorts before "beta"
  const requests: (readonly [string | undefined, string, string])[] = []
  t.mock.method(globalThis, 'fetch', async (input: string | URL | Request, init?: RequestInit) => {
    const url = new URL(String(input), 'http://fixture.test')
    requests.push([init?.method, url.pathname, url.search])
    return Response.json({ items: [
      { name: 'Zeta-notes', path: 'skills/Zeta-notes.md' },
      { name: 'audit-review', path: 'skills/audit-review/SKILL.md', size: 12 },
      { name: 'beta', path: 'skills/beta/skill.md' },
    ] })
  })
  // When
  const skills = await listInstalledAgentSkills('agent-a')
  // Then
  assert.deepEqual(skills, [
    { name: 'audit-review', path: 'skills/audit-review/SKILL.md' },
    { name: 'beta', path: 'skills/beta/skill.md' },
    { name: 'Zeta-notes', path: 'skills/Zeta-notes.md' },
  ])
  assert.deepEqual(requests, [['GET', inventoryPath, '']])
})

test('an empty inventory is an empty installed list', async (t) => {
  // Given
  const fetch = t.mock.method(globalThis, 'fetch', async () => inventory([]))
  // When
  const skills = await listInstalledAgentSkills('agent-a')
  // Then
  assert.deepEqual(skills, [])
  assert.equal(fetch.mock.callCount(), 1)
})

for (const status of [403, 404, 500, 503]) {
  test(`a ${status} inventory answer stays an error instead of claiming there are no skills`, async (t) => {
    // Given
    t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'Unavailable' }, { status }))
    // When / Then
    await assert.rejects(listInstalledAgentSkills('agent-a'), (error: unknown) => error instanceof ApiError && error.status === status)
  })
}

test('a body that is not an inventory is refused instead of read as no skills', async (t) => {
  // Given: the old directory listing shape
  t.mock.method(globalThis, 'fetch', async () => Response.json([{ name: 'report.md', path: 'skills/report.md', is_dir: false, size: 0 }]))
  // When / Then
  await assert.rejects(listInstalledAgentSkills('agent-a'), { name: 'ZodError' })
})

test('a late inventory cannot reach the cache after owner replacement', async (t) => {
  // Given
  const pending = Promise.withResolvers<Response>()
  const fetch = t.mock.method(globalThis, 'fetch', () => pending.promise)
  const request = listInstalledAgentSkills('agent-a')
  t.after(() => { authSession.adoptStoredSession(authSession.capture()) })
  // When
  authSession.adoptStoredSession(authSession.capture())
  pending.resolve(inventory([{ name: 'stale', path: 'skills/stale.md' }]))
  // Then
  await assert.rejects(request, StaleSessionError)
  assert.equal(fetch.mock.callCount(), 1)
})

test('the inventory request follows the query\'s cancellation', async (t) => {
  // Given
  const controller = new AbortController()
  const signals: (AbortSignal | null | undefined)[] = []
  t.mock.method(globalThis, 'fetch', async (_input: string | URL | Request, init?: RequestInit) => {
    signals.push(init?.signal)
    return inventory([{ name: 'report', path: 'skills/report.md' }])
  })
  // When
  const skills = await listInstalledAgentSkills('agent-a', controller.signal)
  // Then
  assert.deepEqual(skills, [{ name: 'report', path: 'skills/report.md' }])
  assertForwardsCancellation(signals, controller)
})

test('a cancelled query rejects while its inventory is in flight', async (t) => {
  // Given
  const controller = new AbortController()
  const body = new DiscoveryBodyResponse()
  t.after(() => body.result.resolve('{"items":[]}'))
  const fetch = t.mock.method(globalThis, 'fetch', async () => body)
  const request = listInstalledAgentSkills('agent-a', controller.signal)
  await body.started.promise
  // When
  controller.abort()
  body.result.resolve(JSON.stringify({ items: [{ name: 'late', path: 'skills/late.md' }] }))
  // Then
  await assert.rejects(request, (error: unknown) => error instanceof DOMException && error.name === 'AbortError')
  assert.equal(fetch.mock.callCount(), 1)
})
test('a ClawHub search sends its encoded term and its request follows the caller\'s cancellation', async (t) => {
  // Given
  const controller = new AbortController()
  const signals: (AbortSignal | null | undefined)[] = []
  const urls: URL[] = []
  t.mock.method(globalThis, 'fetch', async (input: string | URL | Request, init?: RequestInit) => {
    urls.push(new URL(String(input), 'http://fixture.test'))
    signals.push(init?.signal)
    return Response.json([{ slug: 'research' }])
  })
  // When
  const rows = await searchClawhub('market & research', controller.signal)
  // Then
  assert.deepEqual(rows, [{ slug: 'research' }])
  assert.deepEqual(urls.map((url) => [url.pathname, url.searchParams.get('q')]), [['/api/skills/clawhub/search', 'market & research']])
  assertForwardsCancellation(signals, controller)
})

for (const [typed, term, enabled] of [
  ['  market  ', 'market', true],
  ['ab', 'ab', true],
  [' a ', 'a', false],
  ['   ', '', false],
  ['', '', false],
] as const) {
  test(`the ClawHub query for ${JSON.stringify(typed)} is keyed on ${JSON.stringify(term)} and ${enabled ? 'runs' : 'waits for two characters'}`, () => {
    // When
    const options = clawhubSearchOptions(typed)
    // Then
    assert.deepEqual(options.queryKey, ['clawhub', term])
    assert.equal(options.enabled, enabled)
  })
}

test('a ClawHub search left behind by a newer term is cancelled in flight', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const signals: (AbortSignal | null | undefined)[] = []
  const started = Promise.withResolvers<void>()
  t.mock.method(globalThis, 'fetch', (_input: string | URL | Request, init?: RequestInit) => {
    signals.push(init?.signal)
    started.resolve()
    return new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => reject(init.signal?.reason), { once: true })
    })
  })
  const options = clawhubSearchOptions('market')
  const search = assert.rejects(client.fetchQuery(options))
  await started.promise
  // When
  await client.cancelQueries({ queryKey: options.queryKey })
  // Then
  await search
  assert.equal(signals[0]?.aborted, true)
})

test('a throttled ClawHub search surfaces its 429 with the Retry-After and is never retried', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const fetch = t.mock.method(globalThis, 'fetch', async () => throttled(429, '30'))
  // When / Then
  await assert.rejects(
    client.fetchQuery(clawhubSearchOptions('market')),
    (error: unknown) => error instanceof ApiError && error.status === 429 && error.retryAfterMs === 30_000,
  )
  assert.equal(fetch.mock.callCount(), 1)
})

test('every other ClawHub failure keeps the one shared retry', () => {
  assert.equal(retryClawhubSearch(0, new ApiError(502, 'ClawHub is down')), true)
  assert.equal(retryClawhubSearch(0, new TypeError('network')), true)
  assert.equal(retryClawhubSearch(1, new ApiError(502, 'ClawHub is down')), false)
  assert.equal(retryClawhubSearch(0, new ApiError(429, 'Too many requests', undefined, 30_000)), false)
})
