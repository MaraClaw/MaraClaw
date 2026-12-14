import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { InfiniteQueryObserver, MutationObserver, QueryClient, QueryObserver, type InfiniteData } from '@tanstack/react-query'

import { canLoadMoreNotifications, notificationArchiveOptions, notificationKeys, notificationListOptions, notificationReadOptions, notificationRestoreOptions, notificationsReadAllOptions, notificationUnreadOptions } from '../src/hooks/notification-options.ts'
import { createSessionQueryScope, fenceMutationOptions, RetiredWorkspaceError } from '../src/hooks/session-query-scope.ts'
import { createAuthSessionStore } from '../src/lib/auth-session.ts'
import { ApiError } from '../src/lib/http.ts'
import { notificationCategories, NotificationKind, notificationViews, type NotificationCategory, type NotificationRow, type NotificationUnreadCounts, type NotificationView } from '../src/lib/notifications-api.ts'
import type { UserOut } from '../src/lib/types/auth.ts'

const first: NotificationRow = { id: 'first', title: 'First', type: NotificationKind.AutonomyL2, is_read: false, archived_at: null }
const second: NotificationRow = { id: 'second', title: 'Second', type: NotificationKind.ApprovalPending, is_read: false, archived_at: null }
const broadcast: NotificationRow = { id: 'broadcast', title: 'Broadcast', type: NotificationKind.Broadcast, is_read: false, archived_at: null }
const archivedAt = '2030-01-02T00:00:00Z'
const user: UserOut = { id: 'member', email: 'member@example.com', display_name: 'Member', role: 'member', tenant_id: 'source', email_verified: true }

function matches(row: NotificationRow, category: string) {
  switch (category) {
    case 'all': return true
    case 'tool': return row.type === NotificationKind.AutonomyL2
    case 'approval': return row.type === NotificationKind.ApprovalPending
    case 'social': return row.type === NotificationKind.Broadcast
    case 'broadcast': return row.type === NotificationKind.Broadcast
    default: throw new Error(`Unexpected category ${category}`)
  }
}

type Screen = { readonly category: NotificationCategory; readonly view: NotificationView }

// Every list was cached by an earlier visit; the shell's badge, the Inbox count and the one list on screen are mounted.
async function fixture(t: TestContext, screen: Screen = { category: 'all', view: 'active' }, pageSize = Infinity) {
  let token: string | null = null
  let rows = [first, second, broadcast]
  let failWrites = false
  let failLists = false
  const reads: string[] = []
  const store = createAuthSessionStore({ read: () => token, write: (next) => { token = next }, clear: () => { token = null } })
  store.applySession(store.capture(), { access_token: 'fixture', user })
  // The workspace stale time: a cached view reloads when shown again only if it was invalidated.
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000 }, mutations: { retry: false, gcTime: Infinity } } })
  t.after(() => client.clear())
  const scope = createSessionQueryScope(store, store.capture(), client)
  t.mock.method(globalThis, 'fetch', async (input: string | URL | Request, init?: RequestInit) => {
    const url = new URL(String(input), 'http://fixture.test')
    const category = url.searchParams.get('category') ?? 'all'
    const view = url.searchParams.get('view') ?? 'active'
    if (init?.method === 'POST') {
      if (failWrites) return Response.json({ detail: 'Unavailable' }, { status: 503 })
      if (url.pathname.endsWith('/archive') || url.pathname.endsWith('/restore')) {
        rows = rows.map((row) => url.pathname.includes(`/${row.id}/`) ? { ...row, archived_at: url.pathname.endsWith('/archive') ? row.archived_at ?? archivedAt : null } : row)
        return Response.json({ ok: true })
      }
      rows = rows.map((row) => ({ ...row, is_read: row.is_read || (url.pathname.endsWith('/read-all') ? row.archived_at === null && matches(row, category) : url.pathname.includes(`/${row.id}/read`)) }))
      return new Response(null, { status: 204 })
    }
    const unread = rows.filter((row) => row.archived_at === null && !row.is_read)
    if (url.pathname === '/api/notifications/unread-counts') {
      reads.push('counts')
      return Response.json(Object.fromEntries(notificationCategories.map((value) => [value, unread.filter((row) => matches(row, value)).length])))
    }
    const cursor = url.searchParams.get('cursor')
    reads.push(`list ${category} ${view} ${cursor ?? 'head'}`)
    if (failLists) return Response.json({ detail: 'Unavailable' }, { status: 503 })
    const visible = rows.filter((row) => matches(row, category) && (row.archived_at === null) === (view === 'active'))
    const start = cursor === null ? 0 : visible.findIndex((row) => row.id === cursor) + 1
    const items = visible.slice(start, start + pageSize)
    return Response.json({ items, next_cursor: start + pageSize < visible.length ? items.at(-1)?.id : null })
  })
  await Promise.all(notificationCategories.flatMap((category) => notificationViews.map((view) => client.fetchInfiniteQuery(notificationListOptions(category, view)))))
  const mounted = [
    new QueryObserver(client, notificationUnreadOptions('all')),
    new QueryObserver(client, notificationUnreadOptions(screen.category)),
    new InfiniteQueryObserver(client, notificationListOptions(screen.category, screen.view)),
  ]
  for (const observer of mounted) t.after(observer.subscribe(() => undefined))
  await Promise.all(mounted.map((observer) => observer.refetch()))
  reads.length = 0
  const count = (category: NotificationCategory) => client.getQueryData<NotificationUnreadCounts>(notificationKeys.unread)?.[category]
  const list = (category: NotificationCategory, view: NotificationView = 'active') => client.getQueryData<InfiniteData<{ readonly items: readonly NotificationRow[] }>>(notificationKeys.list(category, view))?.pages.flatMap((page) => page.items)
  // Shows a cached view again; it must reload by itself (it was left stale), and resolves with the rows it settles on.
  function revisit(category: NotificationCategory, view: NotificationView = 'active') {
    const observer = new InfiniteQueryObserver(client, notificationListOptions(category, view))
    const settled = Promise.withResolvers<readonly NotificationRow[]>()
    t.after(observer.subscribe((result) => { if (result.isSuccess && !result.isFetching) settled.resolve(result.data.pages.flatMap((page) => page.items)) }))
    assert.equal(observer.getCurrentResult().isFetching, true, `${category} ${view} was not left stale`)
    return settled.promise
  }
  return { client, scope, store, count, list, reads, revisit, failWrites: () => { failWrites = true }, failLists: (value: boolean) => { failLists = value } }
}

test('a mutation rereads only the shared counts and the list on screen; views left behind reload when shown again', { timeout: 10_000 }, async (t) => {
  // Given the Social Inbox on screen, every other view cached from an earlier visit
  const { client, scope, reads, revisit } = await fixture(t, { category: 'social', view: 'active' })
  // When
  await new MutationObserver(client, fenceMutationOptions(scope, notificationReadOptions(client))).mutate(broadcast.id)
  // Then
  assert.deepEqual(reads.toSorted(), ['counts', 'list social active head'])
  for (const category of notificationCategories) {
    for (const view of notificationViews) {
      if (category === 'social' && view === 'active') continue
      const state = client.getQueryState<InfiniteData<unknown>>(notificationKeys.list(category, view))
      assert.equal(state?.isInvalidated, true, `${category} ${view}`)
      assert.equal(state?.data?.pages.length, 1)
    }
  }
  reads.length = 0
  assert.deepEqual(await revisit('all'), [first, second, { ...broadcast, is_read: true }])
  assert.deepEqual(await revisit('broadcast'), [{ ...broadcast, is_read: true }])
  assert.deepEqual(reads, ['list all active head', 'list broadcast active head'])
})

test('a view whose first page fails to reload offers no load more until a retry reloads it; a failed next page keeps its retry', { timeout: 10_000 }, async (t) => {
  // Given All cached two pages deep with the tool row on its first page, then the Tool Inbox on screen and that row archived
  const { client, scope, reads, failLists } = await fixture(t, { category: 'tool', view: 'active' }, 1)
  const earlier = new InfiniteQueryObserver(client, notificationListOptions('all'))
  const leave = earlier.subscribe(() => undefined)
  await earlier.fetchNextPage()
  leave()
  await new MutationObserver(client, fenceMutationOptions(scope, notificationArchiveOptions(client))).mutate(first.id)
  failLists(true)
  reads.length = 0
  // When All is shown again and its first page fails to reload
  const all = new InfiniteQueryObserver(client, notificationListOptions('all'))
  const failed = Promise.withResolvers<void>()
  t.after(all.subscribe((result) => { if (result.isError && !result.isFetching) failed.resolve() }))
  await failed.promise
  // Then it keeps the old first page and its cursor but offers no continuation from them
  const stale = all.getCurrentResult()
  assert.deepEqual(stale.data?.pages.flatMap((page) => page.items), [first])
  assert.equal(stale.hasNextPage, true)
  assert.equal(canLoadMoreNotifications(stale), false, 'load more offered from a first page whose reload failed')
  // When the retry reloads it
  failLists(false)
  await all.refetch()
  // Then the archived row is gone and loading more continues from the fresh first page; a failed next page keeps its retry
  assert.deepEqual(all.getCurrentResult().data?.pages.flatMap((page) => page.items), [second])
  assert.equal(canLoadMoreNotifications(all.getCurrentResult()), true)
  failLists(true)
  const broken = await all.fetchNextPage()
  assert.equal(broken.isFetchNextPageError, true)
  assert.equal(canLoadMoreNotifications(broken), true)
  failLists(false)
  assert.deepEqual((await all.fetchNextPage()).data?.pages.flatMap((page) => page.items), [second, broadcast])
  assert.deepEqual(reads, ['list all active head', 'list all active head', 'list all active second', 'list all active second'])
})
test('duplicate mark-read refreshes authoritative counts without decrementing twice', async (t) => {
  // Given
  const { client, scope, count, list } = await fixture(t, { category: 'tool', view: 'active' })
  const observer = new MutationObserver(client, fenceMutationOptions(scope, notificationReadOptions(client)))
  // When
  await observer.mutate(first.id)
  await observer.mutate(first.id)
  // Then
  assert.deepEqual(list('tool'), [{ ...first, is_read: true }])
  assert.equal(count('all'), 2)
  assert.equal(count('approval'), 1)
})

test('category bulk read refreshes overlapping counts and preserves unrelated global unread', async (t) => {
  // Given
  const { client, scope, count, list } = await fixture(t, { category: 'social', view: 'active' })
  const observer = new MutationObserver(client, fenceMutationOptions(scope, notificationsReadAllOptions(client)))
  // When
  await observer.mutate('broadcast')
  // Then
  assert.deepEqual(list('social'), [{ ...broadcast, is_read: true }])
  assert.equal(count('broadcast'), 0)
  assert.equal(count('social'), 0)
  assert.equal(count('tool'), 1)
  assert.equal(count('approval'), 1)
  assert.equal(count('all'), 2)
})

for (const kind of ['single', 'bulk'] as const) {
  test(`a failed ${kind} read retains cached unread state and exposes an error for retry`, async (t) => {
    // Given
    const { client, scope, count, list, failWrites } = await fixture(t)
    failWrites()
    // When
    const mutate = kind === 'single'
      ? () => new MutationObserver(client, fenceMutationOptions(scope, notificationReadOptions(client))).mutate(first.id)
      : () => new MutationObserver(client, fenceMutationOptions(scope, notificationsReadAllOptions(client))).mutate('all')
    await assert.rejects(mutate())
    // Then
    assert.equal(client.getMutationCache().getAll().at(-1)?.state.status, 'error')
    assert.deepEqual(list('all'), [first, second, broadcast])
    assert.equal(count('all'), 3)
  })
}

test('read-all cancels an old unread poll before it can overwrite authoritative counts', async (t) => {
  // Given
  const { client, scope, count } = await fixture(t)
  const response = Promise.withResolvers<NotificationUnreadCounts>()
  const { queryFn } = notificationUnreadOptions('all')
  let calls = 0
  const poll = client.fetchQuery({ queryKey: notificationKeys.unread, staleTime: 0, queryFn: (context) => calls++ === 0 ? response.promise : queryFn(context) })
  const cancelled = poll.catch(() => undefined)
  const observer = new MutationObserver(client, fenceMutationOptions(scope, notificationsReadAllOptions(client)))
  // When
  await observer.mutate('tool')
  response.resolve({ all: 3, tool: 1, approval: 1, social: 1, broadcast: 1 })
  await cancelled
  // Then
  assert.equal(count('all'), 2)
  assert.equal(count('tool'), 0)
})

test('a retired owner cannot commit read-all results into notification caches', async (t) => {
  // Given
  const { client, scope, store, count, list } = await fixture(t)
  const response = Promise.withResolvers<Response>()
  const started = Promise.withResolvers<void>()
  t.mock.method(globalThis, 'fetch', () => { started.resolve(); return response.promise })
  const observer = new MutationObserver(client, fenceMutationOptions(scope, notificationsReadAllOptions(client)))
  const rejected = assert.rejects(observer.mutate('all'), RetiredWorkspaceError)
  await started.promise
  // When
  store.applySession(store.capture(), { access_token: 'replacement', user })
  response.resolve(new Response(null, { status: 204 }))
  await rejected
  // Then
  assert.deepEqual(list('all'), [first, second, broadcast])
  assert.equal(count('all'), 3)
})

test('duplicate archive refreshes every overlapping count and the list on screen without marking read', { timeout: 10_000 }, async (t) => {
  // Given
  const { client, scope, count, list, revisit } = await fixture(t, { category: 'social', view: 'active' })
  const observer = new MutationObserver(client, fenceMutationOptions(scope, notificationArchiveOptions(client)))
  // When
  await observer.mutate(broadcast.id)
  await observer.mutate(broadcast.id)
  // Then
  assert.deepEqual(list('social'), [])
  for (const category of ['all', 'social', 'broadcast'] as const) assert.equal(count(category), category === 'all' ? 2 : 0)
  assert.equal(count('approval'), 1)
  assert.deepEqual(await revisit('broadcast', 'archived'), [{ ...broadcast, archived_at: archivedAt }])
  assert.deepEqual(await revisit('all'), [first, second])
})

test('restoring an unread notification refreshes Active counts and removes it from Archived', { timeout: 10_000 }, async (t) => {
  // Given
  const { client, scope, count, list, revisit } = await fixture(t, { category: 'social', view: 'archived' })
  await new MutationObserver(client, fenceMutationOptions(scope, notificationArchiveOptions(client))).mutate(broadcast.id)
  const observer = new MutationObserver(client, fenceMutationOptions(scope, notificationRestoreOptions(client)))
  // When
  await observer.mutate(broadcast.id)
  await observer.mutate(broadcast.id)
  // Then
  assert.deepEqual(list('social', 'archived'), [])
  for (const category of ['all', 'social', 'broadcast'] as const) assert.equal(count(category), category === 'all' ? 3 : 1)
  assert.deepEqual(await revisit('broadcast'), [broadcast])
})

test('bulk read excludes archived unread notifications', { timeout: 10_000 }, async (t) => {
  // Given
  const { client, scope, count, list, revisit } = await fixture(t)
  await new MutationObserver(client, fenceMutationOptions(scope, notificationArchiveOptions(client))).mutate(first.id)
  // When
  await new MutationObserver(client, fenceMutationOptions(scope, notificationsReadAllOptions(client))).mutate('all')
  // Then
  assert.equal(count('all'), 0)
  assert.equal(list('all')?.every((row) => row.is_read), true)
  assert.deepEqual(await revisit('tool', 'archived'), [{ ...first, archived_at: archivedAt }])
})

for (const options of [notificationArchiveOptions, notificationRestoreOptions]) {
  test(`${options.name} failure preserves both caches and counts`, async (t) => {
    // Given
    const view = options === notificationRestoreOptions ? 'archived' : 'active'
    const { client, scope, count, list, failWrites } = await fixture(t, { category: 'all', view })
    if (view === 'archived') await new MutationObserver(client, fenceMutationOptions(scope, notificationArchiveOptions(client))).mutate(first.id)
    const before = list('all', view)
    const unread = count('all')
    failWrites()
    // When
    await assert.rejects(new MutationObserver(client, fenceMutationOptions(scope, options(client))).mutate(first.id))
    // Then
    assert.deepEqual(list('all', view), before)
    assert.equal(count('all'), unread)
  })

  for (const succeeds of [true, false]) {
    test(`retired ${options.name} ${succeeds ? 'success' : 'failure'} cannot refresh any notification cache`, async (t) => {
      // Given
      const { client, scope, store, count, list } = await fixture(t)
      const response = Promise.withResolvers<Response>()
      const started = Promise.withResolvers<void>()
      const fetch = t.mock.method(globalThis, 'fetch', () => { started.resolve(); return response.promise })
      const before = list('all')
      const rejected = assert.rejects(new MutationObserver(client, fenceMutationOptions(scope, options(client))).mutate(first.id), succeeds ? RetiredWorkspaceError : ApiError)
      await started.promise
      store.applySession(store.capture(), { access_token: 'replacement', user })
      // When
      response.resolve(succeeds ? Response.json({ ok: true }) : Response.json({ detail: 'Obsolete failure' }, { status: 503 }))
      await rejected
      // Then
      assert.equal(fetch.mock.callCount(), 1)
      assert.deepEqual(list('all'), before)
      assert.equal(count('all'), 3)
    })
  }
}
