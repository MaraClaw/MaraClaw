import * as Dialog from '@radix-ui/react-dialog'
import { useId, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from 'react'
import { flushSync } from 'react-dom'

import { Avatar, type AvatarKind } from '@/components/ui/avatar'
import { Button } from '@/components/ui/button'
import { useTranslation } from '@/hooks/use-translation'
import { CENTERED_CROP, cropSquare, dragCrop, MAX_CROP_ZOOM, type AvatarCrop } from '@/lib/avatar-crop'
import { isBuiltinAvatar } from '@/lib/avatar-path'
import { cn } from '@/lib/utils'

const EXPORT_PIXELS = 512

/** Shows an avatar with the controls to choose, position and remove its image. */
export function AvatarEditor({ name, src, kind, onSave, onRemove, children }: {
  readonly name: string
  readonly src: string | null | undefined
  readonly kind: AvatarKind
  /** Both resolve to whether the change was stored; the caller tells the user about success and failure. */
  readonly onSave: (image: Blob) => Promise<boolean>
  readonly onRemove: () => Promise<boolean>
  /** Another way to choose an image, beside the first. */
  readonly children?: ReactNode
}) {
  const { t } = useTranslation()
  const field = useId()
  const input = useRef<HTMLInputElement>(null)
  const [bitmap, setBitmap] = useState<ImageBitmap | null>(null)
  const [unreadable, setUnreadable] = useState(false)
  const [removing, setRemoving] = useState(false)

  async function choose(file: File) {
    try {
      setBitmap(await createImageBitmap(file))
      setUnreadable(false)
    } catch {
      setUnreadable(true)
    }
  }

  async function remove() {
    setRemoving(true)
    const removed = await onRemove()
    // A disabled field takes no focus, so it is enabled again first.
    flushSync(() => { setRemoving(false) })
    if (removed) input.current?.focus()
  }

  return (
    <div className="flex flex-wrap items-center gap-4">
      <Avatar name={name} src={src} kind={kind} size="lg" />
      <div className="flex min-w-0 flex-1 flex-col items-start gap-2">
        <div className="flex flex-wrap gap-2">
          <input ref={input} id={field} type="file" accept="image/png,image/jpeg,image/webp" className="peer sr-only"
            aria-describedby={unreadable ? `${field}-hint ${field}-error` : `${field}-hint`} aria-invalid={unreadable} disabled={removing}
            onChange={(event) => {
              const file = event.currentTarget.files?.[0]
              event.currentTarget.value = ''
              if (file) void choose(file)
            }} />
          <Button asChild variant="outline" className="min-h-11 peer-focus-visible:ring-2 peer-focus-visible:ring-ring peer-focus-visible:ring-offset-2">
            <label htmlFor={field} className={removing ? 'cursor-not-allowed opacity-50' : 'cursor-pointer'}>{t('Choose image')}</label>
          </Button>
          {children}
          {src && !isBuiltinAvatar(src) ? (
            <Button type="button" variant="ghost" className="min-h-11" disabled={removing} onClick={() => { void remove() }}>
              {removing ? t('Removing…') : t('Remove image')}
            </Button>
          ) : null}
        </div>
        <p id={`${field}-hint`} className="text-sm text-muted-foreground">{t('PNG, JPEG or WebP.')}</p>
        {unreadable ? <p id={`${field}-error`} role="alert" className="text-sm text-destructive">{t('This file could not be read as an image. Choose a PNG, JPEG or WebP image.')}</p> : null}
      </div>
      {bitmap ? (
        <CropDialog bitmap={bitmap} kind={kind} onSave={onSave} returnFocus={input}
          onClose={() => { setBitmap(null); bitmap.close() }} />
      ) : null}
    </div>
  )
}

function CropDialog({ bitmap, kind, onSave, onClose, returnFocus }: {
  readonly bitmap: ImageBitmap
  readonly kind: AvatarKind
  readonly onSave: (image: Blob) => Promise<boolean>
  readonly onClose: () => void
  readonly returnFocus: RefObject<HTMLInputElement | null>
}) {
  const { t } = useTranslation()
  const canvas = useRef<HTMLCanvasElement>(null)
  const [crop, setCrop] = useState(CENTERED_CROP)
  const [saving, setSaving] = useState(false)
  const { side } = cropSquare(bitmap, crop)

  async function save() {
    const element = canvas.current
    if (element === null) return
    setSaving(true)
    const image = await new Promise<Blob | null>((resolve) => { element.toBlob(resolve, 'image/webp', 0.92) })
    if (image !== null && await onSave(image)) onClose()
    else setSaving(false)
  }

  return (
    <Dialog.Root open onOpenChange={(open) => { if (!open && !saving) onClose() }}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/60" />
        <Dialog.Content
          onCloseAutoFocus={(event) => { event.preventDefault(); returnFocus.current?.focus() }}
          className="fixed top-1/2 left-1/2 z-50 flex max-h-[90svh] w-[calc(100%_-_2rem)] max-w-sm -translate-x-1/2 -translate-y-1/2 flex-col gap-4 overflow-y-auto rounded-2xl border border-border bg-card p-6 shadow-card">
          <Dialog.Title className="font-display text-lg font-semibold">{t('Position the image')}</Dialog.Title>
          <Dialog.Description className="text-sm text-muted-foreground">{t('Drag the image or use the sliders.')}</Dialog.Description>
          <CropCanvas ref={canvas} bitmap={bitmap} crop={crop} kind={kind} label={t('Preview')} onCrop={saving ? undefined : setCrop} />
          <fieldset disabled={saving} className="flex flex-col gap-1">
            <CropSlider label={t('Zoom')} min={1} max={MAX_CROP_ZOOM} step={0.05} value={crop.zoom}
              onChange={(zoom) => { setCrop({ ...crop, zoom }) }} />
            <CropSlider label={t('Horizontal position')} min={0} max={100} step={1} value={crop.x} disabled={bitmap.width <= side}
              onChange={(x) => { setCrop({ ...crop, x }) }} />
            <CropSlider label={t('Vertical position')} min={0} max={100} step={1} value={crop.y} disabled={bitmap.height <= side}
              onChange={(y) => { setCrop({ ...crop, y }) }} />
          </fieldset>
          <div className="flex flex-wrap justify-end gap-2">
            <Dialog.Close asChild><Button type="button" variant="outline" className="min-h-11" disabled={saving}>{t('Cancel')}</Button></Dialog.Close>
            <Button type="button" className="min-h-11" disabled={saving} onClick={() => { void save() }}>{saving ? t('Saving…') : t('Save image')}</Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}

/** Draws the framed square. The same canvas is what gets stored, so the preview cannot differ from the result. */
function CropCanvas({ ref, bitmap, crop, kind, label, onCrop }: {
  readonly ref: RefObject<HTMLCanvasElement | null>
  readonly bitmap: ImageBitmap
  readonly crop: AvatarCrop
  readonly kind: AvatarKind
  readonly label: string
  readonly onCrop: ((crop: AvatarCrop) => void) | undefined
}) {
  const last = useRef({ x: 0, y: 0 })

  useLayoutEffect(() => {
    const context = ref.current?.getContext('2d')
    if (!context) return
    const { left, top, side } = cropSquare(bitmap, crop)
    context.imageSmoothingQuality = 'high'
    context.clearRect(0, 0, EXPORT_PIXELS, EXPORT_PIXELS)
    context.drawImage(bitmap, left, top, side, side, 0, 0, EXPORT_PIXELS, EXPORT_PIXELS)
  }, [ref, bitmap, crop])

  return (
    <canvas ref={ref} role="img" aria-label={label} width={EXPORT_PIXELS} height={EXPORT_PIXELS}
      className={cn('mx-auto size-56 max-w-full shrink-0 cursor-grab touch-none bg-muted active:cursor-grabbing', kind === 'agent' ? 'rounded-3xl' : 'rounded-full')}
      onPointerDown={(event) => {
        event.currentTarget.setPointerCapture(event.pointerId)
        last.current = { x: event.clientX, y: event.clientY }
      }}
      onPointerMove={(event) => {
        if (onCrop === undefined || !event.currentTarget.hasPointerCapture(event.pointerId)) return
        const frame = event.currentTarget.getBoundingClientRect().width
        onCrop(dragCrop(bitmap, crop, { x: (event.clientX - last.current.x) / frame, y: (event.clientY - last.current.y) / frame }))
        last.current = { x: event.clientX, y: event.clientY }
      }} />
  )
}

function CropSlider({ label, value, onChange, ...range }: {
  readonly label: string
  readonly value: number
  readonly min: number
  readonly max: number
  readonly step: number
  readonly disabled?: boolean
  readonly onChange: (value: number) => void
}) {
  return (
    <label className="flex min-h-11 flex-wrap items-center gap-x-3 text-sm">
      <span className="w-36 shrink-0">{label}</span>
      <input type="range" {...range} value={value} className="min-w-32 flex-1 accent-primary disabled:opacity-50"
        onChange={(event) => { onChange(event.currentTarget.valueAsNumber) }} />
    </label>
  )
}
