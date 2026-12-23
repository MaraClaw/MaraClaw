import { expect, type Locator, type Page } from '@playwright/test'

import type { BoardTicketPriority, BoardTicketType } from '../src/lib/board-ticket-kinds.ts'
import { operator } from './synthetic-api.ts'
import { boardId, syntheticBoards, type BoardCall, type BoardReply } from './synthetic-boards.ts'

const stamp = '2030-01-01T00:00:00Z'
const guid = (kind: string, n: number) => `${kind}${String(n).padStart(7, '0')}-0000-4000-8000-000000000000`

/** The board every view test opens: the first one `syntheticBoards` lists. */
export const roadmap = { id: boardId(1), name: 'Roadmap' } as const
export const columnId = (n: number) => guid('c', n)
export const defaultColumns = [
  { id: columnId(1), name: 'To do' }, { id: columnId(2), name: 'Doing' }, { id: columnId(3), name: 'Done' },
]

export type StubMention = { kind: 'user' | 'agent'; id: string; label: string }
export type StubTicket = {
  id: string
  column_id: string
  number: number
  type: BoardTicketType
  priority: BoardTicketPriority
  title: string
  description: string
  assignee: { id: string; display_name: string; avatar_url: string | null } | null
  author_id: string | null
  author_name: string
  author_avatar_url?: string
  version: number
  mentions: StubMention[]
}
export type StubComment = {
  id: string
  ticket_id: string
  /** An agent's comment carries the agent in place of a person. */
  author_agent_id?: string
  author_user_id: string | null
  author_name: string
  author_avatar_url?: string
  body: string
  mentions: StubMention[]
  edited: boolean
}

export const ticketGuid = (n: number) => guid('e', n)

/** People the mention search and the assignee search find: two users and an agent that all match "ali". */
export const alice: StubMention = { kind: 'user', id: guid('a', 11), label: 'Alice Cooper' }
export const alina: StubMention = { kind: 'user', id: guid('a', 12), label: 'Alina Park' }
export const alibi: StubMention = { kind: 'agent', id: guid('9', 1), label: 'Alibi Bot' }
export const bob: StubMention = { kind: 'user', id: guid('a', 13), label: 'Bob Stone' }
const people = [alice, alina, alibi, bob]

export function ticket(n: number, column: string, title = `Ticket ${n}`, extra: Partial<StubTicket> = {}): StubTicket {
  return {
    id: ticketGuid(n), column_id: column, number: n, type: 'task', priority: 'medium', title, description: '', assignee: null, author_id: operator.id,
    author_name: operator.displayName, version: 1, mentions: [], ...extra,
  }
}

/** `count` tickets in one column, numbered from `first`, titled "Task 0001" and so on. */
export function tickets(count: number, column: string, first = 1): StubTicket[] {
  return Array.from({ length: count }, (_, index) => ticket(first + index, column, `Task ${String(index + 1).padStart(4, '0')}`))
}

const fullTicket = (item: StubTicket) => ({
  ...cardOf(item), board_id: roadmap.id, author_id: item.author_id, author_avatar_url: item.author_avatar_url ?? null, description: item.description, mentions: item.mentions,
})
const cardOf = (item: StubTicket) => ({
  id: item.id, column_id: item.column_id, number: item.number, type: item.type, priority: item.priority, title: item.title, assignee: item.assignee, author_name: item.author_name,
  version: item.version, created_at: stamp, updated_at: stamp,
})
const commentOut = (item: StubComment) => ({
  id: item.id, ticket_id: item.ticket_id, author_kind: item.author_agent_id ? 'agent' : 'user', author_user_id: item.author_user_id, author_agent_id: item.author_agent_id ?? null,
  author_name: item.author_name, author_avatar_url: item.author_avatar_url ?? null, body: item.body, mentions: item.mentions, edited: item.edited, created_at: stamp, updated_at: stamp,
})

const PAGE = 50
const conflict = (item: StubTicket, boardVersion: number): BoardReply => ({
  status: 409,
  json: { detail: { code: 'ticket_version_conflict', message: 'The ticket changed since it was read', ticket: fullTicket(item), board_version: boardVersion } },
})
const gone = (what: string): BoardReply => ({ status: 404, json: { detail: `${what} not found` } })

/**
 * A board with columns and tickets (its own copies of `initial`, so one test never changes another's): the same bookkeeping
 * the engine does (versions, order within a column, a ticket's version moving with every write), kept in plain arrays so a
 * test can read what the page did and change the board behind its back with `bump`.
 */
export function ticketWorld(initial: StubTicket[]) {
  const world = {
    version: 1,
    columns: defaultColumns.map((item) => ({ ...item })),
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
      const [, , , id, section, first, second, third] = call.path.split('/')
      if (id !== roadmap.id) return undefined
      const write = () => { world.version += 1 }
      const find = (ticketId: string | undefined) => world.tickets.find((item) => item.id === ticketId)
      const body = call.body as Record<string, unknown> | undefined
      const page = <T>(items: readonly T[]) => {
        const size = Number(call.query.get('limit') ?? PAGE)
        const cursor = call.query.get('cursor')
        const start = cursor === null ? 0 : Number(cursor.slice(2))
        return { items: items.slice(start, start + size), next_cursor: start + size < items.length ? `o/${start + size}` : null }
      }
      const key = `${call.method} ${section ?? ''}`

      if (key === 'GET version') return { status: 200, json: { version: world.version } }
      if (key === 'GET columns' && first === undefined) return { status: 200, json: { items: world.columns } }
      if (key === 'POST columns' && first === undefined) {
        const created = { id: columnId(100 + world.columns.length), name: (body as { name: string }).name }
        world.columns.push(created)
        write()
        return { status: 201, json: created }
      }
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
        const created = ticket(0, input.column_id, input.title, { id: input.id, number: Math.max(0, ...world.tickets.map((item) => item.number)) + 1 })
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
          const patch = body as {
            expected_version: number; title?: string; description?: string; assignee_id?: string | null; mentions?: { kind: 'user' | 'agent'; id: string }[]
            type?: BoardTicketType; priority?: BoardTicketPriority
          }
          if (patch.expected_version !== item.version) return conflict(item, world.version)
          if (patch.title !== undefined) item.title = patch.title
          if (patch.description !== undefined) item.description = patch.description
          if (patch.assignee_id !== undefined) {
            const chosen = people.find((entry) => entry.id === patch.assignee_id)
            item.assignee = chosen === undefined ? null : { id: chosen.id, display_name: chosen.label, avatar_url: null }
          }
          if (patch.mentions !== undefined) item.mentions = patch.mentions.flatMap((ref) => people.filter((entry) => entry.id === ref.id))
          if (patch.type !== undefined) item.type = patch.type
          if (patch.priority !== undefined) item.priority = patch.priority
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
              id: input.id, ticket_id: item.id, author_user_id: operator.id, author_name: operator.displayName, body: input.body,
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

/**
 * The org-admin boards of `syntheticBoards` with a ticket world behind the first one: assign `boards` to `api.boards`.
 * `calls` lists every `/api/boards` request in browser order, with its query. `refuse` answers a request in the world's place.
 */
export function boardView(initial: StubTicket[], refuse?: (call: BoardCall) => BoardReply | undefined) {
  const world = ticketWorld(initial)
  const calls: BoardCall[] = []
  const boards = syntheticBoards({ names: [roadmap.name] })
  boards.view = (call) => { calls.push(call); return refuse?.(call) ?? world.handle(call) }
  return { boards, calls, world }
}

// Holds back the answer to the requests `matches` until `release()`: the browser sends one and waits (`arrived`), and the
// board routes behind this one see the call only once it is released. Register it after the board routes.
async function holdRequests(page: Page, matches: (url: URL) => boolean) {
  let arrive: () => void = () => undefined
  let release: () => void = () => undefined
  const arrived = new Promise<void>((resolve) => { arrive = resolve })
  const released = new Promise<void>((resolve) => { release = resolve })
  await page.route(matches, async (route) => {
    arrive()
    await released
    await route.fallback()
  })
  return { arrived, release: () => release() }
}

/** Holds back the answer to the mention search for `search`. */
export const holdMentionSearch = (page: Page, search: string) =>
  holdRequests(page, (url) => url.pathname.endsWith('/mention-candidates') && url.searchParams.get('q') === search)

/** Holds back every page of a column's tickets after its first. */
export const holdLaterPages = (page: Page) =>
  holdRequests(page, (url) => /\/columns\/[^/]+\/tickets$/.test(url.pathname) && url.searchParams.has('cursor'))

/** Holds back every ticket move. */
export const holdTicketMove = (page: Page) => holdRequests(page, (url) => url.pathname.endsWith('/move'))

/** Holds back every ticket create. */
export const holdTicketCreate = (page: Page) => holdRequests(page, (url) => /^\/api\/boards\/[^/]+\/tickets$/.test(url.pathname))

/** Picks an option of one of the app's selects with the pointer, from the list the select opens. */
export async function pick(field: Locator, option: string) {
  await field.click()
  await field.page().getByRole('listbox').getByRole('option', { name: option, exact: true }).click()
}

export const boardUrl = `/boards/${roadmap.id}`
export const board = (page: Page) => page.getByRole('region', { name: 'Board columns' })
export const column = (page: Page, name: string) => board(page).getByRole('listitem').filter({ has: page.getByRole('heading', { name, exact: true, level: 2 }) })
export const card = (scope: Locator, title: string) => scope.locator('[data-ticket-card]').filter({ hasText: title })

export const commentGuid = (n: number) => guid('d', n)
export const isVersionRead = (call: BoardCall) => call.method === 'GET' && call.path.endsWith('/version')
/** Moves the page's clock on until the board reads its version again, however late the page got the answer to the read before. */
export async function nextPoll(page: Page, calls: readonly BoardCall[]) {
  const before = calls.filter(isVersionRead).length
  await expect.poll(async () => {
    await page.clock.runFor(5_000)
    return calls.filter(isVersionRead).length
  }).toBeGreaterThan(before)
}
export const ticketPageReads = (calls: readonly BoardCall[], column = columnId(1)) =>
  calls.filter((call) => call.method === 'GET' && call.path.endsWith(`/columns/${column}/tickets`))
