import { z } from 'zod'

import {
  BoardAdminsOutSchema, BoardAdminsSetSchema, BoardCandidatesPageOutSchema, BoardColumnCreateSchema, BoardColumnOutSchema,
  BoardColumnPatchSchema, BoardColumnsOutSchema, BoardCreateSchema, BoardMemberAddSchema, BoardMemberOutSchema,
  BoardMembersPageOutSchema, BoardOutSchema, BoardRenameSchema, BoardsStatusOutSchema, BoardTicketOutSchema,
  type BoardCandidatesPageOut, type BoardColumnOut, type BoardColumnsOut, type BoardMemberOut, type BoardMembersPageOut, type BoardOut,
  type BoardsStatusOut,
} from './engine-contracts.generated.ts'
import { ApiError, apiRequest } from './http.ts'
import type { MessageKey } from './translations.ts'

export type {
  BoardAccess, BoardCandidateOut, BoardCandidatesPageOut, BoardColumnOut, BoardColumnsOut, BoardMemberOut, BoardMembersPageOut,
  BoardOut, BoardRole, BoardsStatusOut,
} from './engine-contracts.generated.ts'

export const BOARD_NAME_MAX = 100
export const BOARD_MEMBERS_PAGE_SIZE = 100
export const BOARD_CANDIDATES_PAGE_SIZE = 50

const nameRequired = 'Enter a board name.' satisfies MessageKey
const nameTooLong = 'Use 100 characters or fewer.' satisfies MessageKey
export const boardNameFormSchema = z.object({
  name: z.string().trim().min(1, nameRequired).refine((name) => [...name].length <= BOARD_NAME_MAX, nameTooLong),
})
export type BoardNameDraft = z.infer<typeof boardNameFormSchema>

const failureSchema = z.discriminatedUnion('code', [
  z.object({ code: z.literal('boards_disabled') }),
  z.object({ code: z.literal('platform_admin_no_content') }),
  z.object({ code: z.literal('board_limit_reached'), limit: z.int().nonnegative(), used: z.int().nonnegative() }),
  z.object({ code: z.literal('board_name_taken') }),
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

/** Whether the picked admins differ from the saved ones. */
export function adminDraftChanged(saved: readonly string[], draft: ReadonlySet<string>): boolean {
  return saved.length !== draft.size || saved.some((id) => !draft.has(id))
}

export async function fetchBoardsStatus(signal?: AbortSignal): Promise<BoardsStatusOut> {
  return apiRequest('/api/boards', { schema: BoardsStatusOutSchema, signal })
}

export async function fetchBoard(boardId: string, signal?: AbortSignal): Promise<BoardOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}`, { schema: BoardOutSchema, signal })
}

export async function fetchBoardColumns(boardId: string, signal?: AbortSignal): Promise<BoardColumnsOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/columns`, { schema: BoardColumnsOutSchema, signal })
}

export async function createBoard(name: string): Promise<BoardOut> {
  return apiRequest('/api/boards', { schema: BoardOutSchema, method: 'POST', body: BoardCreateSchema.parse({ name }) })
}

export async function renameBoard({ id, name }: { readonly id: string; readonly name: string }): Promise<BoardOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(id)}`, { schema: BoardOutSchema, method: 'PATCH', body: BoardRenameSchema.parse({ name }) })
}

export async function deleteBoard(id: string): Promise<void> {
  await apiRequest<void>(`/api/boards/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

export async function fetchBoardMembersPage(boardId: string, cursor: string | null, signal?: AbortSignal): Promise<BoardMembersPageOut> {
  const query = new URLSearchParams({ limit: String(BOARD_MEMBERS_PAGE_SIZE) })
  if (cursor !== null) query.set('cursor', cursor)
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/members?${query}`, { schema: BoardMembersPageOutSchema, signal })
}

/** Every admin of the board: the admin rows of all member pages (a board holds at most 200 people). */
export async function fetchBoardAdmins(boardId: string, signal?: AbortSignal): Promise<readonly BoardMemberOut[]> {
  const admins: BoardMemberOut[] = []
  let cursor: string | null = null
  do {
    const page: BoardMembersPageOut = await fetchBoardMembersPage(boardId, cursor, signal)
    admins.push(...page.items.filter((member) => member.role === 'admin'))
    cursor = page.next_cursor
  } while (cursor !== null)
  return admins
}

/** Active non-admin people of the organization: the board's current members included (the admins picker) or left out (the add-people list). */
export async function fetchBoardCandidatesPage(
  boardId: string, search: string, cursor: string | null, signal?: AbortSignal, includeMembers = true,
): Promise<BoardCandidatesPageOut> {
  const query = new URLSearchParams({ include_members: String(includeMembers), limit: String(BOARD_CANDIDATES_PAGE_SIZE) })
  if (search !== '') query.set('q', search)
  if (cursor !== null) query.set('cursor', cursor)
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/member-candidates?${query}`, { schema: BoardCandidatesPageOutSchema, signal })
}

/** Replaces the board's admin set: listed people become admins and the other admins become plain members. */
export async function setBoardAdmins(boardId: string, userIds: readonly string[]) {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/admins`, {
    schema: BoardAdminsOutSchema, method: 'PUT', body: BoardAdminsSetSchema.parse({ user_ids: userIds }),
  })
}

/** 201 for a new member, 200 for one already on the board; both answer the person. */
export async function addBoardMember(boardId: string, userId: string): Promise<BoardMemberOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/members`, {
    schema: BoardMemberOutSchema, method: 'POST', body: BoardMemberAddSchema.parse({ user_id: userId }),
  })
}

export async function removeBoardMember(boardId: string, userId: string): Promise<void> {
  await apiRequest(`/api/boards/${encodeURIComponent(boardId)}/members/${encodeURIComponent(userId)}`, { method: 'DELETE' })
}

/** Appends the column at the end of the board. */
export async function createBoardColumn(boardId: string, name: string): Promise<BoardColumnOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/columns`, {
    schema: BoardColumnOutSchema, method: 'POST', body: BoardColumnCreateSchema.parse({ name }),
  })
}

export async function renameBoardColumn(boardId: string, columnId: string, name: string): Promise<BoardColumnOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/columns/${encodeURIComponent(columnId)}`, {
    schema: BoardColumnOutSchema, method: 'PATCH', body: BoardColumnPatchSchema.parse({ name }),
  })
}

/** `afterId` is the column this one ends up behind; null puts it first. */
export async function moveBoardColumn(boardId: string, columnId: string, afterId: string | null): Promise<BoardColumnOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/columns/${encodeURIComponent(columnId)}`, {
    schema: BoardColumnOutSchema, method: 'PATCH', body: BoardColumnPatchSchema.parse({ after_id: afterId }),
  })
}

/** A column that holds tickets needs `moveTo`, the column that takes them; without it the engine answers 409 `column_not_empty`. */
export async function deleteBoardColumn(boardId: string, columnId: string, moveTo?: string): Promise<void> {
  const query = moveTo === undefined ? '' : `?${new URLSearchParams({ move_to: moveTo })}`
  await apiRequest<void>(`/api/boards/${encodeURIComponent(boardId)}/columns/${encodeURIComponent(columnId)}${query}`, { method: 'DELETE' })
}
