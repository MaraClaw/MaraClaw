import assert from 'node:assert/strict'
import { test } from 'node:test'
import { QueryClient } from '@tanstack/react-query'

import { noteOwnWrite, notePageRead, versionStore } from '../src/lib/board-versions.ts'
import { boardKeys } from '../src/lib/boards-query.ts'
import {
  boardTicketsOptions, boardVersionOptions, mentionCandidatesOptions, StaleBoardReadError, ticketCommentsOptions,
} from '../src/lib/board-tickets-query.ts'
import { ApiError } from '../src/lib/http.ts'
import { boardId, column, done, otherBoard, serve, tenant, ticketId, todo } from './board-ticket-fixture.ts'

const signal = new AbortController().signal
const page = (version: number) => ({ items: [], next_cursor: 'next', board_version: version })

test('every ticket key is filed under the tenant and the board, so one board\'s refresh never touches another\'s', () => {
  const keys = [
    boardKeys.tickets(tenant, boardId, todo), boardKeys.version(tenant, boardId), boardKeys.ticket(tenant, boardId, ticketId(1)),
    boardKeys.comments(tenant, boardId, ticketId(1)), boardKeys.mentions(tenant, boardId, 'all', 'ad'),
  ]
  for (const key of keys) assert.deepEqual(key.slice(0, boardKeys.tenant(tenant).length), boardKeys.tenant(tenant))
  assert.deepEqual(boardKeys.tickets(tenant, boardId, todo).slice(0, 4), boardKeys.boardTickets(tenant, boardId))
  assert.notDeepEqual(boardKeys.tickets(tenant, boardId, todo), boardKeys.tickets(tenant, boardId, done))
  assert.notDeepEqual(boardKeys.boardTickets(tenant, boardId), boardKeys.boardTickets(tenant, otherBoard))
  assert.notDeepEqual(boardKeys.tickets(null, boardId, todo), boardKeys.tickets(tenant, boardId, todo))
  assert.notDeepEqual(boardKeys.mentions(tenant, boardId, 'all', 'ad'), boardKeys.mentions(tenant, boardId, 'user', 'ad'))
})

test('a mention search reads only once it is wanted, and files its answer under the kind and the text', () => {
  const options = mentionCandidatesOptions(tenant, boardId, 'user', 'ad', false)
  assert.equal(options.enabled, false)
  assert.deepEqual(options.queryKey, boardKeys.mentions(tenant, boardId, 'user', 'ad'))
  assert.equal(mentionCandidatesOptions(tenant, boardId, 'all', 'ad', true).enabled, true)
})

test('a column reads page after page by cursor, and its first read sets the version the board is known at', async (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const versions = versionStore(client, tenant, boardId)
  const seen = serve(t, () => Response.json(page(6)))
  const options = boardTicketsOptions(tenant, boardId, todo, versions)

  assert.equal(options.enabled, true)
  assert.equal(options.initialPageParam, null)
  assert.equal(options.getNextPageParam({ ...page(6), next_cursor: 'abc' }), 'abc')
  assert.equal(options.getNextPageParam({ ...page(6), next_cursor: null }), undefined)
  await options.queryFn({ pageParam: null, signal })
  await options.queryFn({ pageParam: 'abc', signal })

  assert.deepEqual(seen.map((request) => request.url.searchParams.get('cursor')), [null, 'abc'])
  assert.equal(versions.read().seen, 6)
  assert.equal(boardTicketsOptions(null, boardId, todo, versions).enabled, false)
})

test('a page older than what this tab itself wrote is thrown away and tried again, other failures are not', async (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const versions = versionStore(client, tenant, boardId)
  versions.apply((tracker) => noteOwnWrite(notePageRead(tracker, 5), 9))
  serve(t, () => Response.json(page(8)))
  const options = boardTicketsOptions(tenant, boardId, todo, versions)

  await assert.rejects(options.queryFn({ pageParam: null, signal }), StaleBoardReadError)

  assert.equal(options.retry(0, new StaleBoardReadError()), true)
  assert.equal(options.retry(2, new StaleBoardReadError()), true)
  assert.equal(options.retry(3, new StaleBoardReadError()), false)
  assert.equal(options.retry(0, new ApiError(500, 'down')), false)
  serve(t, () => Response.json(page(9)))
  assert.equal((await options.queryFn({ pageParam: null, signal })).board_version, 9)
})

test('comments page oldest first from the ticket and read nothing until asked', () => {
  const options = ticketCommentsOptions(tenant, boardId, ticketId(1), false)
  assert.equal(options.enabled, false)
  assert.equal(options.initialPageParam, null)
  assert.equal(options.getNextPageParam({ items: [], next_cursor: 'c' }), 'c')
  assert.deepEqual(options.queryKey, boardKeys.comments(tenant, boardId, ticketId(1)))
})

function polled(t: Parameters<typeof serve>[0]) {
  const client = new QueryClient()
  t.after(() => client.clear())
  const keys = {
    todo: boardKeys.tickets(tenant, boardId, todo), done: boardKeys.tickets(tenant, boardId, done),
    other: boardKeys.tickets(tenant, otherBoard, todo), comments: boardKeys.comments(tenant, boardId, ticketId(1)),
    columns: boardKeys.columns(tenant, boardId), otherColumns: boardKeys.columns(tenant, otherBoard),
    ticket: boardKeys.ticket(tenant, boardId, ticketId(1)), otherTicket: boardKeys.ticket(tenant, otherBoard, ticketId(1)),
  }
  for (const key of Object.values(keys)) client.setQueryData(key, column(todo, [1]))
  const versions = versionStore(client, tenant, boardId)
  const options = boardVersionOptions(client, tenant, boardId, versions)
  const invalidated = () => Object.entries(keys).filter(([, key]) => client.getQueryState(key)?.isInvalidated).map(([name]) => name).sort()
  return { client, versions, options, invalidated }
}

test('the first poll and a poll with nothing new change nothing, a newer version refreshes this board\'s columns, their tickets, its open ticket and its comments', async (t) => {
  const { versions, options, invalidated } = polled(t)
  let answer = 5
  serve(t, () => Response.json({ version: answer }))

  assert.equal(await options.queryFn({ signal }), 5)
  assert.equal(await options.queryFn({ signal }), 5)
  assert.deepEqual(invalidated(), [])

  answer = 7
  assert.equal(await options.queryFn({ signal }), 7)
  assert.deepEqual(invalidated(), ['columns', 'comments', 'done', 'ticket', 'todo'])
  assert.equal(versions.read().seen, 7)
})

test('a poll answer older than this tab\'s own write refreshes nothing', async (t) => {
  const { versions, options, invalidated } = polled(t)
  versions.apply((tracker) => noteOwnWrite(notePageRead(tracker, 5), 9))
  serve(t, () => Response.json({ version: 8 }))

  await options.queryFn({ signal })

  assert.deepEqual(invalidated(), [])
  assert.equal(versions.read().seen, 5)
})

test('the poll reads with the board\'s cadence and stops by itself when the board is turned off', async (t) => {
  const { options } = polled(t)
  assert.equal(options.enabled, true)
  assert.equal(options.retry, false)
  assert.equal(options.refetchIntervalInBackground, true)
  assert.equal(typeof options.refetchInterval, 'function')
  serve(t, () => Response.json({ detail: { code: 'boards_disabled', message: 'off' } }, { status: 403 }))
  await assert.rejects(options.queryFn({ signal }), ApiError)
})