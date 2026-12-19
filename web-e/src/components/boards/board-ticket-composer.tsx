import { PlusIcon } from 'lucide-react'
import { useEffect, useId, useRef, useState, type FormEvent, type KeyboardEvent } from 'react'

import { useBoardView } from '@/components/boards/board-view-context'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { createTicketOptions } from '@/hooks/board-ticket-options'
import { useMutation, useWorkspaceSession } from '@/hooks/session-workspace'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardColumnOut } from '@/lib/boards-api'
import { boardFailureMessage } from '@/lib/boards-messages'

const MAX_TITLE_LENGTH = 200

/** The foot of a column: a button that opens a one-line form. A new ticket joins the bottom of the column at once, and the form stays open for the next one. */
export function BoardTicketComposer({ column }: { readonly column: BoardColumnOut }) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const view = useBoardView()
  const create = useMutation(createTicketOptions(scope.client, view.tenant, view.boardId, view.versions))
  const [open, setOpen] = useState(false)
  const [title, setTitle] = useState('')
  const [problem, setProblem] = useState<string | null>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const input = useRef<HTMLInputElement>(null)
  const returnFocus = useRef(false)
  const inputId = useId()

  useEffect(() => {
    if (open) input.current?.focus()
    else if (returnFocus.current) {
      returnFocus.current = false
      trigger.current?.focus()
    }
  }, [open])

  function close() {
    returnFocus.current = true
    setOpen(false)
    setTitle('')
    setProblem(null)
  }

  function submit(event: FormEvent) {
    event.preventDefault()
    const text = title.trim()
    if (text === '') return
    setProblem(null)
    setTitle('')
    create.mutate(
      { id: crypto.randomUUID(), columnId: column.id, title: text, authorName: view.userName },
      {
        onError: (error) => {
          setProblem(boardFailureMessage(error, 'create-ticket', translate))
          setTitle((current) => (current === '' ? text : current))
        },
      },
    )
  }

  function onKeyDown(event: KeyboardEvent<HTMLFormElement>) {
    if (event.key === 'Escape') {
      event.preventDefault()
      close()
    }
  }

  if (!open) {
    return (
      <Button
        ref={trigger} type="button" variant="ghost" data-add-ticket
        aria-label={translate('Add a ticket to {name}', { name: column.name })}
        onClick={() => setOpen(true)} className="mt-2 w-full justify-start text-muted-foreground"
      >
        <PlusIcon aria-hidden />
        {translate('Add a ticket')}
      </Button>
    )
  }
  return (
    <form onSubmit={submit} onKeyDown={onKeyDown} className="mt-2 space-y-2">
      <Label htmlFor={inputId} className="sr-only">{translate('Ticket title')}</Label>
      <Input
        id={inputId} ref={input} value={title} maxLength={MAX_TITLE_LENGTH} autoComplete="off"
        aria-invalid={problem !== null} aria-describedby={problem === null ? undefined : `${inputId}-problem`}
        placeholder={translate('Ticket title')} onChange={(event) => setTitle(event.target.value)}
      />
      {problem === null ? null : <p id={`${inputId}-problem`} role="alert" className="text-sm text-destructive">{problem}</p>}
      <div className="flex gap-2">
        <Button type="submit" disabled={title.trim() === ''}>{translate('Add ticket')}</Button>
        <Button type="button" variant="ghost" onClick={close}>{translate('Cancel')}</Button>
      </div>
    </form>
  )
}
