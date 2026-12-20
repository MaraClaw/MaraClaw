import { ChevronDown, ChevronUp, Pencil, Trash2 } from 'lucide-react'
import { useEffect, useId, useRef, useState, type FormEvent } from 'react'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { cancelOnEscape, escapeCancelsMark } from '@/components/boards/escape-cancels'
import { Label } from '@/components/ui/label'
import { Select } from '@/components/ui/select'
import { IconTooltip } from '@/components/ui/tooltip'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardColumnOut } from '@/lib/boards-api'
import { checkColumnName, COLUMN_NAME_MAX } from '@/lib/board-columns'

export type ColumnRowMode = 'view' | 'rename' | 'delete' | 'delete-target'

type Props = {
  readonly column: BoardColumnOut
  readonly index: number
  readonly count: number
  readonly mode: ColumnRowMode
  /** The other columns, one of which takes the tickets of this column when it is deleted. */
  readonly targets: readonly BoardColumnOut[]
  readonly busy: boolean
  readonly problem: string | null
  readonly onMove: (direction: 'up' | 'down') => void
  readonly onStartRename: () => void
  readonly onStartDelete: () => void
  readonly onCancel: () => void
  readonly onRename: (name: string) => void
  readonly onDelete: (moveTo?: string) => void
}

const iconButton = 'size-11 shrink-0'

/** One column of the board in the settings: its name, the buttons that move or change it, and its inline rename or delete form. */
export function BoardColumnRow(props: Props) {
  const { t: translate } = useTranslation()
  const { column, index, count, mode, busy, problem } = props
  const name = column.name
  return (
    <li className="space-y-2 rounded-xl border border-border px-3 py-2" data-column-row={column.id}>
      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
        <p className="min-w-0 flex-1 basis-32 wrap-break-word text-sm font-medium text-foreground">{name}</p>
        <div className="flex items-center">
          <IconTooltip label={translate('Rename {name}', { name })}>
            <Button variant="ghost" size="icon" className={iconButton} data-rename={column.id} aria-label={translate('Rename {name}', { name })} disabled={busy} onClick={props.onStartRename}>
              <Pencil aria-hidden />
            </Button>
          </IconTooltip>
          <IconTooltip label={translate('Move {name} up', { name })}>
            <Button variant="ghost" size="icon" className={iconButton} data-move={`${column.id}:up`} aria-label={translate('Move {name} up', { name })} disabled={busy || index === 0} onClick={() => props.onMove('up')}>
              <ChevronUp aria-hidden />
            </Button>
          </IconTooltip>
          <IconTooltip label={translate('Move {name} down', { name })}>
            <Button variant="ghost" size="icon" className={iconButton} data-move={`${column.id}:down`} aria-label={translate('Move {name} down', { name })} disabled={busy || index === count - 1} onClick={() => props.onMove('down')}>
              <ChevronDown aria-hidden />
            </Button>
          </IconTooltip>
          <IconTooltip label={translate('Delete {name}', { name })}>
            <Button variant="ghost" size="icon" className={iconButton} data-delete={column.id} aria-label={translate('Delete {name}', { name })} disabled={busy} onClick={props.onStartDelete}>
              <Trash2 aria-hidden />
            </Button>
          </IconTooltip>
        </div>
      </div>
      {mode === 'rename' ? <RenameForm {...props} /> : null}
      {mode === 'delete' || mode === 'delete-target' ? <DeleteConfirmation {...props} needsTarget={mode === 'delete-target'} /> : null}
      {problem && mode === 'view' ? <p role="alert" className="text-sm text-destructive">{problem}</p> : null}
    </li>
  )
}

function RenameForm({ column, busy, problem, onCancel, onRename }: Props) {
  const { t: translate } = useTranslation()
  const [draft, setDraft] = useState(column.name)
  const [invalid, setInvalid] = useState<string | null>(null)
  const inputId = useId()
  const messageId = useId()
  const message = invalid ?? problem

  function submit(event: FormEvent) {
    event.preventDefault()
    const checked = checkColumnName(draft)
    if (checked.problem === 'empty') return setInvalid(translate('Enter a column name.'))
    if (checked.problem === 'too_long') return setInvalid(translate('Use {max} characters or fewer.', { max: COLUMN_NAME_MAX }))
    setInvalid(null)
    if (checked.name === column.name) return onCancel()
    onRename(checked.name)
  }

  return (
    <form noValidate onSubmit={submit} {...escapeCancelsMark} onKeyDown={(event) => cancelOnEscape(event, onCancel)} className="space-y-2">
      <Label htmlFor={inputId}>{translate('Column name')}</Label>
      <div className="flex flex-wrap gap-2">
        <Input
          id={inputId} autoFocus value={draft} className="min-w-0 flex-1 basis-40"
          aria-invalid={message !== null} aria-describedby={message === null ? undefined : messageId}
          onChange={(event) => { setDraft(event.target.value); setInvalid(null) }}
        />
        <Button type="submit" disabled={busy}>{translate('Save')}</Button>
        <Button type="button" variant="ghost" disabled={busy} onClick={onCancel}>{translate('Cancel')}</Button>
      </div>
      {message === null ? null : <p id={messageId} role="alert" className="text-sm text-destructive">{message}</p>}
    </form>
  )
}

function DeleteConfirmation({ column, targets, busy, problem, needsTarget, onCancel, onDelete }: Props & { readonly needsTarget: boolean }) {
  const { t: translate } = useTranslation()
  const [moveTo, setMoveTo] = useState('')
  const group = useRef<HTMLDivElement>(null)
  const selectId = useId()
  // The confirmation takes focus when it opens, and again when it asks for a target.
  useEffect(() => { group.current?.focus() }, [needsTarget])

  return (
    <div
      ref={group} tabIndex={-1} role="group" aria-label={translate('Delete “{name}”?', { name: column.name })}
      {...escapeCancelsMark} onKeyDown={(event) => cancelOnEscape(event, onCancel)}
      className="space-y-3 rounded-lg bg-muted/60 p-3 outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <p className="wrap-break-word text-sm">
        {needsTarget ? translate('This column still has tickets. Choose a column to move them to.') : translate('Delete “{name}”? This cannot be undone.', { name: column.name })}
      </p>
      {needsTarget ? (
        targets.length === 0 ? (
          <p className="text-sm text-muted-foreground">{translate('Add another column first, so the tickets in this one have somewhere to go.')}</p>
        ) : (
          <div className="space-y-2">
            <Label htmlFor={selectId}>{translate('Move tickets to')}</Label>
            <Select id={selectId} value={moveTo} onChange={(event) => setMoveTo(event.target.value)}>
              <option value="">{translate('Choose a column')}</option>
              {targets.map((target) => <option key={target.id} value={target.id}>{target.name}</option>)}
            </Select>
          </div>
        )
      ) : null}
      {problem ? <p role="alert" className="text-sm text-destructive">{problem}</p> : null}
      <div className="flex flex-wrap gap-2">
        <Button
          variant="outline" className="border-destructive/40 text-destructive hover:bg-destructive/10 hover:text-destructive"
          disabled={busy || (needsTarget && moveTo === '')}
          onClick={() => (needsTarget ? onDelete(moveTo) : onDelete())}
        >{needsTarget ? translate('Delete and move tickets') : translate('Delete')}</Button>
        <Button variant="ghost" disabled={busy} onClick={onCancel}>{translate('Cancel')}</Button>
      </div>
    </div>
  )
}
