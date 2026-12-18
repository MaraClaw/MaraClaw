import assert from 'node:assert/strict'
import test from 'node:test'
import { MutationObserver, QueryClient, QueryObserver } from '@tanstack/react-query'
import { z } from 'zod'

import { ownMutationOptions } from '../src/hooks/session-mutation.ts'
import { createSessionQueryScope } from '../src/hooks/session-query-client.ts'
import { mergeDepartment, previewDepartmentMerge, type DepartmentsPage } from '../src/lib/departments-api.ts'
import { ApiError } from '../src/lib/http.ts'
import { StaleSessionError } from '../src/lib/session-policy.ts'
import { departmentAssignmentsOptions, departmentPageKey } from '../src/pages/users-department-assignment-options.ts'
import { mergeDepartmentOptions } from '../src/pages/users-department-mutations.ts'
import { createFixture } from './helpers.ts'

const source = { id: '10000000-0000-4000-8000-000000000001', tenant_id: '20000000-0000-4000-8000-000000000001', name: 'Operations', description: '  Escalations\nBilling  ', created_at: '2026-10-18T00:00:00Z' }
const destination = { ...source, id: '10000000-0000-4000-8000-000000000002', name: 'Engineering', description: '  Onboarding\nProduct support  ' }
const other = { ...source, id: '10000000-0000-4000-8000-000000000003', name: 'Finance' }
const confirmationToken = `v1:${'6'.repeat(64)}`
const input = { tenantId: source.tenant_id, sourceId: source.id, destinationId: destination.id, confirmationToken }
const queryKey = ['admin-departments', input.tenantId]
const pageKey = departmentPageKey(input.tenantId, '', null)
const assignment = (user_id: string, department_id: string) => ({ user_id, department_id, tenant_id: source.tenant_id })
const directory: DepartmentsPage = {
  items: [source, destination, other],
  next_cursor: null,
}

for (const field of ['source', 'destination'] as const) {
  test(`preview rejects null ${field} description instead of hiding reviewed metadata`, async (t) => {
    // Given
    t.mock.method(globalThis, 'fetch', async () => Response.json({ ...result, [field]: { ...result[field], description: null } }))
    // When / Then
    await assert.rejects(previewDepartmentMerge(input), z.ZodError)
  })
}
const result = {
  confirmation_token: confirmationToken,
  source, destination: { ...destination, name: 'Current engineering' },
  source_membership_count: 2, destination_membership_count: 2, overlapping_membership_count: 1,
  source_agent_grant_count: 3, destination_agent_grant_count: 4, overlapping_agent_grant_count: 2,
}

test('confirmed merge sends the exact reviewed token in its single write', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json(result))
  const observer = new MutationObserver(client, mergeDepartmentOptions(client))
  // When
  await observer.mutate(input)
  // Then
  const [, options] = fetch.mock.calls[0]?.arguments ?? []
  assert.deepEqual(JSON.parse(String(options?.body)), { destination_id: destination.id, confirmation_token: confirmationToken })
  assert.equal(fetch.mock.callCount(), 1)
})

for (const confirmation_token of [undefined, null, 'v1:short', `v1:${'A'.repeat(64)}`, `v2:${'1'.repeat(64)}`]) {
  for (const endpoint of [previewDepartmentMerge, mergeDepartment]) {
    test(`${endpoint.name} rejects a missing or malformed preview confirmation ${confirmation_token}`, async (t) => {
      // Given
      t.mock.method(globalThis, 'fetch', async () => Response.json({ ...result, confirmation_token }))
      // When / Then
      await assert.rejects(endpoint(input), z.ZodError)
    })
  }
}

test('merge refreshes inactive assignment pages and user details without touching another tenant roster', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const page = [...queryKey, 'assignments', ['source-only']]
  const owned = [pageKey, page, ['admin-users', input.tenantId, 'page', 'search'], ['admin-user', 'unseen-user']]
  const unrelated = [['admin-departments', 'other-tenant', 'assignments', ['source-only']], ['admin-users', 'other-tenant', 'page']]
  for (const key of [...owned, ...unrelated]) client.setQueryData(key, directory)
  client.setQueryData(page, [assignment('source-only', source.id), assignment('source-only', other.id)])
  t.mock.method(globalThis, 'fetch', async () => Response.json(result))
  const { policy } = createFixture()
  const observer = new MutationObserver(client, ownMutationOptions(policy, policy.capture(), mergeDepartmentOptions(client)))
  // When
  await observer.mutate(input)
  // Then
  assert.deepEqual(client.getQueryData(pageKey), { items: [result.destination, other], next_cursor: null })
  const current = [assignment('source-only', destination.id), assignment('source-only', other.id)]
  const reopened = await client.fetchQuery({ queryKey: page, queryFn: async () => current, staleTime: Infinity })
  assert.deepEqual(reopened, current)
  for (const key of owned.filter((key) => key !== page)) assert.equal(client.getQueryState(key)?.isInvalidated, true)
  for (const key of unrelated) {
    assert.deepEqual(client.getQueryData(key), directory)
    assert.equal(client.getQueryState(key)?.isInvalidated, false)
  }
})

test('merge into a destination outside the first page prunes the source, replaces the destination wherever cached and refreshes every page', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const laterKey = departmentPageKey(input.tenantId, '', 'cursor/2+')
  const searchKey = departmentPageKey(input.tenantId, 'eng', null)
  client.setQueryData(pageKey, { items: [source, other], next_cursor: 'cursor/2+' })
  client.setQueryData(laterKey, { items: [destination], next_cursor: null })
  client.setQueryData(searchKey, { items: [destination], next_cursor: null })
  t.mock.method(globalThis, 'fetch', async () => Response.json(result))
  const { policy } = createFixture()
  const observer = new MutationObserver(client, ownMutationOptions(policy, policy.capture(), mergeDepartmentOptions(client)))
  // When
  await observer.mutate(input)
  // Then
  assert.deepEqual(client.getQueryData(pageKey), { items: [other], next_cursor: 'cursor/2+' })
  assert.deepEqual(client.getQueryData(laterKey), { items: [result.destination], next_cursor: null })
  assert.deepEqual(client.getQueryData(searchKey), { items: [result.destination], next_cursor: null })
  for (const key of [pageKey, laterKey, searchKey]) assert.equal(client.getQueryState(key)?.isInvalidated, true)
})

test('confirmed merge finishes without waiting for directory reconciliation', { timeout: 1000 }, async (t) => {
  // Given
  const client = new QueryClient()
  client.setQueryData(pageKey, directory)
  const refreshed = Promise.withResolvers<DepartmentsPage>()
  const query = new QueryObserver(client, { queryKey: pageKey, queryFn: () => refreshed.promise, staleTime: Infinity })
  const unsubscribe = query.subscribe(() => {})
  t.after(() => { refreshed.resolve(directory); unsubscribe(); client.clear() })
  t.mock.method(globalThis, 'fetch', async () => Response.json(result))
  const observer = new MutationObserver(client, mergeDepartmentOptions(client))
  // When
  await observer.mutate(input)
  // Then
  assert.equal(observer.getCurrentResult().status, 'success')
  assert.equal(query.getCurrentResult().isFetching, true)
  assert.equal(client.getQueryData<DepartmentsPage>(pageKey)?.items.some((item) => item.id === source.id), false)
})

for (const status of [403, 404, 409, 422, 503]) {
  test(`merge failure ${status} preserves memberships and does not automatically repeat the write`, async (t) => {
    // Given
    const client = new QueryClient()
    t.after(() => client.clear())
    client.setQueryData(pageKey, directory)
    const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'Merge rejected' }, { status }))
    const observer = new MutationObserver(client, mergeDepartmentOptions(client))
    // When
    const pending = observer.mutate(input)
    // Then
    await assert.rejects(pending, (error) => error instanceof ApiError && error.status === status)
    assert.deepEqual(client.getQueryData(pageKey), directory)
    assert.equal(client.getQueryState(pageKey)?.isInvalidated, false)
    assert.equal(fetch.mock.callCount(), 1)
  })
}

for (const status of [200, 403, 409]) {
  test(`late merge ${status} cannot affect a same-token replacement session`, async (t) => {
    // Given
    const { policy } = createFixture()
    const client = new QueryClient()
    t.after(() => client.clear())
    const keys = [pageKey, ['admin-users', input.tenantId, 'page'], ['admin-user', 'overlap']]
    for (const key of keys) client.setQueryData(key, directory)
    const response = Promise.withResolvers<Response>()
    const started = Promise.withResolvers<void>()
    t.mock.method(globalThis, 'fetch', () => { started.resolve(); return response.promise })
    const observer = new MutationObserver(client, ownMutationOptions(policy, policy.capture(), mergeDepartmentOptions(client)))
    const rejected = assert.rejects(observer.mutate(input), StaleSessionError)
    await started.promise
    // When
    policy.replace('token-a')
    response.resolve(Response.json(status === 200 ? result : { detail: status === 409 ? { code: 'department_merge_preview_changed' } : 'Denied' }, { status }))
    // Then
    await rejected
    for (const key of keys) {
      assert.deepEqual(client.getQueryData(key), directory)
      assert.equal(client.getQueryState(key)?.isInvalidated, false)
    }
  })
}

test('merge refetches only the observed assignment pages and leaves every inactive page invalidated', async (t) => {
  // Given
  const { policy } = createFixture()
  const { client, owner } = createSessionQueryScope(policy.capture())
  t.after(() => client.clear())
  const pages = Array.from({ length: 4 }, (_, page) => [`member-${page}-b`, `member-${page}-a`])
  const options = pages.map((userIds) => departmentAssignmentsOptions(input.tenantId, userIds))
  for (const [index, option] of options.entries()) client.setQueryData(option.queryKey, [assignment(`member-${index}-a`, source.id)])
  const requested: string[][] = []
  t.mock.method(globalThis, 'fetch', async (url: RequestInfo | URL) => {
    const ids = new URL(String(url), 'https://example.test').searchParams.getAll('user_id')
    if (!String(url).includes('/assignments?')) return Response.json(result)
    requested.push(ids)
    return Response.json(ids.map((id) => assignment(id, destination.id)))
  })
  const [, visible] = options
  const observer = visible ? new QueryObserver(client, visible) : null
  t.after(observer?.subscribe(() => {}) ?? (() => {}))
  const merge = new MutationObserver(client, ownMutationOptions(policy, owner, mergeDepartmentOptions(client)))
  // When
  await merge.mutate(input)
  await new Promise<void>((resolve) => {
    const unsubscribe = client.getQueryCache().subscribe(() => { if (client.isFetching() === 0) { unsubscribe(); resolve() } })
    if (client.isFetching() === 0) { unsubscribe(); resolve() }
  })
  // Then
  assert.deepEqual(requested, [['member-1-a', 'member-1-b']])
  assert.deepEqual(observer?.getCurrentResult().data?.get('member-1-a'), [destination.id])
  for (const [index, option] of options.entries()) {
    if (option === visible) continue
    assert.equal(client.getQueryState(option.queryKey)?.isInvalidated, true)
    assert.deepEqual(client.getQueryData(option.queryKey), [assignment(`member-${index}-a`, source.id)])
  }
})
