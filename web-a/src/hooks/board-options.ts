import { infiniteQueryOptions, keepPreviousData, queryOptions, type QueryClient } from '@tanstack/react-query'

import {
  addBoardMember, boardFailure, createBoard, createBoardColumn, deleteBoard, deleteBoardColumn, fetchBoardAdmins, fetchBoardCandidatesPage,
  fetchBoardsStatus, moveBoardColumn, removeBoardMember, renameBoard, renameBoardColumn, setBoardAdmins,
  type BoardsStatusOut,
} from '../lib/boards-api.ts'
import { boardKeys } from '../lib/boards-query.ts'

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

// A refusal means what the page shows is out of date: boards turned off, the limit moved, the board gone, or the columns reordered.
export function refreshAfterRefusal(client: QueryClient, tenant: string | null, boardId?: string) {
  return (error: Error) => {
    switch (boardFailure(error).code) {
      case 'boards_disabled':
        markBoardsDisabled(client, tenant)
        return
      case 'board_limit_reached':
        void client.invalidateQueries({ queryKey: boardKeys.status(tenant) })
        return
      case 'not_found':
        void client.invalidateQueries({ queryKey: boardKeys.tenant(tenant) })
        return
      case 'invalid_after_column':
      case 'invalid_column':
        if (boardId !== undefined) void client.invalidateQueries({ queryKey: boardKeys.columns(tenant, boardId) })
        return
      default:
    }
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

function peopleMutation<Variables, Data>(
  client: QueryClient, tenant: string | null, boardId: string, mutationFn: (variables: Variables) => Promise<Data>,
) {
  return {
    mutationFn,
    retry: false,
    onSuccess: () => Promise.all([
      client.invalidateQueries({ queryKey: boardKeys.members(tenant, boardId) }),
      client.invalidateQueries({ queryKey: boardKeys.addableSearches(tenant, boardId) }),
    ]),
    onError: refreshAfterRefusal(client, tenant, boardId),
  }
}

function columnMutation<Variables, Data>(
  client: QueryClient, tenant: string | null, boardId: string, mutationFn: (variables: Variables) => Promise<Data>,
) {
  return {
    mutationFn,
    retry: false,
    onSuccess: () => client.invalidateQueries({ queryKey: boardKeys.columns(tenant, boardId) }),
    onError: refreshAfterRefusal(client, tenant, boardId),
  }
}

export function addBoardMemberOptions(client: QueryClient, tenant: string | null, boardId: string) {
  return peopleMutation(client, tenant, boardId, (userId: string) => addBoardMember(boardId, userId))
}

export function removeBoardMemberOptions(client: QueryClient, tenant: string | null, boardId: string) {
  return peopleMutation(client, tenant, boardId, (userId: string) => removeBoardMember(boardId, userId))
}

export function createColumnOptions(client: QueryClient, tenant: string | null, boardId: string) {
  return columnMutation(client, tenant, boardId, (name: string) => createBoardColumn(boardId, name))
}

export function renameColumnOptions(client: QueryClient, tenant: string | null, boardId: string) {
  return columnMutation(client, tenant, boardId, ({ columnId, name }: { readonly columnId: string; readonly name: string }) =>
    renameBoardColumn(boardId, columnId, name))
}

export function moveColumnOptions(client: QueryClient, tenant: string | null, boardId: string) {
  return columnMutation(client, tenant, boardId, ({ columnId, afterId }: { readonly columnId: string; readonly afterId: string | null }) =>
    moveBoardColumn(boardId, columnId, afterId))
}

export function deleteColumnOptions(client: QueryClient, tenant: string | null, boardId: string) {
  return columnMutation(client, tenant, boardId, ({ columnId, moveTo }: { readonly columnId: string; readonly moveTo?: string }) =>
    deleteBoardColumn(boardId, columnId, moveTo))
}
