import * as Dialog from '@radix-ui/react-dialog'
import type { ReactNode } from 'react'

export function BoardDialogContent({ title, description, children }: {
  readonly title: string
  readonly description: string
  readonly children: ReactNode
}) {
  return (
    <Dialog.Portal>
      <Dialog.Overlay className="fixed inset-0 z-50 bg-background/80 motion-safe:animate-in motion-safe:fade-in-0" />
      <Dialog.Content className="fixed inset-x-4 top-1/2 z-50 mx-auto flex max-h-[90svh] max-w-xl -translate-y-1/2 flex-col gap-5 overflow-y-auto rounded-2xl border border-border bg-card p-6 shadow-card outline-none [overflow-wrap:anywhere]">
        <Dialog.Title className="font-display text-lg font-semibold">{title}</Dialog.Title>
        <Dialog.Description className="text-sm leading-relaxed text-muted-foreground">{description}</Dialog.Description>
        {children}
      </Dialog.Content>
    </Dialog.Portal>
  )
}
