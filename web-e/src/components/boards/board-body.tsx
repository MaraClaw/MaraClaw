import { monitorForElements } from '@atlaskit/pragmatic-drag-and-drop/adapter/element-adapter'
import { combine } from '@atlaskit/pragmatic-drag-and-drop/combine'
import { autoScrollForElements } from '@atlaskit/pragmatic-drag-and-drop-auto-scroll/element'
import { useEffect, useMemo, useRef } from 'react'

import { BoardColumn } from '@/components/boards/board-column'
import { BoardRequestFailure } from '@/components/boards/board-request-failure'
import { BoardTicketWindow } from '@/components/boards/board-ticket-window'
import { BoardFocusContext, BoardViewContext, type BoardView } from '@/components/boards/board-view-context'
import { useBoardMoves } from '@/hooks/use-board-moves'
import { useBoardPoll } from '@/hooks/use-board-poll'
import { useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { useAuth } from '@/hooks/use-auth'
import { useStableCallback } from '@/hooks/use-stable-callback'
import { useTranslation } from '@/hooks/use-translation'
import { readColumnDrop, readTicketDrag } from '@/lib/board-drag'
import { versionStore } from '@/lib/board-versions'
import type { BoardColumnOut, BoardOut } from '@/lib/boards-api'
import { boardColumnsOptions, canManageBoard } from '@/lib/boards-query'

const NO_COLUMNS: readonly BoardColumnOut[] = []

/**
 * The board's main area: it owns the page's remaining height and its own overflow container, so a wide row of columns
 * scrolls here and never moves the page. Each column scrolls its own tickets; a ticket opens in a window. `ticketId`
 * is the open ticket (the page keeps it in the address) and `onTicketChange` opens or closes one.
 */
export function BoardBody({ board, ticketId, onTicketChange }: {
  readonly board: BoardOut
  readonly ticketId: string | null
  readonly onTicketChange: (ticketId: string | null) => void
}) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const { user } = useAuth()
  const tenant = user?.tenant_id ?? null
  const columns = useQuery(boardColumnsOptions(tenant, board.id))
  const versions = useMemo(() => versionStore(scope.client, tenant, board.id), [scope.client, tenant, board.id])
  const list = columns.data?.items ?? NO_COLUMNS
  const section = useRef<HTMLElement>(null)
  useBoardPoll(tenant, board.id, versions)
  const moves = useBoardMoves({ tenant, boardId: board.id, columns: list, versions })
  const openTicket = useStableCallback((id: string) => onTicketChange(id))
  const { dropTicket, moveTicket, positionOf, requestFocus, focusRequest, clearFocusRequest } = moves
  const userId = user?.id ?? null
  const userName = user?.display_name ?? ''

  const view = useMemo<BoardView>(() => ({
    tenant, boardId: board.id, boardName: board.name, boardKey: board.key, access: board.role, userId, userName, columns: list, versions, openTicket,
    moveTicket, positionOf, requestFocus,
  }), [tenant, board.id, board.name, board.key, board.role, userId, userName, list, versions, openTicket, moveTicket, positionOf, requestFocus])
  const focus = useMemo(() => ({ request: focusRequest, done: clearFocusRequest }), [focusRequest, clearFocusRequest])

  // Every drop lands here: a dragged card may have scrolled out of its column and unmounted, so the board, not the card, hears it.
  useEffect(() => {
    const element = section.current
    if (element === null) return
    return combine(
      monitorForElements({
        canMonitor: ({ source }) => readTicketDrag(source.data) !== null,
        onDrop: ({ source, location }) => {
          const drag = readTicketDrag(source.data)
          const drop = location.current.dropTargets.map((target) => readColumnDrop(target.data)).find((entry) => entry !== null)
          if (drag !== null && drop !== undefined) dropTicket(drag, drop)
        },
      }),
      autoScrollForElements({ element, canScroll: ({ source }) => readTicketDrag(source.data) !== null }),
    )
  }, [dropTicket])

  return (
    <BoardViewContext value={view}>
      <BoardFocusContext value={focus}>
        <section
          ref={section} aria-label={translate('Board columns')} data-board-body tabIndex={-1}
          className="min-h-0 flex-1 overflow-auto p-4 outline-none focus-visible:ring-2 focus-visible:ring-ring sm:p-6"
        >
          {columns.isPending ? (
            <div role="status" className="flex h-full items-stretch gap-3">
              <span className="sr-only">{translate('Loading columns…')}</span>
              {[0, 1, 2].map((column) => <div key={column} aria-hidden className="w-80 shrink-0 rounded-2xl bg-muted/50 motion-safe:animate-pulse sm:w-96" />)}
            </div>
          ) : columns.isError && columns.data === undefined ? (
            <BoardRequestFailure error={columns.error} action="load" retrying={columns.isFetching} onRetry={() => { void columns.refetch() }} />
          ) : list.length === 0 ? (
            <p className="max-w-prose text-sm text-muted-foreground">
              {canManageBoard(board.role)
                ? translate('This board has no columns yet. Add the first one in Board settings.')
                : translate('This board has no columns yet. A board admin sets them up.')}
            </p>
          ) : (
            <ol className="flex h-full min-h-72 items-stretch gap-3">
              {list.map((column) => <BoardColumn key={column.id} column={column} />)}
            </ol>
          )}
        </section>
        <BoardTicketWindow ticketId={ticketId} onClose={() => onTicketChange(null)} />
      </BoardFocusContext>
    </BoardViewContext>
  )
}
