import { useId, type KeyboardEvent, type SyntheticEvent } from 'react'

import { BoardTicketAssignee } from '@/components/boards/board-ticket-assignee'
import { TicketPriorityIcon, TicketTypeIcon } from '@/components/boards/board-ticket-icons'
import { useBoardView, type TicketSave } from '@/components/boards/board-view-context'
import { holdSelectFocus } from '@/components/boards/hold-select-focus'
import { DETAIL_NAME, DETAIL_ROW, DETAIL_VALUE } from '@/components/boards/ticket-detail-row'
import { Avatar } from '@/components/ui/avatar'
import { Label } from '@/components/ui/label'
import { Select } from '@/components/ui/select'
import { useTranslation } from '@/hooks/use-translation'
import {
  BoardTicketPriorityValues, BoardTicketTypeValues, TICKET_PRIORITY_LABELS, TICKET_TYPE_LABELS, type BoardTicketPriority, type BoardTicketType,
} from '@/lib/board-ticket-kinds'
import type { BoardTicketOut } from '@/lib/board-tickets-api'
import { cn } from '@/lib/utils'

// A select that must not change while something is pending. `disabled` would drop its focus, so it is only marked, and
// whatever would open it is stopped.
const refuse = (event: SyntheticEvent) => event.preventDefault()
const blocked = {
  'aria-disabled': true,
  onPointerDown: refuse,
  onClick: refuse,
  onKeyDown: (event: KeyboardEvent) => { if (event.key !== 'Tab' && event.key !== 'Escape') event.preventDefault() },
}

/**
 * Beside the ticket's text: its status (the column it is in), who it is assigned to and reported by, its type and
 * priority, and when it was made and last changed. Nothing here changes while a change is pending.
 */
export function BoardTicketProperties({ ticket, busy, onStatus, save }: {
  readonly ticket: BoardTicketOut
  readonly busy: boolean
  readonly onStatus: (columnId: string) => void
  readonly save: TicketSave
}) {
  const { t: translate, formatDate } = useTranslation()
  const view = useBoardView()
  const statusId = useId()
  const headingId = useId()
  const reporterId = useId()
  const typeId = useId()
  const priorityId = useId()
  const field = { onBlur: holdSelectFocus, className: 'has-[[aria-disabled=true]]:opacity-60', ...(busy ? blocked : {}) }

  return (
    <>
      <div className="space-y-2">
        <Label htmlFor={statusId}>{translate('Status')}</Label>
        <Select id={statusId} value={ticket.column_id} {...field} onChange={(event) => { if (!busy) onStatus(event.target.value) }}>
          {/* A column this page has not read yet is left blank: without it the select would name the first one. */}
          {view.columns.some((column) => column.id === ticket.column_id) ? null : <option value={ticket.column_id} disabled />}
          {view.columns.map((column) => <option key={column.id} value={column.id}>{column.name}</option>)}
        </Select>
      </div>
      <section aria-labelledby={headingId} className="rounded-xl border border-border">
        <h3 id={headingId} className="border-b border-border px-4 py-3 text-sm font-medium">{translate('Details')}</h3>
        <div className="space-y-4 p-4">
          <BoardTicketAssignee row assignee={ticket.assignee} busy={busy} onAssign={(person, done) => save({ assigneeId: person?.id ?? null }, done)} />
          <div role="group" aria-labelledby={reporterId} className={DETAIL_ROW}>
            <span id={reporterId} className={DETAIL_NAME}>{translate('Reporter')}</span>
            <p className={cn('flex items-center gap-2 text-sm', DETAIL_VALUE)}>
              <Avatar name={ticket.author_name} src={ticket.author_avatar_url} kind="person" />
              <span className="min-w-0 wrap-anywhere">{ticket.author_name}</span>
            </p>
          </div>
          <div className={DETAIL_ROW}>
            <Label htmlFor={typeId} className={DETAIL_NAME}>{translate('Type')}</Label>
            <div className={cn('flex items-center gap-2', DETAIL_VALUE)}>
              <TicketTypeIcon type={ticket.type} />
              <Select
                id={typeId} value={ticket.type} {...field}
                onChange={(event) => { if (!busy) save({ type: event.target.value as BoardTicketType }) }}
              >
                {BoardTicketTypeValues.map((type) => <option key={type} value={type}>{translate(TICKET_TYPE_LABELS[type])}</option>)}
              </Select>
            </div>
          </div>
          <div className={DETAIL_ROW}>
            <Label htmlFor={priorityId} className={DETAIL_NAME}>{translate('Priority')}</Label>
            <div className={cn('flex items-center gap-2', DETAIL_VALUE)}>
              <TicketPriorityIcon priority={ticket.priority} />
              <Select
                id={priorityId} value={ticket.priority} {...field}
                onChange={(event) => { if (!busy) save({ priority: event.target.value as BoardTicketPriority }) }}
              >
                {BoardTicketPriorityValues.map((priority) => <option key={priority} value={priority}>{translate(TICKET_PRIORITY_LABELS[priority])}</option>)}
              </Select>
            </div>
          </div>
        </div>
      </section>
      <dl className="grid grid-cols-[7.5rem_minmax(0,1fr)] gap-x-3 gap-y-1 px-4 text-xs text-muted-foreground">
        <dt>{translate('Created')}</dt>
        <dd>{formatDate(ticket.created_at, { dateStyle: 'medium' })}</dd>
        <dt>{translate('Updated')}</dt>
        <dd>{formatDate(ticket.updated_at, { dateStyle: 'medium' })}</dd>
      </dl>
    </>
  )
}
