import type { QueryClient } from '@tanstack/react-query'

import {
  fetchBoardTicket, fetchBoardVersion, fetchColumnTicketsPage, fetchMentionCandidates, fetchTicketCommentsPage,
  type BoardCommentsPageOut, type BoardTicketsPageOut,
} from './board-tickets-api.ts'
import { boardVersionInterval, isStaleRead, notePageRead, observeVersion, type VersionStore } from './board-versions.ts'
import { boardKeys } from './boards-query.ts'
import { browserPollEnvironment } from './poll-policy.ts'

type SignalContext = { readonly signal: AbortSignal }
type PageContext = { readonly pageParam: string | null; readonly signal: AbortSignal }

/** A read that shows the board as it was before this tab's own latest change. */
export class StaleBoardReadError extends Error {
  constructor() {
    super('The board answered with a version older than a change made in this tab.')
    this.name = 'StaleBoardReadError'
  }
}

const STALE_RETRIES = 3
const STALE_RETRY_MS = 300

/** One column's tickets, page after page by cursor. A page older than this tab's own latest write is thrown away and read again (the write may not be visible to that read yet). */
export function boardTicketsOptions(tenant: string | null, boardId: string, columnId: string, versions: VersionStore) {
  return {
    queryKey: boardKeys.tickets(tenant, boardId, columnId),
    initialPageParam: null,
    queryFn: async ({ pageParam, signal }: PageContext): Promise<BoardTicketsPageOut> => {
      const page = await fetchColumnTicketsPage(boardId, columnId, { cursor: pageParam, signal })
      if (isStaleRead(versions.read(), page.board_version)) throw new StaleBoardReadError()
      versions.apply((tracker) => notePageRead(tracker, page.board_version))
      return page
    },
    getNextPageParam: (page: BoardTicketsPageOut) => page.next_cursor ?? undefined,
    enabled: tenant !== null,
    retry: (failureCount: number, error: Error) => error instanceof StaleBoardReadError && failureCount < STALE_RETRIES,
    retryDelay: STALE_RETRY_MS,
  }
}

/** The board's change counter, read every ten to fifteen seconds. A newer version than the tab has seen means someone else changed the board: its columns, every loaded page of their tickets, the open ticket and its comments are read again from the top. */
export function boardVersionOptions(client: QueryClient, tenant: string | null, boardId: string, versions: VersionStore) {
  return {
    queryKey: boardKeys.version(tenant, boardId),
    queryFn: async ({ signal }: SignalContext): Promise<number> => {
      const { version } = await fetchBoardVersion(boardId, signal)
      const verdict = observeVersion(versions.read(), version)
      versions.apply(() => verdict.next)
      if (verdict.action === 'refresh') {
        void client.invalidateQueries({ queryKey: boardKeys.columns(tenant, boardId) })
        void client.invalidateQueries({ queryKey: boardKeys.boardTickets(tenant, boardId) })
        void client.invalidateQueries({ queryKey: boardKeys.boardTicketDetails(tenant, boardId) })
        void client.invalidateQueries({ queryKey: boardKeys.boardComments(tenant, boardId) })
      }
      return version
    },
    enabled: tenant !== null,
    retry: false,
    refetchInterval: boardVersionInterval(browserPollEnvironment),
    refetchIntervalInBackground: true,
    refetchOnWindowFocus: true,
  }
}

export function boardTicketOptions(tenant: string | null, boardId: string, ticketId: string) {
  return {
    queryKey: boardKeys.ticket(tenant, boardId, ticketId),
    queryFn: ({ signal }: SignalContext) => fetchBoardTicket(boardId, ticketId, signal),
    enabled: tenant !== null,
    retry: false,
  }
}

/** A ticket's comments, oldest first. */
export function ticketCommentsOptions(tenant: string | null, boardId: string, ticketId: string, enabled = true) {
  return {
    queryKey: boardKeys.comments(tenant, boardId, ticketId),
    initialPageParam: null,
    queryFn: ({ pageParam, signal }: PageContext) => fetchTicketCommentsPage(boardId, ticketId, { cursor: pageParam, signal }),
    getNextPageParam: (page: BoardCommentsPageOut) => page.next_cursor ?? undefined,
    enabled: enabled && tenant !== null,
    retry: false,
  }
}

/** People (and agents, for 'all') that match `search` (already trimmed and settled by the caller). A search that is no longer wanted is aborted with its query. */
export function mentionCandidatesOptions(tenant: string | null, boardId: string, kind: 'user' | 'all', search: string, enabled: boolean) {
  return {
    queryKey: boardKeys.mentions(tenant, boardId, kind, search),
    queryFn: ({ signal }: SignalContext) => fetchMentionCandidates(boardId, { search, kind, signal }),
    enabled: enabled && tenant !== null,
    retry: false,
  }
}
