import { useId, useState, type FormEvent } from 'react'

import type { TicketSave } from '@/components/boards/board-view-context'
import { cancelOnEscape, escapeCancelsMark } from '@/components/boards/escape-cancels'
import { MentionComposer } from '@/components/boards/mention-composer'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useTranslation } from '@/hooks/use-translation'
import { mentionPayload, type MentionRef } from '@/lib/board-mentions'
import { MAX_TICKET_DESCRIPTION_LENGTH, MAX_TICKET_TITLE_LENGTH, type BoardTicketOut } from '@/lib/board-tickets-api'

/** The title and description of a ticket, open for editing. Only what changed is sent; the description carries the people it names. */
export function BoardTicketFields({ base, save, saving, onDone }: {
  readonly base: BoardTicketOut
  readonly save: TicketSave
  readonly saving: boolean
  readonly onDone: () => void
}) {
  const { t: translate } = useTranslation()
  const [title, setTitle] = useState(base.title)
  const [description, setDescription] = useState(base.description)
  const [refs, setRefs] = useState<readonly MentionRef[]>(base.mentions)
  const titleId = useId()
  const descriptionId = useId()
  const text = title.trim()
  const titleChanged = text !== base.title
  const descriptionChanged = description !== base.description
  const canSave = text !== '' && (titleChanged || descriptionChanged) && !saving

  function submit(event: FormEvent) {
    event.preventDefault()
    if (!canSave) return
    save(
      { ...(titleChanged ? { title: text } : {}), ...(descriptionChanged ? { description, mentions: mentionPayload(description, refs) } : {}) },
      { onSuccess: onDone },
    )
  }

  return (
    <form
      onSubmit={submit} {...escapeCancelsMark} className="space-y-4"
      onKeyDown={(event) => { if (!event.defaultPrevented) cancelOnEscape(event, onDone) }}
    >
      <div className="space-y-2">
        <Label htmlFor={titleId}>{translate('Title')}</Label>
        <Input id={titleId} value={title} maxLength={MAX_TICKET_TITLE_LENGTH} autoComplete="off" autoFocus onChange={(event) => setTitle(event.target.value)} />
      </div>
      <div className="space-y-2">
        <Label htmlFor={descriptionId}>{translate('Description')}</Label>
        <MentionComposer
          id={descriptionId} value={description} refs={refs} maxLength={MAX_TICKET_DESCRIPTION_LENGTH} className="min-h-40"
          onChange={(value, next) => { setDescription(value); setRefs(next) }}
        />
      </div>
      <div className="flex gap-2">
        <Button type="submit" disabled={!canSave}>{translate('Save changes')}</Button>
        <Button type="button" variant="ghost" onClick={onDone}>{translate('Cancel')}</Button>
      </div>
    </form>
  )
}
