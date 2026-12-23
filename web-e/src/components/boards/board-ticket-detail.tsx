import * as Dialog from '@radix-ui/react-dialog'
import { useState } from 'react'
import { toast } from 'sonner'

import { BoardTicketComments } from '@/components/boards/board-ticket-comments'
import { BoardTicketDelete } from '@/components/boards/board-ticket-delete'
import { BoardTicketFields } from '@/components/boards/board-ticket-fields'
import { BoardTicketProperties } from '@/components/boards/board-ticket-properties'
import { useBoardView, type TicketSave } from '@/components/boards/board-view-context'
import { MentionText } from '@/components/boards/mention-text'
import { Button } from '@/components/ui/button'
import { updateTicketOptions } from '@/hooks/board-ticket-options'
import { useMutation, useWorkspaceSession } from '@/hooks/session-workspace'
import { useTranslation } from '@/hooks/use-translation'
import { canDeleteTicket } from '@/lib/board-people'
import type { BoardTicketOut } from '@/lib/board-tickets-api'
import { boardFailure } from '@/lib/boards-api'
import { boardFailureMessage } from '@/lib/boards-messages'

/**
 * The inside of the ticket window. `base` is the copy on screen and the one every change is measured against: it moves
 * when this window saves or moves the ticket, takes up a newer copy read in the background while nothing is being
 * changed, and is replaced by the server's copy when someone else changed the ticket first (an edit in progress is then
 * dropped). On a wide screen the details sit beside the text; on a narrow one they come between it and the comments.
 */
export function BoardTicketDetail({ ticket, onRemoved }: { readonly ticket: BoardTicketOut; readonly onRemoved: () => void }) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const view = useBoardView()
  const update = useMutation(updateTicketOptions(scope.client, view.tenant, view.boardId, view.versions))
  const [base, setBase] = useState(ticket)
  const [editing, setEditing] = useState(false)
  const [moving, setMoving] = useState(false)
  const busy = update.isPending || moving

  // A change has to name the version the person was looking at, so a newer one is not taken up under their hands.
  if (!editing && !busy && ticket.version > base.version) setBase(ticket)

  function adoptServerCopy(error: unknown) {
    const failure = boardFailure(error)
    if (failure.code !== 'ticket_version_conflict') return
    setBase(failure.ticket)
    setEditing(false)
  }

  const save: TicketSave = (patch, done) => {
    update.mutate({ ticketId: base.id, columnId: base.column_id, patch: { ...patch, expectedVersion: base.version } }, {
      onSuccess: (saved) => {
        setBase(saved)
        done?.onSuccess?.(saved)
      },
      onError: (error) => {
        adoptServerCopy(error)
        toast.error(boardFailureMessage(error, 'update-ticket', translate))
      },
    })
  }

  /** A change of status puts the card at the bottom of that column. */
  function move(columnId: string) {
    setMoving(true)
    view.moveTicket(base, { kind: 'column', columnId }, {
      onSaved: (saved) => {
        setBase(saved)
        setMoving(false)
      },
      onFailed: (error) => {
        adoptServerCopy(error)
        setMoving(false)
      },
    })
  }

  return (
    <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
      <div className="grid gap-6 p-4 sm:p-6 lg:grid-cols-[minmax(0,1fr)_22rem] lg:grid-rows-[auto_1fr] lg:gap-x-8">
        <div className="min-w-0 space-y-4 lg:col-start-1 lg:row-start-1">
          <Dialog.Title className="font-display text-2xl font-semibold wrap-anywhere">{base.title}</Dialog.Title>
          {editing ? null : <Button type="button" variant="outline" onClick={() => setEditing(true)}>{translate('Edit ticket')}</Button>}
          <section aria-label={translate('Description')}>
            {editing ? (
              <BoardTicketFields base={base} save={save} saving={busy} onDone={() => setEditing(false)} />
            ) : base.description === '' ? (
              <p className="text-sm text-muted-foreground">{translate('No description yet.')}</p>
            ) : <MentionText text={base.description} mentions={base.mentions} />}
          </section>
        </div>
        <div className="min-w-0 space-y-4 lg:col-start-2 lg:row-span-2 lg:row-start-1">
          <BoardTicketProperties ticket={base} busy={busy} onStatus={move} save={save} />
          {canDeleteTicket(view.access, view.userId, base.author_id) ? <BoardTicketDelete ticket={base} onRemoved={onRemoved} /> : null}
        </div>
        <div className="min-w-0 lg:col-start-1 lg:row-start-2">
          <BoardTicketComments ticketId={base.id} />
        </div>
      </div>
    </div>
  )
}
