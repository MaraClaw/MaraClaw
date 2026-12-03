import assert from 'node:assert/strict'
import test from 'node:test'
import { MutationObserver, QueryClient } from '@tanstack/react-query'
import { z } from 'zod'

import { broadcastJobStatusOptions } from '../src/hooks/broadcast-options.ts'
import { ownMutationOptions } from '../src/hooks/session-mutation.ts'
import { adminSession } from '../src/lib/admin-session.ts'
import { acceptBroadcast, broadcastDraftSchema, broadcastIdSchema, fetchBroadcastJobStatus, sendBroadcast, type BroadcastSubmission } from '../src/lib/broadcast-api.ts'
import { ApiError, apiRequest } from '../src/lib/http.ts'
import { StaleSessionError } from '../src/lib/session-policy.ts'
import { canSendBroadcast } from '../src/lib/types/auth-guards.ts'
import { adminUser, createFixture } from './helpers.ts'
import { assertFixedPoll } from './poll-expectations.ts'
import { focusRefetch, pollInterval, throttled } from './poll-fixture.ts'

const counts = { ok: true, broadcast_id: '0d75651c-8c6c-4404-9046-50e1b3ff6dd2', users_notified: 7, agents_notified: 3, emails_sent: 5 }
const draft = { title: '  Maintenance  ', body: 'First line\nSecond line', send_email: false }
const key = '5d2f6d54-7a4b-4f47-9d63-6c2b2f1f2a10'
const acceptance = { broadcast_id: counts.broadcast_id, status: 'accepted', accepted_at: '2026-11-09T04:00:00Z', users_total: 7, agents_total: 3 }
const progress = { ...acceptance, status: 'processing', completed_at: null, processed: 5, users_notified: 3, agents_notified: 1, skipped: 1, emails_queued: 2 }
const completed = { ...progress, status: 'completed', completed_at: '2026-11-09T04:01:00Z', processed: 10, users_notified: 6, agents_notified: 3, skipped: 1 }
const jobId = broadcastIdSchema.parse(counts.broadcast_id)

test('acceptance posts the reviewed payload and retry key to the durable endpoint', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json(acceptance, { status: 202 }))
  const result = await acceptBroadcast(draft, key)
  const [url, options] = fetch.mock.calls[0]?.arguments ?? []
  assert.equal(url, '/api/notifications/broadcast/jobs')
  assert.equal(options?.method, 'POST')
  assert.equal(options?.body, JSON.stringify(draft))
  assert.equal(new Headers(options?.headers).get('Idempotency-Key'), key)
  assert.deepEqual(result, acceptance)
  assert.equal(Object.isFrozen(result), true)
})

test('the job status polls every 2 s through the poll policy while the job runs', (t) =>
  assertFixedPoll(t, broadcastJobStatusOptions(adminSession.capture(), jobId), { cadence: 2_000, body: progress }))

test('a completed job stops its poll for good, even when a later read fails', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const replies = [() => Response.json(completed), () => throttled(503)]
  t.mock.method(globalThis, 'fetch', async () => replies.shift()?.())
  const options = broadcastJobStatusOptions(adminSession.capture(), jobId)
  // When
  await client.fetchQuery(options)
  assert.equal(pollInterval(client, options), false)
  await assert.rejects(client.fetchQuery(options), ApiError)
  // Then
  assert.equal(pollInterval(client, options), false)
  assert.equal(focusRefetch(client, options), false)
})

test('job status reads the accepted ID with cancellation and distinct committed counters', async (t) => {
  const controller = new AbortController()
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json(progress))
  const result = await fetchBroadcastJobStatus(broadcastIdSchema.parse(counts.broadcast_id), controller.signal)
  const [url, options] = fetch.mock.calls[0]?.arguments ?? []
  assert.equal(url, `/api/notifications/broadcast/jobs/${counts.broadcast_id}`)
  assert.equal(options?.method, 'GET')
  assert.equal(options?.signal?.aborted, false)
  controller.abort()
  assert.equal(options?.signal?.aborted, true)
  assert.deepEqual(result, progress)
})

for (const malformed of [
  {}, { ...acceptance, status: 'completed' }, { ...acceptance, broadcast_id: 'invalid' },
  { ...acceptance, accepted_at: '2026-11-09' },
  ...['users_total', 'agents_total'].flatMap((field) => [-1, 1.5, '2', null].map((value) => ({ ...acceptance, [field]: value }))),
]) test(`acceptance rejects malformed receipt ${JSON.stringify(malformed)}`, async (t) => {
  t.mock.method(globalThis, 'fetch', async () => Response.json(malformed, { status: 202 }))
  await assert.rejects(acceptBroadcast(draft, key), z.ZodError)
})

for (const malformed of [
  {}, { ...progress, broadcast_id: key }, { ...progress, status: 'accepted' },
  { ...progress, processed: 11 }, { ...progress, processed: 4 }, { ...progress, emails_queued: 4 },
  { ...progress, status: 'completed' }, { ...progress, completed_at: '2026-11-09T04:01:00Z' },
  ...['users_total', 'agents_total', 'processed', 'users_notified', 'agents_notified', 'skipped', 'emails_queued'].flatMap((field) =>
    [-1, 1.5, '2', null, undefined].map((value) => ({ ...progress, [field]: value }))),
]) test(`job status rejects malformed progress ${JSON.stringify(malformed)}`, async (t) => {
  t.mock.method(globalThis, 'fetch', async () => Response.json(malformed))
  await assert.rejects(fetchBroadcastJobStatus(broadcastIdSchema.parse(counts.broadcast_id)), z.ZodError)
})

test('job status accepts an empty completed audience', async (t) => {
  const empty = { ...progress, status: 'completed', completed_at: '2026-11-09T04:01:00Z', users_total: 0, agents_total: 0, processed: 0, users_notified: 0, agents_notified: 0, skipped: 0, emails_queued: 0 }
  t.mock.method(globalThis, 'fetch', async () => Response.json(empty))
  assert.deepEqual(await fetchBroadcastJobStatus(broadcastIdSchema.parse(counts.broadcast_id)), empty)
})

test('broadcast posts the exact current-tenant payload and parses distinct counts', async (t) => {
  // Given
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json(counts))
  // When
  const result = await sendBroadcast(draft, key)
  // Then
  const [url, options] = fetch.mock.calls[0]?.arguments ?? []
  assert.equal(url, '/api/notifications/broadcast')
  assert.equal(options?.method, 'POST')
  assert.equal(options?.body, JSON.stringify(draft))
  assert.equal(new Headers(options?.headers).get('Idempotency-Key'), key)
  assert.deepEqual(result, counts)
  assert.equal(Object.isFrozen(result), true)
})

test('broadcast cannot be sent without an idempotency key', () => {
  // Given / When
  // @ts-expect-error the key is a required argument
  const withoutKey: () => unknown = () => sendBroadcast(draft)
  // Then
  assert.equal(typeof withoutKey, 'function')
  assert.equal(sendBroadcast.length, 2)
})

test('requests without an idempotency key send no Idempotency-Key header', async (t) => {
  // Given
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json({}))
  // When
  await apiRequest('/api/anything')
  // Then
  assert.equal(new Headers(fetch.mock.calls[0]?.arguments[1]?.headers).has('Idempotency-Key'), false)
})

for (const malformed of [
  null, {}, { ...counts, ok: false }, { ...counts, ok: 'true' },
  ...[undefined, null, 'not-a-uuid'].map((broadcast_id) => ({ ...counts, broadcast_id })),
  ...['users_notified', 'agents_notified', 'emails_sent'].flatMap((field) =>
    [-1, 1.5, '2', null, undefined].map((value) => ({ ...counts, [field]: value }))),
]) {
  test(`broadcast rejects malformed response ${JSON.stringify(malformed)}`, async (t) => {
    // Given
    t.mock.method(globalThis, 'fetch', async () => Response.json(malformed))
    // When
    const pending = sendBroadcast(draft, key)
    // Then
    await assert.rejects(pending, z.ZodError)
  })
}

test('broadcast accepts zero counts without inventing recipients', async (t) => {
  // Given
  const empty = { ...counts, users_notified: 0, agents_notified: 0, emails_sent: 0 }
  t.mock.method(globalThis, 'fetch', async () => Response.json(empty))
  // When
  const result = await sendBroadcast({ ...draft, body: '', send_email: true }, key)
  // Then
  assert.deepEqual(result, empty)
})

for (const [status, detail] of [
  [400, 'System email is not configured. Please configure it in Platform Settings.'],
  [403, 'Only org admins can send broadcasts'],
] as const) {
  test(`broadcast preserves HTTP ${status} and its exact detail`, async (t) => {
    // Given
    const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ detail }, { status }))
    // When
    const pending = sendBroadcast(draft, key)
    // Then
    await assert.rejects(pending, (error) => error instanceof ApiError && error.status === status && error.detail === detail && error.message === detail)
    assert.equal(fetch.mock.callCount(), 1)
  })
}

for (const invalid of [
  { ...draft, title: '' }, { ...draft, title: ' \n\t ' },
  { ...draft, title: 'a'.repeat(201) }, { ...draft, body: 'b'.repeat(1001) },
]) {
  test(`draft rejects invalid field lengths ${invalid.title.length}/${invalid.body.length}`, () => {
    // Given / When
    const result = broadcastDraftSchema.safeParse(invalid)
    // Then
    assert.equal(result.success, false)
  })
}

test('draft preserves whitespace and accepts exact limits and an empty optional body', () => {
  // Given / When
  const exact = broadcastDraftSchema.parse({ ...draft, title: 'a'.repeat(200), body: 'b'.repeat(1000) })
  const empty = broadcastDraftSchema.parse({ ...draft, body: '' })
  // Then
  assert.equal(exact.title.length, 200)
  assert.equal(exact.body.length, 1000)
  assert.deepEqual(empty, { ...draft, body: '' })
})

for (const token of ['token-a', 'token-b']) for (const status of [200, 403]) {
  test(`late broadcast ${status} fences all callbacks when replaced by ${token}`, async (t) => {
    // Given
    const { policy } = createFixture()
    const client = new QueryClient()
    t.after(() => client.clear())
    const response = Promise.withResolvers<Response>()
    const started = Promise.withResolvers<void>()
    t.mock.method(globalThis, 'fetch', () => { started.resolve(); return response.promise })
    const callbacks: string[] = []
    const mutation = new MutationObserver(client, ownMutationOptions(policy, policy.capture(), {
      mutationFn: (submission: BroadcastSubmission) => acceptBroadcast(submission.draft, submission.idempotencyKey),
      retry: false,
      onSuccess: () => { callbacks.push('success/reset/confirmation/notification') },
      onError: () => { callbacks.push('error/confirmation/notification') },
      onSettled: () => { callbacks.push('unlock') },
    }))
    const rejected = assert.rejects(mutation.mutate({ draft, idempotencyKey: key }), StaleSessionError)
    await started.promise
    // When
    policy.replace(token)
    response.resolve(Response.json(status === 200 ? acceptance : { detail: 'Only org admins can send broadcasts' }, { status }))
    // Then
    await rejected
    assert.deepEqual(callbacks, [])
  })
}

for (const [role, platform, allowed] of [
  ['org_admin', false, true], ['org_admin', true, false], ['platform_admin', false, false],
  ['platform_admin', true, false], ['member', false, false], ['agent_admin', false, false],
] as const) {
  test(`broadcast access for ${role} with platform identity ${platform} is ${allowed}`, () => {
    // Given
    const user = { ...adminUser(), role, is_platform_admin: platform }
    // When / Then
    assert.equal(canSendBroadcast(user), allowed)
    assert.equal(canSendBroadcast(null), false)
  })
}
