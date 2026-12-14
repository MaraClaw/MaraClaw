import assert from 'node:assert/strict'
import test from 'node:test'
import { MutationObserver, QueryClient, QueryObserver } from '@tanstack/react-query'

import { notificationKeys } from '../src/hooks/notification-options.ts'
import { organizationAdmissionDecisionOptions, organizationAdmissionEmailRetryOptions, organizationAdmissionKeys, organizationAdmissionsOptions } from '../src/hooks/organization-admission-options.ts'
import { ownMutationOptions } from '../src/hooks/session-mutation.ts'
import { ApiError } from '../src/lib/http.ts'
import type { OrganizationAdmissionPage } from '../src/lib/organization-admissions-api.ts'
import { StaleSessionError } from '../src/lib/session-policy.ts'
import { createFixture } from './helpers.ts'
import { approvedOrganizationAdmission, organizationAdmission } from './organization-admission-fixtures.ts'
import { assertFixedPoll } from './poll-expectations.ts'

test('disabled organization queue observers do not send requests', (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ items: [], has_more: false, next_cursor: null }))
  const observer = new QueryObserver(client, organizationAdmissionsOptions('pending', null, false))
  t.after(observer.subscribe(() => undefined))
  assert.equal(fetch.mock.callCount(), 0)
})

test('the organization queue polls every 30 s through the poll policy', (t) =>
  assertFixedPoll(t, organizationAdmissionsOptions('pending', null, true), { cadence: 30_000, body: { items: [organizationAdmission], has_more: false, next_cursor: null } }))

test('organization queue caches isolate status and position', async (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ items: [], has_more: false, next_cursor: null }))
  await client.fetchQuery(organizationAdmissionsOptions('pending', 'position-1', true))
  assert.equal(fetch.mock.calls[0]?.arguments[0], '/api/admin/organization-admissions?status=pending&limit=50&cursor=position-1')
  assert.deepEqual(client.getQueryData(organizationAdmissionKeys.list('pending', 'position-1')), { items: [], has_more: false, next_cursor: null })
  assert.equal(client.getQueryData(organizationAdmissionKeys.list('pending', null)), undefined)
  assert.equal(client.getQueryData(organizationAdmissionKeys.list('pending', 'position-2')), undefined)
  assert.equal(client.getQueryData(organizationAdmissionKeys.list('approved', 'position-1')), undefined)
})

test('a poll answered after a status switch lands only on the view that asked', async (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const pending = Promise.withResolvers<Response>()
  const approvedAnswer = { items: [approvedOrganizationAdmission], has_more: false, next_cursor: null }
  t.mock.method(globalThis, 'fetch', (input: string | URL | Request) => String(input).includes('status=pending') ? pending.promise : Promise.resolve(Response.json(approvedAnswer)))
  const slow = client.fetchQuery(organizationAdmissionsOptions('pending', null, true))
  await client.fetchQuery(organizationAdmissionsOptions('approved', null, true))
  pending.resolve(Response.json({ items: [organizationAdmission], has_more: false, next_cursor: null }))
  await slow
  assert.deepEqual(client.getQueryData(organizationAdmissionKeys.list('approved', null)), approvedAnswer)
  assert.equal(client.getQueryData<OrganizationAdmissionPage>(organizationAdmissionKeys.list('pending', null))?.items[0]?.id, organizationAdmission.id)
})

/** Resolves once the observer has no read in flight (at once when it has none). */
function idle(observer: { getCurrentResult(): { isFetching: boolean }; subscribe(listener: (result: { isFetching: boolean }) => void): () => void }) {
  return new Promise<void>((resolve) => {
    const stop = observer.subscribe((result) => { if (!result.isFetching) { stop(); resolve() } })
    if (!observer.getCurrentResult().isFetching) { stop(); resolve() }
  })
}

test('returning to a status left moments ago reads the queue again instead of acting on the cached page', async (t) => {
  // The session client keeps reads fresh for 30 s: the queue must not inherit that when the filter changes.
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: 30_000 } } })
  t.after(() => client.clear())
  let decidedElsewhere = false
  t.mock.method(globalThis, 'fetch', async (input: string | URL | Request) => {
    const pending = String(input).includes('status=pending')
    const items = pending ? (decidedElsewhere ? [] : [organizationAdmission]) : (decidedElsewhere ? [approvedOrganizationAdmission] : [])
    return Response.json({ items, has_more: false, next_cursor: null })
  })
  const observer = new QueryObserver(client, organizationAdmissionsOptions('pending', null, true))
  t.after(observer.subscribe(() => undefined))
  await idle(observer)
  assert.deepEqual(observer.getCurrentResult().data?.items.map((item) => item.status), ['pending'])
  decidedElsewhere = true
  observer.setOptions(organizationAdmissionsOptions('approved', null, true))
  await idle(observer)
  assert.deepEqual(observer.getCurrentResult().data?.items.map((item) => item.status), ['approved'])
  observer.setOptions(organizationAdmissionsOptions('pending', null, true))
  await idle(observer)
  assert.deepEqual(observer.getCurrentResult().data?.items, [])
})
test('a poll in flight when a decision lands cannot bring the decided request back as pending', async (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const key = organizationAdmissionKeys.list('pending', 'position-1')
  client.setQueryData(key, { items: [organizationAdmission], has_more: false, next_cursor: null })
  const poll = Promise.withResolvers<Response>()
  t.mock.method(globalThis, 'fetch', (_input: string | URL | Request, init?: RequestInit) =>
    init?.method === 'POST' ? Promise.resolve(Response.json(approvedOrganizationAdmission)) : poll.promise)
  const stale = client.fetchQuery({ ...organizationAdmissionsOptions('pending', 'position-1', true), staleTime: 0 })
  const mutation = new MutationObserver(client, organizationAdmissionDecisionOptions(client, organizationAdmission.id, true))
  await mutation.mutate({ decision: 'approve' })
  poll.resolve(Response.json({ items: [organizationAdmission], has_more: false, next_cursor: null }))
  await stale
  assert.equal(client.getQueryData<OrganizationAdmissionPage>(key)?.items[0]?.status, 'approved')
  assert.equal(client.getQueryState(key)?.isInvalidated, true)
})

test('disallowed organization decisions reject before any POST', async (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(approvedOrganizationAdmission))
  const mutation = new MutationObserver(client, organizationAdmissionDecisionOptions(client, organizationAdmission.id, false))
  await assert.rejects(mutation.mutate({ decision: 'approve' }), (error) => error instanceof ApiError && error.status === 403)
  assert.equal(fetch.mock.callCount(), 0)
})

test('organization decisions replace cached records and invalidate queues and notifications', async (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const pageKey = organizationAdmissionKeys.list('pending', null)
  client.setQueryData(pageKey, { items: [organizationAdmission], has_more: false, next_cursor: null })
  client.setQueryData(notificationKeys.unread, { unread_count: 1 })
  t.mock.method(globalThis, 'fetch', async () => Response.json(approvedOrganizationAdmission))
  const mutation = new MutationObserver(client, organizationAdmissionDecisionOptions(client, organizationAdmission.id, true))
  await mutation.mutate({ decision: 'approve' })
  assert.deepEqual(client.getQueryData(pageKey), { items: [approvedOrganizationAdmission], has_more: false, next_cursor: null })
  assert.equal(client.getQueryState(pageKey)?.isInvalidated, true)
  assert.equal(client.getQueryState(notificationKeys.unread)?.isInvalidated, true)
})

test('organization conflicts invalidate the queue without replaying a decision', async (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const pageKey = organizationAdmissionKeys.list('pending', null)
  client.setQueryData(pageKey, { items: [organizationAdmission], has_more: false, next_cursor: null })
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'Already reviewed' }, { status: 409 }))
  const mutation = new MutationObserver(client, organizationAdmissionDecisionOptions(client, organizationAdmission.id, true))
  await assert.rejects(mutation.mutate({ decision: 'reject' }), (error) => error instanceof ApiError && error.status === 409)
  assert.equal(client.getQueryState(pageKey)?.isInvalidated, true)
  assert.equal(fetch.mock.callCount(), 1)
})

for (const status of [200, 401, 503]) {
  test(`retired organization decision completion (${status}) has no cache or callback effects`, async (t) => {
    const { policy } = createFixture()
    const client = new QueryClient()
    t.after(() => client.clear())
    const key = organizationAdmissionKeys.list('pending', null)
    const page = { items: [organizationAdmission], has_more: false, next_cursor: null }
    client.setQueryData(key, page)
    client.setQueryData(notificationKeys.unread, { unread_count: 1 })
    const started = Promise.withResolvers<void>()
    const response = Promise.withResolvers<Response>()
    t.mock.method(globalThis, 'fetch', () => { started.resolve(); return response.promise })
    const callbacks: string[] = []
    const options = organizationAdmissionDecisionOptions(client, organizationAdmission.id, true)
    const mutation = new MutationObserver(client, ownMutationOptions(policy, policy.capture(), {
      ...options, onSuccess: (detail) => { options.onSuccess(detail); callbacks.push('success') },
      onError: (error: Error) => { options.onError(error); callbacks.push('error') },
    }))
    const rejected = assert.rejects(mutation.mutate({ decision: 'approve' }), StaleSessionError)
    await started.promise
    policy.replace('replacement')
    response.resolve(Response.json(status === 200 ? approvedOrganizationAdmission : { detail: 'Late failure' }, { status }))
    await rejected
    assert.deepEqual(client.getQueryData(key), page)
    assert.equal(client.getQueryState(key)?.isInvalidated, false)
    assert.equal(client.getQueryState(notificationKeys.unread)?.isInvalidated, false)
    assert.deepEqual(callbacks, [])
  })
}

test('disallowed credentials retry rejects before transport', async (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(approvedOrganizationAdmission))
  const mutation = new MutationObserver(client, organizationAdmissionEmailRetryOptions(client, organizationAdmission.id, false))
  await assert.rejects(mutation.mutate(), (error) => error instanceof ApiError && error.status === 403)
  assert.equal(fetch.mock.callCount(), 0)
})

test('credentials retry updates delivery while retaining the approved decision and identity', async (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const key = organizationAdmissionKeys.list('approved', null)
  const failed = { ...approvedOrganizationAdmission, credential_email_status: 'failed', credential_email_error: 'smtp_unavailable' }
  client.setQueryData(key, { items: [failed], has_more: false, next_cursor: null })
  t.mock.method(globalThis, 'fetch', async () => Response.json(approvedOrganizationAdmission))
  const mutation = new MutationObserver(client, organizationAdmissionEmailRetryOptions(client, failed.id, true))
  await mutation.mutate()
  assert.deepEqual(client.getQueryData(key), { items: [approvedOrganizationAdmission], has_more: false, next_cursor: null })
  assert.equal(client.getQueryState(key)?.isInvalidated, true)
})

for (const status of [409, 503]) {
  test(`credentials retry failure (${status}) retains the approved record without replay`, async (t) => {
    const client = new QueryClient()
    t.after(() => client.clear())
    const key = organizationAdmissionKeys.list('approved', null), page = { items: [approvedOrganizationAdmission], has_more: false, next_cursor: null }
    client.setQueryData(key, page)
    const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'Email retry refused' }, { status }))
    const mutation = new MutationObserver(client, organizationAdmissionEmailRetryOptions(client, organizationAdmission.id, true))
    await assert.rejects(mutation.mutate(), (error) => error instanceof ApiError && error.message === 'Email retry refused')
    assert.deepEqual(client.getQueryData(key), page)
    assert.equal(client.getQueryState(key)?.isInvalidated, status === 409)
    assert.equal(fetch.mock.callCount(), 1)
  })
}

for (const status of [200, 401, 503]) {
  test(`retired credentials retry (${status}) has no cache or callback effects`, async (t) => {
    const { policy } = createFixture(), client = new QueryClient()
    t.after(() => client.clear())
    const key = organizationAdmissionKeys.list('approved', null), page = { items: [approvedOrganizationAdmission], has_more: false, next_cursor: null }
    client.setQueryData(key, page)
    const started = Promise.withResolvers<void>(), response = Promise.withResolvers<Response>()
    t.mock.method(globalThis, 'fetch', () => { started.resolve(); return response.promise })
    const callbacks: string[] = [], options = organizationAdmissionEmailRetryOptions(client, organizationAdmission.id, true)
    const mutation = new MutationObserver(client, ownMutationOptions(policy, policy.capture(), {
      ...options, onSuccess: (detail) => { options.onSuccess(detail); callbacks.push('success') },
      onError: (error: Error) => { options.onError(error); callbacks.push('error') },
    }))
    const rejected = assert.rejects(mutation.mutate(undefined), StaleSessionError)
    await started.promise
    policy.replace('replacement')
    response.resolve(Response.json(status === 200 ? approvedOrganizationAdmission : { detail: 'Late failure' }, { status }))
    await rejected
    assert.deepEqual(client.getQueryData(key), page)
    assert.equal(client.getQueryState(key)?.isInvalidated, false)
    assert.deepEqual(callbacks, [])
  })
}
