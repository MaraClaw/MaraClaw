import * as Dialog from '@radix-ui/react-dialog'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { toast } from 'sonner'

import { BoardCandidateList } from '@/components/boards/board-candidate-list'
import { BoardDialogContent } from '@/components/boards/board-dialog'
import { BoardPersonOption, type BoardPerson } from '@/components/boards/board-person-option'
import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { boardAdminsOptions, setBoardAdminsOptions } from '@/hooks/board-options'
import { useBoardsDisabledFallback } from '@/hooks/use-boards'
import { useSessionMutation } from '@/hooks/use-session-mutation'
import { useTranslation } from '@/hooks/use-translation'
import { adminDraftChanged, boardFailure, type BoardMemberOut, type BoardOut } from '@/lib/boards-api'

type SaveMutation = ReturnType<typeof useSaveBoardAdmins>

function useSaveBoardAdmins(tenant: string | null) {
  return useSessionMutation(setBoardAdminsOptions(useQueryClient(), tenant))
}

const person = (admin: BoardMemberOut): BoardPerson => ({ id: admin.user_id, name: admin.display_name, email: admin.email, avatar: admin.avatar_url })

function AdminsPicker({ board, tenant, saved, save, onDone }: {
  readonly board: BoardOut
  readonly tenant: string | null
  readonly saved: readonly BoardMemberOut[]
  readonly save: SaveMutation
  readonly onDone: () => void
}) {
  const { t, number } = useTranslation()
  const savedIds = saved.map((admin) => admin.user_id)
  const [draft, setDraft] = useState<ReadonlySet<string>>(() => new Set(savedIds))
  const [added, setAdded] = useState<ReadonlyMap<string, BoardPerson>>(new Map())
  const failure = save.isError ? boardFailure(save.error) : null
  const known = new Map([...added.values(), ...saved.map(person)].map((entry) => [entry.id, entry]))
  const picked = [...known.values()].filter((entry) => draft.has(entry.id) || savedIds.includes(entry.id))

  function toggle(entry: BoardPerson, checked: boolean) {
    setDraft((previous) => {
      const next = new Set(previous)
      if (checked) next.add(entry.id)
      else next.delete(entry.id)
      return next
    })
    if (checked) setAdded((previous) => new Map(previous).set(entry.id, entry))
  }

  return (
    <div className="flex flex-col gap-5">
      <fieldset disabled={save.isPending} className="flex min-w-0 flex-col gap-2">
        <legend className="mb-2 text-sm font-medium">{t('Admins ({count})', { count: number(draft.size) })}</legend>
        {picked.length === 0 ? <p className="text-sm text-muted-foreground">{t('No admins yet. Add people below.')}</p> : (
          <div className="max-h-64 overflow-y-auto rounded-xl border border-border p-3">
            {picked.map((entry) => (
              <BoardPersonOption key={entry.id} person={entry} checked={draft.has(entry.id)} disabled={save.isPending} onChange={(checked) => toggle(entry, checked)} />
            ))}
          </div>
        )}
      </fieldset>
      <BoardCandidateList
        tenant={tenant} boardId={board.id} hidden={new Set(picked.map((entry) => entry.id))} draft={draft} disabled={save.isPending} onToggle={toggle}
      />
      {failure?.code === 'invalid_board_user'
        ? <p role="alert" className="text-sm text-destructive">{t('Someone you selected cannot be a board admin. They may be inactive or no longer in your organization.')}</p> : null}
      {save.isError && failure?.code !== 'invalid_board_user' && failure?.code !== 'boards_disabled'
        ? <ErrorToast error={save.error} message={t('Could not save the board admins. Try again.')} /> : null}
      <div className="flex flex-wrap justify-end gap-3">
        <Dialog.Close asChild><Button type="button" variant="outline" disabled={save.isPending}>{t('Cancel')}</Button></Dialog.Close>
        <Button
          type="button" disabled={save.isPending || !adminDraftChanged(savedIds, draft)}
          onClick={() => save.mutate({ boardId: board.id, userIds: [...draft] }, {
            onSuccess: () => { toast.success(t('Board admins saved.')); onDone() },
          })}
        >
          {t(save.isPending ? 'Saving…' : 'Save admins')}
        </Button>
      </div>
    </div>
  )
}

function AdminsLoader({ board, tenant, save, onDone }: {
  readonly board: BoardOut
  readonly tenant: string | null
  readonly save: SaveMutation
  readonly onDone: () => void
}) {
  const { t } = useTranslation()
  const admins = useQuery(boardAdminsOptions(tenant, board.id, true))
  useBoardsDisabledFallback(tenant, admins.error)
  if (admins.data) return <AdminsPicker board={board} tenant={tenant} saved={admins.data} save={save} onDone={onDone} />
  if (admins.isError) {
    return (
      <div className="flex flex-col items-start gap-3">
        <ErrorToast error={admins.error} message={t('Could not load the board admins. Try again.')} />
        <Button type="button" variant="outline" disabled={admins.isFetching} onClick={() => { void admins.refetch() }}>{t('Retry')}</Button>
      </div>
    )
  }
  return <p role="status" className="text-sm text-muted-foreground">{t('Loading admins…')}</p>
}

export function BoardAdminsDialog({ board, tenant }: { readonly board: BoardOut; readonly tenant: string | null }) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const save = useSaveBoardAdmins(tenant)
  return (
    <Dialog.Root open={open} onOpenChange={(next) => { if (!save.isPending) { setOpen(next); save.reset() } }}>
      <Dialog.Trigger asChild>
        <Button type="button" variant="outline" aria-label={t('Board admins of {name}', { name: board.name })}>{t('Board admins')}</Button>
      </Dialog.Trigger>
      <BoardDialogContent title={t('Board admins')} description={t('Board admins add people to “{name}” and set up its columns.', { name: board.name })}>
        <AdminsLoader board={board} tenant={tenant} save={save} onDone={() => setOpen(false)} />
      </BoardDialogContent>
    </Dialog.Root>
  )
}
