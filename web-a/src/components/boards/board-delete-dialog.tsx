import * as Dialog from '@radix-ui/react-dialog'
import { useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'

import { BoardDialogContent } from '@/components/boards/board-dialog'
import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { deleteBoardOptions } from '@/hooks/board-options'
import { useSessionMutation } from '@/hooks/use-session-mutation'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardOut } from '@/lib/boards-api'

/** `onRemoved` runs once the board is gone from the refreshed list, so the caller can place focus where the row was. */
export function BoardDeleteDialog({ board, tenant, onRemoved }: {
  readonly board: BoardOut
  readonly tenant: string | null
  readonly onRemoved: () => void
}) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const options = deleteBoardOptions(useQueryClient(), tenant)
  const remove = useSessionMutation({ ...options, onSuccess: async () => { await options.onSuccess(); onRemoved() } })
  return (
    <Dialog.Root open={open} onOpenChange={(next) => { if (!remove.isPending) { setOpen(next); remove.reset() } }}>
      <Dialog.Trigger asChild>
        <Button type="button" variant="outline" aria-label={t('Delete {name}', { name: board.name })}>{t('Delete')}</Button>
      </Dialog.Trigger>
      <BoardDialogContent
        title={t('Delete board?')}
        description={t('“{name}” and everything on it will be deleted for all its members. This cannot be undone.', { name: board.name })}
      >
        {remove.isError ? <ErrorToast error={remove.error} message={t('Could not delete the board. Try again.')} /> : null}
        <div className="flex flex-wrap justify-end gap-3">
          <Dialog.Close asChild><Button type="button" variant="outline" disabled={remove.isPending}>{t('Cancel')}</Button></Dialog.Close>
          <Button type="button" variant="destructive" disabled={remove.isPending} onClick={() => remove.mutate(board.id)}>
            {t(remove.isPending ? 'Deleting…' : 'Delete board')}
          </Button>
        </div>
      </BoardDialogContent>
    </Dialog.Root>
  )
}
