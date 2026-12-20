import { useState } from 'react'
import { toast } from 'sonner'

import { BoardTicketAssignee } from '@/components/boards/board-ticket-assignee'
import { BoardTicketComments } from '@/components/boards/board-ticket-comments'
import { BoardTicketDelete } from '@/components/boards/board-ticket-delete'
import { BoardTicketFields } from '@/components/boards/board-ticket-fields'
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
 * The open ticket. `base` is the copy every save is measured against: it moves when this sheet saves, and it is
 * replaced by the server's copy when someone else changed the ticket first (the edit in progress is then dropped).
 */
export function BoardTicketDetail({ ticket, onRemoved }: { readonly ticket: BoardTicketOut; readonly onRemoved: () => void }) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const view = useBoardView()
  const update = useMutation(updateTicketOptions(scope.client, view.tenant, view.boardId, view.versions))
  const [base, setBase] = useState(ticket)
  const [editing, setEditing] = useState(false)

  const save: TicketSave = (patch, done) => {
    update.mutate({ ticketId: base.id, columnId: base.column_id, patch: { ...patch, expectedVersion: base.version } }, {
      onSuccess: (saved) => {
        setBase(saved)
        done?.onSuccess?.(saved)
      },
      onError: (error) => {
        const failure = boardFailure(error)
        if (failure.code === 'ticket_version_conflict') {
          setBase(failure.ticket)
          setEditing(false)
        }
        toast.error(boardFailureMessage(error, 'update-ticket', translate))
      },
    })
  }

  return (
    <div className="min-h-0 flex-1 space-y-6 overflow-y-auto p-6">
      <section aria-label={translate('Description')} className="space-y-3">
        {editing ? (
          <BoardTicketFields base={base} save={save} saving={update.isPending} onDone={() => setEditing(false)} />
        ) : (
          <>
            {base.description === '' ? <p className="text-sm text-muted-foreground">{translate('No description yet.')}</p> : <MentionText text={base.description} mentions={base.mentions} />}
            <Button type="button" variant="outline" onClick={() => setEditing(true)}>{translate('Edit ticket')}</Button>
          </>
        )}
      </section>
      <BoardTicketAssignee assignee={base.assignee} busy={update.isPending} onAssign={(person, done) => save({ assigneeId: person?.id ?? null }, done)} />
      <BoardTicketComments ticketId={base.id} />
      {canDeleteTicket(view.access, view.userId, base.author_id) ? <BoardTicketDelete ticket={base} onRemoved={onRemoved} /> : null}
    </div>
  )
}
