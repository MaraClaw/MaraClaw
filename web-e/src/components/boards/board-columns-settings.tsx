import { useEffect, useId, useRef, useState, type FormEvent } from 'react'

import { BoardColumnRow, type ColumnRowMode } from '@/components/boards/board-column-row'
import { BoardRequestFailure } from '@/components/boards/board-request-failure'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { createColumnOptions, deleteColumnOptions, moveColumnOptions, renameColumnOptions } from '@/hooks/board-options'
import { useMutation, useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { useAuth } from '@/hooks/use-auth'
import { useTranslation } from '@/hooks/use-translation'
import { boardFailure, type BoardOut } from '@/lib/boards-api'
import { boardFailureMessage } from '@/lib/boards-messages'
import { boardColumnsOptions } from '@/lib/boards-query'
import { checkColumnName, columnMoveTarget, COLUMN_NAME_MAX, deleteTargets } from '@/lib/board-columns'

type Open = { readonly id: string; readonly mode: Exclude<ColumnRowMode, 'view'> } | null
type Problem = { readonly id: string; readonly message: string } | null

/** The board's columns in order: add one, rename, move up or down, delete (naming a column for its tickets when it has any). */
export function BoardColumnsSettings({ board }: { readonly board: BoardOut }) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const { user } = useAuth()
  const tenant = user?.tenant_id ?? null
  const columns = useQuery(boardColumnsOptions(tenant, board.id))
  const create = useMutation(createColumnOptions(scope.client, tenant, board.id))
  const rename = useMutation(renameColumnOptions(scope.client, tenant, board.id))
  const move = useMutation(moveColumnOptions(scope.client, tenant, board.id))
  const remove = useMutation(deleteColumnOptions(scope.client, tenant, board.id))
  const busy = create.isPending || rename.isPending || move.isPending || remove.isPending
  const items = columns.data?.items ?? []

  const [open, setOpen] = useState<Open>(null)
  const [problem, setProblem] = useState<Problem>(null)
  const [announcement, setAnnouncement] = useState('')
  const [name, setName] = useState('')
  const [nameProblem, setNameProblem] = useState<string | null>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const nameInput = useRef<HTMLInputElement>(null)
  const list = useRef<HTMLOListElement>(null)
  const returnFocus = useRef<string | null>(null)
  const moved = useRef<{ readonly id: string; readonly direction: 'up' | 'down' } | null>(null)
  const deleted = useRef<string | null>(null)
  const nameId = useId()
  const nameProblemId = useId()

  // Closing a form returns focus to the control that opened it.
  useEffect(() => {
    if (open !== null) return
    const selector = returnFocus.current
    returnFocus.current = null
    if (selector !== null) list.current?.querySelector<HTMLElement>(selector)?.focus()
  }, [open])

  // A moved column keeps focus on its button; at the end of the list the opposite arrow takes it.
  useEffect(() => {
    const target = moved.current
    if (target === null || move.isPending) return
    moved.current = null
    const find = (direction: 'up' | 'down') => list.current?.querySelector<HTMLButtonElement>(`[data-move="${target.id}:${direction}"]`)
    const same = find(target.direction)
    const other = find(target.direction === 'up' ? 'down' : 'up')
    ;(same && !same.disabled ? same : other)?.focus()
  }, [columns.data, move.isPending])

  // A column deleted here takes its row with it, so focus moves to the list's heading; one deleted elsewhere leaves focus alone.
  useEffect(() => {
    if (deleted.current === null || columns.data?.items.some((column) => column.id === deleted.current)) return
    deleted.current = null
    heading.current?.focus()
  }, [columns.data])

  function close(selector: string | null) {
    returnFocus.current = selector
    setProblem(null)
    setOpen(null)
  }

  function submitCreate(event: FormEvent) {
    event.preventDefault()
    const checked = checkColumnName(name)
    if (checked.problem === 'empty') return setNameProblem(translate('Enter a column name.'))
    if (checked.problem === 'too_long') return setNameProblem(translate('Use {max} characters or fewer.', { max: COLUMN_NAME_MAX }))
    setNameProblem(null)
    create.mutate(checked.name, {
      onSuccess() {
        setName('')
        setAnnouncement(translate('Column added.'))
        nameInput.current?.focus()
      },
      onError(error) { setNameProblem(boardFailureMessage(error, 'create-column', translate)) },
    })
  }

  function moveColumn(columnId: string, columnName: string, direction: 'up' | 'down') {
    const target = columnMoveTarget(items, columnId, direction)
    if (target === null) return
    const position = items.findIndex((column) => column.id === columnId) + (direction === 'up' ? 0 : 2)
    moved.current = { id: columnId, direction }
    setProblem(null)
    move.mutate({ columnId, afterId: target.afterId }, {
      onSuccess() { setAnnouncement(translate('Moved {name} to position {position} of {count}.', { name: columnName, position, count: items.length })) },
      onError(error) { setProblem({ id: columnId, message: boardFailureMessage(error, 'move-column', translate) }) },
    })
  }

  function renameColumn(columnId: string, newName: string) {
    setProblem(null)
    rename.mutate({ columnId, name: newName }, {
      onSuccess() { setAnnouncement(translate('Column renamed.')); close(`[data-rename="${columnId}"]`) },
      onError(error) { setProblem({ id: columnId, message: boardFailureMessage(error, 'rename-column', translate) }) },
    })
  }

  function deleteColumn(columnId: string, moveTo?: string) {
    setProblem(null)
    deleted.current = columnId
    remove.mutate(moveTo === undefined ? { columnId } : { columnId, moveTo }, {
      onSuccess() { setOpen(null); setAnnouncement(translate('Column deleted.')) },
      onError(error) {
        deleted.current = null
        // A column with tickets asks where they go instead of failing.
        if (boardFailure(error).code === 'column_not_empty') return setOpen({ id: columnId, mode: 'delete-target' })
        setProblem({ id: columnId, message: boardFailureMessage(error, 'delete-column', translate) })
      },
    })
  }

  return (
    <section className="space-y-4">
      <form noValidate onSubmit={submitCreate} className="space-y-2">
        <Label htmlFor={nameId}>{translate('New column name')}</Label>
        <div className="flex flex-wrap gap-2">
          <Input
            id={nameId} ref={nameInput} value={name} className="min-w-0 flex-1 basis-40"
            aria-invalid={nameProblem !== null} aria-describedby={nameProblem === null ? undefined : nameProblemId}
            onChange={scope.effect((event) => { setName(event.target.value); setNameProblem(null) })}
          />
          <Button type="submit" disabled={busy}>{translate('Add column')}</Button>
        </div>
        {nameProblem === null ? null : <p id={nameProblemId} role="alert" className="text-sm text-destructive">{nameProblem}</p>}
      </form>
      <h3 ref={heading} tabIndex={-1} className="text-sm font-medium outline-none focus-visible:ring-2 focus-visible:ring-ring">{translate('Columns')}</h3>
      <p role="status" className="sr-only">{announcement}</p>
      {columns.isPending ? (
        <p role="status" className="text-sm text-muted-foreground">{translate('Loading columns…')}</p>
      ) : columns.isError && items.length === 0 ? (
        <BoardRequestFailure error={columns.error} action="load" retrying={columns.isFetching} onRetry={() => { void columns.refetch() }} />
      ) : items.length === 0 ? (
        <p className="text-sm text-muted-foreground">{translate('No columns yet.')}</p>
      ) : (
        <ol ref={list} className="space-y-2">
          {items.map((column, index) => (
            <BoardColumnRow
              key={column.id} column={column} index={index} count={items.length} busy={busy}
              mode={open?.id === column.id ? open.mode : 'view'}
              targets={deleteTargets(items, column.id)}
              problem={problem?.id === column.id ? problem.message : null}
              onMove={(direction) => moveColumn(column.id, column.name, direction)}
              onStartRename={() => { setProblem(null); setOpen({ id: column.id, mode: 'rename' }) }}
              onStartDelete={() => { setProblem(null); setOpen({ id: column.id, mode: 'delete' }) }}
              onCancel={() => close(open?.mode === 'rename' ? `[data-rename="${column.id}"]` : `[data-delete="${column.id}"]`)}
              onRename={(newName) => renameColumn(column.id, newName)}
              onDelete={(moveTo) => deleteColumn(column.id, moveTo)}
            />
          ))}
        </ol>
      )}
    </section>
  )
}
