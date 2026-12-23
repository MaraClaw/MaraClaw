import type { Request } from '@playwright/test'

import { company } from './synthetic-roster.ts'

/** A board request as the browser sent it, and the answer a test gives to it instead of the routes below. */
export type BoardCall = { readonly method: string; readonly path: string; readonly query: URLSearchParams; readonly body: unknown }
export type BoardReply = { readonly status: number; readonly json?: unknown }

type BoardRole = 'org_admin' | 'board_admin' | 'board_member'
type SyntheticBoard = { id: string; name: string; key: string; role: BoardRole; version: number; created_at: string }
type SyntheticPerson = { user_id: string; email: string; display_name: string; avatar_url: string | null }

const pad = (value: number) => String(value).padStart(2, '0')
export const boardId = (index: number) => `b${String(index).padStart(7, '0')}-0000-4000-8000-000000000000`
export const personId = (index: number) => `c${String(index).padStart(7, '0')}-0000-4000-8000-000000000000`
export const personName = (index: number) => `Person ${pad(index)}`
export const personEmail = (index: number) => `person${pad(index)}@example.test`
// The engine derives a board's ticket-key prefix from its name; four letters are enough for the views.
const boardPrefix = (name: string) => name.replace(/[^a-z]/gi, '').slice(0, 4).toUpperCase() || 'BRD'

/**
 * An organization's boards for the org-admin pages and the platform-admin switch. `refuse` makes the next create answer
 * with a typed refusal; `invalidUser` makes a save that lists that person answer `invalid_board_user`; the members and
 * candidate reads page by `membersPageSize` and `candidatesPageSize` whatever `limit` the client sent. `view` sees every
 * `/api/boards` request first (columns, tickets, comments, versions: `board-view-fixture.ts`) and answers the ones it knows.
 */
export function syntheticBoards(options: {
  readonly enabled?: boolean
  readonly limit?: number
  readonly names?: readonly string[]
  readonly people?: number
  readonly admins?: number
  readonly membersPageSize?: number
  readonly candidatesPageSize?: number
} = {}) {
  const people: SyntheticPerson[] = Array.from({ length: options.people ?? 30 }, (_, index) => ({
    user_id: personId(index + 1), email: personEmail(index + 1), display_name: personName(index + 1), avatar_url: null,
  }))
  const boards: SyntheticBoard[] = (options.names ?? []).map((name, index) => ({
    id: boardId(index + 1), name, key: boardPrefix(name), role: 'org_admin', version: 1, created_at: '2026-12-01T00:00:00Z',
  }))
  return {
    enabled: options.enabled ?? true,
    limit: options.limit ?? 3,
    companyEnabled: false,
    boards,
    people,
    admins: new Map(boards.map((board) => [board.id, new Set(people.slice(0, options.admins ?? 2).map((person) => person.user_id))])),
    membersPageSize: options.membersPageSize ?? 100,
    candidatesPageSize: options.candidatesPageSize ?? 50,
    refuse: null as 'limit' | 'disabled' | null,
    invalidUser: null as string | null,
    candidateQueries: [] as string[],
    view: null as ((call: BoardCall) => BoardReply | undefined) | null,
  }
}
export type SyntheticBoards = ReturnType<typeof syntheticBoards>

const reply = (body: unknown, status = 200) => ({ status, body })
const refusal = (status: number, code: string, message: string, extra: object = {}) => reply({ detail: { code, message, ...extra } }, status)

function page<Item>(items: readonly Item[], url: URL, size: number) {
  const cursor = url.searchParams.get('cursor')
  const start = cursor === null ? 0 : Number(cursor.slice('page-'.length))
  const end = start + size
  return { items: items.slice(start, end), next_cursor: end < items.length ? `page-${end}` : null }
}

export function boardsReply(state: SyntheticBoards, method: string, url: URL, request: Request) {
  const path = url.pathname
  const viewed = /^\/api\/boards(\/|$)/.test(path)
    ? state.view?.({ method, path, query: url.searchParams, body: request.postData() === null ? undefined : request.postDataJSON() })
    : undefined
  if (viewed) return reply(viewed.json, viewed.status)
  if (path === `/api/admin/companies/${company.id}/boards` && (method === 'GET' || method === 'PUT')) {
    if (method === 'PUT') state.companyEnabled = (request.postDataJSON() as { enabled: boolean }).enabled
    return reply({ enabled: state.companyEnabled })
  }
  if (path === '/api/boards' && method === 'GET') {
    return reply({ enabled: state.enabled, limit: state.limit, used: state.boards.length, items: state.boards })
  }
  if (path === '/api/boards' && method === 'POST') {
    if (state.refuse === 'disabled') { state.enabled = false; return refusal(403, 'boards_disabled', 'Boards are turned off for your organization') }
    if (state.refuse === 'limit' || state.boards.length >= state.limit) {
      return refusal(409, 'board_limit_reached', 'limit reached', { limit: state.limit, used: Math.max(state.limit, state.boards.length) })
    }
    const { name } = request.postDataJSON() as { name: string }
    if (state.boards.some((board) => board.name === name)) return refusal(409, 'board_name_taken', 'A board with this name already exists')
    const board: SyntheticBoard = { id: boardId(state.boards.length + 100), name, key: boardPrefix(name), role: 'org_admin', version: 1, created_at: '2026-12-19T00:00:00Z' }
    state.boards = [...state.boards, board]
    state.admins.set(board.id, new Set())
    return reply(board, 201)
  }
  const route = /^\/api\/boards\/([^/]+)(?:\/(members|admins|member-candidates))?$/.exec(path)
  if (!route) return null
  const board = state.boards.find((candidate) => candidate.id === route[1])
  if (!board) return reply({ detail: 'Board not found' }, 404)
  const admins = state.admins.get(board.id) ?? new Set<string>()
  if (route[2] === undefined && method === 'PATCH') {
    const { name } = request.postDataJSON() as { name: string }
    if (state.boards.some((other) => other.id !== board.id && other.name === name)) return refusal(409, 'board_name_taken', 'A board with this name already exists')
    state.boards = state.boards.map((other) => other.id === board.id ? { ...other, name } : other)
    return reply({ ...board, name })
  }
  if (route[2] === undefined && method === 'DELETE') {
    state.boards = state.boards.filter((other) => other.id !== board.id)
    return reply(null, 204)
  }
  if (route[2] === undefined && method === 'GET') return reply(board)
  if (route[2] === 'members' && method === 'GET') {
    const rows = state.people.map((person) => ({ ...person, is_active: true, role: admins.has(person.user_id) ? 'admin' : 'member' }))
      .filter((row) => row.role === 'admin' || row.user_id === personId(30))
    return reply(page(rows, url, state.membersPageSize))
  }
  if (route[2] === 'member-candidates' && method === 'GET') {
    const query = (url.searchParams.get('q') ?? '').trim().toLowerCase()
    state.candidateQueries.push(query)
    const rows = state.people.filter((person) => `${person.display_name} ${person.email}`.toLowerCase().includes(query))
      .map((person) => ({ ...person, board_role: admins.has(person.user_id) ? 'admin' : null }))
    return reply(page(rows, url, state.candidatesPageSize))
  }
  if (route[2] === 'admins' && method === 'PUT') {
    const { user_ids } = request.postDataJSON() as { user_ids: string[] }
    if (state.invalidUser !== null && user_ids.includes(state.invalidUser)) {
      return refusal(422, 'invalid_board_user', 'This person cannot be put on a board', { user_id: state.invalidUser })
    }
    state.admins.set(board.id, new Set(user_ids))
    return reply({ items: state.people.filter((person) => user_ids.includes(person.user_id)).map((person) => ({ ...person, is_active: true, role: 'admin' })) })
  }
  return null
}
