import { keepPreviousData } from '@tanstack/react-query'
import { useId, useRef, useState } from 'react'

import { useBoardView, type TicketSave } from '@/components/boards/board-view-context'
import { cancelOnEscape, escapeCancelsMark } from '@/components/boards/escape-cancels'
import { DETAIL_NAME, DETAIL_ROW, DETAIL_VALUE } from '@/components/boards/ticket-detail-row'
import { Avatar } from '@/components/ui/avatar'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useQuery } from '@tanstack/react-query'
import { useDebouncedValue } from '@/hooks/use-debounced-value'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardTicketOut } from '@/lib/board-tickets-api'
import { mentionCandidatesOptions } from '@/lib/board-tickets-query'
import { boardFailureMessage } from '@/lib/boards-messages'
import { cn } from '@/lib/utils'

// A long translation wraps inside its button, and a pending one is marked rather than disabled.
const ACTION = 'h-auto min-h-11 max-w-full py-2 whitespace-normal aria-disabled:pointer-events-none aria-disabled:opacity-50'

/**
 * Who the ticket is assigned to, as a row of the ticket window's details: one person from those who can reach the board,
 * found by name, or nobody. While `saving` nothing can be picked, and the controls stay focusable so focus is not lost.
 */
export function BoardTicketAssignee({ base, save, saving }: { readonly base: BoardTicketOut; readonly save: TicketSave; readonly saving: boolean }) {
  const { t } = useTranslation()
  const view = useBoardView()
  const [choosing, setChoosing] = useState(false)
  const [text, setText] = useState('')
  const change = useRef<HTMLButtonElement>(null)
  const headingId = useId()
  const searchId = useId()
  const search = useDebouncedValue(text.trim(), 300)
  const people = useQuery({ ...mentionCandidatesOptions(view.tenant, view.boardId, 'user', search, choosing), placeholderData: keepPreviousData })
  const items = people.data?.items ?? []

  function close() {
    setChoosing(false)
    setText('')
    change.current?.focus()
  }

  return (
    <section aria-labelledby={headingId} className={cn(DETAIL_ROW, 'items-start')}>
      <h3 id={headingId} className={cn(DETAIL_NAME, 'leading-7')}>{t('Assignee')}</h3>
      <div className={cn('flex flex-wrap items-center gap-2', DETAIL_VALUE)}>
        {base.assignee === null ? (
          <p className="text-sm leading-7 text-muted-foreground">{t('Unassigned')}</p>
        ) : (
          <p className="flex min-w-0 items-center gap-2 text-sm">
            <Avatar name={base.assignee.display_name} src={base.assignee.avatar_url} kind="person" />
            <span className="min-w-0 wrap-break-word">{base.assignee.display_name}</span>
          </p>
        )}
        <Button ref={change} type="button" variant="outline" className={ACTION} aria-expanded={choosing} aria-disabled={saving} onClick={() => { if (!saving) setChoosing((open) => !open) }}>
          {t('Change assignee')}
        </Button>
        {base.assignee === null ? null : (
          <Button type="button" variant="ghost" className={ACTION} aria-disabled={saving} onClick={() => { if (!saving) save({ assigneeId: null }) }}>{t('Clear assignee')}</Button>
        )}
      </div>
      {choosing ? (
        <div {...escapeCancelsMark} onKeyDown={(event) => cancelOnEscape(event, close)} className="w-full space-y-2 rounded-xl border border-border p-3">
          <Label htmlFor={searchId}>{t('Search people')}</Label>
          <Input id={searchId} value={text} autoComplete="off" autoFocus maxLength={100} onChange={(event) => setText(event.target.value)} />
          {people.isError ? <p role="alert" className="text-sm text-destructive">{boardFailureMessage(people.error, 'search-people', t)}</p> : null}
          {people.isPending ? <p role="status" className="text-sm text-muted-foreground">{t('Searching…')}</p> : null}
          {people.isSuccess && items.length === 0 ? <p role="status" className="text-sm text-muted-foreground">{t('No people match')}</p> : null}
          <ul className="space-y-1">
            {items.map((person) => (
              <li key={person.id}>
                <button
                  type="button" aria-pressed={person.id === base.assignee?.id} aria-disabled={saving}
                  onClick={() => { if (!saving) save({ assigneeId: person.id }, { onSuccess: close }) }}
                  className="flex min-h-11 w-full items-center gap-2 rounded-lg px-2 text-left text-sm outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring aria-disabled:opacity-50 aria-pressed:bg-muted"
                >
                  <Avatar name={person.label} src={person.avatar_url} kind="person" />
                  <span className="min-w-0 flex-1 wrap-break-word">{person.label}</span>
                </button>
              </li>
            ))}
          </ul>
          {people.data?.next_cursor == null ? null : <p className="text-xs text-muted-foreground">{t('Type a name to narrow the list.')}</p>}
        </div>
      ) : null}
    </section>
  )
}
