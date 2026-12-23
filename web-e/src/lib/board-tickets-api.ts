import {
  BoardCommentCreateSchema, BoardCommentPatchSchema, BoardCommentWriteOutSchema, BoardCommentsPageOutSchema,
  BoardTicketCreateSchema, BoardTicketMoveOutSchema, BoardTicketMoveSchema, BoardTicketOutSchema, BoardTicketPatchSchema,
  BoardTicketWriteOutSchema, BoardTicketsPageOutSchema, BoardVersionOutSchema, MentionCandidatesOutSchema,
  type BoardCommentWriteOut, type BoardCommentsPageOut, type BoardTicketMoveOut, type BoardTicketOut, type BoardTicketPriority, type BoardTicketType,
  type BoardTicketWriteOut, type BoardTicketsPageOut, type BoardVersionOut, type MentionCandidatesOut, type MentionRefIn,
} from './engine-contracts.generated.ts'
import { apiRequest } from './http.ts'

export type {
  BoardCommentOut, BoardCommentWriteOut, BoardCommentsPageOut, BoardMentionOut, BoardTicketAssigneeOut, BoardTicketCardOut,
  BoardTicketMoveOut, BoardTicketOut, BoardTicketWriteOut, BoardTicketsPageOut, BoardVersionOut, MentionCandidateOut,
  MentionCandidatesOut, MentionRefIn,
} from './engine-contracts.generated.ts'

/** Rows per ticket page; the engine accepts up to 100. */
export const TICKET_PAGE_SIZE = 50
export const COMMENT_PAGE_SIZE = 50
export const MENTION_PAGE_SIZE = 20
/** The engine's character limits for a ticket's title and description. */
export const MAX_TICKET_TITLE_LENGTH = 200
export const MAX_TICKET_DESCRIPTION_LENGTH = 10_000

type PageRequest = { readonly cursor: string | null; readonly signal?: AbortSignal }

/** One cheap read of the board's change counter: the only request an idle board makes. */
export function fetchBoardVersion(boardId: string, signal?: AbortSignal): Promise<BoardVersionOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/version`, { schema: BoardVersionOutSchema, ...(signal === undefined ? {} : { signal }) })
}

/** A column's tickets in board order, card fields only. */
export function fetchColumnTicketsPage(boardId: string, columnId: string, { cursor, signal }: PageRequest): Promise<BoardTicketsPageOut> {
  const query = new URLSearchParams({ limit: String(TICKET_PAGE_SIZE) })
  if (cursor !== null) query.set('cursor', cursor)
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/columns/${encodeURIComponent(columnId)}/tickets?${query}`, {
    schema: BoardTicketsPageOutSchema, ...(signal === undefined ? {} : { signal }),
  })
}

export type TicketCreate = {
  readonly id: string
  readonly columnId: string
  readonly title: string
  readonly description?: string
  readonly assigneeId?: string
  readonly mentions?: readonly MentionRefIn[]
  readonly type?: BoardTicketType
  readonly priority?: BoardTicketPriority
}

/** The client picks the ticket id: a repeat of the same create answers 200 instead of making a second ticket. No `after_id` puts it at the bottom of the column. A description, an assignee, a type, a priority and `mentions` (every person the description names) go along only when given. */
export function createBoardTicket(boardId: string, input: TicketCreate): Promise<BoardTicketWriteOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/tickets`, {
    schema: BoardTicketWriteOutSchema, method: 'POST',
    body: BoardTicketCreateSchema.parse({
      id: input.id, column_id: input.columnId, title: input.title,
      ...(input.description === undefined ? {} : { description: input.description }),
      ...(input.assigneeId === undefined ? {} : { assignee_id: input.assigneeId }),
      ...(input.mentions === undefined ? {} : { mentions: input.mentions }),
      ...(input.type === undefined ? {} : { type: input.type }),
      ...(input.priority === undefined ? {} : { priority: input.priority }),
    }),
  })
}

export function fetchBoardTicket(boardId: string, ticketId: string, signal?: AbortSignal): Promise<BoardTicketOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/tickets/${encodeURIComponent(ticketId)}`, {
    schema: BoardTicketOutSchema, ...(signal === undefined ? {} : { signal }),
  })
}

export type TicketPatch = {
  readonly expectedVersion: number
  readonly title?: string
  readonly description?: string
  readonly assigneeId?: string | null
  readonly mentions?: readonly MentionRefIn[]
  readonly type?: BoardTicketType
  readonly priority?: BoardTicketPriority
}

/** Only the fields named change. `mentions` goes with a new `description` and lists every person it names. */
export function patchBoardTicket(boardId: string, ticketId: string, patch: TicketPatch): Promise<BoardTicketWriteOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/tickets/${encodeURIComponent(ticketId)}`, {
    schema: BoardTicketWriteOutSchema, method: 'PATCH',
    body: BoardTicketPatchSchema.parse({
      expected_version: patch.expectedVersion,
      ...(patch.title === undefined ? {} : { title: patch.title }),
      ...(patch.description === undefined ? {} : { description: patch.description }),
      ...(patch.assigneeId === undefined ? {} : { assignee_id: patch.assigneeId }),
      ...(patch.mentions === undefined ? {} : { mentions: patch.mentions }),
      ...(patch.type === undefined ? {} : { type: patch.type }),
      ...(patch.priority === undefined ? {} : { priority: patch.priority }),
    }),
  })
}

export type TicketMove = { readonly toColumnId: string; readonly afterId: string | null; readonly expectedVersion: number }

/** `afterId` is the ticket this one ends up behind; null puts it first. The engine derives the position from the neighbours. */
export function moveBoardTicket(boardId: string, ticketId: string, move: TicketMove): Promise<BoardTicketMoveOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/tickets/${encodeURIComponent(ticketId)}/move`, {
    schema: BoardTicketMoveOutSchema, method: 'POST',
    body: BoardTicketMoveSchema.parse({ to_column_id: move.toColumnId, after_id: move.afterId, expected_version: move.expectedVersion }),
  })
}

export async function deleteBoardTicket(boardId: string, ticketId: string): Promise<void> {
  await apiRequest(`/api/boards/${encodeURIComponent(boardId)}/tickets/${encodeURIComponent(ticketId)}`, { method: 'DELETE' })
}

/** Comments oldest first. */
export function fetchTicketCommentsPage(boardId: string, ticketId: string, { cursor, signal }: PageRequest): Promise<BoardCommentsPageOut> {
  const query = new URLSearchParams({ limit: String(COMMENT_PAGE_SIZE) })
  if (cursor !== null) query.set('cursor', cursor)
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/tickets/${encodeURIComponent(ticketId)}/comments?${query}`, {
    schema: BoardCommentsPageOutSchema, ...(signal === undefined ? {} : { signal }),
  })
}

export function createBoardComment(
  boardId: string, ticketId: string, input: { readonly id: string; readonly body: string; readonly mentions: readonly MentionRefIn[] },
): Promise<BoardCommentWriteOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/tickets/${encodeURIComponent(ticketId)}/comments`, {
    schema: BoardCommentWriteOutSchema, method: 'POST', body: BoardCommentCreateSchema.parse({ id: input.id, body: input.body, mentions: input.mentions }),
  })
}

export function patchBoardComment(
  boardId: string, ticketId: string, commentId: string, input: { readonly body: string; readonly mentions: readonly MentionRefIn[] },
): Promise<BoardCommentWriteOut> {
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/tickets/${encodeURIComponent(ticketId)}/comments/${encodeURIComponent(commentId)}`, {
    schema: BoardCommentWriteOutSchema, method: 'PATCH', body: BoardCommentPatchSchema.parse({ body: input.body, mentions: input.mentions }),
  })
}

export async function deleteBoardComment(boardId: string, ticketId: string, commentId: string): Promise<void> {
  await apiRequest(`/api/boards/${encodeURIComponent(boardId)}/tickets/${encodeURIComponent(ticketId)}/comments/${encodeURIComponent(commentId)}`, { method: 'DELETE' })
}

/** People first, then agents ('all'), or people only ('user', the set an assignee comes from), matching `search` (already trimmed and settled by the caller). */
export function fetchMentionCandidates(
  boardId: string, { search, kind, signal }: { readonly search: string; readonly kind: 'user' | 'all'; readonly signal?: AbortSignal },
): Promise<MentionCandidatesOut> {
  const query = new URLSearchParams({ kind, limit: String(MENTION_PAGE_SIZE) })
  if (search !== '') query.set('q', search)
  return apiRequest(`/api/boards/${encodeURIComponent(boardId)}/mention-candidates?${query}`, {
    schema: MentionCandidatesOutSchema, ...(signal === undefined ? {} : { signal }),
  })
}
