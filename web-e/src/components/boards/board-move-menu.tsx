import { EllipsisIcon } from 'lucide-react'
import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from 'react'
import { createPortal } from 'react-dom'

import { useBoardView } from '@/components/boards/board-view-context'
import { useTranslation } from '@/hooks/use-translation'
import type { BoardMove } from '@/lib/board-ordering'
import type { BoardTicketCardOut } from '@/lib/board-tickets-api'

type Item = { readonly key: string; readonly label: string; readonly move: BoardMove }
type Place = { readonly top: number; readonly left: number }

const GAP = 4
const MARGIN = 8

/**
 * The keyboard and screen-reader way to move a card, and the alternative to dragging it: one button per card opens a
 * menu of every other column and of up, down, top and bottom. Choosing an item runs the same move as a drop.
 */
export function BoardMoveMenu({ ticket }: { readonly ticket: BoardTicketCardOut }) {
  const { t: translate } = useTranslation()
  const view = useBoardView()
  const [items, setItems] = useState<readonly Item[] | null>(null)
  const [place, setPlace] = useState<Place | null>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const menu = useRef<HTMLDivElement>(null)
  const open = items !== null

  function openMenu() {
    const { index, count, more } = view.positionOf(ticket)
    const there: Item[] = view.columns
      .filter((column) => column.id !== ticket.column_id)
      .map((column) => ({ key: `column-${column.id}`, label: translate('Move to {name}', { name: column.name }), move: { kind: 'column', columnId: column.id } }))
    const here: Item[] = []
    if (index > 0) here.push({ key: 'up', label: translate('Move up'), move: { kind: 'up' } })
    if (index < count - 1 || more) here.push({ key: 'down', label: translate('Move down'), move: { kind: 'down' } })
    if (index > 0) here.push({ key: 'top', label: translate('Move to top'), move: { kind: 'top' } })
    if (index < count - 1 || more) here.push({ key: 'bottom', label: translate('Move to bottom'), move: { kind: 'bottom' } })
    setPlace(null)
    setItems([...there, ...here])
  }

  function close(returnFocus: boolean) {
    setItems(null)
    if (returnFocus) trigger.current?.focus()
  }

  // The menu sits under its button, or above it near the bottom of the screen, and never leaves the viewport.
  useLayoutEffect(() => {
    const button = trigger.current
    const box = menu.current
    if (!open || button === null || box === null) return
    const anchor = button.getBoundingClientRect()
    const below = anchor.bottom + GAP + box.offsetHeight <= window.innerHeight - MARGIN
    setPlace({
      top: below ? anchor.bottom + GAP : Math.max(MARGIN, anchor.top - GAP - box.offsetHeight),
      left: Math.min(Math.max(MARGIN, anchor.right - box.offsetWidth), window.innerWidth - box.offsetWidth - MARGIN),
    })
  }, [open])

  useEffect(() => {
    if (place !== null) menu.current?.querySelector<HTMLElement>('[role="menuitem"]')?.focus()
  }, [place])

  useEffect(() => {
    if (!open) return
    const away = (event: PointerEvent) => {
      if (event.target instanceof Node && !menu.current?.contains(event.target) && !trigger.current?.contains(event.target)) setItems(null)
    }
    const dismiss = () => setItems(null)
    document.addEventListener('pointerdown', away, true)
    window.addEventListener('resize', dismiss)
    window.addEventListener('scroll', dismiss, true)
    return () => {
      document.removeEventListener('pointerdown', away, true)
      window.removeEventListener('resize', dismiss)
      window.removeEventListener('scroll', dismiss, true)
    }
  }, [open])

  function onMenuKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    const entries = [...event.currentTarget.querySelectorAll<HTMLElement>('[role="menuitem"]')]
    const at = entries.indexOf(document.activeElement as HTMLElement)
    const go = (index: number) => { event.preventDefault(); entries.at(index % entries.length)?.focus() }
    switch (event.key) {
      case 'ArrowDown': go(at + 1); break
      case 'ArrowUp': go(at <= 0 ? -1 : at - 1); break
      case 'Home': go(0); break
      case 'End': go(-1); break
      case 'Escape': event.preventDefault(); event.stopPropagation(); close(true); break
      case 'Tab': close(true); break
      default:
    }
  }

  return (
    <>
      <button
        ref={trigger} type="button" data-ticket-move aria-haspopup="menu" aria-expanded={open}
        aria-label={translate('Move "{title}" to…', { title: ticket.title })}
        onClick={() => { if (open) close(false); else openMenu() }}
        className="relative inline-flex size-8 shrink-0 items-center justify-center rounded-md text-muted-foreground outline-none transition-colors after:absolute after:-inset-1.5 hover:bg-card hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring aria-expanded:bg-card aria-expanded:text-foreground motion-reduce:transition-none"
      >
        <EllipsisIcon aria-hidden className="size-4" />
      </button>
      {open ? createPortal(
        <div
          ref={menu} role="menu" aria-label={translate('Move "{title}"', { title: ticket.title })} onKeyDown={onMenuKeyDown}
          style={{ position: 'fixed', top: place?.top ?? 0, left: place?.left ?? 0, visibility: place === null ? 'hidden' : 'visible' }}
          className="z-50 w-60 max-w-[calc(100vw-1rem)] rounded-xl border border-border bg-popover p-1 text-popover-foreground shadow-lg"
        >
          {items.map((item) => (
            <button
              key={item.key} type="button" role="menuitem" tabIndex={-1}
              onClick={() => { close(false); view.moveTicket(ticket, item.move) }}
              className="flex min-h-11 w-full items-center rounded-lg px-3 text-left text-sm wrap-break-word outline-none hover:bg-muted focus-visible:bg-muted focus-visible:ring-2 focus-visible:ring-ring"
            >
              {item.label}
            </button>
          ))}
        </div>,
        document.body,
      ) : null}
    </>
  )
}
