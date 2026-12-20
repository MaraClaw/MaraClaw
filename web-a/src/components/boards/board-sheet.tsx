import * as Dialog from '@radix-ui/react-dialog'
import { X } from 'lucide-react'
import type { ReactNode } from 'react'

import { useTranslation } from '@/hooks/use-translation'

/**
 * A panel that slides in from the end edge: Radix Dialog with its required title and description, so it traps focus,
 * closes on Escape and hands focus back to whatever opened it unless `onCloseAutoFocus` takes over. The panel scrolls
 * inside itself; `children` fill what is left under the header.
 */
export function BoardSheetContent({ title, description, onEscapeKeyDown, onCloseAutoFocus, children }: {
  readonly title: ReactNode
  readonly description: ReactNode
  readonly onEscapeKeyDown?: (event: KeyboardEvent) => void
  readonly onCloseAutoFocus?: (event: Event) => void
  readonly children: ReactNode
}) {
  const { t } = useTranslation()
  return (
    <Dialog.Portal>
      <Dialog.Overlay className="fixed inset-0 z-50 bg-background/80 motion-safe:animate-in motion-safe:fade-in-0" />
      <Dialog.Content
        onEscapeKeyDown={onEscapeKeyDown} onCloseAutoFocus={onCloseAutoFocus}
        className="fixed inset-y-0 end-0 z-50 flex w-full flex-col gap-0 border-s border-border bg-card shadow-card outline-none sm:max-w-xl motion-safe:animate-in motion-safe:slide-in-from-right motion-safe:duration-200"
      >
        <header className="flex flex-col gap-1.5 p-6 pe-16 pb-4">
          <Dialog.Title className="font-display text-lg font-semibold wrap-break-word">{title}</Dialog.Title>
          <Dialog.Description className="text-sm leading-relaxed text-muted-foreground wrap-break-word">{description}</Dialog.Description>
        </header>
        <Dialog.Close
          aria-label={t('Close')}
          className="absolute end-3 top-3 inline-flex size-11 items-center justify-center rounded-xl text-muted-foreground outline-none hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
        >
          <X aria-hidden className="size-4" />
        </Dialog.Close>
        {children}
      </Dialog.Content>
    </Dialog.Portal>
  )
}
