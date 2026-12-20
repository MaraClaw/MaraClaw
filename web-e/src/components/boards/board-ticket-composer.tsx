import * as Dialog from '@radix-ui/react-dialog'
import { PlusIcon } from 'lucide-react'
import { useState } from 'react'

import { BoardTicketCreateForm } from '@/components/boards/board-ticket-create-form'
import { useBoardView } from '@/components/boards/board-view-context'
import { keepSheetOpenInForm } from '@/components/boards/escape-cancels'
import { Button } from '@/components/ui/button'
import { createTicketOptions } from '@/hooks/board-ticket-options'
import { useMutation, useWorkspaceSession } from '@/hooks/session-workspace'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardColumnOut } from '@/lib/boards-api'

/**
 * The foot of a column: a button that opens a dialog for a new ticket. A new ticket joins the bottom of the column at once;
 * the dialog closes when the server accepts it and stays open, with the draft, when it refuses. While the create is in
 * flight nothing dismisses the dialog, and a click outside never does.
 */
export function BoardTicketComposer({ column }: { readonly column: BoardColumnOut }) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const view = useBoardView()
  const create = useMutation(createTicketOptions(scope.client, view.tenant, view.boardId, view.versions))
  const [open, setOpen] = useState(false)
  const heading = translate('Add a ticket to {name}', { name: column.name })

  function change(next: boolean) {
    if (!next && create.isPending) return
    if (next) create.reset()
    setOpen(next)
  }

  return (
    <Dialog.Root open={open} onOpenChange={change}>
      <Dialog.Trigger asChild>
        <Button type="button" variant="ghost" data-add-ticket aria-label={heading} className="mt-2 w-full justify-start text-muted-foreground">
          <PlusIcon aria-hidden />
          {translate('Add a ticket')}
        </Button>
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/60 backdrop-blur-sm" />
        <Dialog.Content
          aria-describedby={undefined}
          // Escape closes the mention list and the people search before it closes the dialog.
          onEscapeKeyDown={(event) => { if (create.isPending) event.preventDefault(); else keepSheetOpenInForm(event) }}
          onInteractOutside={(event) => event.preventDefault()}
          className="fixed top-1/2 left-1/2 z-50 max-h-[90svh] w-[calc(100%_-_2rem)] max-w-lg -translate-x-1/2 -translate-y-1/2 space-y-4 overflow-y-auto overscroll-contain rounded-2xl border border-border bg-card p-6 shadow-elevated"
        >
          <Dialog.Title className="font-display text-xl font-semibold">{heading}</Dialog.Title>
          <BoardTicketCreateForm
            columnId={column.id} pending={create.isPending} failure={create.error}
            onCreate={(ticket) => create.mutate(ticket, { onSuccess: () => setOpen(false) })}
            onCancel={() => change(false)}
          />
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}