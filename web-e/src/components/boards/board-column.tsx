import { useId, useMemo } from 'react'

import { BoardRequestFailure } from '@/components/boards/board-request-failure'
import { BoardTicketComposer } from '@/components/boards/board-ticket-composer'
import { BoardTicketList } from '@/components/boards/board-ticket-list'
import { useBoardView } from '@/components/boards/board-view-context'
import { useInfiniteQuery } from '@/hooks/session-workspace'
import { useStableCallback } from '@/hooks/use-stable-callback'
import { useTranslation } from '@/hooks/use-translation'
import { distinctTickets } from '@/lib/board-ordering'
import { boardTicketsOptions } from '@/lib/board-tickets-query'
import type { BoardColumnOut } from '@/lib/boards-api'

/** One column: its name, its tickets read page after page, and the form that adds one. */
export function BoardColumn({ column }: { readonly column: BoardColumnOut }) {
  const { t: translate } = useTranslation()
  const { tenant, boardId, versions } = useBoardView()
  const tickets = useInfiniteQuery(boardTicketsOptions(tenant, boardId, column.id, versions))
  const items = useMemo(() => distinctTickets(tickets.data?.pages), [tickets.data])
  const headingId = useId()
  const { fetchNextPage } = tickets
  // The list asks again on every render until the page lands; `cancelRefetch: false` makes a repeat ask join the read in flight instead of restarting it.
  const loadMore = useStableCallback(() => { void fetchNextPage({ cancelRefetch: false }) })

  return (
    <li className="flex w-80 shrink-0 flex-col rounded-2xl bg-muted/50 p-3 sm:w-96">
      <h2 id={headingId} className="px-1 pb-3 text-sm font-medium wrap-break-word">{column.name}</h2>
      {tickets.isPending ? (
        <div className="space-y-2" role="status">
          <span className="sr-only">{translate('Loading tickets…')}</span>
          {[0, 1, 2].map((row) => <div key={row} aria-hidden className="h-20.5 rounded-sm bg-muted motion-safe:animate-pulse" />)}
        </div>
      ) : tickets.isError && items.length === 0 ? (
        <BoardRequestFailure error={tickets.error} action="load-tickets" retrying={tickets.isFetching} onRetry={() => { void tickets.refetch() }} />
      ) : (
        <BoardTicketList
          columnId={column.id} tickets={items} hasMore={tickets.hasNextPage} loadingMore={tickets.isFetchingNextPage}
          onLoadMore={loadMore} labelledBy={headingId}
          empty={<p className="px-1 py-3 text-sm text-muted-foreground">{translate('No tickets in this column yet.')}</p>}
        />
      )}
      <BoardTicketComposer column={column} />
    </li>
  )
}
