import * as Dialog from '@radix-ui/react-dialog'
import { XIcon } from 'lucide-react'
import { useState } from 'react'

import { BoardRequestFailure } from '@/components/boards/board-request-failure'
import { BoardTicketDetail } from '@/components/boards/board-ticket-detail'
import { TicketTypeIcon } from '@/components/boards/board-ticket-icons'
import { useBoardView } from '@/components/boards/board-view-context'
import { keepSheetOpenInForm } from '@/components/boards/escape-cancels'
import { Button } from '@/components/ui/button'
import { useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { useTranslation } from '@/hooks/use-translation'
import type { ColumnPages } from '@/lib/board-ordering'
import type { BoardTicketOut } from '@/lib/board-tickets-api'
import { boardTicketOptions } from '@/lib/board-tickets-query'
import { boardFailure } from '@/lib/boards-api'
import { boardKeys } from '@/lib/boards-query'

/**
 * The open ticket in a window over the board, the whole screen on a phone. It follows `ticketId` (the page keeps it in the
 * address); closing hands focus back to the ticket's card.
 */
export function BoardTicketWindow({ ticketId, onClose }: { readonly ticketId: string | null; readonly onClose: () => void }) {
  const [shown, setShown] = useState(ticketId)
  // The last ticket stays known once it is closed, so focus can go back to its card.
  if (ticketId !== null && ticketId !== shown) setShown(ticketId)
  const scope = useWorkspaceSession()
  const view = useBoardView()

  function returnFocus(event: Event) {
    event.preventDefault()
    // The column lists say where the card is now, which the ticket's own copy does not while a move is still on its way.
    const column = view.columns.find((entry) => scope.client.getQueryData<ColumnPages>(boardKeys.tickets(view.tenant, view.boardId, entry.id))
      ?.pages.some((page) => page.items.some((item) => item.id === shown)))
    const ticket = shown === null ? undefined : scope.client.getQueryData<BoardTicketOut>(boardKeys.ticket(view.tenant, view.boardId, shown))
    // With no card on the board (not loaded yet, or deleted elsewhere) focus stays on the board until one shows.
    if (column === undefined) document.querySelector<HTMLElement>('[data-board-body]')?.focus()
    const columnId = column?.id ?? ticket?.column_id
    if (shown !== null && columnId !== undefined) view.requestFocus({ ticketId: shown, columnId, part: 'open' })
  }

  return (
    <Dialog.Root open={ticketId !== null} onOpenChange={(open) => { if (!open) onClose() }}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/60 backdrop-blur-sm" />
        <Dialog.Content
          aria-describedby={undefined} onEscapeKeyDown={keepSheetOpenInForm} onCloseAutoFocus={returnFocus}
          className="fixed inset-0 z-50 flex flex-col bg-card outline-none sm:inset-auto sm:top-1/2 sm:left-1/2 sm:h-[min(48rem,90svh)] sm:w-[calc(100%_-_3rem)] sm:max-w-5xl sm:-translate-x-1/2 sm:-translate-y-1/2 sm:rounded-2xl sm:border sm:border-border sm:shadow-elevated"
        >
          {shown === null ? null : <BoardTicketPanel key={shown} ticketId={shown} onRemoved={onClose} />}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}

function BoardTicketPanel({ ticketId, onRemoved }: { readonly ticketId: string; readonly onRemoved: () => void }) {
  const { t: translate } = useTranslation()
  const view = useBoardView()
  const ticket = useQuery(boardTicketOptions(view.tenant, view.boardId, ticketId))
  // A later read that fails keeps the ticket, and any edit of it, on screen; only a ticket that is gone is replaced.
  const failed = ticket.isError && (ticket.data === undefined || boardFailure(ticket.error).code === 'not_found')

  return (
    <>
      <header className="flex shrink-0 items-center justify-between gap-3 border-b border-border py-1.5 pr-2 pl-4 sm:pl-6">
        <p className="flex min-w-0 items-center gap-2 text-sm text-muted-foreground">
          <span className="truncate">{view.boardName}</span>
          {ticket.data === undefined ? null : (
            <>
              <span aria-hidden>/</span>
              <TicketTypeIcon type={ticket.data.type} />
              <span className="shrink-0 font-medium">{`${view.boardKey}-${ticket.data.number}`}</span>
            </>
          )}
        </p>
        <Dialog.Close asChild>
          <Button type="button" variant="ghost" size="icon" aria-label={translate('Close')} className="size-11"><XIcon aria-hidden /></Button>
        </Dialog.Close>
      </header>
      {ticket.data === undefined || failed ? (
        <div className="space-y-4 p-4 sm:p-6">
          <Dialog.Title className="font-display text-2xl font-semibold">{translate('Ticket')}</Dialog.Title>
          {failed ? (
            <BoardRequestFailure
              error={ticket.error} action="load-ticket" retrying={ticket.isFetching}
              {...(boardFailure(ticket.error).code === 'not_found' ? {} : { onRetry: () => { void ticket.refetch() } })}
            />
          ) : <p role="status" className="text-sm text-muted-foreground">{translate('Loading ticket…')}</p>}
        </div>
      ) : (
        <BoardTicketDetail ticket={ticket.data} onRemoved={onRemoved} />
      )}
    </>
  )
}
