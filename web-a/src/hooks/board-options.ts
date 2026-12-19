import { infiniteQueryOptions, keepPreviousData, queryOptions, type QueryClient } from '@tanstack/react-query'

import {
  boardFailure, createBoard, deleteBoard, fetchBoardAdmins, fetchBoardCandidatesPage, fetchBoardsStatus, renameBoard, setBoardAdmins,
  type BoardsStatusOut,
} from '../lib/boards-api.ts'
import { ApiError } from '../lib/http.ts'

export const boardKeys = {
  tenant: (tenant: string | null) => ['admin-boards', tenant] as const,
  status: (tenant: string | null) => ['admin-boards', tenant, 'status'] as const,
  admins: (tenant: string | null, boardId: string) => ['admin-boards', tenant, 'admins', boardId] as const,
  candidates: (tenant: string | null, boardId: string, search: string) => ['admin-boards', tenant, 'candidates', boardId, search] as const,
}

export function boardsStatusOptions(tenant: string | null, enabled: boolean) {
  return queryOptions({
    queryKey: boardKeys.status(tenant),
    queryFn: ({ signal }) => fetchBoardsStatus(signal),
    enabled: enabled && tenant !== null,
    retry: false,
  })
}

/** The board's admins, read fresh each time the admins dialog opens. */
export function boardAdminsOptions(tenant: string | null, boardId: string, enabled: boolean) {
  return queryOptions({
    queryKey: boardKeys.admins(tenant, boardId),
    queryFn: ({ signal }) => fetchBoardAdmins(boardId, signal),
    enabled: enabled && tenant !== null,
    retry: false, staleTime: 0, gcTime: 0,
  })
}

export function boardCandidatesOptions(tenant: string | null, boardId: string, search: string, enabled: boolean) {
  return infiniteQueryOptions({
    queryKey: boardKeys.candidates(tenant, boardId, search),
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) => fetchBoardCandidatesPage(boardId, search, pageParam, signal),
    getNextPageParam: (page) => page.next_cursor,
    placeholderData: keepPreviousData,
    enabled: enabled && tenant !== null,
    retry: false, staleTime: 0, gcTime: 0,
  })
}

/** Boards turned off for the organization: the cached status says so at once, before any refetch. */
export function markBoardsDisabled(client: QueryClient, tenant: string | null) {
  client.setQueryData<BoardsStatusOut>(boardKeys.status(tenant), (status) => status && { ...status, enabled: false })
}

// A refusal means what the page shows is out of date: boards turned off, the limit moved, or the board is gone.
function refreshAfterRefusal(client: QueryClient, tenant: string | null) {
  return (error: Error) => {
    const { code } = boardFailure(error)
    if (code === 'boards_disabled') markBoardsDisabled(client, tenant)
    else if (code === 'board_limit_reached') void client.invalidateQueries({ queryKey: boardKeys.status(tenant) })
    else if (error instanceof ApiError && error.status === 404) void client.invalidateQueries({ queryKey: boardKeys.tenant(tenant) })
  }
}

function boardMutationOptions<Variables, Data>(client: QueryClient, tenant: string | null, mutationFn: (variables: Variables) => Promise<Data>) {
  return {
    mutationFn,
    retry: false,
    onSuccess: () => client.invalidateQueries({ queryKey: boardKeys.tenant(tenant) }),
    onError: refreshAfterRefusal(client, tenant),
  }
}

export function createBoardOptions(client: QueryClient, tenant: string | null) {
  return boardMutationOptions(client, tenant, createBoard)
}

export function renameBoardOptions(client: QueryClient, tenant: string | null) {
  return boardMutationOptions(client, tenant, renameBoard)
}

export function deleteBoardOptions(client: QueryClient, tenant: string | null) {
  return boardMutationOptions(client, tenant, deleteBoard)
}

export function setBoardAdminsOptions(client: QueryClient, tenant: string | null) {
  return boardMutationOptions(client, tenant, ({ boardId, userIds }: { readonly boardId: string; readonly userIds: readonly string[] }) =>
    setBoardAdmins(boardId, userIds))
}
