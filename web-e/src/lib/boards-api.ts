import { z } from 'zod'

import {
  BoardCandidatesPageOutSchema, BoardColumnCreateSchema, BoardColumnOutSchema, BoardColumnPatchSchema, BoardColumnsOutSchema,
  BoardMemberAddSchema, BoardMemberOutSchema, BoardMembersPageOutSchema, BoardOutSchema, BoardsStatusOutSchema, BoardTicketOutSchema,
  type BoardColumnOut, type BoardColumnsOut, type BoardCandidatesPageOut, type BoardMemberOut, type BoardMembersPageOut,
  type BoardOut, type BoardsStatusOut,
} from './engine-contracts.generated.ts'
import { ApiError, apiRequest } from './http.ts'

export type {
  BoardAccess, BoardCandidateOut, BoardCandidatesPageOut, BoardColumnOut, BoardColumnsOut, BoardMemberOut, BoardMembersPageOut,
  BoardOut, BoardRole, BoardsStatusOut,
} from './engine-contracts.generated.ts'

/** Rows per people page; the engine accepts up to 100. */
export const BOARD_PAGE_SIZE = 50

const failureSchema = z.discriminatedUnion('code', [
  z.object({ code: z.literal('boards_disabled') }),
  z.object({ code: z.literal('platform_admin_no_content') }),
  z.object({ code: z.literal('invalid_board_user'), user_id: z.string() }),
  z.object({ code: z.literal('board_member_limit_reached'), limit: z.int().nonnegative() }),
  z.object({ code: z.literal('board_admin_protected') }),
  z.object({ code: z.literal('column_limit_reached'), limit: z.int().nonnegative() }),
  z.object({ code: z.literal('column_name_taken') }),
  z.object({ code: z.literal('column_not_empty') }),
  z.object({ code: z.literal('invalid_move_target') }),
  z.object({ code: z.literal('invalid_after_column') }),
  z.object({ code: z.literal('ticket_limit_reached'), limit: z.int().nonnegative() }),
  z.object({ code: z.literal('ticket_id_taken') }),
  z.object({ code: z.literal('comment_id_taken') }),
  z.object({ code: z.literal('position_conflict') }),
  z.object({ code: z.literal('ticket_version_conflict'), ticket: BoardTicketOutSchema, board_version: z.int().nonnegative() }),
  z.object({ code: z.literal('invalid_assignee') }),
  z.object({ code: z.literal('invalid_column') }),
  z.object({ code: z.literal('invalid_after_ticket') }),
  z.object({ code: z.literal('invalid_mention') }),
  z.object({ code: z.literal('too_many_mentions') }),
])
export type BoardFailure = z.infer<typeof failureSchema> | { readonly code: 'not_found' | 'unknown' }

/** The typed refusal an engine board route answered with. Any 404 is `not_found` (a board the caller cannot reach reads like one that is gone); anything else the engine did not code is `unknown`. */
export function boardFailure(error: unknown): BoardFailure {
  if (!(error instanceof ApiError)) return { code: 'unknown' }
  if (error.status === 404) return { code: 'not_found' }
  const parsed = failureSchema.safeParse(error.detail)
  return parsed.success ? parsed.data : { code: 'unknown' }
}

type PageRequest = { readonly cursor: string | null; readonly signal?: AbortSignal }

export function fetchBoardsStatus(signal?: AbortSignal): Promise<BoardsStatusOut> {
  return apiRequest('/api/boards', { schema: BoardsStatusOutSchema, ...(signal === undefined ? {} : { signal }) })
}

export function fetchBoard(boardId: string, signal?: AbortSignal): Promise<BoardOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}`, { schema: BoardOutSchema, ...(signal === undefined ? {} : { signal }) })
}

export function fetchBoardMembersPage(boardId: string, { cursor, signal }: PageRequest): Promise<BoardMembersPageOut> {
  const query = new URLSearchParams({ limit: String(BOARD_PAGE_SIZE) })
  if (cursor !== null) query.set('cursor', cursor)
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/members?${query}`, { schema: BoardMembersPageOutSchema, ...(signal === undefined ? {} : { signal }) })
}

/** People the board could take, never the ones already on it. A blank search lists everyone. */
export function fetchBoardCandidatesPage(
  boardId: string, { search, cursor, signal }: PageRequest & { readonly search: string },
): Promise<BoardCandidatesPageOut> {
  const query = new URLSearchParams({ include_members: 'false', limit: String(BOARD_PAGE_SIZE) })
  const text = search.trim()
  if (text !== '') query.set('q', text)
  if (cursor !== null) query.set('cursor', cursor)
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/member-candidates?${query}`, { schema: BoardCandidatesPageOutSchema, ...(signal === undefined ? {} : { signal }) })
}

/** 201 for a new member, 200 for one already on the board; both answer the person. */
export function addBoardMember(boardId: string, userId: string): Promise<BoardMemberOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/members`, {
    schema: BoardMemberOutSchema, method: 'POST', body: BoardMemberAddSchema.parse({ user_id: userId }),
  })
}

export async function removeBoardMember(boardId: string, userId: string): Promise<void> {
  await apiRequest(`/api/boards/${encodeURIComponent(boardId)}/members/${encodeURIComponent(userId)}`, { method: 'DELETE' })
}

export function fetchBoardColumns(boardId: string, signal?: AbortSignal): Promise<BoardColumnsOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/columns`, { schema: BoardColumnsOutSchema, ...(signal === undefined ? {} : { signal }) })
}

/** Appends the column at the end of the board. */
export function createBoardColumn(boardId: string, name: string): Promise<BoardColumnOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/columns`, {
    schema: BoardColumnOutSchema, method: 'POST', body: BoardColumnCreateSchema.parse({ name }),
  })
}

export function renameBoardColumn(boardId: string, columnId: string, name: string): Promise<BoardColumnOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/columns/${encodeURIComponent(columnId)}`, {
    schema: BoardColumnOutSchema, method: 'PATCH', body: BoardColumnPatchSchema.parse({ name }),
  })
}

/** `afterId` is the column this one ends up behind; null puts it first. */
export function moveBoardColumn(boardId: string, columnId: string, afterId: string | null): Promise<BoardColumnOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/columns/${encodeURIComponent(columnId)}`, {
    schema: BoardColumnOutSchema, method: 'PATCH', body: BoardColumnPatchSchema.parse({ after_id: afterId }),
  })
}

/** A column that holds tickets needs `moveTo`, the column that takes them; without it the engine answers 409 `column_not_empty`. */
export async function deleteBoardColumn(boardId: string, columnId: string, moveTo?: string): Promise<void> {
  const query = moveTo === undefined ? '' : `?${new URLSearchParams({ move_to: moveTo })}`
  await apiRequest(`/api/boards/${encodeURIComponent(boardId)}/columns/${encodeURIComponent(columnId)}${query}`, { method: 'DELETE' })
}
