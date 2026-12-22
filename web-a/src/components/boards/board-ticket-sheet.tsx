import * as Dialog from '@radix-ui/react-dialog'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'

import { BoardRequestFailure } from '@/components/boards/board-request-failure'
import { BoardSheetContent } from '@/components/boards/board-sheet'
import { BoardTicketDetail } from '@/components/boards/board-ticket-detail'
import { useBoardView } from '@/components/boards/board-view-context'
import { keepSheetOpenInForm } from '@/components/boards/escape-cancels'
import { Avatar } from '@/components/ui/avatar'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardTicketOut } from '@/lib/board-tickets-api'
import { boardTicketOptions } from '@/lib/board-tickets-query'
import { boardFailure } from '@/lib/boards-api'
import { boardKeys } from '@/lib/boards-query'

/** The open ticket in a side panel. It follows `ticketId` (the page keeps it in the address); closing hands focus back to the ticket's card. */
export function BoardTicketSheet({ ticketId, onClose }: { readonly ticketId: string | null; readonly onClose: () => void }) {
  const [shown, setShown] = useState(ticketId)
  // The last ticket stays drawn while the panel slides shut.
  if (ticketId !== null && ticketId !== shown) setShown(ticketId)
  const client = useQueryClient()
  const view = useBoardView()

  function returnFocus(event: Event) {
    event.preventDefault()
    const ticket = shown === null ? undefined : client.getQueryData<BoardTicketOut>(boardKeys.ticket(view.tenant, view.boardId, shown))
    if (shown !== null && ticket !== undefined) view.requestFocus({ ticketId: shown, columnId: ticket.column_id, part: 'open' })
    else document.querySelector<HTMLElement>('[data-board-body]')?.focus()
  }

  return (
    <Dialog.Root open={ticketId !== null} onOpenChange={(open) => { if (!open) onClose() }}>
      {shown === null ? null : <BoardTicketPanel key={shown} ticketId={shown} onRemoved={onClose} onCloseAutoFocus={returnFocus} />}
    </Dialog.Root>
  )
}

function BoardTicketPanel({ ticketId, onRemoved, onCloseAutoFocus }: {
  readonly ticketId: string
  readonly onRemoved: () => void
  readonly onCloseAutoFocus: (event: Event) => void
}) {
  const { t, date } = useTranslation()
  const view = useBoardView()
  const ticket = useQuery(boardTicketOptions(view.tenant, view.boardId, ticketId))
  const column = view.columns.find((entry) => entry.id === ticket.data?.column_id)?.name ?? ''

  return (
    <BoardSheetContent
      title={ticket.data?.title ?? t('Ticket')}
      description={ticket.data === undefined
        ? t('Ticket details')
        : (
          <span className="flex items-center gap-2">
            <Avatar name={ticket.data.author_name} src={ticket.data.author_avatar_url} kind="person" />
            <span className="min-w-0">
              {t('In {column}. Added by {name} on {date}.', {
                column, name: ticket.data.author_name, date: date(ticket.data.created_at, { dateStyle: 'medium' }),
              })}
            </span>
          </span>
        )}
      onEscapeKeyDown={keepSheetOpenInForm} onCloseAutoFocus={onCloseAutoFocus}
    >
      {ticket.isPending ? (
        <p role="status" className="p-6 text-sm text-muted-foreground">{t('Loading ticket…')}</p>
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
    </BoardSheetContent>
  )
}
