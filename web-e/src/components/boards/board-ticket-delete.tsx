import { useEffect, useRef, useState } from 'react'
import { toast } from 'sonner'

import { useBoardView } from '@/components/boards/board-view-context'
import { cancelOnEscape, escapeCancelsMark } from '@/components/boards/escape-cancels'
import { Button } from '@/components/ui/button'
import { deleteTicketOptions } from '@/hooks/board-ticket-options'
import { useMutation, useWorkspaceSession } from '@/hooks/session-workspace'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardTicketOut } from '@/lib/board-tickets-api'
import { boardFailureMessage } from '@/lib/boards-messages'

/** Deleting a ticket asks first. The engine decides who may (admins any ticket, members their own) and a refusal is shown calmly. */
export function BoardTicketDelete({ ticket, onRemoved }: { readonly ticket: BoardTicketOut; readonly onRemoved: () => void }) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const view = useBoardView()
  const remove = useMutation(deleteTicketOptions(scope.client, view.tenant, view.boardId))
  const [confirming, setConfirming] = useState(false)
  const [problem, setProblem] = useState<string | null>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const confirmation = useRef<HTMLDivElement>(null)
  const returnFocus = useRef(false)

  useEffect(() => {
    if (confirming) confirmation.current?.focus()
    else if (returnFocus.current) {
      returnFocus.current = false
      trigger.current?.focus()
    }
  }, [confirming])

  function cancel() {
    returnFocus.current = true
    setProblem(null)
    setConfirming(false)
  }

  function confirmDelete() {
    setProblem(null)
    remove.mutate({ ticketId: ticket.id, columnId: ticket.column_id }, {
      onSuccess: () => {
        toast.success(translate('Ticket deleted'))
        onRemoved()
      },
      onError: (error) => setProblem(boardFailureMessage(error, 'delete-ticket', translate)),
    })
  }

  return (
    <section className="space-y-3">
      {confirming ? (
        <div
          ref={confirmation} tabIndex={-1} role="group" aria-label={translate('Delete this ticket?')} {...escapeCancelsMark}
          onKeyDown={(event) => cancelOnEscape(event, cancel)} className="space-y-3 rounded-xl border border-destructive/40 p-3 outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <p className="text-sm wrap-break-word">{translate('Delete "{title}"? The ticket and its comments are removed for everyone.', { title: ticket.title })}</p>
          {problem === null ? null : <p role="alert" className="text-sm text-destructive">{problem}</p>}
          <div className="flex gap-2">
            <Button type="button" variant="outline" disabled={remove.isPending} onClick={confirmDelete} className="border-destructive text-destructive hover:bg-destructive/10">
              {translate('Delete ticket')}
            </Button>
            <Button type="button" variant="ghost" onClick={cancel}>{translate('Cancel')}</Button>
          </div>
        </div>
      ) : (
        <Button ref={trigger} type="button" variant="outline" onClick={() => setConfirming(true)} className="border-destructive/40 text-destructive hover:bg-destructive/10">
          {translate('Delete ticket')}
        </Button>
      )}
    </section>
  )
}
