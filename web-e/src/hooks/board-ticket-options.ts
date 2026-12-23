import type { QueryClient } from '@tanstack/react-query'

import {
  appendTicket, insertTicket, removeTicket, replaceTicket, ticketCard, type ColumnPages,
} from '../lib/board-ordering.ts'
import {
  DEFAULT_TICKET_PRIORITY, DEFAULT_TICKET_TYPE, type BoardTicketPriority, type BoardTicketType,
} from '../lib/board-ticket-kinds.ts'
import {
  createBoardComment, createBoardTicket, deleteBoardComment, deleteBoardTicket, moveBoardTicket, patchBoardComment, patchBoardTicket,
  type BoardTicketAssigneeOut, type BoardTicketCardOut, type BoardTicketMoveOut, type BoardTicketWriteOut, type MentionRefIn, type TicketPatch,
} from '../lib/board-tickets-api.ts'
import { noteOwnWrite, type VersionStore } from '../lib/board-versions.ts'
import { boardFailure } from '../lib/boards-api.ts'
import { boardKeys } from '../lib/boards-query.ts'
import { refreshAfterRefusal } from './board-options.ts'

type Snapshots = Readonly<Record<string, ColumnPages | undefined>>

const distinct = (ids: readonly string[]) => [...new Set(ids)]

// A change starts: whatever the board poll, a column read or a read of the changed ticket is fetching shows the board from before it, so it is cancelled.
async function cancelReads(client: QueryClient, tenant: string | null, boardId: string, columnIds: readonly string[], ticketId?: string) {
  await Promise.all([
    client.cancelQueries({ queryKey: boardKeys.version(tenant, boardId) }),
    ticketId === undefined ? undefined : client.cancelQueries({ queryKey: boardKeys.ticket(tenant, boardId, ticketId) }),
    ...distinct(columnIds).map((columnId) => client.cancelQueries({ queryKey: boardKeys.tickets(tenant, boardId, columnId) })),
  ])
}

function snapshot(client: QueryClient, tenant: string | null, boardId: string, columnIds: readonly string[]): Snapshots {
  return Object.fromEntries(distinct(columnIds).map((columnId) => [columnId, client.getQueryData<ColumnPages>(boardKeys.tickets(tenant, boardId, columnId))]))
}

function restore(client: QueryClient, tenant: string | null, boardId: string, snapshots: Snapshots | undefined) {
  for (const [columnId, pages] of Object.entries(snapshots ?? {})) client.setQueryData(boardKeys.tickets(tenant, boardId, columnId), pages)
}

function refreshColumns(client: QueryClient, tenant: string | null, boardId: string, columnIds: readonly string[]) {
  for (const columnId of distinct(columnIds)) void client.invalidateQueries({ queryKey: boardKeys.tickets(tenant, boardId, columnId) })
}

function editColumn(client: QueryClient, tenant: string | null, boardId: string, columnId: string, edit: (pages: ColumnPages) => ColumnPages) {
  client.setQueryData<ColumnPages>(boardKeys.tickets(tenant, boardId, columnId), (pages) => pages && edit(pages))
}

function withoutVersion({ board_version: boardVersion, ...ticket }: BoardTicketWriteOut) {
  return { ticket, boardVersion }
}

// Someone else changed the ticket first: take their copy as the truth, wherever it now lives, and read the columns it touches again.
function adoptServerTicket(
  client: QueryClient, tenant: string | null, boardId: string, versions: VersionStore, columnIds: readonly string[], error: unknown,
): boolean {
  const failure = boardFailure(error)
  if (failure.code !== 'ticket_version_conflict') return false
  const card = ticketCard(failure.ticket)
  versions.apply((tracker) => noteOwnWrite(tracker, failure.board_version))
  client.setQueryData(boardKeys.ticket(tenant, boardId, card.id), failure.ticket)
  for (const columnId of distinct(columnIds)) {
    editColumn(client, tenant, boardId, columnId, (pages) => (columnId === card.column_id ? replaceTicket(pages, card) : removeTicket(pages, card.id)))
  }
  refreshColumns(client, tenant, boardId, [...columnIds, card.column_id])
  return true
}

export type MoveVariables = {
  readonly ticketId: string
  readonly fromColumnId: string
  readonly toColumnId: string
  /** The ticket this one ends up behind in the target column; null puts it first. */
  readonly afterId: string | null
  readonly expectedVersion: number
}

function applyMove(client: QueryClient, tenant: string | null, boardId: string, move: MoveVariables) {
  const source = client.getQueryData<ColumnPages>(boardKeys.tickets(tenant, boardId, move.fromColumnId))
  const card = source?.pages.flatMap((page) => page.items).find((item) => item.id === move.ticketId)
  if (source === undefined || card === undefined) return
  const lifted = removeTicket(source, move.ticketId)
  if (move.fromColumnId === move.toColumnId) {
    client.setQueryData(boardKeys.tickets(tenant, boardId, move.fromColumnId), insertTicket(lifted, card, move.afterId))
    return
  }
  client.setQueryData(boardKeys.tickets(tenant, boardId, move.fromColumnId), lifted)
  editColumn(client, tenant, boardId, move.toColumnId, (pages) => insertTicket(pages, { ...card, column_id: move.toColumnId }, move.afterId))
}

/** The card is moved in the cache before the server answers: the two columns are snapshotted, restored on any refusal, and read again once it is settled. */
export function moveTicketOptions(client: QueryClient, tenant: string | null, boardId: string, versions: VersionStore) {
  return {
    mutationFn: (move: MoveVariables) => moveBoardTicket(boardId, move.ticketId, {
      toColumnId: move.toColumnId, afterId: move.afterId, expectedVersion: move.expectedVersion,
    }),
    retry: false,
    onMutate: async (move: MoveVariables): Promise<Snapshots> => {
      const columns = [move.fromColumnId, move.toColumnId]
      await cancelReads(client, tenant, boardId, columns, move.ticketId)
      const saved = snapshot(client, tenant, boardId, columns)
      applyMove(client, tenant, boardId, move)
      return saved
    },
    onSuccess: ({ ticket, board_version: boardVersion }: BoardTicketMoveOut, move: MoveVariables) => {
      versions.apply((tracker) => noteOwnWrite(tracker, boardVersion))
      client.setQueryData(boardKeys.ticket(tenant, boardId, ticket.id), ticket)
      editColumn(client, tenant, boardId, move.toColumnId, (pages) => replaceTicket(pages, ticketCard(ticket)))
    },
    onError: (error: Error, move: MoveVariables, saved: Snapshots | undefined) => {
      restore(client, tenant, boardId, saved)
      if (!adoptServerTicket(client, tenant, boardId, versions, [move.fromColumnId, move.toColumnId], error)) refreshAfterRefusal(client, tenant, boardId)(error)
    },
    onSettled: (_data: BoardTicketMoveOut | undefined, _error: Error | null, move: MoveVariables) => {
      refreshColumns(client, tenant, boardId, [move.fromColumnId, move.toColumnId])
    },
  }
}

export type CreateVariables = {
  readonly id: string
  readonly columnId: string
  readonly title: string
  readonly description?: string
  /** Every person the description names. */
  readonly mentions?: readonly MentionRefIn[]
  /** Shown on the card until the server answers with its own copy; only its id goes to the server. */
  readonly assignee?: BoardTicketAssigneeOut
  /** Shown on the card until the server answers with its own copy. */
  readonly authorName: string
  /** Left out, the engine gives the ticket its default. */
  readonly type?: BoardTicketType
  readonly priority?: BoardTicketPriority
}

/** A new ticket joins the bottom of its column at once when the column is fully loaded; otherwise it appears once the server has placed it. */
export function createTicketOptions(client: QueryClient, tenant: string | null, boardId: string, versions: VersionStore) {
  return {
    mutationFn: ({ id, columnId, title, description, mentions, assignee, type, priority }: CreateVariables) => createBoardTicket(boardId, {
      id, columnId, title,
      ...(description === undefined ? {} : { description }),
      ...(mentions === undefined ? {} : { mentions }),
      ...(assignee === undefined ? {} : { assigneeId: assignee.id }),
      ...(type === undefined ? {} : { type }),
      ...(priority === undefined ? {} : { priority }),
    }),
    retry: false,
    onMutate: async (input: CreateVariables): Promise<Snapshots> => {
      await cancelReads(client, tenant, boardId, [input.columnId])
      const saved = snapshot(client, tenant, boardId, [input.columnId])
      const loaded = saved[input.columnId]
      if (loaded !== undefined && loaded.pages.at(-1)?.next_cursor === null) {
        const now = new Date().toISOString()
        // The engine numbers a ticket when it stores it, so this card has no number (0) until the answer arrives.
        const card: BoardTicketCardOut = {
          id: input.id, column_id: input.columnId, number: 0, type: input.type ?? DEFAULT_TICKET_TYPE, priority: input.priority ?? DEFAULT_TICKET_PRIORITY,
          title: input.title, assignee: input.assignee ?? null, author_name: input.authorName, version: 1, created_at: now, updated_at: now,
        }
        editColumn(client, tenant, boardId, input.columnId, (pages) => appendTicket(pages, card))
      }
      return saved
    },
    onSuccess: (data: BoardTicketWriteOut, input: CreateVariables) => {
      const { ticket, boardVersion } = withoutVersion(data)
      versions.apply((tracker) => noteOwnWrite(tracker, boardVersion))
      client.setQueryData(boardKeys.ticket(tenant, boardId, ticket.id), ticket)
      editColumn(client, tenant, boardId, input.columnId, (pages) => replaceTicket(pages, ticketCard(ticket)))
    },
    onError: (error: Error, _input: CreateVariables, saved: Snapshots | undefined) => {
      restore(client, tenant, boardId, saved)
      refreshAfterRefusal(client, tenant, boardId)(error)
    },
    onSettled: (_data: BoardTicketWriteOut | undefined, _error: Error | null, input: CreateVariables) => {
      refreshColumns(client, tenant, boardId, [input.columnId])
    },
  }
}

export type UpdateVariables = { readonly ticketId: string; readonly columnId: string; readonly patch: TicketPatch }

export function updateTicketOptions(client: QueryClient, tenant: string | null, boardId: string, versions: VersionStore) {
  return {
    mutationFn: ({ ticketId, patch }: UpdateVariables) => patchBoardTicket(boardId, ticketId, patch),
    retry: false,
    onMutate: ({ columnId, ticketId }: UpdateVariables) => cancelReads(client, tenant, boardId, [columnId], ticketId),
    onSuccess: (data: BoardTicketWriteOut, { columnId }: UpdateVariables) => {
      const { ticket, boardVersion } = withoutVersion(data)
      versions.apply((tracker) => noteOwnWrite(tracker, boardVersion))
      client.setQueryData(boardKeys.ticket(tenant, boardId, ticket.id), ticket)
      editColumn(client, tenant, boardId, columnId, (pages) => replaceTicket(pages, ticketCard(ticket)))
    },
    onError: (error: Error, { columnId }: UpdateVariables) => {
      if (!adoptServerTicket(client, tenant, boardId, versions, [columnId], error)) refreshAfterRefusal(client, tenant, boardId)(error)
    },
  }
}

export type DeleteVariables = { readonly ticketId: string; readonly columnId: string }

// A delete answers no version, so the next poll may read the change as someone else's and refresh the columns once.
export function deleteTicketOptions(client: QueryClient, tenant: string | null, boardId: string) {
  return {
    mutationFn: ({ ticketId }: DeleteVariables) => deleteBoardTicket(boardId, ticketId),
    retry: false,
    onMutate: async ({ ticketId, columnId }: DeleteVariables): Promise<Snapshots> => {
      await cancelReads(client, tenant, boardId, [columnId])
      const saved = snapshot(client, tenant, boardId, [columnId])
      editColumn(client, tenant, boardId, columnId, (pages) => removeTicket(pages, ticketId))
      return saved
    },
    onSuccess: (_data: void, { ticketId }: DeleteVariables) => {
      client.removeQueries({ queryKey: boardKeys.ticket(tenant, boardId, ticketId) })
      client.removeQueries({ queryKey: boardKeys.comments(tenant, boardId, ticketId) })
    },
    onError: (error: Error, _vars: DeleteVariables, saved: Snapshots | undefined) => {
      restore(client, tenant, boardId, saved)
      refreshAfterRefusal(client, tenant, boardId)(error)
    },
    onSettled: (_data: void | undefined, _error: Error | null, { columnId }: DeleteVariables) => {
      refreshColumns(client, tenant, boardId, [columnId])
    },
  }
}

export type CreateCommentVariables = {
  readonly ticketId: string
  readonly id: string
  readonly body: string
  readonly mentions: readonly MentionRefIn[]
}
export type PatchCommentVariables = { readonly ticketId: string; readonly commentId: string; readonly body: string; readonly mentions: readonly MentionRefIn[] }
export type DeleteCommentVariables = { readonly ticketId: string; readonly commentId: string }

function refreshComments(client: QueryClient, tenant: string | null, boardId: string, ticketId: string) {
  void client.invalidateQueries({ queryKey: boardKeys.comments(tenant, boardId, ticketId) })
}

const cancelPoll = (client: QueryClient, tenant: string | null, boardId: string) => client.cancelQueries({ queryKey: boardKeys.version(tenant, boardId) })

export function createCommentOptions(client: QueryClient, tenant: string | null, boardId: string, versions: VersionStore) {
  return {
    mutationFn: ({ ticketId, id, body, mentions }: CreateCommentVariables) => createBoardComment(boardId, ticketId, { id, body, mentions }),
    retry: false,
    onMutate: () => cancelPoll(client, tenant, boardId),
    onSuccess: (data: { readonly board_version: number }) => { versions.apply((tracker) => noteOwnWrite(tracker, data.board_version)) },
    onError: refreshAfterRefusal(client, tenant, boardId),
    onSettled: (_data: unknown, _error: Error | null, { ticketId }: CreateCommentVariables) => { refreshComments(client, tenant, boardId, ticketId) },
  }
}

export function patchCommentOptions(client: QueryClient, tenant: string | null, boardId: string, versions: VersionStore) {
  return {
    mutationFn: ({ ticketId, commentId, body, mentions }: PatchCommentVariables) => patchBoardComment(boardId, ticketId, commentId, { body, mentions }),
    retry: false,
    onMutate: () => cancelPoll(client, tenant, boardId),
    onSuccess: (data: { readonly board_version: number }) => { versions.apply((tracker) => noteOwnWrite(tracker, data.board_version)) },
    onError: refreshAfterRefusal(client, tenant, boardId),
    onSettled: (_data: unknown, _error: Error | null, { ticketId }: PatchCommentVariables) => { refreshComments(client, tenant, boardId, ticketId) },
  }
}

export function deleteCommentOptions(client: QueryClient, tenant: string | null, boardId: string) {
  return {
    mutationFn: ({ ticketId, commentId }: DeleteCommentVariables) => deleteBoardComment(boardId, ticketId, commentId),
    retry: false,
    onMutate: () => cancelPoll(client, tenant, boardId),
    onError: refreshAfterRefusal(client, tenant, boardId),
    onSettled: (_data: void | undefined, _error: Error | null, { ticketId }: DeleteCommentVariables) => { refreshComments(client, tenant, boardId, ticketId) },
  }
}
