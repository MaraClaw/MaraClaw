import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { z } from 'zod'

import {
  addBoardMember, boardFailure, BOARD_PAGE_SIZE, createBoardColumn, deleteBoardColumn, fetchBoard, fetchBoardCandidatesPage,
  fetchBoardColumns, fetchBoardMembersPage, fetchBoardsStatus, moveBoardColumn, removeBoardMember, renameBoardColumn,
} from '../src/lib/boards-api.ts'
import { boardFailureMessage, type BoardAction } from '../src/lib/boards-messages.ts'
import { ApiError, RequestTimeoutError } from '../src/lib/http.ts'
import { createTranslator, loadVietnamese } from '../src/lib/i18n/translation.ts'

const boardId = 'b0a7c4e2-55d1-4a43-9a3b-0c1f2d3e4f50'
const columnId = '3f2c9d51-7b0e-4e0b-8f61-2a6b1c9d7e11'
const userId = '8d6f2a14-0c3b-4b9e-9f27-5e1a7c3d9b62'
const board = { id: boardId, name: 'Roadmap', key: 'ROAD', version: 3, created_at: '2030-01-01T00:00:00Z', role: 'board_admin' }
const member = { user_id: userId, email: 'ada@example.test', display_name: 'Ada', avatar_url: null, role: 'member', is_active: true }
const candidate = { user_id: userId, email: 'ada@example.test', display_name: 'Ada', avatar_url: null, board_role: null }
const cursor = 'opaque/+?='

type Seen = { readonly method: string; readonly url: URL; readonly body: unknown }

function serve(t: TestContext, answer: (seen: Seen) => Response): Seen[] {
  const seen: Seen[] = []
  t.mock.method(globalThis, 'fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const request: Seen = {
      method: init?.method ?? 'GET', url: new URL(String(input), 'http://fixture.test'),
      body: init?.body === undefined ? undefined : JSON.parse(String(init.body)),
    }
    seen.push(request)
    return answer(request)
  })
  return seen
}

test('the boards list and a single board parse their generated envelopes from the board paths', async (t) => {
  const seen = serve(t, ({ url }) => Response.json(url.pathname === '/api/boards'
    ? { enabled: true, limit: 2, used: 1, items: [board] } : board))

  const status = await fetchBoardsStatus()
  const one = await fetchBoard(boardId)

  assert.deepEqual(status.items.map((item) => item.role), ['board_admin'])
  assert.equal(one.name, 'Roadmap')
  assert.deepEqual(seen.map((request) => [request.method, request.url.pathname]), [['GET', '/api/boards'], ['GET', `/api/boards/${boardId}`]])
})

test('a malformed board envelope is rejected at the boundary', async (t) => {
  serve(t, () => Response.json({ enabled: 'yes', items: [] }))
  await assert.rejects(fetchBoardsStatus(), z.ZodError)
})

test('member pages carry the page size and an encoded opaque cursor only after the first page', async (t) => {
  const seen = serve(t, () => Response.json({ items: [member], next_cursor: null }))

  await fetchBoardMembersPage(boardId, { cursor: null })
  await fetchBoardMembersPage(boardId, { cursor })

  assert.deepEqual(seen.map((request) => request.url.pathname), [`/api/boards/${boardId}/members`, `/api/boards/${boardId}/members`])
  assert.equal(seen[0]?.url.search, `?limit=${BOARD_PAGE_SIZE}`)
  assert.equal(seen[1]?.url.searchParams.get('cursor'), cursor)
  assert.match(seen[1]?.url.search ?? '', /cursor=opaque%2F%2B%3F%3D/)
})

test('candidate pages never include current members and send a trimmed search only when there is one', async (t) => {
  const seen = serve(t, () => Response.json({ items: [candidate], next_cursor: cursor }))

  await fetchBoardCandidatesPage(boardId, { search: '', cursor: null })
  await fetchBoardCandidatesPage(boardId, { search: '   ', cursor: null })
  await fetchBoardCandidatesPage(boardId, { search: '  Ada ', cursor })

  for (const request of seen) {
    assert.equal(request.url.pathname, `/api/boards/${boardId}/member-candidates`)
    assert.equal(request.url.searchParams.get('include_members'), 'false')
    assert.equal(request.url.searchParams.get('limit'), String(BOARD_PAGE_SIZE))
  }
  assert.deepEqual(seen.map((request) => request.url.searchParams.get('q')), [null, null, 'Ada'])
  assert.deepEqual(seen.map((request) => request.url.searchParams.get('cursor')), [null, null, cursor])
})

test('adding a person posts the user id, and both a new (201) and an existing (200) answer parse', async (t) => {
  let status = 201
  const seen = serve(t, () => Response.json(member, { status }))

  const created = await addBoardMember(boardId, userId)
  status = 200
  const existing = await addBoardMember(boardId, userId)

  assert.deepEqual(seen.map((request) => [request.method, request.url.pathname, request.body]), [
    ['POST', `/api/boards/${boardId}/members`, { user_id: userId }],
    ['POST', `/api/boards/${boardId}/members`, { user_id: userId }],
  ])
  assert.equal(created.user_id, existing.user_id)
})

test('removing a person deletes that member row and accepts the empty 204 answer', async (t) => {
  const seen = serve(t, () => new Response(null, { status: 204 }))

  assert.equal(await removeBoardMember(boardId, userId), undefined)

  assert.deepEqual(seen.map((request) => [request.method, request.url.pathname]), [['DELETE', `/api/boards/${boardId}/members/${userId}`]])
})

test('column reads and writes follow the column routes with exactly the fields the engine accepts', async (t) => {
  const seen = serve(t, ({ method, url }) => {
    if (method === 'DELETE') return new Response(null, { status: 204 })
    if (method === 'GET' && url.pathname.endsWith('/columns')) return Response.json({ items: [{ id: columnId, name: 'To do' }] })
    return Response.json({ id: columnId, name: 'To do' }, { status: method === 'POST' ? 201 : 200 })
  })

  assert.deepEqual((await fetchBoardColumns(boardId)).items, [{ id: columnId, name: 'To do' }])
  await createBoardColumn(boardId, 'To do')
  await renameBoardColumn(boardId, columnId, 'Doing')
  await moveBoardColumn(boardId, columnId, null)
  await moveBoardColumn(boardId, columnId, userId)
  await deleteBoardColumn(boardId, columnId)
  await deleteBoardColumn(boardId, columnId, 'other column')

  const columns = `/api/boards/${boardId}/columns`
  assert.deepEqual(seen.map((request) => [request.method, request.url.pathname + request.url.search, request.body]), [
    ['GET', columns, undefined],
    ['POST', columns, { name: 'To do' }],
    ['PATCH', `${columns}/${columnId}`, { name: 'Doing' }],
    ['PATCH', `${columns}/${columnId}`, { after_id: null }],
    ['PATCH', `${columns}/${columnId}`, { after_id: userId }],
    ['DELETE', `${columns}/${columnId}`, undefined],
    ['DELETE', `${columns}/${columnId}?move_to=other+column`, undefined],
  ])
})

const refusals: readonly (readonly [string, number, unknown, unknown])[] = [
  ['boards turned off', 403, { code: 'boards_disabled', message: 'x' }, { code: 'boards_disabled' }],
  ['platform admin', 403, { code: 'platform_admin_no_content' }, { code: 'platform_admin_no_content' }],
  ['ineligible person', 422, { code: 'invalid_board_user', user_id: userId }, { code: 'invalid_board_user', user_id: userId }],
  ['member limit', 409, { code: 'board_member_limit_reached', limit: 200 }, { code: 'board_member_limit_reached', limit: 200 }],
  ['admin row', 403, { code: 'board_admin_protected' }, { code: 'board_admin_protected' }],
  ['column limit', 409, { code: 'column_limit_reached', limit: 20 }, { code: 'column_limit_reached', limit: 20 }],
  ['name taken', 409, { code: 'column_name_taken' }, { code: 'column_name_taken' }],
  ['not empty', 409, { code: 'column_not_empty' }, { code: 'column_not_empty' }],
  ['move target', 422, { code: 'invalid_move_target' }, { code: 'invalid_move_target' }],
  ['after column', 422, { code: 'invalid_after_column' }, { code: 'invalid_after_column' }],
  ['plain 404', 404, 'Board not found', { code: 'not_found' }],
  ['coded 404', 404, { code: 'board_gone' }, { code: 'not_found' }],
  ['unknown code', 409, { code: 'something_new' }, { code: 'unknown' }],
  ['limit that is not a count', 409, { code: 'column_limit_reached', limit: 'many' }, { code: 'unknown' }],
  ['code at any status', 500, { code: 'boards_disabled' }, { code: 'boards_disabled' }],
  ['text detail', 403, 'Board administrator required', { code: 'unknown' }],
  ['no detail', 502, null, { code: 'unknown' }],
]

for (const [name, status, detail, expected] of refusals) {
  test(`boardFailure reads the typed refusal by code: ${name}`, () => {
    assert.deepEqual(boardFailure(new ApiError(status, detail)), expected)
  })
}

test('boardFailure treats anything that is not an engine answer as unknown', () => {
  assert.deepEqual(boardFailure(new Error('boom')), { code: 'unknown' })
  assert.deepEqual(boardFailure(new RequestTimeoutError(1, undefined)), { code: 'unknown' })
  assert.deepEqual(boardFailure('boards_disabled'), { code: 'unknown' })
})

const actions: readonly BoardAction[] = ['load', 'add-member', 'remove-member', 'create-column', 'rename-column', 'move-column', 'delete-column']

test('every refusal reads as a sentence that says what to do, with the engine limits filled in', () => {
  const english = createTranslator('en')
  const message = (status: number, detail: unknown, action: BoardAction) => boardFailureMessage(new ApiError(status, detail), action, english)

  assert.equal(message(409, { code: 'column_limit_reached', limit: 20 }, 'create-column'), 'A board can have at most 20 columns.')
  assert.equal(message(409, { code: 'board_member_limit_reached', limit: 200 }, 'add-member'), 'This board already has 200 people, the most it can hold.')
  assert.equal(message(409, { code: 'column_name_taken' }, 'rename-column'), 'A column with this name already exists. Choose another name.')
  assert.equal(message(403, { code: 'board_admin_protected' }, 'remove-member'), 'Only an organization admin can remove a board admin.')
  assert.equal(message(403, { code: 'boards_disabled' }, 'load'), 'Boards are turned off for your organization.')
  assert.equal(message(404, 'Board member not found', 'remove-member'), 'This person is no longer on the board.')
  assert.equal(message(404, 'Board not found', 'load'), 'This board was not found, or you do not have access to it.')
  assert.equal(message(403, 'Board administrator required', 'create-column'), 'You do not have permission to do this on this board.')
})

test('an unrecognised failure falls back to its own action copy, or the timeout notice', () => {
  const english = createTranslator('en')
  const fallbacks = actions.map((action) => boardFailureMessage(new ApiError(500, 'boom'), action, english))
  assert.equal(new Set(fallbacks).size, actions.length)
  for (const text of fallbacks) assert.match(text, /^Could not .+\. Try again\.$/)
  assert.equal(boardFailureMessage(new RequestTimeoutError(1, undefined), 'load', english), 'The server took too long to respond. Check your connection and try again.')
})

test('every refusal message has its own Vietnamese text', async () => {
  await loadVietnamese()
  const english = createTranslator('en')
  const vietnamese = createTranslator('vi')
  const errors = [
    ...actions.map((action) => [new ApiError(500, 'boom'), action] as const),
    [new ApiError(404, 'x'), 'load'] as const, [new ApiError(404, 'x'), 'remove-member'] as const,
    [new ApiError(403, { code: 'boards_disabled' }), 'load'] as const,
    [new ApiError(403, { code: 'platform_admin_no_content' }), 'load'] as const,
    [new ApiError(422, { code: 'invalid_board_user', user_id: userId }), 'add-member'] as const,
    [new ApiError(409, { code: 'board_member_limit_reached', limit: 200 }), 'add-member'] as const,
    [new ApiError(403, { code: 'board_admin_protected' }), 'remove-member'] as const,
    [new ApiError(409, { code: 'column_limit_reached', limit: 20 }), 'create-column'] as const,
    [new ApiError(409, { code: 'column_name_taken' }), 'create-column'] as const,
    [new ApiError(409, { code: 'column_not_empty' }), 'delete-column'] as const,
    [new ApiError(422, { code: 'invalid_move_target' }), 'delete-column'] as const,
    [new ApiError(422, { code: 'invalid_after_column' }), 'move-column'] as const,
    [new ApiError(403, 'Board administrator required'), 'create-column'] as const,
  ]
  for (const [error, action] of errors) {
    assert.notEqual(boardFailureMessage(error, action, vietnamese), boardFailureMessage(error, action, english), `${action}: ${JSON.stringify(error.detail)}`)
  }
})
