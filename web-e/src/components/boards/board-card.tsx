import { draggable } from '@atlaskit/pragmatic-drag-and-drop/adapter/element-adapter'
import { GripVerticalIcon } from 'lucide-react'
import { memo, useEffect, useRef, useState } from 'react'

import { BoardAvatar } from '@/components/boards/board-avatar'
import { BoardMoveMenu } from '@/components/boards/board-move-menu'
import { useBoardView } from '@/components/boards/board-view-context'
import { useTranslation } from '@/hooks/use-translation'
import { ticketDragData } from '@/lib/board-drag'
import type { BoardTicketCardOut } from '@/lib/board-tickets-api'
import { cn } from '@/lib/utils'

/**
 * One ticket in a column: title, who it is assigned to, a grip to drag it by and a menu to move it without dragging.
 * It carries no description. Memoized: the list passes the same card object until the ticket really changes.
 */
export const BoardCard = memo(function BoardCard({ ticket }: { readonly ticket: BoardTicketCardOut }) {
  const { t: translate } = useTranslation()
  const { openTicket } = useBoardView()
  const card = useRef<HTMLElement>(null)
  const grip = useRef<HTMLSpanElement>(null)
  const [dragging, setDragging] = useState(false)

  useEffect(() => {
    const element = card.current
    const dragHandle = grip.current
    if (element === null || dragHandle === null) return
    return draggable({
      element, dragHandle,
      getInitialData: () => ticketDragData(ticket),
      onDragStart: () => setDragging(true),
      onDrop: () => setDragging(false),
    })
  }, [ticket])

  return (
    <article
      ref={card} data-ticket-card data-ticket-id={ticket.id}
      className={cn('flex items-stretch rounded-xl border border-border bg-card shadow-sm transition-opacity motion-reduce:transition-none', dragging && 'opacity-40')}
    >
      <span ref={grip} aria-hidden data-ticket-grip className="flex w-7 shrink-0 cursor-grab touch-none items-center justify-center text-muted-foreground active:cursor-grabbing">
        <GripVerticalIcon className="size-4" />
      </span>
      <button
        type="button" data-ticket-open onClick={() => openTicket(ticket.id)}
        className="min-h-11 min-w-0 flex-1 rounded-lg py-2 text-left text-sm font-medium wrap-break-word outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {ticket.title}
        {ticket.assignee === null ? null : <span className="sr-only">{translate('Assigned to {name}', { name: ticket.assignee.display_name })}</span>}
      </button>
      <div className="flex shrink-0 items-center gap-1 pr-1 pl-1">
        {ticket.assignee === null ? null : <BoardAvatar name={ticket.assignee.display_name} src={ticket.assignee.avatar_url} />}
        <BoardMoveMenu ticket={ticket} />
      </div>
    </article>
  )
})
