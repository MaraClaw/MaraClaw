import assert from 'node:assert/strict'
import { test } from 'node:test'
import { InfiniteQueryObserver, QueryClient } from '@tanstack/react-query'
import { ZodError } from 'zod'

import { createSessionQueryScope } from '../src/hooks/session-query-scope.ts'
import { authSession } from '../src/lib/auth-session.ts'
import type { PublishedPageResponse } from '../src/lib/engine-contracts.generated.ts'
import { StaleSessionError } from '../src/lib/http.ts'
import { listPublishedPagesPage, PUBLISHED_PAGE_SIZE } from '../src/lib/pages-api.ts'
import { loadedPublishedPages, publishedPagesQuery } from '../src/lib/published-pages-query.ts'

const cursorPrefix = 'shelf/+?=&'

/** Five pages share each timestamp, one microsecond apart, like rows published in one burst. */
function published(index: number): PublishedPageResponse {
  const micros = String(123456 + Math.floor(index / 5)).padStart(6, '0')
  return {
    id: `00000000-0000-4000-8000-${String(index).padStart(12, '0')}`,
    short_id: `s${index}`,
    source_path: `workspace/p${index}.html`,
    title: `Page ${index}`,
    view_count: 0,
    created_at: `2026-12-14T09:30:00.${micros}Z`,
    url: `/p/s${index}`,
  }
}

const newestFirst = (left: PublishedPageResponse, right: PublishedPageResponse) =>
  (right.created_at ?? '').localeCompare(left.created_at ?? '') || right.id.localeCompare(left.id)

/** The engine's keyset contract: newest first by (created_at, id), the cursor carries the last row's values. */
function shelfServer(rows: PublishedPageResponse[]) {
  const requests: { readonly agent: string | null; readonly limit: string | null; readonly cursor: string | null }[] = []
  const fetch = async (input: string | URL | Request) => {
    const url = new URL(String(input), 'https://fixture.test')
    assert.equal(url.pathname, '/api/pages/page')
    const cursor = url.searchParams.get('cursor')
    requests.push({ agent: url.searchParams.get('agent_id'), limit: url.searchParams.get('limit'), cursor })
    const anchor = cursor === null ? null : JSON.parse(atob(cursor.slice(cursorPrefix.length))) as { created_at: string; id: string }
    const eligible = [...rows].sort(newestFirst).filter((row) => anchor === null
      || newestFirst(row, { ...row, created_at: anchor.created_at, id: anchor.id }) > 0)
    const limit = Number(url.searchParams.get('limit'))
    const items = eligible.slice(0, limit)
    const last = items.at(-1)
    const next = eligible.length > limit && last ? cursorPrefix + btoa(JSON.stringify({ created_at: last.created_at, id: last.id })) : null
    return Response.json({ items, next_cursor: next })
  }
  return { requests, fetch, order: () => [...rows].sort(newestFirst).map((row) => row.id) }
}

function shelfObserver(t: { after: (fn: () => void) => void }) {
  const client = new QueryClient()
  const scope = createSessionQueryScope(authSession, authSession.capture(), client)
  const observer = new InfiniteQueryObserver(client, { ...publishedPagesQuery(scope, 'agent'), staleTime: Infinity })
  const unsubscribe = observer.subscribe(() => {})
  t.after(() => { unsubscribe(); client.clear() })
  return { client, observer }
}

test('published pages encode the agent, the page size and the opaque cursor and parse the native response', async (t) => {
  const page = { items: [published(0)], next_cursor: `${cursorPrefix}next` }
  t.mock.method(globalThis, 'fetch', async (input: string | URL | Request, init?: RequestInit) => {
    const url = new URL(String(input), 'https://fixture.test')
    assert.equal(url.pathname, '/api/pages/page')
    assert.deepEqual([...url.searchParams.keys()].sort(), ['agent_id', 'cursor', 'limit'])
    assert.equal(url.searchParams.get('agent_id'), 'agent/one')
    assert.equal(url.searchParams.get('cursor'), `${cursorPrefix}position`)
    assert.equal(url.searchParams.get('limit'), String(PUBLISHED_PAGE_SIZE))
    assert.equal(init?.method, 'GET')
    return Response.json(page)
  })
  assert.deepEqual(await listPublishedPagesPage('agent/one', { cursor: `${cursorPrefix}position` }), page)
})

for (const body of [[published(0)], { items: [{ ...published(0), view_count: '1' }], next_cursor: null }, { items: [], next_cursor: 7 }]) {
  test(`published pages reject malformed native response ${JSON.stringify(body).slice(0, 60)}`, async (t) => {
    t.mock.method(globalThis, 'fetch', async () => Response.json(body))
    await assert.rejects(listPublishedPagesPage('agent'), ZodError)
  })
}

test('the first shelf read is bounded and Load more returns every page exactly once across tied timestamps', async (t) => {
  // Given 45 published pages in tied groups of five
  const server = shelfServer(Array.from({ length: 45 }, (_, index) => published(index)))
  t.mock.method(globalThis, 'fetch', server.fetch)
  const { observer } = shelfObserver(t)

  // When the shelf opens
  const first = await observer.refetch()

  // Then only one bounded page is read
  assert.equal(first.data?.pages.length, 1)
  assert.equal(loadedPublishedPages(first.data?.pages).length, PUBLISHED_PAGE_SIZE)
  assert.equal(observer.getCurrentResult().hasNextPage, true)

  // When Load more runs until the end
  await observer.fetchNextPage()
  const last = await observer.fetchNextPage()

  // Then every page arrived once, newest first, following only the cursors the engine returned
  assert.equal(last.hasNextPage, false)
  assert.deepEqual(loadedPublishedPages(last.data?.pages).map((page) => page.id), server.order())
  assert.deepEqual(server.requests.map((request) => [request.agent, request.limit]), Array(3).fill(['agent', String(PUBLISHED_PAGE_SIZE)]))
  assert.deepEqual(server.requests.map((request) => request.cursor), [null, ...(last.data?.pageParams.slice(1) ?? [])])
})

test('publishing and unpublishing after later pages refetches the loaded pages with fresh cursors and never duplicates or drops one', async (t) => {
  // Given two loaded shelf pages
  const rows = Array.from({ length: 45 }, (_, index) => published(index))
  const server = shelfServer(rows)
  t.mock.method(globalThis, 'fetch', server.fetch)
  const { client, observer } = shelfObserver(t)
  await observer.refetch()
  const loaded = await observer.fetchNextPage()
  const seen = loadedPublishedPages(loaded.data?.pages).map((page) => page.id)
  const staleCursor = loaded.data?.pages[1]?.next_cursor

  // When three pages are published and two seen pages (the cursor's anchor among them) are unpublished
  rows.push(...[100, 101, 102].map((index) => ({ ...published(index), created_at: '2026-12-14T10:00:00.000000Z' })))
  for (const id of [seen[3], seen[39]]) rows.splice(rows.findIndex((row) => row.id === id), 1)
  const before = server.requests.length
  await client.invalidateQueries({ queryKey: ['pages', 'agent'] })

  // Then the loaded pages are read again from the first one with fresh cursors
  const refreshed = observer.getCurrentResult()
  assert.equal(refreshed.data?.pages.length, 2)
  assert.deepEqual(loadedPublishedPages(refreshed.data?.pages).map((page) => page.id), server.order().slice(0, 40))
  const refetched = server.requests.slice(before).map((request) => request.cursor)
  assert.deepEqual(refetched, [null, refreshed.data?.pageParams[1]])
  assert.notEqual(refetched[1], staleCursor)

  // When the rest is loaded
  while (observer.getCurrentResult().hasNextPage) await observer.fetchNextPage()

  // Then each published page that exists appears exactly once
  const ids = loadedPublishedPages(observer.getCurrentResult().data?.pages).map((page) => page.id)
  assert.deepEqual(ids, server.order())
  assert.equal(new Set(ids).size, 46)
})

for (const retire of ['owner', 'signal'] as const) {
  test(`published pages discard a late response after ${retire} retirement`, async (t) => {
    const pending = Promise.withResolvers<Response>()
    const controller = new AbortController()
    t.mock.method(globalThis, 'fetch', () => pending.promise)
    const request = listPublishedPagesPage('agent', { signal: controller.signal })
    if (retire === 'owner') authSession.adoptStoredSession(authSession.capture())
    else controller.abort()
    pending.resolve(Response.json({ items: [published(0)], next_cursor: null }))
    await assert.rejects(request, (error: unknown) => retire === 'owner'
      ? error instanceof StaleSessionError : error instanceof DOMException && error.name === 'AbortError')
  })
}
