import { keepPreviousData } from '@tanstack/react-query'

import {
  fetchBoard, fetchBoardCandidatesPage, fetchBoardColumns, fetchBoardMembersPage,
  type BoardAccess, type BoardCandidatesPageOut, type BoardMembersPageOut, type BoardRole,
} from './boards-api.ts'

/** Every board cache entry is filed under the tenant, so a switch of organization never reads another's boards. */
export const boardKeys = {
  tenant: (tenant: string | null) => ['admin-boards', tenant] as const,
  status: (tenant: string | null) => ['admin-boards', tenant, 'status'] as const,
  admins: (tenant: string | null, boardId: string) => ['admin-boards', tenant, 'admins', boardId] as const,
  candidates: (tenant: string | null, boardId: string, search: string) => ['admin-boards', tenant, 'candidates', boardId, search] as const,
  members: (tenant: string | null, boardId: string) => ['admin-boards', tenant, 'members', boardId] as const,
  // The add-people list leaves the board's members out, so it is filed apart from the admins picker's candidates.
  addableSearches: (tenant: string | null, boardId: string) => ['admin-boards', tenant, 'addable', boardId] as const,
  addable: (tenant: string | null, boardId: string, search: string) => ['admin-boards', tenant, 'addable', boardId, search] as const,
  board: (tenant: string | null, boardId: string) => ['admin-boards', tenant, 'board', boardId] as const,
  columns: (tenant: string | null, boardId: string) => ['admin-boards', tenant, 'columns', boardId] as const,
  boardTickets: (tenant: string | null, boardId: string) => ['admin-boards', tenant, 'tickets', boardId] as const,
  tickets: (tenant: string | null, boardId: string, columnId: string) => ['admin-boards', tenant, 'tickets', boardId, columnId] as const,
  version: (tenant: string | null, boardId: string) => ['admin-boards', tenant, 'version', boardId] as const,
  boardTicketDetails: (tenant: string | null, boardId: string) => ['admin-boards', tenant, 'ticket', boardId] as const,
  ticket: (tenant: string | null, boardId: string, ticketId: string) => ['admin-boards', tenant, 'ticket', boardId, ticketId] as const,
  boardComments: (tenant: string | null, boardId: string) => ['admin-boards', tenant, 'comments', boardId] as const,
  comments: (tenant: string | null, boardId: string, ticketId: string) => ['admin-boards', tenant, 'comments', boardId, ticketId] as const,
  mentions: (tenant: string | null, boardId: string, kind: 'user' | 'all', search: string) => ['admin-boards', tenant, 'mentions', boardId, kind, search] as const,
}

type SignalContext = { readonly signal: AbortSignal }
type PageContext = { readonly pageParam: string | null; readonly signal: AbortSignal }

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

/** The board's people, read fresh each time a settings section opens. */
export function boardMembersOptions(tenant: string | null, boardId: string, enabled = true) {
  return {
    queryKey: boardKeys.members(tenant, boardId),
    initialPageParam: null,
    queryFn: ({ pageParam, signal }: PageContext) => fetchBoardMembersPage(boardId, pageParam, signal),
    getNextPageParam: (page: BoardMembersPageOut) => page.next_cursor ?? undefined,
    enabled: enabled && tenant !== null,
    retry: false,
    staleTime: 0,
  }
}

/** People who could join the board (its members left out), matching `search` (already trimmed and settled by the caller). The previous search stays on screen while the next one loads. */
export function boardAddableOptions(tenant: string | null, boardId: string, search: string, enabled: boolean) {
  return {
    queryKey: boardKeys.addable(tenant, boardId, search),
    initialPageParam: null,
    queryFn: ({ pageParam, signal }: PageContext) => fetchBoardCandidatesPage(boardId, search, pageParam, signal, false),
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
