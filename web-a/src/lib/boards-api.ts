import { z } from 'zod'

import {
  BoardAdminsOutSchema, BoardAdminsSetSchema, BoardCandidatesPageOutSchema, BoardCreateSchema, BoardMembersPageOutSchema,
  BoardOutSchema, BoardRenameSchema, BoardsStatusOutSchema,
  type BoardCandidatesPageOut, type BoardMemberOut, type BoardMembersPageOut, type BoardOut, type BoardsStatusOut,
} from './engine-contracts.generated.ts'
import { ApiError, apiRequest } from './http.ts'
import type { MessageKey } from './translations.ts'

export type { BoardCandidateOut, BoardMemberOut, BoardOut, BoardsStatusOut } from './engine-contracts.generated.ts'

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
])
export type BoardFailure = z.infer<typeof failureSchema> | { readonly code: 'unknown' }

/** The typed refusal an engine board route answered with, or `unknown` for anything else. */
export function boardFailure(error: unknown): BoardFailure {
  const parsed = error instanceof ApiError ? failureSchema.safeParse(error.detail) : null
  return parsed?.success ? parsed.data : { code: 'unknown' }
}

/** Whether the picked admins differ from the saved ones. */
export function adminDraftChanged(saved: readonly string[], draft: ReadonlySet<string>): boolean {
  return saved.length !== draft.size || saved.some((id) => !draft.has(id))
}

export async function fetchBoardsStatus(signal?: AbortSignal): Promise<BoardsStatusOut> {
  return apiRequest('/api/boards', { schema: BoardsStatusOutSchema, signal })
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

async function fetchBoardMembersPage(boardId: string, cursor: string | null, signal?: AbortSignal): Promise<BoardMembersPageOut> {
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

/** Active non-admin people of the organization, the board's current members included. */
export async function fetchBoardCandidatesPage(
  boardId: string, search: string, cursor: string | null, signal?: AbortSignal,
): Promise<BoardCandidatesPageOut> {
  const query = new URLSearchParams({ include_members: 'true', limit: String(BOARD_CANDIDATES_PAGE_SIZE) })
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
