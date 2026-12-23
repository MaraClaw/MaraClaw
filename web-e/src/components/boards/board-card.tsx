import { draggable } from '@atlaskit/pragmatic-drag-and-drop/adapter/element-adapter'
import { UserRoundIcon } from 'lucide-react'
import { memo, useEffect, useId, useRef, useState } from 'react'

import { BoardMoveMenu } from '@/components/boards/board-move-menu'
import { TicketPriorityIcon, TicketTypeIcon } from '@/components/boards/board-ticket-icons'
import { useBoardView } from '@/components/boards/board-view-context'
import { Avatar } from '@/components/ui/avatar'
import { useTranslation } from '@/hooks/use-translation'
import { ticketDragData } from '@/lib/board-drag'
import { TICKET_PRIORITY_LABELS, TICKET_TYPE_LABELS } from '@/lib/board-ticket-kinds'
import type { BoardTicketCardOut } from '@/lib/board-tickets-api'
import { cn } from '@/lib/utils'

/**
 * One ticket in a column: its title, then its type and key, its priority and who it is assigned to. The whole card opens
 * the ticket (the title button is stretched over it) and drags it; the menu at the top right moves it without dragging.
 * It carries no description. Memoized: the list passes the same card object until the ticket really changes.
 */
export const BoardCard = memo(function BoardCard({ ticket }: { readonly ticket: BoardTicketCardOut }) {
  const { t: translate } = useTranslation()
  const { openTicket, boardKey } = useBoardView()
  const card = useRef<HTMLElement>(null)
  const [dragging, setDragging] = useState(false)
  const keyId = useId()
  const detailsId = useId()

  useEffect(() => {
    const element = card.current
    if (element === null) return
    return draggable({
      element,
      getInitialData: () => ticketDragData(ticket),
      onDragStart: () => setDragging(true),
      onDrop: () => setDragging(false),
    })
  }, [ticket])

  const details = [
    `${translate('Type')}: ${translate(TICKET_TYPE_LABELS[ticket.type])}.`,
    `${translate('Priority')}: ${translate(TICKET_PRIORITY_LABELS[ticket.priority])}.`,
    ticket.assignee === null ? '' : translate('Assigned to {name}', { name: ticket.assignee.display_name }),
  ].join(' ').trim()

  return (
    <article
      ref={card} data-ticket-card data-ticket-id={ticket.id}
      className={cn(
        'group/card relative rounded-sm border border-border bg-card p-3 shadow-sm transition-[background-color,opacity] hover:bg-accent motion-reduce:transition-none',
        'has-[[data-ticket-open]:focus-visible]:outline-2 has-[[data-ticket-open]:focus-visible]:-outline-offset-2 has-[[data-ticket-open]:focus-visible]:outline-ring has-[[data-ticket-open]:focus-visible]:outline-solid',
        dragging && 'opacity-40',
      )}
    >
      <div className="flex items-start gap-2">
        <button
          type="button" data-ticket-open onClick={() => openTicket(ticket.id)} aria-describedby={`${keyId} ${detailsId}`}
          className="min-w-0 flex-1 cursor-pointer text-left text-sm font-medium wrap-anywhere outline-none after:absolute after:inset-0"
        >
          {ticket.title}
        </button>
        {/* Faded until the card is pointed at, only where a pointer can do that, and never while the menu holds focus or is open. */}
        <div className="relative z-10 -my-1.5 -mr-1.5 group-focus-within/card:opacity-100! group-hover/card:opacity-100! has-[[aria-expanded=true]]:opacity-100! [@media(hover:hover)]:opacity-0">
          <BoardMoveMenu ticket={ticket} />
        </div>
      </div>
      <div className="mt-2 flex h-7 items-center justify-between gap-2">
        <span className="flex min-w-0 items-center gap-1.5">
          <TicketTypeIcon type={ticket.type} />
          {/* A card drawn before the server has answered has no number yet. */}
          {ticket.number === 0 ? null : <span id={keyId} className="truncate text-xs font-medium text-muted-foreground">{`${boardKey}-${ticket.number}`}</span>}
        </span>
        <span className="flex shrink-0 items-center gap-2">
          <TicketPriorityIcon priority={ticket.priority} />
          {ticket.assignee === null ? (
            <span aria-hidden className="inline-flex size-7 items-center justify-center rounded-full border border-dashed border-muted-foreground/50 text-muted-foreground">
              <UserRoundIcon className="size-4" />
            </span>
          ) : <Avatar name={ticket.assignee.display_name} src={ticket.assignee.avatar_url} kind="person" />}
        </span>
      </div>
      <span id={detailsId} className="sr-only">{details}</span>
    </article>
  )
})
