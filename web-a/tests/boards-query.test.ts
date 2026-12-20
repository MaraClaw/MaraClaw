import assert from 'node:assert/strict'
import { test } from 'node:test'
import { InfiniteQueryObserver, QueryClient } from '@tanstack/react-query'

import {
  boardAddableOptions, boardColumnsOptions, boardKeys, boardMembersOptions, boardOptions,
  canManageBoard, canRemoveMember, distinctPeople,
} from '../src/lib/boards-query.ts'

const tenant = '7c1d0a52-5b6e-4a43-8c20-9d1f3b5a7e11'
const otherTenant = '2a9f4c1e-0d3b-4f6a-b7c5-1e8d9a0b3c44'
const boardId = 'b0a7c4e2-55d1-4a43-9a3b-0c1f2d3e4f50'
const otherBoard = 'c1b8d5f3-66e2-4b54-8b4c-1d2f3e4f5a61'
const person = (id: string, name: string) => ({ user_id: id, email: `${name}@example.test`, display_name: name, avatar_url: null, role: 'member', is_active: true })
const ada = person('8d6f2a14-0c3b-4b9e-9f27-5e1a7c3d9b62', 'ada')
const bo = person('9e7a3b25-1d4c-4caf-8a38-6f2b8d4e0c73', 'bo')
const cursor = 'opaque/+?='

test('every key is filed under the tenant, so another organization never shares a cache entry', () => {
  const keys = (id: string) => [
    boardKeys.tenant(id), boardKeys.status(id), boardKeys.board(id, boardId), boardKeys.columns(id, boardId),
    boardKeys.members(id, boardId), boardKeys.addable(id, boardId, 'ada'),
    boardKeys.admins(id, boardId), boardKeys.candidates(id, boardId, 'ada'),
  ]
  for (const key of keys(tenant)) assert.deepEqual(key.slice(0, 2), ['admin-boards', tenant])
  for (const [index, key] of keys(tenant).entries()) assert.notDeepEqual(key, keys(otherTenant)[index])
  for (const key of keys(tenant).slice(1)) assert.deepEqual(key.slice(0, boardKeys.tenant(tenant).length), boardKeys.tenant(tenant))
  assert.deepEqual(boardKeys.status(null).slice(0, 2), ['admin-boards', null])
})

test('a board keys its columns, people and candidate searches apart from every other board and search', () => {
  assert.notDeepEqual(boardKeys.members(tenant, boardId), boardKeys.members(tenant, otherBoard))
  assert.notDeepEqual(boardKeys.columns(tenant, boardId), boardKeys.columns(tenant, otherBoard))
  assert.notDeepEqual(boardKeys.addable(tenant, boardId, 'ada'), boardKeys.addable(tenant, boardId, 'bo'))
  assert.equal(boardKeys.addable(tenant, boardId, 'ada')[2], 'addable')
  assert.notDeepEqual(boardKeys.addable(tenant, boardId, 'ada'), boardKeys.candidates(tenant, boardId, 'ada'))
  assert.deepEqual(boardKeys.addable(tenant, boardId, 'ada').slice(0, 4), boardKeys.addableSearches(tenant, boardId))
})

test('no read runs without a tenant, and people reads wait until their section asks for them', () => {
  assert.equal(boardOptions(null, boardId).enabled, false)
  assert.equal(boardColumnsOptions(tenant, boardId).enabled, true)
  assert.equal(boardColumnsOptions(null, boardId).enabled, false)
  assert.equal(boardMembersOptions(tenant, boardId).enabled, true)
  assert.equal(boardMembersOptions(tenant, boardId, false).enabled, false)
  assert.equal(boardMembersOptions(null, boardId, true).enabled, false)
  assert.equal(boardAddableOptions(tenant, boardId, '', false).enabled, false)
  assert.equal(boardAddableOptions(tenant, boardId, '', true).enabled, true)
})

test('members follow opaque cursors from the first page and the loaded pages hold each person once', async (t) => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  t.after(() => client.clear())
  const requests: (string | null)[] = []
  t.mock.method(globalThis, 'fetch', async (input: RequestInfo | URL) => {
    const url = new URL(String(input), 'http://fixture.test')
    assert.equal(url.pathname, `/api/boards/${boardId}/members`)
    requests.push(url.searchParams.get('cursor'))
    return Response.json(requests.length === 1 ? { items: [ada], next_cursor: cursor } : { items: [{ ...ada, display_name: 'Ada again' }, bo], next_cursor: null })
  })
  const observer = new InfiniteQueryObserver(client, boardMembersOptions(tenant, boardId))

  await observer.refetch()
  await observer.fetchNextPage()

  assert.deepEqual(requests, [null, cursor])
  assert.deepEqual(distinctPeople(observer.getCurrentResult().data?.pages), [ada, bo])
  assert.equal(observer.getCurrentResult().hasNextPage, false)
})

test('candidates search the board, keep the search in the key and stop at the last page', async (t) => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  t.after(() => client.clear())
  const seen: [string | null, string | null, string | null][] = []
  t.mock.method(globalThis, 'fetch', async (input: RequestInfo | URL) => {
    const url = new URL(String(input), 'http://fixture.test')
    seen.push([url.searchParams.get('q'), url.searchParams.get('cursor'), url.searchParams.get('include_members')])
    return Response.json({ items: [{ ...ada, board_role: null }], next_cursor: seen.length === 1 ? cursor : null })
  })
  const observer = new InfiniteQueryObserver(client, boardAddableOptions(tenant, boardId, 'ad', true))

  await observer.refetch()
  await observer.fetchNextPage()

  assert.deepEqual(seen, [['ad', null, 'false'], ['ad', cursor, 'false']])
  assert.deepEqual(observer.getCurrentResult().data?.pageParams, [null, cursor])
  assert.deepEqual(boardAddableOptions(tenant, boardId, 'ad', true).queryKey, boardKeys.addable(tenant, boardId, 'ad'))
})

test('distinctPeople keeps the first copy of a person across pages and tolerates no pages', () => {
  assert.deepEqual(distinctPeople(undefined), [])
  assert.deepEqual(distinctPeople([{ items: [ada, bo] }, { items: [bo, ada] }]).map((item) => item.user_id), [ada.user_id, bo.user_id])
})

test('only organization and board admins manage a board, and only an organization admin removes an admin row', () => {
  assert.deepEqual((['org_admin', 'board_admin', 'board_member'] as const).map(canManageBoard), [true, true, false])
  assert.deepEqual((['org_admin', 'board_admin', 'board_member'] as const).map((viewer) => canRemoveMember(viewer, 'member')), [true, true, false])
  assert.deepEqual((['org_admin', 'board_admin', 'board_member'] as const).map((viewer) => canRemoveMember(viewer, 'admin')), [true, false, false])
})
