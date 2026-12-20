import { zodResolver } from '@hookform/resolvers/zod'
import * as Dialog from '@radix-ui/react-dialog'
import { useQueryClient } from '@tanstack/react-query'
import { useId, useState } from 'react'
import { useForm } from 'react-hook-form'

import { BoardDialogContent } from '@/components/boards/board-dialog'
import { BoardNameField, boardNameTaken } from '@/components/boards/board-name-field'
import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { renameBoardOptions } from '@/hooks/board-options'
import { useSessionMutation } from '@/hooks/use-session-mutation'
import { useTranslation } from '@/hooks/use-translation'
import { boardFailure, boardNameFormSchema, type BoardNameDraft, type BoardOut } from '@/lib/boards-api'

type RenameMutation = ReturnType<typeof useRenameBoard>

function useRenameBoard(tenant: string | null) {
  return useSessionMutation(renameBoardOptions(useQueryClient(), tenant))
}

function RenameForm({ board, rename, onDone }: { readonly board: BoardOut; readonly rename: RenameMutation; readonly onDone: () => void }) {
  const { t } = useTranslation()
  const id = useId()
  const form = useForm<BoardNameDraft>({ resolver: zodResolver(boardNameFormSchema), defaultValues: { name: board.name } })
  return (
    <form noValidate className="flex flex-col gap-5" onSubmit={form.handleSubmit(({ name }) => {
      if (rename.isPending) return
      if (name === board.name) return onDone()
      rename.mutate({ id: board.id, name }, {
        onSuccess: onDone,
        onError: (error) => {
          if (boardFailure(error).code !== 'board_name_taken') return
          form.setError('name', { type: 'server', message: boardNameTaken })
          form.setFocus('name')
        },
      })
    })}>
      <BoardNameField id={id} label={t('Board name')} registration={form.register('name')} error={form.formState.errors.name} pending={rename.isPending} />
      {rename.isError && boardFailure(rename.error).code !== 'board_name_taken'
        ? <ErrorToast error={rename.error} message={t('Could not rename the board. Try again.')} /> : null}
      <div className="flex flex-wrap justify-end gap-3">
        <Dialog.Close asChild><Button type="button" variant="outline" disabled={rename.isPending}>{t('Cancel')}</Button></Dialog.Close>
        <Button type="submit" disabled={rename.isPending}>{t(rename.isPending ? 'Saving…' : 'Save name')}</Button>
      </div>
    </form>
  )
}

export function BoardRenameDialog({ board, tenant }: { readonly board: BoardOut; readonly tenant: string | null }) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const rename = useRenameBoard(tenant)
  return (
    <Dialog.Root open={open} onOpenChange={(next) => { if (!rename.isPending) { setOpen(next); rename.reset() } }}>
      <Dialog.Trigger asChild>
        <Button type="button" variant="outline" aria-label={t('Rename {name}', { name: board.name })}>{t('Rename')}</Button>
      </Dialog.Trigger>
      <BoardDialogContent title={t('Rename board')} description={t('Choose a new name for “{name}”.', { name: board.name })}>
        <RenameForm board={board} rename={rename} onDone={() => setOpen(false)} />
      </BoardDialogContent>
    </Dialog.Root>
  )
}
