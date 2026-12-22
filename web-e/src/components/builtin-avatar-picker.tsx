import * as Dialog from '@radix-ui/react-dialog'
import { useRef, useState, type SyntheticEvent } from 'react'

import { Avatar, type AvatarKind } from '@/components/ui/avatar'
import { Button } from '@/components/ui/button'
import { useTranslation } from '@/hooks/use-translation'
import { builtinAvatarUrl } from '@/lib/avatars-api'
import type { AgentAvatar, UserAvatar } from '@/lib/engine-contracts.generated'
import { cn } from '@/lib/utils'

/** A button that offers the engine's drawings, and saves the chosen one. It sits inside an `AvatarEditor`. */
export function BuiltinAvatarPicker<Name extends AgentAvatar | UserAvatar>({ kind, avatars, nameOf, src, onChoose }: {
  readonly kind: AvatarKind
  readonly avatars: readonly Name[]
  readonly nameOf: (avatar: Name) => string
  readonly src: string | null | undefined
  /** Resolves to whether the choice was stored; the caller tells the user about success and failure. */
  readonly onChoose: (avatar: Name) => Promise<boolean>
}) {
  const { t } = useTranslation()
  const options = useRef<HTMLFieldSetElement>(null)
  const [open, setOpen] = useState(false)
  const [saving, setSaving] = useState(false)

  async function save(event: SyntheticEvent<HTMLFormElement>) {
    event.preventDefault()
    const chosen = new FormData(event.currentTarget).get('avatar')
    const avatar = avatars.find((name) => name === chosen)
    if (avatar === undefined) return
    setSaving(true)
    if (await onChoose(avatar)) setOpen(false)
    setSaving(false)
  }

  return (
    <Dialog.Root open={open} onOpenChange={(next) => { if (!saving) setOpen(next) }}>
      <Dialog.Trigger asChild><Button type="button" variant="outline" className="min-h-11">{t('Choose built-in avatar')}</Button></Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/60" />
        <Dialog.Content aria-describedby={undefined}
          onOpenAutoFocus={(event) => {
            const current = options.current?.querySelector<HTMLInputElement>('input:checked')
            if (!current) return
            event.preventDefault()
            current.focus()
          }}
          className="fixed top-1/2 left-1/2 z-50 max-h-[90svh] w-[calc(100%_-_2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 overflow-y-auto rounded-2xl border border-border bg-card p-6 shadow-card">
          <Dialog.Title className="font-display text-lg font-semibold">{t('Choose built-in avatar')}</Dialog.Title>
          <form className="mt-4 flex flex-col gap-4" onSubmit={(event) => { void save(event) }}>
            <fieldset ref={options} disabled={saving} className="grid grid-cols-5 gap-1 disabled:opacity-60">
              <legend className="sr-only">{t('Built-in avatars')}</legend>
              {avatars.map((avatar) => (
                <label key={avatar} title={nameOf(avatar)}
                  className={cn('relative cursor-pointer border-2 border-transparent p-1 hover:bg-muted has-checked:border-primary has-focus-visible:ring-2 has-focus-visible:ring-ring', kind === 'agent' ? 'rounded-2xl' : 'rounded-full')}>
                  <input type="radio" name="avatar" value={avatar} required defaultChecked={src === builtinAvatarUrl(avatar)} className="sr-only" />
                  <Avatar name={nameOf(avatar)} src={builtinAvatarUrl(avatar)} kind={kind} size="lg" className={cn('aspect-square size-full', kind === 'agent' && 'rounded-xl')} />
                  <span className="sr-only">{nameOf(avatar)}</span>
                </label>
              ))}
            </fieldset>
            <div className="flex flex-wrap justify-end gap-2">
              <Dialog.Close asChild><Button type="button" variant="outline" className="min-h-11" disabled={saving}>{t('Cancel')}</Button></Dialog.Close>
              <Button type="submit" className="min-h-11" disabled={saving}>{saving ? t('Saving…') : t('Save image')}</Button>
            </div>
          </form>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
