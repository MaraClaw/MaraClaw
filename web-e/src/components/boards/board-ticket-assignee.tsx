import { keepPreviousData } from '@tanstack/react-query'
import { useId, useRef, useState } from 'react'

import { useBoardView } from '@/components/boards/board-view-context'
import { cancelOnEscape, escapeCancelsMark } from '@/components/boards/escape-cancels'
import { Avatar } from '@/components/ui/avatar'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useQuery } from '@/hooks/session-workspace'
import { useDebouncedValue } from '@/hooks/use-debounced-value'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardTicketAssigneeOut } from '@/lib/board-tickets-api'
import { mentionCandidatesOptions } from '@/lib/board-tickets-query'
import { boardFailureMessage } from '@/lib/boards-messages'

/**
 * Who the ticket is assigned to: one person from those who can reach the board, found by name, or nobody. Controlled: the
 * owner holds `assignee` and answers `onAssign`; the search closes after a pick only when the owner calls `done.onSuccess`.
 */
export function BoardTicketAssignee({ assignee, busy, onAssign }: {
  readonly assignee: BoardTicketAssigneeOut | null
  readonly busy: boolean
  readonly onAssign: (assignee: BoardTicketAssigneeOut | null, done?: { readonly onSuccess?: () => void }) => void
}) {
  const { t: translate } = useTranslation()
  const view = useBoardView()
  const [choosing, setChoosing] = useState(false)
  const [text, setText] = useState('')
  const change = useRef<HTMLButtonElement>(null)
  const headingId = useId()
  const searchId = useId()
  const search = useDebouncedValue(text.trim())
  const people = useQuery({ ...mentionCandidatesOptions(view.tenant, view.boardId, 'user', search, choosing), placeholderData: keepPreviousData })
  const items = people.data?.items ?? []

  function close() {
    setChoosing(false)
    setText('')
    change.current?.focus()
  }

  return (
    <section aria-labelledby={headingId} className="space-y-3">
      <h3 id={headingId} className="text-sm font-medium">{translate('Assignee')}</h3>
      <div className="flex flex-wrap items-center gap-2">
        {assignee === null ? (
          <p className="text-sm text-muted-foreground">{translate('Unassigned')}</p>
        ) : (
          <p className="flex min-w-0 items-center gap-2 text-sm">
            <Avatar name={assignee.display_name} src={assignee.avatar_url} kind="person" />
            <span className="min-w-0 wrap-break-word">{assignee.display_name}</span>
          </p>
        )}
        <Button ref={change} type="button" variant="outline" aria-expanded={choosing} disabled={busy} onClick={() => setChoosing((open) => !open)}>
          {translate('Change assignee')}
        </Button>
        {assignee === null ? null : (
          <Button type="button" variant="ghost" disabled={busy} onClick={() => onAssign(null)}>{translate('Clear assignee')}</Button>
        )}
      </div>
      {choosing ? (
        <div {...escapeCancelsMark} onKeyDown={(event) => cancelOnEscape(event, close)} className="space-y-2 rounded-xl border border-border p-3">
          <Label htmlFor={searchId}>{translate('Search people')}</Label>
          <Input id={searchId} value={text} autoComplete="off" autoFocus maxLength={100} onChange={(event) => setText(event.target.value)} onKeyDown={(event) => { if (event.key === 'Enter' && !event.nativeEvent.isComposing && event.keyCode !== 229) event.preventDefault() }} />
          {people.isError ? <p role="alert" className="text-sm text-destructive">{boardFailureMessage(people.error, 'search-people', translate)}</p> : null}
          {people.isPending ? <p role="status" className="text-sm text-muted-foreground">{translate('Searching…')}</p> : null}
          {people.isSuccess && items.length === 0 ? <p role="status" className="text-sm text-muted-foreground">{translate('No people match')}</p> : null}
          <ul className="space-y-1">
            {items.map((person) => (
              <li key={person.id}>
                <button
                  type="button" aria-pressed={person.id === assignee?.id} disabled={busy}
                  onClick={() => onAssign({ id: person.id, display_name: person.label, avatar_url: person.avatar_url }, { onSuccess: close })}
                  className="flex min-h-11 w-full items-center gap-2 rounded-lg px-2 text-left text-sm outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring aria-pressed:bg-muted"
                >
                  <Avatar name={person.label} src={person.avatar_url} kind="person" />
                  <span className="min-w-0 flex-1 wrap-break-word">{person.label}</span>
                </button>
              </li>
            ))}
          </ul>
          {people.data?.next_cursor == null ? null : <p className="text-xs text-muted-foreground">{translate('Type a name to narrow the list.')}</p>}
        </div>
      ) : null}
    </section>
  )
}
