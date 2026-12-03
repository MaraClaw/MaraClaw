import assert from 'node:assert/strict'
import type { TestContext } from 'node:test'
import { QueryClient, type FetchQueryOptions, type QueryKey } from '@tanstack/react-query'

import { ApiError } from '../src/lib/http.ts'
import { POLL_CEILING_MS } from '../src/lib/poll-policy.ts'
import { focusRefetch, pageVisibility, pollInterval, throttled } from './poll-fixture.ts'

type PolledQueryOptions<TData, TKey extends QueryKey> =
  FetchQueryOptions<TData, Error, TData, TKey> & Parameters<typeof focusRefetch<TData, TKey>>[1]

const within = (delay: number | false | undefined, low: number, high: number) =>
  assert.ok(typeof delay === 'number' && delay >= low && delay <= high, `${String(delay)} is not within [${low}, ${high}]`)

// The whole poll contract of one option factory against a stubbed API that answers `body`: its cadence while healthy, a
// back-off after an outage and a Retry-After, no polling while the page is hidden, and a refetch on becoming visible only
// for a poll that was paused (stopped while hidden, or due while hidden). Time is the mocked clock, so nothing waits.
export async function assertFixedPoll<TData, TKey extends QueryKey>(
  t: TestContext, options: PolledQueryOptions<TData, TKey>, { cadence, body }: { readonly cadence: number; readonly body: unknown },
) {
  // Given
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  const client = new QueryClient()
  t.after(() => client.clear())
  const page = pageVisibility(t, 'visible')
  const replies: Array<() => Response> = []
  t.mock.method(globalThis, 'fetch', async () => (replies.shift() ?? (() => Response.json(body)))())
  await client.fetchQuery(options)
  // When / Then: healthy, the next tick still ahead and then due
  assert.equal(pollInterval(client, options), cadence)
  assert.equal(focusRefetch(client, options), false)
  t.mock.timers.tick(cadence - 1)
  assert.equal(focusRefetch(client, options), false)
  t.mock.timers.tick(1)
  assert.equal(focusRefetch(client, options), 'always')
  // hidden: nothing is scheduled, and the first visible moment restarts the poll once
  await client.fetchQuery(options)
  page.hide()
  assert.equal(pollInterval(client, options), false)
  page.show()
  assert.equal(focusRefetch(client, options), 'always')
  assert.equal(pollInterval(client, options), cadence)
  assert.equal(focusRefetch(client, options), false)
  // an outage backs off, never below the cadence nor above the ceiling
  replies.push(() => throttled(503))
  await assert.rejects(client.fetchQuery(options), ApiError)
  within(pollInterval(client, options), cadence, Math.max(cadence, POLL_CEILING_MS))
  // a Retry-After holds the next read back at least that long, and a poll due after it resumes
  replies.push(() => throttled(429, '50'))
  await assert.rejects(client.fetchQuery(options), (error: unknown) => error instanceof ApiError && error.retryAfterMs === 50_000)
  const held = pollInterval(client, options)
  within(held, Math.max(cadence, 50_000), Math.max(cadence, POLL_CEILING_MS))
  assert.ok(typeof held === 'number')
  t.mock.timers.tick(held - 1)
  assert.equal(focusRefetch(client, options), false)
  t.mock.timers.tick(1)
  assert.equal(focusRefetch(client, options), 'always')
  // the first success restores the cadence
  await client.fetchQuery(options)
  assert.equal(pollInterval(client, options), cadence)
}
