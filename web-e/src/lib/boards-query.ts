import { keepPreviousData } from '@tanstack/react-query'

import {
  fetchBoard, fetchBoardCandidatesPage, fetchBoardColumns, fetchBoardMembersPage, fetchBoardsStatus,
  type BoardAccess, type BoardCandidatesPageOut, type BoardMembersPageOut, type BoardRole,
} from './boards-api.ts'

/** Every board cache entry is filed under the tenant, so a switch of organization never reads another's boards. */
export const boardKeys = {
  all: (tenant: string | null) => ['boards', tenant] as const,
  status: (tenant: string | null) => ['boards', tenant, 'status'] as const,
  board: (tenant: string | null, boardId: string) => ['boards', tenant, 'board', boardId] as const,
  columns: (tenant: string | null, boardId: string) => ['boards', tenant, 'columns', boardId] as const,
  members: (tenant: string | null, boardId: string) => ['boards', tenant, 'members', boardId] as const,
  candidateSearches: (tenant: string | null, boardId: string) => ['boards', tenant, 'candidates', boardId] as const,
  candidates: (tenant: string | null, boardId: string, search: string) => ['boards', tenant, 'candidates', boardId, search] as const,
  boardTickets: (tenant: string | null, boardId: string) => ['boards', tenant, 'tickets', boardId] as const,
  tickets: (tenant: string | null, boardId: string, columnId: string) => ['boards', tenant, 'tickets', boardId, columnId] as const,
  version: (tenant: string | null, boardId: string) => ['boards', tenant, 'version', boardId] as const,
  boardTicketDetails: (tenant: string | null, boardId: string) => ['boards', tenant, 'ticket', boardId] as const,
  ticket: (tenant: string | null, boardId: string, ticketId: string) => ['boards', tenant, 'ticket', boardId, ticketId] as const,
  boardComments: (tenant: string | null, boardId: string) => ['boards', tenant, 'comments', boardId] as const,
  comments: (tenant: string | null, boardId: string, ticketId: string) => ['boards', tenant, 'comments', boardId, ticketId] as const,
  mentions: (tenant: string | null, boardId: string, kind: 'user' | 'all', search: string) => ['boards', tenant, 'mentions', boardId, kind, search] as const,
}

type SignalContext = { readonly signal: AbortSignal }
type PageContext = { readonly pageParam: string | null; readonly signal: AbortSignal }

export function boardsStatusOptions(tenant: string | null) {
  return {
    queryKey: boardKeys.status(tenant),
    queryFn: ({ signal }: SignalContext) => fetchBoardsStatus(signal),
    enabled: tenant !== null,
    retry: false,
  }
}

export function boardOptions(tenant: string | null, boardId: string) {
  return {
    queryKey: boardKeys.board(tenant, boardId),
    queryFn: ({ signal }: SignalContext) => fetchBoard(boardId, signal),
    enabled: tenant !== null,
    retry: false,
  }
}

export function boardColumnsOptions(tenant: string | null, boardId: string, enabled = true) {
  return {
    queryKey: boardKeys.columns(tenant, boardId),
    queryFn: ({ signal }: SignalContext) => fetchBoardColumns(boardId, signal),
    enabled: enabled && tenant !== null,
    retry: false,
  }
}

/** The board's people, read fresh each time a settings dialog opens. */
export function boardMembersOptions(tenant: string | null, boardId: string, enabled = true) {
  return {
    queryKey: boardKeys.members(tenant, boardId),
    initialPageParam: null,
    queryFn: ({ pageParam, signal }: PageContext) => fetchBoardMembersPage(boardId, { cursor: pageParam, signal }),
    getNextPageParam: (page: BoardMembersPageOut) => page.next_cursor ?? undefined,
    enabled: enabled && tenant !== null,
    retry: false,
    staleTime: 0,
  }
}

/** People who could join the board, matching `search` (already trimmed and settled by the caller). The previous search stays on screen while the next one loads. */
export function boardCandidatesOptions(tenant: string | null, boardId: string, search: string, enabled: boolean) {
  return {
    queryKey: boardKeys.candidates(tenant, boardId, search),
    initialPageParam: null,
    queryFn: ({ pageParam, signal }: PageContext) => fetchBoardCandidatesPage(boardId, { search, cursor: pageParam, signal }),
    getNextPageParam: (page: BoardCandidatesPageOut) => page.next_cursor ?? undefined,
    placeholderData: keepPreviousData,
    enabled: enabled && tenant !== null,
    retry: false,
    staleTime: 0,
  }
}

/** Each person once, first copy wins: a page boundary can repeat a row when people are added or removed between reads. */
export function distinctPeople<Person extends { readonly user_id: string }>(
  pages: readonly { readonly items: readonly Person[] }[] | undefined,
): Person[] {
  const seen = new Set<string>()
  return (pages ?? []).flatMap((page) => page.items.filter((person) => {
    if (seen.has(person.user_id)) return false
    seen.add(person.user_id)
    return true
  }))
}

/** Organization admins and board admins manage a board's people and columns; board members only work on tickets. */
export function canManageBoard(access: BoardAccess): boolean {
  return access === 'org_admin' || access === 'board_admin'
}

/** A board admin cannot remove an admin row; only an organization admin can (the engine answers 403 `board_admin_protected` otherwise). */
export function canRemoveMember(viewer: BoardAccess, row: BoardRole): boolean {
  return viewer === 'org_admin' || (viewer === 'board_admin' && row === 'member')
}
