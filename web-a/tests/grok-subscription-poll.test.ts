import assert from 'node:assert/strict'
import test, { type TestContext } from 'node:test'

import type { GrokSubscriptionStart } from '../src/lib/llm-models-api.ts'
import { MemoryStorage } from './helpers.ts'
import { focusRefetch, pageVisibility, pollInterval, throttled } from './poll-fixture.ts'

// TanStack decides when it is imported whether it runs on a server, and only a browser schedules refetch intervals.
// This file therefore loads it after a window exists, for the life of its own test process.
Object.defineProperty(globalThis, 'window', { configurable: true, value: { localStorage: new MemoryStorage() } })
const { QueryClient, QueryObserver } = await import('@tanstack/react-query')
const { grokSubscriptionStatusOptions } = await import('../src/hooks/grok-subscription-options.ts')

const session: GrokSubscriptionStart = {
  session_id: 'grok-session-1', verification_url: 'https://accounts.example/device', user_code: 'ABCD-EFGH', expires_in: 600, interval: 7,
}
const pending = () => Response.json({ status: 'pending', session_id: session.session_id })
const unknownSession = () => Response.json({ detail: 'Unknown Grok sign-in session' }, { status: 404 })

// Every check is a real request through the stubbed fetch; time is the test runner's mocked timers.
function watch(t: TestContext, answer: (call: number) => Response, started: GrokSubscriptionStart = session) {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] })
  const client = new QueryClient()
  t.after(() => client.clear())
  let calls = 0
  t.mock.method(globalThis, 'fetch', async () => answer(++calls))
  const observer = new QueryObserver(client, grokSubscriptionStatusOptions(started))
  t.after(observer.subscribe(() => undefined))
  const settle = async () => { for (let turn = 0; turn < 5; turn++) await new Promise<void>((resolve) => { setImmediate(resolve) }) }
  return {
    observer,
    calls: () => calls,
    settle,
    advance: async (ms: number) => { t.mock.timers.tick(ms); await settle() },
  }
}

test('a pending sign-in is checked at the provider interval', async (t) => {
  // Given
  const poll = watch(t, pending)
  await poll.settle()
  assert.equal(poll.calls(), 1)
  // When / Then
  await poll.advance(6_999)
  assert.equal(poll.calls(), 1)
  await poll.advance(1)
  assert.equal(poll.calls(), 2)
  await poll.advance(7_000)
  assert.equal(poll.calls(), 3)
  assert.equal(poll.observer.getCurrentResult().isError, false)
})

test('the provider interval never drops below 2 s, and defaults to 5 s without one', async (t) => {
  // Given
  const { interval: _interval, ...withoutInterval } = session
  for (const [started, expected] of [[{ ...session, interval: 1 }, 2_000], [withoutInterval as GrokSubscriptionStart, 5_000]] as const) {
    const poll = watch(t, pending, started)
    await poll.settle()
    // When
    await poll.advance(expected - 1)
    const before = poll.calls()
    await poll.advance(1)
    // Then
    assert.equal(before, 1)
    assert.equal(poll.calls(), 2)
    t.mock.timers.reset()
  }
})

for (const outcome of ['authorized', 'expired', 'denied', 'error'] as const) {
  test(`a sign-in that ends as ${outcome} ends the poll`, async (t) => {
    // Given
    const poll = watch(t, () => Response.json({ status: outcome, session_id: session.session_id }))
    await poll.settle()
    // When
    await poll.advance(10 * 60_000)
    // Then
    assert.equal(poll.calls(), 1)
    assert.equal(poll.observer.getCurrentResult().data?.status, outcome)
  })
}

test('a 404 for an unknown session ends the poll without retrying', async (t) => {
  // Given
  const poll = watch(t, unknownSession)
  await poll.settle()
  // When
  await poll.advance(10 * 60_000)
  // Then
  assert.equal(poll.calls(), 1)
  assert.equal(poll.observer.getCurrentResult().isError, true)
})

test('three failed checks in a row end the poll, each retry waiting longer than the last', async (t) => {
  // Given
  const poll = watch(t, () => throttled(503))
  await poll.settle()
  assert.equal(poll.calls(), 1)
  assert.equal(poll.observer.getCurrentResult().isError, false)
  // When / Then
  await poll.advance(6_999)
  assert.equal(poll.calls(), 1)
  await poll.advance(7_001)
  assert.equal(poll.calls(), 2)
  await poll.advance(13_999)
  assert.equal(poll.calls(), 2)
  await poll.advance(14_001)
  assert.equal(poll.calls(), 3)
  assert.equal(poll.observer.getCurrentResult().isError, true)
  await poll.advance(60 * 60_000)
  assert.equal(poll.calls(), 3)
})

test('a Retry-After holds the next check back at least that long', async (t) => {
  // Given
  const poll = watch(t, (call) => call === 1 ? throttled(503, '20') : pending())
  await poll.settle()
  // When / Then
  await poll.advance(19_999)
  assert.equal(poll.calls(), 1)
  await poll.advance(1)
  assert.equal(poll.calls(), 2)
  assert.equal(poll.observer.getCurrentResult().data?.status, 'pending')
})

test('a check that recovers keeps the poll going and the failed run starts over', async (t) => {
  // Given: two failures in a row, twice, with a good answer between them
  const poll = watch(t, (call) => call === 1 || call === 3 || call === 4 ? throttled(503) : pending())
  await poll.settle()
  // When / Then
  await poll.advance(14_000)
  assert.equal(poll.calls(), 2)
  await poll.advance(7_000)
  assert.equal(poll.calls(), 3)
  await poll.advance(14_000)
  assert.equal(poll.calls(), 4)
  await poll.advance(28_000)
  assert.equal(poll.calls(), 5)
  assert.equal(poll.observer.getCurrentResult().isError, false)
  await poll.advance(7_000)
  assert.equal(poll.calls(), 6)
})

test('a pending sign-in stopped while the tab was hidden is checked again as soon as the tab is visible', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const page = pageVisibility(t, 'visible')
  t.mock.method(globalThis, 'fetch', async () => pending())
  const options = grokSubscriptionStatusOptions(session)
  await client.fetchQuery(options)
  assert.equal(pollInterval(client, options), 7_000)
  assert.equal(focusRefetch(client, options), false)
  // When
  page.hide()
  assert.equal(pollInterval(client, options), false)
  page.show()
  // Then
  assert.equal(focusRefetch(client, options), 'always')
})

test('a finished sign-in is not checked again when the tab becomes visible', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const page = pageVisibility(t, 'visible')
  t.mock.method(globalThis, 'fetch', async () => Response.json({ status: 'denied', session_id: session.session_id }))
  const options = grokSubscriptionStatusOptions(session)
  await client.fetchQuery(options)
  // When
  page.hide()
  assert.equal(pollInterval(client, options), false)
  page.show()
  // Then
  assert.equal(focusRefetch(client, options), false)
})
