import { useId, useRef, useState, type FormEvent } from 'react'

import { BoardTicketAssignee } from '@/components/boards/board-ticket-assignee'
import { TicketPriorityIcon, TicketTypeIcon } from '@/components/boards/board-ticket-icons'
import { useBoardView } from '@/components/boards/board-view-context'
import { holdSelectFocus } from '@/components/boards/hold-select-focus'
import { MentionComposer } from '@/components/boards/mention-composer'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select } from '@/components/ui/select'
import type { CreateVariables } from '@/hooks/board-ticket-options'
import { useTranslation } from '@/hooks/use-translation'
import { mentionPayload, type MentionRef } from '@/lib/board-mentions'
import {
  BoardTicketPriorityValues, BoardTicketTypeValues, DEFAULT_TICKET_PRIORITY, DEFAULT_TICKET_TYPE, TICKET_PRIORITY_LABELS, TICKET_TYPE_LABELS,
  type BoardTicketPriority, type BoardTicketType,
} from '@/lib/board-ticket-kinds'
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
  const [type, setType] = useState<BoardTicketType>(DEFAULT_TICKET_TYPE)
  const [priority, setPriority] = useState<BoardTicketPriority>(DEFAULT_TICKET_PRIORITY)
  const attempt = useRef<{ readonly id: string; readonly key: string } | null>(null)
  const titleId = useId()
  const descriptionId = useId()
  const typeId = useId()
  const priorityId = useId()
  const text = title.trim()
  const canAdd = text !== '' && !pending

  function submit(event: FormEvent) {
    event.preventDefault()
    if (!canAdd) return
    const described = description.trim() === '' ? {} : { description, mentions: mentionPayload(description, refs) }
    // Sent only when they differ from what the engine gives a ticket anyway.
    const kind = { ...(type === DEFAULT_TICKET_TYPE ? {} : { type }), ...(priority === DEFAULT_TICKET_PRIORITY ? {} : { priority }) }
    const key = JSON.stringify([text, described, kind, assignee?.id ?? null])
    const id = attempt.current?.key === key ? attempt.current.id : crypto.randomUUID()
    attempt.current = { id, key }
    onCreate({ id, columnId, title: text, ...described, ...kind, ...(assignee === null ? {} : { assignee }), authorName: view.userName })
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
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="min-w-0 space-y-2">
          <Label htmlFor={typeId}>{translate('Type')}</Label>
          <div className="flex min-w-0 items-center gap-2">
            <TicketTypeIcon type={type} />
            <Select id={typeId} value={type} onBlur={holdSelectFocus} onChange={(event) => setType(event.target.value as BoardTicketType)}>
              {BoardTicketTypeValues.map((value) => <option key={value} value={value}>{translate(TICKET_TYPE_LABELS[value])}</option>)}
            </Select>
          </div>
        </div>
        <div className="min-w-0 space-y-2">
          <Label htmlFor={priorityId}>{translate('Priority')}</Label>
          <div className="flex min-w-0 items-center gap-2">
            <TicketPriorityIcon priority={priority} />
            <Select id={priorityId} value={priority} onBlur={holdSelectFocus} onChange={(event) => setPriority(event.target.value as BoardTicketPriority)}>
              {BoardTicketPriorityValues.map((value) => <option key={value} value={value}>{translate(TICKET_PRIORITY_LABELS[value])}</option>)}
            </Select>
          </div>
        </div>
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