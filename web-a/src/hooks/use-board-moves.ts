import { announce } from '@atlaskit/pragmatic-drag-and-drop-live-region'
import { InfiniteQueryObserver, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { toast } from 'sonner'

import { moveTicketOptions } from '@/hooks/board-ticket-options'
import { useAuth } from '@/hooks/use-auth'
import { useSessionMutation } from '@/hooks/use-session-mutation'
import { useStableCallback } from '@/hooks/use-stable-callback'
import { useTranslation } from '@/hooks/use-translation'
import { adminSession } from '@/lib/admin-session'
import { distinctTickets, dropPlan, planMove, type BoardMove, type ColumnPages, type MovePlan } from '@/lib/board-ordering'
import type { ColumnDrop, TicketDrag } from '@/lib/board-drag'
import { boardTicketsOptions } from '@/lib/board-tickets-query'
import type { BoardTicketCardOut, BoardTicketOut } from '@/lib/board-tickets-api'
import type { VersionStore } from '@/lib/board-versions'
import type { BoardColumnOut } from '@/lib/boards-api'
import { boardFailureMessage } from '@/lib/boards-messages'
import { boardKeys } from '@/lib/boards-query'
import { runOwned } from '@/lib/session-policy'

/** The card control that is to take keyboard focus once it is on screen in `columnId`'s list: the move menu's button after a move, the card's own button after its window closes. */
export type FocusRequest = { readonly ticketId: string; readonly columnId: string; readonly part: 'move' | 'open' }

/**
 * Passed by a caller that keeps keyboard focus itself (the ticket window): no focus is asked for on a card, and the caller
 * hears how the move ended. `onFailed` gets null when there was nothing to move.
 */
export type MoveReport = { readonly onSaved: (ticket: BoardTicketOut) => void; readonly onFailed: (error: unknown) => void }

/** Where a card sits in its column's loaded tickets, and whether more are still to load. */
export type TicketPosition = { readonly index: number; readonly count: number; readonly more: boolean }

type Args = {
  readonly tenant: string | null
  readonly boardId: string
  readonly columns: readonly BoardColumnOut[]
  readonly versions: VersionStore
}

const MAX_PAGES = 200

// Moves that need the whole of a column (its end, or a count) read every remaining page first.
const NEEDS_WHOLE_COLUMN = new Set<BoardMove['kind']>(['down', 'bottom', 'column'])

async function loadAllPages(client: QueryClient, { tenant, boardId, versions }: Args, columnId: string) {
  const observer = new InfiniteQueryObserver(client, boardTicketsOptions(tenant, boardId, columnId, versions))
  let result = observer.getCurrentResult()
  for (let pages = 0; (result.data === undefined || result.hasNextPage) && pages < MAX_PAGES; pages += 1) {
    result = await observer.fetchNextPage()
    if (result.isError) throw result.error
  }
}

export function useBoardMoves(args: Args) {
  const { t } = useTranslation()
  const client = useQueryClient()
  const { owner } = useAuth()
  const { tenant, boardId, columns, versions } = args
  const mutation = useSessionMutation(moveTicketOptions(client, tenant, boardId, versions))
  const [focusRequest, setFocusRequest] = useState<FocusRequest | null>(null)

  const pagesOf = (columnId: string) => client.getQueryData<ColumnPages>(boardKeys.tickets(tenant, boardId, columnId))
  const idsOf = (columnId: string) => distinctTickets(pagesOf(columnId)?.pages).map((ticket) => ticket.id)

  const positionOf = useStableCallback((ticket: BoardTicketCardOut): TicketPosition => {
    const ids = idsOf(ticket.column_id)
    return { index: ids.indexOf(ticket.id), count: ids.length, more: pagesOf(ticket.column_id)?.pages.at(-1)?.next_cursor != null }
  })

  const submit = useStableCallback((ticket: BoardTicketCardOut, plan: MovePlan, report?: MoveReport) => {
    const complete = pagesOf(plan.toColumnId)?.pages.at(-1)?.next_cursor == null
    const column = columns.find((entry) => entry.id === plan.toColumnId)?.name ?? ''
    if (report === undefined) setFocusRequest({ ticketId: ticket.id, columnId: plan.toColumnId, part: 'move' })
    // Awaited rather than given callbacks: two moves can be on their way at once, and only the later one's callbacks would run.
    mutation.mutateAsync(
      { ticketId: ticket.id, fromColumnId: ticket.column_id, toColumnId: plan.toColumnId, afterId: plan.afterId, expectedVersion: ticket.version },
    ).then(
      ({ ticket: saved }) => {
        const values = { title: ticket.title, column, position: plan.position, count: plan.count }
        announce(complete
          ? t('Moved "{title}" to {column}, position {position} of {count}', values)
          : t('Moved "{title}" to {column}, position {position}', values))
        report?.onSaved(saved)
      },
      (error: unknown) => {
        // A session that has since been replaced has nothing left to be told.
        if (!adminSession.isCurrent(owner)) return
        if (report === undefined) setFocusRequest({ ticketId: ticket.id, columnId: ticket.column_id, part: 'move' })
        toast.error(boardFailureMessage(error, 'move-ticket', t))
        report?.onFailed(error)
      },
    )
  })

  /** The menu's moves, which stand in for dragging, and the window's change of status. */
  const moveTicket = useStableCallback(async (ticket: BoardTicketCardOut, move: BoardMove, report?: MoveReport) => {
    if (NEEDS_WHOLE_COLUMN.has(move.kind)) {
      try {
        await runOwned(adminSession, owner, () => loadAllPages(client, args, move.kind === 'column' ? move.columnId : ticket.column_id))
      } catch (error) {
        if (!adminSession.isCurrent(owner)) return
        toast.error(boardFailureMessage(error, 'load-tickets', t))
        report?.onFailed(error)
        return
      }
    }
    const ids = Object.fromEntries(columns.map((column) => [column.id, idsOf(column.id)]))
    const plan = planMove(move, { id: ticket.id, columnId: ticket.column_id }, ids)
    if (plan === null) report?.onFailed(null)
    else submit(ticket, plan, report)
  })

  /** A card dropped on a column by the pointer. */
  const dropTicket = useStableCallback((drag: TicketDrag, drop: ColumnDrop) => {
    const ticket = distinctTickets(pagesOf(drag.columnId)?.pages).find((entry) => entry.id === drag.ticketId)
    const plan = dropPlan(drop.columnId, idsOf(drop.columnId), drag.ticketId, drop.afterId)
    if (ticket !== undefined && plan !== null) submit(ticket, plan)
  })

  return { moveTicket, dropTicket, positionOf, focusRequest, requestFocus: setFocusRequest, clearFocusRequest: () => setFocusRequest(null) }
}
