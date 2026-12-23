import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { MutationObserver, QueryClient, type QueryKey } from '@tanstack/react-query'

import {
  addBoardMemberOptions, createColumnOptions, deleteColumnOptions, moveColumnOptions, removeBoardMemberOptions, renameColumnOptions,
} from '../src/hooks/board-options.ts'
import { boardKeys } from '../src/lib/boards-query.ts'
import type { BoardsStatusOut } from '../src/lib/boards-api.ts'

const tenant = '7c1d0a52-5b6e-4a43-8c20-9d1f3b5a7e11'
const boardId = 'b0a7c4e2-55d1-4a43-9a3b-0c1f2d3e4f50'
const otherBoard = 'c1b8d5f3-66e2-4b54-8b4c-1d2f3e4f5a61'
const columnId = '3f2c9d51-7b0e-4e0b-8f61-2a6b1c9d7e11'
const userId = '8d6f2a14-0c3b-4b9e-9f27-5e1a7c3d9b62'
const person = { user_id: userId, email: 'ada@example.test', display_name: 'Ada', avatar_url: null, role: 'member', is_active: true }
const status: BoardsStatusOut = { enabled: true, limit: 2, used: 1, items: [{ id: boardId, name: 'Roadmap', key: 'ROAD', version: 1, created_at: '2030-01-01T00:00:00Z', role: 'board_admin' }] }

function seeded(t: TestContext) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  t.after(() => client.clear())
  const keys: Record<string, QueryKey> = {
    members: boardKeys.members(tenant, boardId), candidates: boardKeys.candidates(tenant, boardId, 'ada'),
    emptySearch: boardKeys.candidates(tenant, boardId, ''), columns: boardKeys.columns(tenant, boardId),
    board: boardKeys.board(tenant, boardId), otherMembers: boardKeys.members(tenant, otherBoard),
    otherColumns: boardKeys.columns(tenant, otherBoard), status: boardKeys.status(tenant),
  }
  for (const key of Object.values(keys)) client.setQueryData(key, key === keys['status'] ? status : { items: [] })
  const invalidated = () => Object.entries(keys).filter(([, key]) => client.getQueryState(key)?.isInvalidated).map(([name]) => name).sort()
  return { client, keys, invalidated }
}

function answer(t: TestContext, make: () => Response) {
  const seen: { method: string; path: string }[] = []
  t.mock.method(globalThis, 'fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    seen.push({ method: init?.method ?? 'GET', path: new URL(String(input), 'http://fixture.test').pathname })
    return make()
  })
  return seen
}

test('adding a person refreshes that board\'s people and every candidate search, and nothing else', async (t) => {
  const { client, invalidated } = seeded(t)
  const seen = answer(t, () => Response.json(person, { status: 201 }))

  await new MutationObserver(client, addBoardMemberOptions(client, tenant, boardId)).mutate(userId)

  assert.deepEqual(seen, [{ method: 'POST', path: `/api/boards/${boardId}/members` }])
  assert.deepEqual(invalidated(), ['candidates', 'emptySearch', 'members'])
})

test('removing a person refreshes the same two lists', async (t) => {
  const { client, invalidated } = seeded(t)
  const seen = answer(t, () => new Response(null, { status: 204 }))

  await new MutationObserver(client, removeBoardMemberOptions(client, tenant, boardId)).mutate(userId)

  assert.deepEqual(seen, [{ method: 'DELETE', path: `/api/boards/${boardId}/members/${userId}` }])
  assert.deepEqual(invalidated(), ['candidates', 'emptySearch', 'members'])
})

const columnWrites = [
  ['create', (client: QueryClient) => new MutationObserver(client, createColumnOptions(client, tenant, boardId)).mutate('Doing'),
    () => Response.json({ id: columnId, name: 'Doing' }, { status: 201 })],
  ['rename', (client: QueryClient) => new MutationObserver(client, renameColumnOptions(client, tenant, boardId)).mutate({ columnId, name: 'Doing' }),
    () => Response.json({ id: columnId, name: 'Doing' })],
  ['move', (client: QueryClient) => new MutationObserver(client, moveColumnOptions(client, tenant, boardId)).mutate({ columnId, afterId: null }),
    () => Response.json({ id: columnId, name: 'Doing' })],
  ['delete', (client: QueryClient) => new MutationObserver(client, deleteColumnOptions(client, tenant, boardId)).mutate({ columnId }),
    () => new Response(null, { status: 204 })],
] as const

for (const [name, write, reply] of columnWrites) {
  test(`a column ${name} refreshes that board's columns only`, async (t) => {
    const { client, invalidated } = seeded(t)
    answer(t, reply)

    await write(client)

    assert.deepEqual(invalidated(), ['columns'])
  })
}

test('a refusal that boards are turned off flips the cached status to off and keeps the boards listed', async (t) => {
  const { client, keys, invalidated } = seeded(t)
  answer(t, () => Response.json({ detail: { code: 'boards_disabled', message: 'off' } }, { status: 403 }))

  await assert.rejects(new MutationObserver(client, createColumnOptions(client, tenant, boardId)).mutate('Doing'))

  assert.deepEqual(client.getQueryData(keys['status'] as QueryKey), { ...status, enabled: false })
  assert.deepEqual(invalidated(), [])
})

test('a 404 means the board is gone for this person, so everything cached for the tenant is refreshed', async (t) => {
  const { client, keys, invalidated } = seeded(t)
  answer(t, () => Response.json({ detail: 'Board not found' }, { status: 404 }))

  await assert.rejects(new MutationObserver(client, addBoardMemberOptions(client, tenant, boardId)).mutate(userId))

  assert.deepEqual(invalidated(), Object.keys(keys).sort())
})

test('a stale ordering refusal refreshes the columns, while a name clash leaves them alone', async (t) => {
  const stale = seeded(t)
  answer(t, () => Response.json({ detail: { code: 'invalid_after_column', message: 'x' } }, { status: 422 }))
  await assert.rejects(new MutationObserver(stale.client, moveColumnOptions(stale.client, tenant, boardId)).mutate({ columnId, afterId: columnId }))
  assert.deepEqual(stale.invalidated(), ['columns'])

  const clash = seeded(t)
  answer(t, () => Response.json({ detail: { code: 'column_name_taken', message: 'x' } }, { status: 409 }))
  await assert.rejects(new MutationObserver(clash.client, renameColumnOptions(clash.client, tenant, boardId)).mutate({ columnId, name: 'Doing' }))
  assert.deepEqual(clash.invalidated(), [])
})

test('a refused delete of a column with tickets sends move_to on the retry', async (t) => {
  const { client } = seeded(t)
  const urls: string[] = []
  t.mock.method(globalThis, 'fetch', async (input: RequestInfo | URL) => {
    urls.push(String(input))
    return urls.length === 1
      ? Response.json({ detail: { code: 'column_not_empty', message: 'x' } }, { status: 409 })
      : new Response(null, { status: 204 })
  })
  const observer = new MutationObserver(client, deleteColumnOptions(client, tenant, boardId))

  await assert.rejects(observer.mutate({ columnId }))
  await observer.mutate({ columnId, moveTo: otherBoard })

  assert.deepEqual(urls.map((url) => new URL(url, 'http://fixture.test').search), ['', `?move_to=${otherBoard}`])
})
