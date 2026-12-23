import { dropTargetForElements } from '@atlaskit/pragmatic-drag-and-drop/adapter/element-adapter'
import { combine } from '@atlaskit/pragmatic-drag-and-drop/combine'
import { autoScrollForElements } from '@atlaskit/pragmatic-drag-and-drop-auto-scroll/element'
import { useVirtualizer } from '@tanstack/react-virtual'
import { useContext, useEffect, useRef, useState, type ReactNode } from 'react'

import { BoardCard } from '@/components/boards/board-card'
import { BoardFocusContext } from '@/components/boards/board-view-context'
import { useTranslation } from '@/hooks/use-translation'
import { columnDropData, readTicketDrag } from '@/lib/board-drag'
import { afterIdAt, dropSlot, restoreTarget, slotOffset, type Row } from '@/lib/board-ordering'
import type { BoardTicketCardOut } from '@/lib/board-tickets-api'

const ROW_ESTIMATE = 82
const ROW_GAP = 8
const OVERSCAN = 4
// A page is asked for once the rows drawn come within this many rows of the end of what is loaded.
const LOAD_AHEAD = 8

type Props = {
  readonly columnId: string
  readonly tickets: readonly BoardTicketCardOut[]
  readonly hasMore: boolean
  readonly loadingMore: boolean
  readonly onLoadMore: () => void
  readonly empty: ReactNode
  readonly labelledBy: string
}

/**
 * One column's tickets, drawn a window at a time: only the rows in view (and a few either side) are in the document,
 * however many tickets are loaded. The scrolling element is the drop target for the whole column, because a card
 * that is being dragged may scroll out of the window and unmount mid-drag.
 */
export function BoardTicketList({ columnId, tickets, hasMore, loadingMore, onLoadMore, empty, labelledBy }: Props) {
  const { t: translate } = useTranslation()
  const scroller = useRef<HTMLDivElement>(null)
  const [slot, setSlot] = useState<number | null>(null)
  const focus = useContext(BoardFocusContext)
  const virtualizer = useVirtualizer({
    count: tickets.length,
    getScrollElement: () => scroller.current,
    estimateSize: () => ROW_ESTIMATE,
    gap: ROW_GAP,
    overscan: OVERSCAN,
    getItemKey: (index) => tickets[index]?.id ?? index,
  })
  const rows = virtualizer.getVirtualItems()
  const last = rows.at(-1)

  // The drop target reads what the list shows now, not what it showed when it was set up.
  const live = useRef<{ readonly ids: readonly string[]; readonly rows: readonly Row[] }>({ ids: [], rows: [] })
  useEffect(() => { live.current = { ids: tickets.map((ticket) => ticket.id), rows } })

  useEffect(() => {
    const element = scroller.current
    if (element === null) return
    return combine(
      dropTargetForElements({
        element,
        canDrop: ({ source }) => readTicketDrag(source.data) !== null,
        getData: ({ input, source }) => {
          const offset = input.clientY - element.getBoundingClientRect().top + element.scrollTop
          const at = dropSlot(offset, live.current.rows)
          return columnDropData(columnId, afterIdAt(live.current.ids, readTicketDrag(source.data)?.ticketId ?? '', at), at)
        },
        onDragEnter: ({ self }) => setSlot(typeof self.data['slot'] === 'number' ? self.data['slot'] : null),
        onDrag: ({ self }) => setSlot(typeof self.data['slot'] === 'number' ? self.data['slot'] : null),
        onDragLeave: () => setSlot(null),
        onDrop: () => setSlot(null),
      }),
      autoScrollForElements({ element, canScroll: ({ source }) => readTicketDrag(source.data) !== null }),
    )
  }, [columnId])

  useEffect(() => {
    if (hasMore && !loadingMore && last !== undefined && last.index >= tickets.length - LOAD_AHEAD) onLoadMore()
  }, [hasMore, loadingMore, last, tickets.length, onLoadMore])

  // After a move, focus goes back to the moved card; the window may have dropped its row, so it is scrolled into view first.
  useEffect(() => {
    const request = focus.request
    if (request === null || request.columnId !== columnId) return
    const index = tickets.findIndex((ticket) => ticket.id === request.ticketId)
    if (index === -1) return
    const mounted = rows.map((row) => tickets[row.index]?.id ?? '')
    if (restoreTarget(request.ticketId, mounted) === null) { virtualizer.scrollToIndex(index); return }
    const control = scroller.current?.querySelector<HTMLElement>(`[data-ticket-id="${CSS.escape(request.ticketId)}"] [data-ticket-${request.part}]`)
    if (control === null || control === undefined) return
    control.focus()
    focus.done()
  })

  return (
    <div className="relative min-h-0 flex-1">
      <div ref={scroller} data-ticket-list className="h-full min-h-24 overflow-y-auto">
        {tickets.length === 0 ? empty : (
          <ul aria-labelledby={labelledBy} className="relative w-full" style={{ height: virtualizer.getTotalSize() }}>
            {rows.map((row) => {
              const ticket = tickets[row.index]
              return ticket === undefined ? null : (
                <li
                  key={row.key} data-index={row.index} ref={virtualizer.measureElement}
                  className="absolute top-0 left-0 w-full" style={{ transform: `translateY(${row.start}px)` }}
                >
                  <BoardCard ticket={ticket} />
                </li>
              )
            })}
          </ul>
        )}
        {slot === null ? null : (
          <div
            aria-hidden data-drop-line className="pointer-events-none absolute inset-x-0 z-10 h-0.5 rounded-full bg-primary"
            style={{ top: slotOffset(slot, rows) - ROW_GAP / 2 - (scroller.current?.scrollTop ?? 0) }}
          />
        )}
      </div>
      {loadingMore ? <p role="status" className="sr-only">{translate('Loading more tickets…')}</p> : null}
    </div>
  )
}
