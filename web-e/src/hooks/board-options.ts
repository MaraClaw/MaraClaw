import type { QueryClient } from '@tanstack/react-query'

import {
  addBoardMember, boardFailure, createBoardColumn, deleteBoardColumn, moveBoardColumn, removeBoardMember, renameBoardColumn,
  type BoardsStatusOut,
} from '../lib/boards-api.ts'
import { boardKeys } from '../lib/boards-query.ts'

// A refusal means what the page shows is out of date: boards turned off, the board gone, or the columns reordered.
export function refreshAfterRefusal(client: QueryClient, tenant: string | null, boardId: string) {
  return (error: Error) => {
    switch (boardFailure(error).code) {
      case 'boards_disabled':
        client.setQueryData<BoardsStatusOut>(boardKeys.status(tenant), (status) => status && { ...status, enabled: false })
        return
      case 'not_found':
        void client.invalidateQueries({ queryKey: boardKeys.all(tenant) })
        return
      case 'invalid_after_column':
      case 'invalid_column':
        void client.invalidateQueries({ queryKey: boardKeys.columns(tenant, boardId) })
        return
      default:
    }
  }
}

function peopleMutation<Variables, Data>(
  client: QueryClient, tenant: string | null, boardId: string, mutationFn: (variables: Variables) => Promise<Data>,
) {
  return {
    mutationFn,
    retry: false,
    onSuccess: () => Promise.all([
      client.invalidateQueries({ queryKey: boardKeys.members(tenant, boardId) }),
      client.invalidateQueries({ queryKey: boardKeys.candidateSearches(tenant, boardId) }),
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
