import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  COMMENT_PAGE_SIZE, createBoardComment, createBoardTicket, deleteBoardComment, deleteBoardTicket, fetchBoardTicket, fetchBoardVersion,
  fetchColumnTicketsPage, fetchMentionCandidates, fetchTicketCommentsPage, moveBoardTicket, patchBoardComment, patchBoardTicket,
  TICKET_PAGE_SIZE,
} from '../src/lib/board-tickets-api.ts'
import { boardFailure } from '../src/lib/boards-api.ts'
import { ApiError } from '../src/lib/http.ts'
import { boardId, done, fullTicket, guid, serve, ticketId, todo, userId } from './board-ticket-fixture.ts'

const base = `/api/boards/${boardId}`
const comment = {
  id: guid(0x2000), ticket_id: ticketId(1), author_kind: 'user', author_user_id: userId, author_agent_id: null, author_name: 'Ada',
  body: 'hi', mentions: [], edited: false, created_at: '2030-01-01T00:00:00Z', updated_at: '2030-01-01T00:00:00Z',
}

test('the version and a column page are plain reads; only a later page carries the opaque cursor', async (t) => {
  const seen = serve(t, ({ url }) => Response.json(url.pathname.endsWith('/version') ? { version: 7 } : { items: [], next_cursor: null, board_version: 7 }))

  assert.deepEqual(await fetchBoardVersion(boardId), { version: 7 })
  await fetchColumnTicketsPage(boardId, todo, { cursor: null })
  await fetchColumnTicketsPage(boardId, todo, { cursor: 'opaque/+?=' })

  assert.deepEqual(seen.map((request) => [request.method, request.url.pathname]), [
    ['GET', `${base}/version`], ['GET', `${base}/columns/${todo}/tickets`], ['GET', `${base}/columns/${todo}/tickets`],
  ])
  assert.equal(seen[1]?.url.search, `?limit=${TICKET_PAGE_SIZE}`)
  assert.equal(seen[2]?.url.searchParams.get('cursor'), 'opaque/+?=')
})

test('a create names the client id, the column and the title, and leaves the position out so the ticket lands at the bottom', async (t) => {
  const seen = serve(t, () => Response.json({ ...fullTicket(1, todo), board_version: 8 }, { status: 201 }))

  const created = await createBoardTicket(boardId, { id: ticketId(1), columnId: todo, title: 'Write docs' })

  assert.equal(created.board_version, 8)
  assert.deepEqual(seen.map((request) => [request.method, request.url.pathname, request.body]), [
    ['POST', `${base}/tickets`, { id: ticketId(1), column_id: todo, title: 'Write docs' }],
  ])
})

test('a create may also carry a description, the people it names and an assignee, each sent only when given', async (t) => {
  const seen = serve(t, () => Response.json({ ...fullTicket(1, todo), board_version: 8 }, { status: 201 }))

  await createBoardTicket(boardId, {
    id: ticketId(1), columnId: todo, title: 'Write docs', description: 'Ask @Ada', assigneeId: userId, mentions: [{ kind: 'user', id: userId }],
  })

  assert.deepEqual(seen.map((request) => [request.method, request.url.pathname, request.body]), [
    ['POST', `${base}/tickets`, {
      id: ticketId(1), column_id: todo, title: 'Write docs', description: 'Ask @Ada', assignee_id: userId, mentions: [{ kind: 'user', id: userId }],
    }],
  ])
})

test('a patch sends the expected version and only the fields it changes, and null clears the assignee', async (t) => {
  const seen = serve(t, () => Response.json({ ...fullTicket(1, todo, 3), board_version: 9 }))

  await fetchBoardTicket(boardId, ticketId(1))
  await patchBoardTicket(boardId, ticketId(1), { expectedVersion: 2, title: 'New' })
  await patchBoardTicket(boardId, ticketId(1), { expectedVersion: 3, assigneeId: null })
  await patchBoardTicket(boardId, ticketId(1), { expectedVersion: 4, description: 'Hi @Ada', mentions: [{ kind: 'user', id: userId }] })

  assert.deepEqual(seen.map((request) => [request.method, request.body]), [
    ['GET', undefined],
    ['PATCH', { expected_version: 2, title: 'New' }],
    ['PATCH', { expected_version: 3, assignee_id: null }],
    ['PATCH', { expected_version: 4, description: 'Hi @Ada', mentions: [{ kind: 'user', id: userId }] }],
  ])
  assert.ok(seen.slice(1).every((request) => request.url.pathname === `${base}/tickets/${ticketId(1)}`))
})

test('a create and a patch carry the ticket type and priority only when given', async (t) => {
  const seen = serve(t, () => Response.json({ ...fullTicket(1, todo), board_version: 8 }))

  await createBoardTicket(boardId, { id: ticketId(1), columnId: todo, title: 'Crash on save', type: 'bug', priority: 'highest' })
  await patchBoardTicket(boardId, ticketId(1), { expectedVersion: 1, type: 'story' })
  await patchBoardTicket(boardId, ticketId(1), { expectedVersion: 2, priority: 'lowest' })

  assert.deepEqual(seen.map((request) => [request.method, request.body]), [
    ['POST', { id: ticketId(1), column_id: todo, title: 'Crash on save', type: 'bug', priority: 'highest' }],
    ['PATCH', { expected_version: 1, type: 'story' }],
    ['PATCH', { expected_version: 2, priority: 'lowest' }],
  ])
})

test('a move names the target column, the ticket it follows (null for first) and the version it saw', async (t) => {
  const seen = serve(t, () => Response.json({ ticket: fullTicket(1, done, 3), board_version: 10 }))

  await moveBoardTicket(boardId, ticketId(1), { toColumnId: done, afterId: ticketId(2), expectedVersion: 2 })
  await moveBoardTicket(boardId, ticketId(1), { toColumnId: done, afterId: null, expectedVersion: 3 })

  assert.deepEqual(seen.map((request) => [request.method, request.url.pathname, request.body]), [
    ['POST', `${base}/tickets/${ticketId(1)}/move`, { to_column_id: done, after_id: ticketId(2), expected_version: 2 }],
    ['POST', `${base}/tickets/${ticketId(1)}/move`, { to_column_id: done, after_id: null, expected_version: 3 }],
  ])
})

test('deleting a ticket or a comment answers nothing and uses the item paths', async (t) => {
  const seen = serve(t, () => new Response(null, { status: 204 }))

  await deleteBoardTicket(boardId, ticketId(1))
  await deleteBoardComment(boardId, ticketId(1), comment.id)

  assert.deepEqual(seen.map((request) => [request.method, request.url.pathname]), [
    ['DELETE', `${base}/tickets/${ticketId(1)}`], ['DELETE', `${base}/tickets/${ticketId(1)}/comments/${comment.id}`],
  ])
})

test('comments page oldest first with the cursor, and a post or edit carries the body and the people it names', async (t) => {
  const seen = serve(t, ({ method }) => Response.json(method === 'GET' ? { items: [comment], next_cursor: null } : { ...comment, board_version: 11 }))

  await fetchTicketCommentsPage(boardId, ticketId(1), { cursor: null })
  await fetchTicketCommentsPage(boardId, ticketId(1), { cursor: 'next' })
  await createBoardComment(boardId, ticketId(1), { id: comment.id, body: 'hi @Ada', mentions: [{ kind: 'user', id: userId }] })
  await patchBoardComment(boardId, ticketId(1), comment.id, { body: 'edited', mentions: [] })

  assert.equal(seen[0]?.url.search, `?limit=${COMMENT_PAGE_SIZE}`)
  assert.equal(seen[1]?.url.searchParams.get('cursor'), 'next')
  assert.deepEqual(seen.slice(2).map((request) => [request.method, request.url.pathname, request.body]), [
    ['POST', `${base}/tickets/${ticketId(1)}/comments`, { id: comment.id, body: 'hi @Ada', mentions: [{ kind: 'user', id: userId }] }],
    ['PATCH', `${base}/tickets/${ticketId(1)}/comments/${comment.id}`, { body: 'edited', mentions: [] }],
  ])
})

test('mention search asks for people and agents together and leaves a blank search out', async (t) => {
  const seen = serve(t, () => Response.json({ items: [{ kind: 'user', id: userId, label: 'Ada', avatar_url: null }], next_cursor: null }))

  const found = await fetchMentionCandidates(boardId, { search: 'ad', kind: 'all' })
  await fetchMentionCandidates(boardId, { search: '', kind: 'user' })

  assert.deepEqual(found.items.map((item) => item.label), ['Ada'])
  assert.equal(seen[0]?.url.pathname, `${base}/mention-candidates`)
  assert.equal(seen[0]?.url.searchParams.get('q'), 'ad')
  assert.equal(seen[0]?.url.searchParams.get('kind'), 'all')
  assert.equal(seen[1]?.url.searchParams.has('q'), false)
  assert.equal(seen[1]?.url.searchParams.get('kind'), 'user')
})

test('the engine\'s ticket and comment refusals parse into typed failures, and a version conflict carries the server ticket', () => {
  const code = (status: number, detail: unknown) => boardFailure(new ApiError(status, detail)).code
  assert.equal(code(409, { code: 'ticket_limit_reached', message: 'x', limit: 5000 }), 'ticket_limit_reached')
  for (const known of ['ticket_id_taken', 'comment_id_taken', 'position_conflict', 'invalid_assignee', 'invalid_column', 'invalid_after_ticket', 'invalid_mention', 'too_many_mentions']) {
    assert.equal(code(409, { code: known, message: 'x' }), known)
  }
  const conflict = boardFailure(new ApiError(409, { code: 'ticket_version_conflict', message: 'x', ticket: fullTicket(1, todo, 4), board_version: 12 }))
  assert.equal(conflict.code, 'ticket_version_conflict')
  assert.ok(conflict.code === 'ticket_version_conflict' && conflict.ticket.version === 4 && conflict.board_version === 12)
  assert.equal(code(409, { code: 'ticket_version_conflict', message: 'x', board_version: 12 }), 'unknown')
  assert.equal(code(404, 'Ticket not found'), 'not_found')
})