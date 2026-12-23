import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { MutationObserver, QueryClient, type QueryKey } from '@tanstack/react-query'

import {
  createCommentOptions, createTicketOptions, deleteTicketOptions, moveTicketOptions, patchCommentOptions, updateTicketOptions,
} from '../src/hooks/board-ticket-options.ts'
import { versionStore } from '../src/lib/board-versions.ts'
import { boardFailure } from '../src/lib/boards-api.ts'
import { boardKeys } from '../src/lib/boards-query.ts'
import { boardId, column, deferred, done, doing, fullTicket, guid, idsOf, otherBoard, serve, tenant, ticketId, todo, until, userId } from './board-ticket-fixture.ts'

function world(t: TestContext) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  t.after(() => client.clear())
  const keys = {
    todo: boardKeys.tickets(tenant, boardId, todo), doing: boardKeys.tickets(tenant, boardId, doing),
    done: boardKeys.tickets(tenant, boardId, done), other: boardKeys.tickets(tenant, otherBoard, todo),
  }
  client.setQueryData(keys.todo, column(todo, [1, 2, 3]))
  client.setQueryData(keys.doing, column(doing, [4, 5]))
  client.setQueryData(keys.done, column(done, [6]))
  client.setQueryData(keys.other, column(todo, [1]))
  const ids = (key: QueryKey) => idsOf(client.getQueryData(key))
  const invalidated = () => Object.entries(keys).filter(([, key]) => client.getQueryState(key)?.isInvalidated).map(([name]) => name).sort()
  return { client, keys, versions: versionStore(client, tenant, boardId), ids, invalidated }
}

const ticketIds = (...numbers: number[]) => numbers.map(ticketId)
const moveOne = { ticketId: ticketId(1), fromColumnId: todo, toColumnId: doing, afterId: ticketId(4), expectedVersion: 1 }

test('a move shows the card in its new place before the server answers, then settles on the server\'s copy and refreshes only the two columns', async (t) => {
  const { client, keys, versions, ids, invalidated } = world(t)
  const gate = deferred<Response>()
  const seen = serve(t, () => gate.promise)

  const settled = new MutationObserver(client, moveTicketOptions(client, tenant, boardId, versions)).mutate(moveOne)
  await until(client, () => ids(keys.doing).includes(ticketId(1)))

  assert.deepEqual(ids(keys.todo), ticketIds(2, 3))
  assert.deepEqual(ids(keys.doing), ticketIds(4, 1, 5))
  assert.deepEqual(invalidated(), [])

  gate.resolve(Response.json({ ticket: fullTicket(1, doing, 2), board_version: 9 }))
  await settled

  assert.deepEqual(seen.map((request) => [request.method, request.url.pathname, request.body]), [
    ['POST', `/api/boards/${boardId}/tickets/${ticketId(1)}/move`, { to_column_id: doing, after_id: ticketId(4), expected_version: 1 }],
  ])
  assert.equal(client.getQueryData<ReturnType<typeof column>>(keys.doing)?.pages[0]?.items.find((item) => item.id === ticketId(1))?.version, 2)
  assert.equal(versions.read().newestOwn, 9)
  assert.deepEqual(invalidated(), ['doing', 'todo'])
})

test('a move inside one column puts the card behind its new neighbour and names the same column twice only once', async (t) => {
  const { client, keys, versions, ids, invalidated } = world(t)
  serve(t, () => Response.json({ ticket: fullTicket(3, todo, 2), board_version: 9 }))

  await new MutationObserver(client, moveTicketOptions(client, tenant, boardId, versions))
    .mutate({ ticketId: ticketId(3), fromColumnId: todo, toColumnId: todo, afterId: null, expectedVersion: 1 })

  assert.deepEqual(ids(keys.todo), ticketIds(3, 1, 2))
  assert.deepEqual(invalidated(), ['todo'])
})

test('a refused move puts both columns back exactly as they were', async (t) => {
  const { client, keys, versions, ids, invalidated } = world(t)
  const before = { todo: client.getQueryData(keys.todo), doing: client.getQueryData(keys.doing) }
  serve(t, () => Response.json({ detail: 'down' }, { status: 500 }))

  await assert.rejects(new MutationObserver(client, moveTicketOptions(client, tenant, boardId, versions)).mutate(moveOne))

  assert.deepEqual(client.getQueryData(keys.todo), before.todo)
  assert.deepEqual(client.getQueryData(keys.doing), before.doing)
  assert.deepEqual(ids(keys.doing), ticketIds(4, 5))
  assert.deepEqual(invalidated(), ['doing', 'todo'])
})

test('a version conflict puts the card back, adopts the server\'s copy of it and remembers the version the server is at', async (t) => {
  const { client, keys, versions, ids, invalidated } = world(t)
  const server = fullTicket(1, todo, 3, 'Renamed by Bao')
  serve(t, () => Response.json({ detail: { code: 'ticket_version_conflict', message: 'stale', ticket: server, board_version: 12 } }, { status: 409 }))

  const failure = await new MutationObserver(client, moveTicketOptions(client, tenant, boardId, versions)).mutate(moveOne).catch((error: unknown) => error)

  assert.equal(boardFailure(failure).code, 'ticket_version_conflict')
  assert.deepEqual(ids(keys.todo), ticketIds(1, 2, 3))
  assert.deepEqual(ids(keys.doing), ticketIds(4, 5))
  const adopted = client.getQueryData<ReturnType<typeof column>>(keys.todo)?.pages[0]?.items[0]
  assert.deepEqual([adopted?.title, adopted?.version], ['Renamed by Bao', 3])
  assert.deepEqual(client.getQueryData(boardKeys.ticket(tenant, boardId, ticketId(1))), server)
  assert.equal(versions.read().newestOwn, 12)
  assert.deepEqual(invalidated(), ['doing', 'todo'])
})

test('a conflict that shows the ticket in a third column removes the stale copy and refreshes that column too', async (t) => {
  const { client, keys, versions, ids, invalidated } = world(t)
  serve(t, () => Response.json({ detail: { code: 'ticket_version_conflict', message: 'stale', ticket: fullTicket(1, done, 3), board_version: 12 } }, { status: 409 }))

  await new MutationObserver(client, moveTicketOptions(client, tenant, boardId, versions)).mutate(moveOne).catch(() => undefined)

  assert.deepEqual(ids(keys.todo), ticketIds(2, 3))
  assert.deepEqual(invalidated(), ['done', 'doing', 'todo'].sort())
})

// Starts one read per key and records which of them a change cancels.
function running(client: QueryClient, keys: Readonly<Record<string, QueryKey>>) {
  const aborted = new Set<string>()
  const reads = Object.entries(keys).map(([name, queryKey]) => client.fetchQuery({
    queryKey, staleTime: 0,
    queryFn: ({ signal }) => new Promise<null>((resolve) => { signal.addEventListener('abort', () => { aborted.add(name); resolve(null) }) }),
  }).catch(() => undefined))
  return { aborted: () => [...aborted].sort(), settle: async () => { await client.cancelQueries(); await Promise.all(reads) } }
}

test('starting a move cancels the board poll, the reads of its two columns and the read of the moved ticket, and leaves every other read running', async (t) => {
  const { client, keys, versions } = world(t)
  const reads = running(client, {
    version: boardKeys.version(tenant, boardId), todo: keys.todo, doing: keys.doing, done: keys.done,
    ticket: boardKeys.ticket(tenant, boardId, ticketId(1)), otherTicket: boardKeys.ticket(tenant, boardId, ticketId(2)),
  })
  serve(t, () => Response.json({ ticket: fullTicket(1, doing, 2), board_version: 9 }))

  await new MutationObserver(client, moveTicketOptions(client, tenant, boardId, versions)).mutate(moveOne)

  assert.deepEqual(reads.aborted(), ['doing', 'ticket', 'todo', 'version'])
  await reads.settle()
})

test('starting a save cancels the read of the saved ticket, so an older copy cannot land on top of the answer', async (t) => {
  const { client, keys, versions } = world(t)
  const reads = running(client, {
    version: boardKeys.version(tenant, boardId), todo: keys.todo, doing: keys.doing,
    ticket: boardKeys.ticket(tenant, boardId, ticketId(1)), otherTicket: boardKeys.ticket(tenant, boardId, ticketId(2)),
  })
  serve(t, () => Response.json({ ...fullTicket(1, todo, 2, 'Renamed'), board_version: 11 }))

  await new MutationObserver(client, updateTicketOptions(client, tenant, boardId, versions))
    .mutate({ ticketId: ticketId(1), columnId: todo, patch: { expectedVersion: 1, title: 'Renamed' } })

  assert.deepEqual(reads.aborted(), ['ticket', 'todo', 'version'])
  await reads.settle()
})

test('a new ticket appears at the bottom of its column at once, goes to the server under its own id, and is dropped again when refused', async (t) => {
  const { client, keys, versions, ids, invalidated } = world(t)
  const gate = deferred<Response>()
  const seen = serve(t, () => gate.promise)
  const fresh = { id: ticketId(7), columnId: doing, title: 'New one', authorName: 'Ada' }

  const settled = new MutationObserver(client, createTicketOptions(client, tenant, boardId, versions)).mutate(fresh)
  await until(client, () => ids(keys.doing).includes(ticketId(7)))
  assert.deepEqual(ids(keys.doing), ticketIds(4, 5, 7))
  const optimistic = client.getQueryData<ReturnType<typeof column>>(keys.doing)?.pages[0]?.items.find((item) => item.id === ticketId(7))
  assert.deepEqual([optimistic?.number, optimistic?.type, optimistic?.priority], [0, 'task', 'medium'])

  gate.resolve(Response.json({ ...fullTicket(7, doing, 1, 'New one'), board_version: 10 }, { status: 201 }))
  await settled
  assert.deepEqual(seen.map((request) => request.body), [{ id: ticketId(7), column_id: doing, title: 'New one' }])
  assert.equal(versions.read().newestOwn, 10)
  assert.deepEqual(invalidated(), ['doing'])

  serve(t, () => Response.json({ detail: { code: 'ticket_limit_reached', message: 'full', limit: 5000 } }, { status: 409 }))
  await assert.rejects(new MutationObserver(client, createTicketOptions(client, tenant, boardId, versions)).mutate({ ...fresh, id: ticketId(8) }))
  assert.deepEqual(ids(keys.doing), ticketIds(4, 5, 7))
})

test('a new ticket shows the person it is given to on its card before the server answers', async (t) => {
  const { client, keys, versions, ids } = world(t)
  const gate = deferred<Response>()
  serve(t, () => gate.promise)
  const assignee = { id: userId, display_name: 'Bao', avatar_url: null }

  const settled = new MutationObserver(client, createTicketOptions(client, tenant, boardId, versions))
    .mutate({ id: ticketId(7), columnId: doing, title: 'New one', authorName: 'Ada', assignee })
  await until(client, () => ids(keys.doing).includes(ticketId(7)))

  const shown = client.getQueryData<ReturnType<typeof column>>(keys.doing)?.pages[0]?.items.find((item) => item.id === ticketId(7))
  assert.deepEqual(shown?.assignee, assignee)

  gate.resolve(Response.json({ ...fullTicket(7, doing, 1, 'New one'), board_version: 10 }, { status: 201 }))
  await settled
})

test('a new ticket goes out with the type and priority chosen for it, and its card shows them before the server answers', async (t) => {
  const { client, keys, versions, ids } = world(t)
  const gate = deferred<Response>()
  const seen = serve(t, () => gate.promise)

  const settled = new MutationObserver(client, createTicketOptions(client, tenant, boardId, versions))
    .mutate({ id: ticketId(7), columnId: doing, title: 'Crash', authorName: 'Ada', type: 'bug', priority: 'high' })
  await until(client, () => ids(keys.doing).includes(ticketId(7)))

  const shown = client.getQueryData<ReturnType<typeof column>>(keys.doing)?.pages[0]?.items.find((item) => item.id === ticketId(7))
  assert.deepEqual([shown?.number, shown?.type, shown?.priority], [0, 'bug', 'high'])

  gate.resolve(Response.json({ ...fullTicket(7, doing, 1, 'Crash'), board_version: 10 }, { status: 201 }))
  await settled
  assert.deepEqual(seen.map((request) => request.body), [{ id: ticketId(7), column_id: doing, title: 'Crash', type: 'bug', priority: 'high' }])
})

test('a new ticket sends its description, the people it names and its assignee id to the server', async (t) => {
  const { client, versions } = world(t)
  const seen = serve(t, () => Response.json({ ...fullTicket(7, doing, 1, 'New one'), board_version: 10 }, { status: 201 }))

  await new MutationObserver(client, createTicketOptions(client, tenant, boardId, versions)).mutate({
    id: ticketId(7), columnId: doing, title: 'New one', authorName: 'Ada', description: 'Ask @Bao',
    mentions: [{ kind: 'user', id: userId }], assignee: { id: userId, display_name: 'Bao', avatar_url: null },
  })

  assert.deepEqual(seen.map((request) => request.body), [{
    id: ticketId(7), column_id: doing, title: 'New one', description: 'Ask @Bao', assignee_id: userId, mentions: [{ kind: 'user', id: userId }],
  }])
})

test('saving a ticket sends the version it was opened at and updates its card and its detail', async (t) => {
  const { client, keys, versions } = world(t)
  const seen = serve(t, () => Response.json({ ...fullTicket(1, todo, 2, 'Renamed'), board_version: 11 }))

  await new MutationObserver(client, updateTicketOptions(client, tenant, boardId, versions))
    .mutate({ ticketId: ticketId(1), columnId: todo, patch: { expectedVersion: 1, title: 'Renamed' } })

  assert.deepEqual(seen.map((request) => request.body), [{ expected_version: 1, title: 'Renamed' }])
  const shown = client.getQueryData<ReturnType<typeof column>>(keys.todo)?.pages[0]?.items[0]
  assert.deepEqual([shown?.title, shown?.version], ['Renamed', 2])
  assert.equal(client.getQueryData<{ title: string; board_version?: number }>(boardKeys.ticket(tenant, boardId, ticketId(1)))?.title, 'Renamed')
  assert.equal(client.getQueryData<{ board_version?: number }>(boardKeys.ticket(tenant, boardId, ticketId(1)))?.board_version, undefined)
  assert.equal(versions.read().newestOwn, 11)
})

test('a save that lost to someone else adopts their version of the ticket', async (t) => {
  const { client, keys, versions } = world(t)
  const server = fullTicket(1, todo, 4, 'Theirs')
  serve(t, () => Response.json({ detail: { code: 'ticket_version_conflict', message: 'stale', ticket: server, board_version: 13 } }, { status: 409 }))

  await new MutationObserver(client, updateTicketOptions(client, tenant, boardId, versions))
    .mutate({ ticketId: ticketId(1), columnId: todo, patch: { expectedVersion: 1, title: 'Mine' } }).catch(() => undefined)

  assert.deepEqual(client.getQueryData(boardKeys.ticket(tenant, boardId, ticketId(1))), server)
  assert.equal(client.getQueryData<ReturnType<typeof column>>(keys.todo)?.pages[0]?.items[0]?.title, 'Theirs')
  assert.equal(versions.read().newestOwn, 13)
})

test('deleting a ticket takes its card and detail out at once, brings the card back when refused, and refreshes its column when done', async (t) => {
  const { client, keys, ids, invalidated } = world(t)
  client.setQueryData(boardKeys.ticket(tenant, boardId, ticketId(1)), fullTicket(1, todo))
  serve(t, () => Response.json({ detail: 'down' }, { status: 500 }))
  await assert.rejects(new MutationObserver(client, deleteTicketOptions(client, tenant, boardId)).mutate({ ticketId: ticketId(1), columnId: todo }))
  assert.deepEqual(ids(keys.todo), ticketIds(1, 2, 3))

  const seen = serve(t, () => new Response(null, { status: 204 }))
  await new MutationObserver(client, deleteTicketOptions(client, tenant, boardId)).mutate({ ticketId: ticketId(1), columnId: todo })

  assert.deepEqual(seen.map((request) => [request.method, request.url.pathname]), [['DELETE', `/api/boards/${boardId}/tickets/${ticketId(1)}`]])
  assert.deepEqual(ids(keys.todo), ticketIds(2, 3))
  assert.equal(client.getQueryData(boardKeys.ticket(tenant, boardId, ticketId(1))), undefined)
  assert.deepEqual(invalidated(), ['todo'])
})

test('posting or editing a comment refreshes that ticket\'s comments and remembers the version it produced', async (t) => {
  const { client, versions } = world(t)
  const commentsKey = boardKeys.comments(tenant, boardId, ticketId(1))
  const otherComments = boardKeys.comments(tenant, boardId, ticketId(2))
  client.setQueryData(commentsKey, { pages: [], pageParams: [] })
  client.setQueryData(otherComments, { pages: [], pageParams: [] })
  const comment = {
    id: guid(0x2000), ticket_id: ticketId(1), author_kind: 'user', author_user_id: null, author_agent_id: null, author_name: 'Ada',
    body: 'hi', mentions: [], edited: false, created_at: '2030-01-01T00:00:00Z', updated_at: '2030-01-01T00:00:00Z', board_version: 14,
  }
  serve(t, () => Response.json(comment))

  await new MutationObserver(client, createCommentOptions(client, tenant, boardId, versions))
    .mutate({ ticketId: ticketId(1), id: comment.id, body: 'hi', mentions: [] })
  assert.equal(client.getQueryState(commentsKey)?.isInvalidated, true)
  assert.equal(client.getQueryState(otherComments)?.isInvalidated, false)
  assert.equal(versions.read().newestOwn, 14)

  serve(t, () => Response.json({ ...comment, board_version: 15 }))
  await new MutationObserver(client, patchCommentOptions(client, tenant, boardId, versions))
    .mutate({ ticketId: ticketId(1), commentId: comment.id, body: 'edited', mentions: [] })
  assert.equal(versions.read().newestOwn, 15)
})