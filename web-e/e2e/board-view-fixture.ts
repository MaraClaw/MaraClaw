import type { Page } from '@playwright/test'

import { columnId, guid, prepareBoards, roadmap, type BoardCall, type BoardReply, type BoardsState } from './boards-fixture'
import { originalUser } from './session-fencing-fixture'

const stamp = '2030-01-01T00:00:00Z'

export type StubMention = { kind: 'user' | 'agent'; id: string; label: string }
export type StubTicket = {
  id: string
  column_id: string
  title: string
  description: string
  assignee: { id: string; display_name: string; avatar_url: null } | null
  author_id: string | null
  author_name: string
  version: number
  mentions: StubMention[]
}
export type StubComment = {
  id: string
  ticket_id: string
  author_user_id: string
  author_name: string
  body: string
  mentions: StubMention[]
  edited: boolean
}

export const ticketGuid = (n: number) => guid('e', n)
export const commentGuid = (n: number) => guid('f', n)

/** People the mention search and the assignee search find: two users and an agent that all match "ali". */
export const alice: StubMention = { kind: 'user', id: guid('a', 11), label: 'Alice Cooper' }
export const alina: StubMention = { kind: 'user', id: guid('a', 12), label: 'Alina Park' }
export const alibi: StubMention = { kind: 'agent', id: guid('9', 1), label: 'Alibi Bot' }
export const bob: StubMention = { kind: 'user', id: guid('a', 13), label: 'Bob Stone' }
const people = [alice, alina, alibi, bob]

export function ticket(n: number, column: string, title = `Ticket ${n}`, extra: Partial<StubTicket> = {}): StubTicket {
  return {
    id: ticketGuid(n), column_id: column, title, description: '', assignee: null, author_id: originalUser.id,
    author_name: originalUser.display_name, version: 1, mentions: [], ...extra,
  }
}

/** `count` tickets in one column, numbered from `first`, titled "Task 0001" and so on. */
export function tickets(count: number, column: string, first = 1): StubTicket[] {
  return Array.from({ length: count }, (_, index) => ticket(first + index, column, `Task ${String(index + 1).padStart(4, '0')}`))
}

export const fullTicket = (item: StubTicket) => ({
  ...cardOf(item), board_id: roadmap.id, author_id: item.author_id, description: item.description, mentions: item.mentions,
})
const cardOf = (item: StubTicket) => ({
  id: item.id, column_id: item.column_id, title: item.title, assignee: item.assignee, author_name: item.author_name,
  version: item.version, created_at: stamp, updated_at: stamp,
})
const commentOut = (item: StubComment) => ({
  id: item.id, ticket_id: item.ticket_id, author_kind: 'user', author_user_id: item.author_user_id, author_agent_id: null,
  author_name: item.author_name, body: item.body, mentions: item.mentions, edited: item.edited, created_at: stamp, updated_at: stamp,
})

const PAGE = 50
const conflict = (item: StubTicket, boardVersion: number): BoardReply => ({
  status: 409,
  json: { detail: { code: 'ticket_version_conflict', message: 'The ticket changed since it was read', ticket: fullTicket(item), board_version: boardVersion } },
})
const gone = (what: string): BoardReply => ({ status: 404, json: { detail: `${what} not found` } })

/**
 * A board with tickets (its own copies of `initial`, so one test never changes another's): the same bookkeeping the engine does (versions, order within a column, a ticket's version
 * moving with every write), kept in plain arrays so a test can read what the page did and change the board behind
 * its back with `bump`.
 */
export function ticketWorld(initial: StubTicket[]) {
  const world = {
    version: 1,
    /** Board order: a column's tickets are the ones of that column, in this order. */
    tickets: initial.map((item) => structuredClone(item)),
    comments: [] as StubComment[],
    idsIn: (column: string) => world.tickets.filter((item) => item.column_id === column).map((item) => item.id),
    /** Someone else changes a ticket: its version and the board's both move on. */
    bump(id: string, change: Partial<StubTicket>) {
      const item = world.tickets.find((entry) => entry.id === id)
      if (item === undefined) throw new Error(`no ticket ${id}`)
      Object.assign(item, change, { version: item.version + 1 })
      world.version += 1
    },
    handle(call: BoardCall): BoardReply | undefined {
      const [, , , , section, first, second, third] = call.path.split('/')
      const write = () => { world.version += 1 }
      const find = (id: string | undefined) => world.tickets.find((item) => item.id === id)
      const body = call.body as Record<string, unknown> | undefined
      const page = <T>(items: readonly T[]) => {
        const size = Number(call.query.get('limit') ?? PAGE)
        const cursor = call.query.get('cursor')
        const start = cursor === null ? 0 : Number(cursor.slice(2))
        return { items: items.slice(start, start + size), next_cursor: start + size < items.length ? `o/${start + size}` : null }
      }
      const key = `${call.method} ${section ?? ''}`

      if (key === 'GET version') return { status: 200, json: { version: world.version } }
      if (key === 'GET columns' && second === 'tickets') {
        return { status: 200, json: { ...page(world.tickets.filter((item) => item.column_id === first).map(cardOf)), board_version: world.version } }
      }
      if (key === 'GET mention-candidates') {
        const text = (call.query.get('q') ?? '').toLowerCase()
        const kind = call.query.get('kind')
        const found = people.filter((item) => item.label.toLowerCase().includes(text) && (kind === 'all' || item.kind === 'user'))
        return { status: 200, json: { items: found.map((item) => ({ ...item, avatar_url: null })), next_cursor: null } }
      }
      if (key === 'POST tickets' && first === undefined) {
        const input = body as { id: string; column_id: string; title: string }
        const existing = find(input.id)
        if (existing !== undefined) return { status: 200, json: { ...fullTicket(existing), board_version: world.version } }
        const created = ticket(0, input.column_id, input.title, { id: input.id })
        world.tickets.push(created)
        write()
        return { status: 201, json: { ...fullTicket(created), board_version: world.version } }
      }
      if (section === 'tickets' && first !== undefined) {
        const item = find(first)
        if (item === undefined) return gone('Ticket')
        const rest = `${call.method} ${second ?? ''}`
        if (rest === 'GET ') return { status: 200, json: fullTicket(item) }
        if (rest === 'PATCH ') {
          const patch = body as { expected_version: number; title?: string; description?: string; assignee_id?: string | null; mentions?: { kind: 'user' | 'agent'; id: string }[] }
          if (patch.expected_version !== item.version) return conflict(item, world.version)
          if (patch.title !== undefined) item.title = patch.title
          if (patch.description !== undefined) item.description = patch.description
          if (patch.assignee_id !== undefined) {
            const chosen = people.find((entry) => entry.id === patch.assignee_id)
            item.assignee = chosen === undefined ? null : { id: chosen.id, display_name: chosen.label, avatar_url: null }
          }
          if (patch.mentions !== undefined) item.mentions = patch.mentions.flatMap((ref) => people.filter((entry) => entry.id === ref.id))
          item.version += 1
          write()
          return { status: 200, json: { ...fullTicket(item), board_version: world.version } }
        }
        if (rest === 'DELETE ') {
          world.tickets = world.tickets.filter((entry) => entry !== item)
          world.comments = world.comments.filter((entry) => entry.ticket_id !== item.id)
          write()
          return { status: 204 }
        }
        if (rest === 'POST move') {
          const move = body as { to_column_id: string; after_id: string | null; expected_version: number }
          if (move.expected_version !== item.version) return conflict(item, world.version)
          world.tickets = world.tickets.filter((entry) => entry !== item)
          item.column_id = move.to_column_id
          const column = world.tickets.filter((entry) => entry.column_id === move.to_column_id)
          const before = move.after_id === null ? column[0] : world.tickets[world.tickets.findIndex((entry) => entry.id === move.after_id) + 1]
          const at = before === undefined || (move.after_id !== null && find(move.after_id)?.column_id !== move.to_column_id) ? world.tickets.length : world.tickets.indexOf(before)
          world.tickets.splice(at, 0, item)
          item.version += 1
          write()
          return { status: 200, json: { ticket: fullTicket(item), board_version: world.version } }
        }
        if (second === 'comments') {
          const own = world.comments.filter((entry) => entry.ticket_id === item.id)
          const mine = third === undefined ? undefined : own.find((entry) => entry.id === third)
          if (call.method === 'GET') return { status: 200, json: page(own.map(commentOut)) }
          if (call.method === 'POST') {
            const input = body as { id: string; body: string; mentions: { kind: 'user' | 'agent'; id: string }[] }
            const created: StubComment = {
              id: input.id, ticket_id: item.id, author_user_id: originalUser.id, author_name: originalUser.display_name, body: input.body,
              mentions: input.mentions.flatMap((ref) => people.filter((entry) => entry.id === ref.id)), edited: false,
            }
            world.comments.push(created)
            write()
            return { status: 201, json: { ...commentOut(created), board_version: world.version } }
          }
          if (mine === undefined) return gone('Comment')
          if (call.method === 'PATCH') {
            const input = body as { body: string; mentions: { kind: 'user' | 'agent'; id: string }[] }
            Object.assign(mine, { body: input.body, edited: true, mentions: input.mentions.flatMap((ref) => people.filter((entry) => entry.id === ref.id)) })
            write()
            return { status: 200, json: { ...commentOut(mine), board_version: world.version } }
          }
          world.comments = world.comments.filter((entry) => entry !== mine)
          write()
          return { status: 204 }
        }
      }
      return undefined
    },
  }
  return world
}

/** The board routes of `boards-fixture.ts` with a ticket world behind them. */
export async function prepareBoardView(page: Page, initial: StubTicket[], state: Partial<BoardsState> = {}) {
  const world = ticketWorld(initial)
  const prepared = await prepareBoards(page, { handle: (call) => world.handle(call), ...state })
  return { ...prepared, world }
}

/**
 * Holds back the answer to the mention search for `search` until `release()`: the browser sends the request and waits, and the board
 * routes behind this one see the call only once it is released. Register it after the board routes.
 */
export async function holdMentionSearch(page: Page, search: string) {
  let release: () => void = () => undefined
  const released = new Promise<void>((resolve) => { release = resolve })
  await page.route(
    (url) => url.pathname.endsWith('/mention-candidates') && url.searchParams.get('q') === search,
    async (route) => {
      await released
      await route.fallback()
    },
  )
  return { release: () => release() }
}

export const isVersionRead = (call: BoardCall) => call.method === 'GET' && call.path.endsWith('/version')
export const ticketPageReads = (calls: readonly BoardCall[], column = columnId(1)) =>
  calls.filter((call) => call.method === 'GET' && call.path.endsWith(`/columns/${column}/tickets`))