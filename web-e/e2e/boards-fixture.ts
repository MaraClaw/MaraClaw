import { expect, type Page } from '@playwright/test'

import type { BoardCandidateOut, BoardColumnOut, BoardMemberOut, BoardOut } from '../src/lib/boards-api'
import { originalCompany, originalToken, prepareWorkspace } from './session-fencing-fixture'

export const guid = (kind: string, n: number) => `${kind}${String(n).padStart(7, '0')}-0000-4000-8000-000000000000`
const createdAt = '2030-01-01T00:00:00Z'

export const roadmap: BoardOut = { id: guid('b', 1), name: 'Roadmap', key: 'ROAD', version: 1, created_at: createdAt, role: 'board_admin' }
export const checklist: BoardOut = { id: guid('b', 2), name: 'Launch checklist', key: 'LAUN', version: 1, created_at: createdAt, role: 'board_member' }
export const unknownBoardId = guid('b', 99)
export const ticketId = guid('e', 1)

export const columnId = (n: number) => guid('c', n)
export const defaultColumns: BoardColumnOut[] = [
  { id: columnId(1), name: 'To do' }, { id: columnId(2), name: 'Doing' }, { id: columnId(3), name: 'Done' },
]

export function member(n: number, name: string, extra: Partial<BoardMemberOut> = {}): BoardMemberOut {
  return { user_id: guid('a', n), email: `${name.split(' ')[0]?.toLowerCase()}@example.test`, display_name: name, avatar_url: null, role: 'member', is_active: true, ...extra }
}
export function candidate(n: number, name: string): BoardCandidateOut {
  return { user_id: guid('d', n), email: `${name.split(' ')[0]?.toLowerCase()}@example.test`, display_name: name, avatar_url: null, board_role: null }
}
export const ada = member(1, 'Ada Admin', { role: 'admin' })
export const bao = member(2, 'Bao Member')
export const ines = member(3, 'Ines Inactive', { is_active: false })

export const boardLimit = 20
export const pageCursor = 'p/+?='

export type BoardCall = { readonly method: string; readonly path: string; readonly query: URLSearchParams; readonly body: unknown }
export type Refusal = { readonly status: number; readonly detail: unknown }
/** A board request answered by the test itself: the ticket world of `board-view-fixture.ts` plugs in here. */
export type BoardReply = { readonly status: number; readonly json?: unknown }

export type BoardsState = {
  /** Whether the organization has boards on: the tenant read and the list answer both say so. */
  enabled: boolean
  boards: BoardOut[]
  members: BoardMemberOut[]
  candidates: BoardCandidateOut[]
  columns: BoardColumnOut[]
  /** Tickets held by a column, by column id; a column that holds some cannot be deleted without a target. */
  tickets: Record<string, number>
  /** Answers a request with a refusal instead of its normal answer. */
  refuse: (call: BoardCall) => Refusal | undefined
  /** Answers a request itself before the routes below do; without it a board holds no tickets and sits at version 1. */
  handle: (call: BoardCall) => BoardReply | undefined
}

const code = (code: string, message: string, extra: Record<string, unknown> = {}) => ({ code, message, ...extra })
const notFound: Refusal = { status: 404, detail: 'Board not found' }

/** The workspace plus the board routes of one organization. `calls` lists every board request in browser order. */
export async function prepareBoards(page: Page, options: Partial<BoardsState> = {}) {
  await prepareWorkspace(page)
  const state: BoardsState = {
    enabled: true, boards: [roadmap, checklist], members: [ada, bao, ines],
    candidates: [candidate(1, 'Cam Candidate'), candidate(2, 'Cuong Candidate'), candidate(3, 'Dung Other')],
    columns: [...defaultColumns], tickets: {}, refuse: () => undefined, handle: () => undefined, ...options,
  }
  const calls: BoardCall[] = []

  await page.route('**/api/tenants/me', (route) => route.fulfill({
    json: { ...originalCompany, is_default_end_user_org: false, boards_enabled: state.enabled },
  }))

  const pageOf = <T>(items: readonly T[], url: URL) => {
    const size = Number(url.searchParams.get('limit'))
    expect(size).toBeGreaterThan(0)
    const cursor = url.searchParams.get('cursor')
    const start = cursor === null ? 0 : Number(cursor.slice(pageCursor.length))
    const end = start + size
    return { items: items.slice(start, end), next_cursor: end < items.length ? `${pageCursor}${end}` : null }
  }

  await page.route((url) => /^\/api\/boards(\/|$)/.test(url.pathname), async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const parts = url.pathname.split('/').slice(3)
    const [boardId, section, subId] = parts
    const body: unknown = request.postData() === null ? undefined : request.postDataJSON()
    const call: BoardCall = { method: request.method(), path: url.pathname, query: url.searchParams, body }
    calls.push(call)
    expect(request.headers().authorization).toBe(`Bearer ${originalToken}`)

    const reply = (status: number, json?: unknown) => (json === undefined ? route.fulfill({ status }) : route.fulfill({ status, json }))
    const refusal = state.refuse(call)
    if (refusal) return reply(refusal.status, { detail: refusal.detail })
    const handled = state.handle(call)
    if (handled) return reply(handled.status, handled.json)

    const board = state.boards.find((item) => item.id === boardId)
    if (boardId === undefined) {
      expect(call.method).toBe('GET')
      return reply(200, { enabled: state.enabled, limit: 2, used: state.boards.length, items: state.boards })
    }
    if (board === undefined) return reply(notFound.status, { detail: notFound.detail })
    const manages = board.role !== 'board_member'
    const key = `${call.method} ${section ?? ''}`
    switch (key) {
      case 'GET ': return reply(200, board)
      case 'GET members': return reply(200, pageOf(state.members, url))
      case 'GET member-candidates': {
        expect(url.searchParams.get('include_members')).toBe('false')
        const text = (url.searchParams.get('q') ?? '').toLowerCase()
        const found = state.candidates.filter((item) => `${item.display_name} ${item.email}`.toLowerCase().includes(text))
        return reply(200, pageOf(found, url))
      }
      case 'POST members': {
        const { user_id } = body as { user_id: string }
        const added = state.candidates.find((item) => item.user_id === user_id)
        if (!manages || !added) return reply(422, { detail: code('invalid_board_user', 'This person cannot be put on a board', { user_id }) })
        state.candidates = state.candidates.filter((item) => item !== added)
        const person = member(0, added.display_name, { user_id, email: added.email, avatar_url: added.avatar_url })
        state.members = [...state.members, person]
        return reply(201, person)
      }
      case 'DELETE members': {
        const row = state.members.find((item) => item.user_id === subId)
        if (!row) return reply(404, { detail: 'Board member not found' })
        if (board.role === 'board_admin' && row.role === 'admin') {
          return reply(403, { detail: code('board_admin_protected', 'Only an organization administrator can remove a board administrator') })
        }
        state.members = state.members.filter((item) => item !== row)
        return reply(204)
      }
      case 'GET version': return reply(200, { version: 1 })
      case 'GET columns': return parts[3] === 'tickets' ? reply(200, { items: [], next_cursor: null, board_version: 1 }) : reply(200, { items: state.columns })
      case 'POST columns': {
        const { name } = body as { name: string }
        if (state.columns.length >= boardLimit) return reply(409, { detail: code('column_limit_reached', 'A board holds at most 20 columns', { limit: boardLimit }) })
        if (state.columns.some((item) => item.name.toLowerCase() === name.toLowerCase())) return reply(409, { detail: code('column_name_taken', 'A column with this name already exists') })
        const created = { id: columnId(100 + state.columns.length + calls.length), name }
        state.columns = [...state.columns, created]
        return reply(201, created)
      }
      case 'PATCH columns': {
        const current = state.columns.find((item) => item.id === subId)
        if (!current) return reply(404, { detail: 'Column not found' })
        const patch = body as { name?: string; after_id?: string | null }
        if (patch.name !== undefined) {
          if (state.columns.some((item) => item !== current && item.name.toLowerCase() === patch.name?.toLowerCase())) return reply(409, { detail: code('column_name_taken', 'A column with this name already exists') })
          state.columns = state.columns.map((item) => (item === current ? { ...item, name: patch.name ?? item.name } : item))
        }
        if (patch.after_id !== undefined) {
          const others = state.columns.filter((item) => item.id !== subId)
          const at = patch.after_id === null ? 0 : others.findIndex((item) => item.id === patch.after_id) + 1
          const moved = state.columns.find((item) => item.id === subId) ?? current
          state.columns = [...others.slice(0, at), moved, ...others.slice(at)]
        }
        return reply(200, state.columns.find((item) => item.id === subId))
      }
      case 'DELETE columns': {
        const held = state.tickets[subId ?? ''] ?? 0
        const target = url.searchParams.get('move_to')
        if (target !== null && (target === subId || !state.columns.some((item) => item.id === target))) return reply(422, { detail: code('invalid_move_target', 'move_to must name another column of this board') })
        if (held > 0 && target === null) return reply(409, { detail: code('column_not_empty', 'Move the tickets of this column to another column first') })
        if (target !== null) state.tickets[target] = (state.tickets[target] ?? 0) + held
        state.columns = state.columns.filter((item) => item.id !== subId)
        return reply(204)
      }
      default:
        expect(`${call.method} ${url.pathname}`, 'Unexpected board request').toBe('a supported board request')
    }
  })
  return { state, calls }
}
