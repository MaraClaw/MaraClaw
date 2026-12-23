import assert from 'node:assert/strict'
import test from 'node:test'
import { InfiniteQueryObserver, MutationObserver, QueryClient, QueryObserver } from '@tanstack/react-query'
import { z } from 'zod'

import {
  boardAdminsOptions, boardCandidatesOptions, boardsStatusOptions, createBoardOptions, deleteBoardOptions,
  renameBoardOptions, setBoardAdminsOptions,
} from '../src/hooks/board-options.ts'
import { ownMutationOptions, type SessionMutationOptions } from '../src/hooks/session-mutation.ts'
import {
  adminDraftChanged, boardFailure, boardNameFormSchema, createBoard, fetchBoardAdmins, fetchBoardCandidatesPage, setBoardAdmins,
} from '../src/lib/boards-api.ts'
import { boardKeys } from '../src/lib/boards-query.ts'
import { ApiError } from '../src/lib/http.ts'
import { companyBoardsOptions } from '../src/hooks/company-options.ts'
import { fetchCompanyBoards, updateCompanyBoards } from '../src/lib/companies-api.ts'
import { createFixture } from './helpers.ts'

const id = (number: number) => `6${String(number).padStart(7, '0')}-0000-4000-8000-000000000000`
const board = { id: id(1), name: 'Roadmap', key: 'ROAD', role: 'org_admin', version: 1, created_at: '2026-12-01T00:00:00Z' }
const status = { enabled: true, limit: 2, used: 1, items: [board] }
const person = (number: number, role: 'admin' | 'member') => ({
  user_id: id(number), email: `person${number}@example.test`, display_name: `Person ${number}`, avatar_url: null, role, is_active: true,
})
const url = (call: { readonly arguments: readonly unknown[] } | undefined) => new URL(String(call?.arguments[0]), 'http://admin.test')
const init = (call: { readonly arguments: readonly unknown[] } | undefined) => call?.arguments[1] as RequestInit | undefined

test('board caches are keyed by tenant and share the tenant prefix', () => {
  // Given / When
  const keys = [boardKeys.status('tenant-a'), boardKeys.admins('tenant-a', id(1)), boardKeys.candidates('tenant-a', id(1), 'ali')]
  // Then
  for (const key of keys) assert.deepEqual(key.slice(0, 2), boardKeys.tenant('tenant-a'))
  assert.deepEqual(boardKeys.tenant('tenant-a'), ['admin-boards', 'tenant-a'])
  assert.notDeepEqual(boardKeys.status('tenant-a'), boardKeys.status('tenant-b'))
  assert.notDeepEqual(boardKeys.admins('tenant-a', id(1)), boardKeys.admins('tenant-a', id(2)))
  assert.notDeepEqual(boardKeys.candidates('tenant-a', id(1), 'ali'), boardKeys.candidates('tenant-a', id(1), 'bob'))
  assert.notDeepEqual(boardKeys.candidates('tenant-a', id(1), 'ali'), boardKeys.candidates('tenant-b', id(1), 'ali'))
})

test('disabled and tenantless board observers make no HTTP requests', (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(status))
  // When
  for (const options of [boardsStatusOptions('tenant-a', false), boardsStatusOptions(null, true)]) {
    t.after(new QueryObserver(client, options).subscribe(() => undefined))
  }
  for (const options of [boardAdminsOptions('tenant-a', id(1), false), boardAdminsOptions(null, id(1), true)]) {
    t.after(new QueryObserver(client, options).subscribe(() => undefined))
  }
  for (const options of [boardCandidatesOptions('tenant-a', id(1), '', false), boardCandidatesOptions(null, id(1), '', true)]) {
    t.after(new InfiniteQueryObserver(client, options).subscribe(() => undefined))
  }
  // Then
  assert.equal(fetch.mock.callCount(), 0)
})

test('the status read of an enabled tenant fetches once from /api/boards', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(status))
  // When
  const result = await client.fetchQuery(boardsStatusOptions('tenant-a', true))
  // Then
  assert.equal(fetch.mock.callCount(), 1)
  assert.equal(url(fetch.mock.calls[0]).pathname, '/api/boards')
  assert.deepEqual(result, status)
  assert.deepEqual(client.getQueryData(boardKeys.status('tenant-a')), status)
  assert.equal(client.getQueryData(boardKeys.status('tenant-b')), undefined)
})

test('board refusals map to their typed code', () => {
  // Given
  const refusals = [
    [403, { code: 'boards_disabled', message: 'Boards are turned off for your organization' }, { code: 'boards_disabled' }],
    [403, { code: 'platform_admin_no_content', message: 'x' }, { code: 'platform_admin_no_content' }],
    [409, { code: 'board_limit_reached', message: 'x', limit: 2, used: 2 }, { code: 'board_limit_reached', limit: 2, used: 2 }],
    [409, { code: 'board_name_taken', message: 'x' }, { code: 'board_name_taken' }],
    [422, { code: 'invalid_board_user', message: 'x', user_id: id(7) }, { code: 'invalid_board_user', user_id: id(7) }],
    [404, 'Board not found', { code: 'not_found' }],
    [404, { code: 'board_name_taken', message: 'x' }, { code: 'not_found' }],
    [409, { code: 'board_limit_reached', message: 'x' }, { code: 'unknown' }],
    [500, null, { code: 'unknown' }],
  ] as const
  // When / Then
  for (const [statusCode, detail, expected] of refusals) assert.deepEqual(boardFailure(new ApiError(statusCode, detail)), expected)
  assert.deepEqual(boardFailure(new TypeError('network')), { code: 'unknown' })
  assert.deepEqual(boardFailure(undefined), { code: 'unknown' })
})

test('a board name is trimmed, required and at most 100 characters', () => {
  // Given / When / Then
  assert.deepEqual(boardNameFormSchema.parse({ name: '  Roadmap ' }), { name: 'Roadmap' })
  assert.equal(boardNameFormSchema.safeParse({ name: '😀'.repeat(100) }).success, true)
  const messages = (name: string) => boardNameFormSchema.safeParse({ name }).error?.issues.map((issue) => issue.message)
  assert.deepEqual(messages('   '), ['Enter a board name.'])
  assert.deepEqual(messages('a'.repeat(101)), ['Use 100 characters or fewer.'])
})

test('creating a board posts the name to /api/boards and an empty name never reaches HTTP', async (t) => {
  // Given
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json(board, { status: 201 }))
  // When
  const created = await createBoard('Roadmap')
  // Then
  assert.equal(url(fetch.mock.calls[0]).pathname, '/api/boards')
  assert.equal(init(fetch.mock.calls[0])?.method, 'POST')
  assert.deepEqual(JSON.parse(String(init(fetch.mock.calls[0])?.body)), { name: 'Roadmap' })
  assert.equal(created.id, board.id)
  await assert.rejects(createBoard(''), z.ZodError)
  assert.equal(fetch.mock.callCount(), 1)
})

test('the current admins are the admin rows of every members page', async (t) => {
  // Given
  const pages = new Map([
    [null, { items: [person(1, 'admin'), person(2, 'member')], next_cursor: 'cursor-2' }],
    ['cursor-2', { items: [person(3, 'member'), person(4, 'admin')], next_cursor: null }],
  ])
  const fetch = t.mock.method(globalThis, 'fetch', async (request: RequestInfo | URL) =>
    Response.json(pages.get(new URL(String(request), 'http://admin.test').searchParams.get('cursor'))))
  // When
  const admins = await fetchBoardAdmins(id(9))
  // Then
  assert.deepEqual(admins.map((admin) => admin.user_id), [id(1), id(4)])
  assert.deepEqual(fetch.mock.calls.map((call) => [url(call).pathname, url(call).searchParams.get('cursor'), url(call).searchParams.get('limit')]), [
    [`/api/boards/${id(9)}/members`, null, '100'], [`/api/boards/${id(9)}/members`, 'cursor-2', '100'],
  ])
})

test('the candidate search asks for current members too, with its query and cursor', async (t) => {
  // Given
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ items: [], next_cursor: null }))
  // When
  await fetchBoardCandidatesPage(id(9), 'ali', 'cursor-2')
  await fetchBoardCandidatesPage(id(9), '', null)
  // Then
  const [first, second] = fetch.mock.calls.map(url)
  assert.equal(first?.pathname, `/api/boards/${id(9)}/member-candidates`)
  assert.deepEqual([...(first?.searchParams ?? [])], [['include_members', 'true'], ['limit', '50'], ['q', 'ali'], ['cursor', 'cursor-2']])
  assert.deepEqual([...(second?.searchParams ?? [])], [['include_members', 'true'], ['limit', '50']])
})

test('saving admins puts the full set and a set above 200 never reaches HTTP', async (t) => {
  // Given
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json({ items: [person(1, 'admin')] }))
  // When
  await setBoardAdmins(id(9), [id(1), id(2)])
  await setBoardAdmins(id(9), [])
  // Then
  assert.equal(url(fetch.mock.calls[0]).pathname, `/api/boards/${id(9)}/admins`)
  assert.equal(init(fetch.mock.calls[0])?.method, 'PUT')
  assert.deepEqual(JSON.parse(String(init(fetch.mock.calls[0])?.body)), { user_ids: [id(1), id(2)] })
  assert.deepEqual(JSON.parse(String(init(fetch.mock.calls[1])?.body)), { user_ids: [] })
  await assert.rejects(setBoardAdmins(id(9), Array.from({ length: 201 }, (_, index) => id(index + 1))), z.ZodError)
  assert.equal(fetch.mock.callCount(), 2)
})

test('the admin draft is changed only when its set differs from the saved admins', () => {
  // Given / When / Then
  assert.equal(adminDraftChanged([id(1), id(2)], new Set([id(2), id(1)])), false)
  assert.equal(adminDraftChanged([], new Set()), false)
  assert.equal(adminDraftChanged([id(1)], new Set([id(1), id(2)])), true)
  assert.equal(adminDraftChanged([id(1), id(2)], new Set([id(1)])), true)
  assert.equal(adminDraftChanged([id(1)], new Set([id(2)])), true)
})

function run<Data, Variables>(client: QueryClient, options: SessionMutationOptions<Data, Error, Variables, unknown>, variables: Variables) {
  const { policy } = createFixture()
  return new MutationObserver(client, ownMutationOptions(policy, policy.capture(), options)).mutate(variables)
}

const mutations = [
  ['create', (client: QueryClient) => run(client, createBoardOptions(client, 'tenant-a'), 'Roadmap'), () => Response.json(board, { status: 201 })],
  ['rename', (client: QueryClient) => run(client, renameBoardOptions(client, 'tenant-a'), { id: id(1), name: 'Plan' }), () => Response.json(board)],
  ['delete', (client: QueryClient) => run(client, deleteBoardOptions(client, 'tenant-a'), id(1)), () => new Response(null, { status: 204 })],
  ['admins', (client: QueryClient) => run(client, setBoardAdminsOptions(client, 'tenant-a'), { boardId: id(1), userIds: [] }), () => Response.json({ items: [] })],
] as const

for (const [kind, mutate, respond] of mutations) {
  test(`a successful board ${kind} invalidates the own tenant's boards only`, async (t) => {
    // Given
    const client = new QueryClient()
    t.after(() => client.clear())
    client.setQueryData(boardKeys.status('tenant-a'), status)
    client.setQueryData(boardKeys.admins('tenant-a', id(1)), [])
    client.setQueryData(boardKeys.status('tenant-b'), status)
    t.mock.method(globalThis, 'fetch', async () => respond())
    // When
    await mutate(client)
    // Then
    assert.equal(client.getQueryState(boardKeys.status('tenant-a'))?.isInvalidated, true)
    assert.equal(client.getQueryState(boardKeys.admins('tenant-a', id(1)))?.isInvalidated, true)
    assert.equal(client.getQueryState(boardKeys.status('tenant-b'))?.isInvalidated, false)
  })
}

test('a boards_disabled refusal turns the cached status off at once and a limit refusal refreshes it', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  client.setQueryData(boardKeys.status('tenant-a'), status)
  client.setQueryData(boardKeys.status('tenant-b'), status)
  const refuse = (code: string, extra: object, statusCode: number) => t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ detail: { code, message: 'refused', ...extra } }, { status: statusCode }))
  const create = () => run(client, createBoardOptions(client, 'tenant-a'), 'Roadmap')
  // When
  refuse('board_limit_reached', { limit: 2, used: 2 }, 409)
  await assert.rejects(create(), ApiError)
  // Then
  assert.equal(client.getQueryState(boardKeys.status('tenant-a'))?.isInvalidated, true)
  assert.equal(client.getQueryData(boardKeys.status('tenant-a')), status)
  // When
  t.mock.restoreAll()
  refuse('boards_disabled', {}, 403)
  await assert.rejects(create(), ApiError)
  // Then
  assert.deepEqual(client.getQueryData(boardKeys.status('tenant-a')), { ...status, enabled: false })
  assert.deepEqual(client.getQueryData(boardKeys.status('tenant-b')), status)
})

for (const [kind, mutate] of [
  ['rename', (client: QueryClient) => run(client, renameBoardOptions(client, 'tenant-a'), { id: id(1), name: 'Plan' })],
  ['delete', (client: QueryClient) => run(client, deleteBoardOptions(client, 'tenant-a'), id(1))],
  ['admins', (client: QueryClient) => run(client, setBoardAdminsOptions(client, 'tenant-a'), { boardId: id(1), userIds: [] })],
] as const) {
  test(`a board ${kind} that finds the board gone refreshes the own tenant's boards`, async (t) => {
    // Given
    const client = new QueryClient()
    t.after(() => client.clear())
    client.setQueryData(boardKeys.status('tenant-a'), status)
    client.setQueryData(boardKeys.status('tenant-b'), status)
    t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'Board not found' }, { status: 404 }))
    // When
    await assert.rejects(mutate(client), ApiError)
    // Then
    assert.equal(client.getQueryState(boardKeys.status('tenant-a'))?.isInvalidated, true)
    assert.equal(client.getQueryState(boardKeys.status('tenant-b'))?.isInvalidated, false)
  })
}

test('the company boards switch is read and written at the company boards route', async (t) => {
  // Given
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, options?: RequestInit) =>
    Response.json({ enabled: options?.method === 'PUT' }))
  // When
  const before = await fetchCompanyBoards(id(5))
  const on = await updateCompanyBoards(id(5), true)
  // Then
  assert.deepEqual([before, on], [{ enabled: false }, { enabled: true }])
  assert.deepEqual(fetch.mock.calls.map((call) => [url(call).pathname, init(call)?.method ?? 'GET']), [
    [`/api/admin/companies/${id(5)}/boards`, 'GET'], [`/api/admin/companies/${id(5)}/boards`, 'PUT'],
  ])
  assert.deepEqual(JSON.parse(String(init(fetch.mock.calls[1])?.body)), { enabled: true })
})

test('the company boards read is keyed by company and skipped without one', (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ enabled: false }))
  // When
  t.after(new QueryObserver(client, companyBoardsOptions('')).subscribe(() => undefined))
  // Then
  assert.equal(fetch.mock.callCount(), 0)
  assert.notDeepEqual(companyBoardsOptions(id(1)).queryKey, companyBoardsOptions(id(2)).queryKey)
})
