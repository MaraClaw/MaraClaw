import { useState } from 'react'

import { BoardRequestFailure } from '@/components/boards/board-request-failure'
import { BoardTicketDetail } from '@/components/boards/board-ticket-detail'
import { useBoardView } from '@/components/boards/board-view-context'
import { keepSheetOpenInForm } from '@/components/boards/escape-cancels'
import { Avatar } from '@/components/ui/avatar'
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardTicketOut } from '@/lib/board-tickets-api'
import { boardTicketOptions } from '@/lib/board-tickets-query'
import { boardFailure } from '@/lib/boards-api'
import { boardKeys } from '@/lib/boards-query'

/** The open ticket in a sheet. It follows `ticketId` (the page keeps it in the address); closing hands focus back to the ticket's card. */
export function BoardTicketSheet({ ticketId, onClose }: { readonly ticketId: string | null; readonly onClose: () => void }) {
  const [shown, setShown] = useState(ticketId)
  // The last ticket stays drawn while the sheet slides shut.
  if (ticketId !== null && ticketId !== shown) setShown(ticketId)
  const scope = useWorkspaceSession()
  const view = useBoardView()

  function returnFocus(event: Event) {
    event.preventDefault()
    const ticket = shown === null ? undefined : scope.client.getQueryData<BoardTicketOut>(boardKeys.ticket(view.tenant, view.boardId, shown))
    if (shown !== null && ticket !== undefined) view.requestFocus({ ticketId: shown, columnId: ticket.column_id, part: 'open' })
    else document.querySelector<HTMLElement>('[data-board-body]')?.focus()
  }

  return (
    <Sheet open={ticketId !== null} onOpenChange={(open) => { if (!open) onClose() }}>
      <SheetContent className="w-full gap-0 sm:max-w-xl" onEscapeKeyDown={keepSheetOpenInForm} onCloseAutoFocus={returnFocus}>
        {shown === null ? null : <BoardTicketPanel key={shown} ticketId={shown} onRemoved={onClose} />}
      </SheetContent>
    </Sheet>
  )
}

function BoardTicketPanel({ ticketId, onRemoved }: { readonly ticketId: string; readonly onRemoved: () => void }) {
  const { t: translate, formatDate } = useTranslation()
  const view = useBoardView()
  const ticket = useQuery(boardTicketOptions(view.tenant, view.boardId, ticketId))
  const column = view.columns.find((entry) => entry.id === ticket.data?.column_id)?.name ?? ''

  return (
    <>
      <SheetHeader className="pr-14">
        <SheetTitle className="wrap-break-word">{ticket.data?.title ?? translate('Ticket')}</SheetTitle>
        <div className="flex items-center gap-2">
          {ticket.data === undefined ? null : <Avatar name={ticket.data.author_name} src={ticket.data.author_avatar_url} kind="person" />}
          <SheetDescription className="min-w-0 wrap-break-word">
            {ticket.data === undefined
              ? translate('Ticket details')
              : translate('In {column}. Added by {name} on {date}.', {
                column, name: ticket.data.author_name, date: formatDate(ticket.data.created_at, { dateStyle: 'medium' }),
              })}
          </SheetDescription>
        </div>
      </SheetHeader>
      {ticket.isPending ? (
        <p role="status" className="p-6 text-sm text-muted-foreground">{translate('Loading ticket…')}</p>
      ) : ticket.isError ? (
        <div className="p-6">
          <BoardRequestFailure
            error={ticket.error} action="load-ticket" retrying={ticket.isFetching}
            {...(boardFailure(ticket.error).code === 'not_found' ? {} : { onRetry: () => { void ticket.refetch() } })}
          />
        </div>
      ) : (
        <BoardTicketDetail ticket={ticket.data} onRemoved={onRemoved} />
      )}
    </>
  )
}
