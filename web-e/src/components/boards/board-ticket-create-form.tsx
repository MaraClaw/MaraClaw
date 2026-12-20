import { useId, useRef, useState, type FormEvent } from 'react'

import { BoardTicketAssignee } from '@/components/boards/board-ticket-assignee'
import { useBoardView } from '@/components/boards/board-view-context'
import { MentionComposer } from '@/components/boards/mention-composer'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import type { CreateVariables } from '@/hooks/board-ticket-options'
import { useTranslation } from '@/hooks/use-translation'
import { mentionPayload, type MentionRef } from '@/lib/board-mentions'
import { MAX_TICKET_DESCRIPTION_LENGTH, MAX_TICKET_TITLE_LENGTH, type BoardTicketAssigneeOut } from '@/lib/board-tickets-api'
import { boardFailureMessage } from '@/lib/boards-messages'

/**
 * The body of the create-ticket dialog. It owns the draft, so closing the dialog unmounts it and the draft is gone. A
 * refused create leaves every field as typed; the next send keeps the same id while the ticket it describes is unchanged,
 * so a repeat is answered with the ticket the first one made and an edited one gets a new id.
 */
export function BoardTicketCreateForm({ columnId, pending, failure, onCreate, onCancel }: {
  readonly columnId: string
  readonly pending: boolean
  readonly failure: Error | null
  readonly onCreate: (ticket: CreateVariables) => void
  readonly onCancel: () => void
}) {
  const { t: translate } = useTranslation()
  const view = useBoardView()
  const [title, setTitle] = useState('')
  const [description, setDescription] = useState('')
  const [refs, setRefs] = useState<readonly MentionRef[]>([])
  const [assignee, setAssignee] = useState<BoardTicketAssigneeOut | null>(null)
  const attempt = useRef<{ readonly id: string; readonly key: string } | null>(null)
  const titleId = useId()
  const descriptionId = useId()
  const text = title.trim()
  const canAdd = text !== '' && !pending

  function submit(event: FormEvent) {
    event.preventDefault()
    if (!canAdd) return
    const described = description.trim() === '' ? {} : { description, mentions: mentionPayload(description, refs) }
    const key = JSON.stringify([text, described, assignee?.id ?? null])
    const id = attempt.current?.key === key ? attempt.current.id : crypto.randomUUID()
    attempt.current = { id, key }
    onCreate({ id, columnId, title: text, ...described, ...(assignee === null ? {} : { assignee }), authorName: view.userName })
  }

  return (
    <form onSubmit={submit} className="space-y-4">
      <div className="space-y-2">
        <Label htmlFor={titleId}>{translate('Title')}</Label>
        <Input id={titleId} value={title} maxLength={MAX_TICKET_TITLE_LENGTH} autoComplete="off" onChange={(event) => setTitle(event.target.value)} />
      </div>
      <div className="space-y-2">
        <Label htmlFor={descriptionId}>{translate('Description')}</Label>
        <MentionComposer
          id={descriptionId} value={description} refs={refs} maxLength={MAX_TICKET_DESCRIPTION_LENGTH} className="min-h-32"
          onChange={(value, next) => { setDescription(value); setRefs(next) }}
        />
      </div>
      <BoardTicketAssignee assignee={assignee} busy={pending} onAssign={(person, done) => { setAssignee(person); done?.onSuccess?.() }} />
      {failure === null ? null : <p role="alert" className="text-sm text-destructive">{boardFailureMessage(failure, 'create-ticket', translate)}</p>}
      <div className="flex flex-wrap justify-end gap-2">
        <Button type="button" variant="outline" className="min-h-11" disabled={pending} onClick={onCancel}>{translate('Cancel')}</Button>
        <Button type="submit" className="min-h-11" disabled={!canAdd} aria-busy={pending}>{translate('Add ticket')}</Button>
      </div>
    </form>
  )
}