import type { InfiniteData } from '@tanstack/react-query'

import type { BoardTicketCardOut, BoardTicketOut, BoardTicketsPageOut } from './board-tickets-api.ts'

/** The loaded pages of one column, as the infinite query holds them. */
export type ColumnPages = InfiniteData<BoardTicketsPageOut, string | null>

export type BoardMove =
  | { readonly kind: 'column'; readonly columnId: string }
  | { readonly kind: 'up' | 'down' | 'top' | 'bottom' }

/** Where a move puts the ticket: behind `afterId` (null = first) in `toColumnId`, as number `position` of `count` there. */
export type MovePlan = {
  readonly toColumnId: string
  readonly afterId: string | null
  readonly position: number
  readonly count: number
}

/** The ticket a slot sits behind once the dragged ticket is out of the list; `insertIndex` counts slots in the list as drawn, dragged ticket included. */
export function afterIdAt(ids: readonly string[], movedId: string, insertIndex: number): string | null {
  let after: string | null = null
  for (const id of ids.slice(0, Math.max(0, insertIndex))) if (id !== movedId) after = id
  return after
}

/** Every column's loaded ticket ids, in order: the menu moves only within what is loaded, so the caller loads the rest of a column first when it needs its end. */
export function planMove(
  move: BoardMove, ticket: { readonly id: string; readonly columnId: string }, idsByColumn: Readonly<Record<string, readonly string[]>>,
): MovePlan | null {
  if (move.kind === 'column') {
    if (move.columnId === ticket.columnId) return null
    // The column may already list the card, when someone else moved it there after the mover's copy was read.
    const target = (idsByColumn[move.columnId] ?? []).filter((id) => id !== ticket.id)
    return { toColumnId: move.columnId, afterId: target.at(-1) ?? null, position: target.length + 1, count: target.length + 1 }
  }
  const ids = idsByColumn[ticket.columnId] ?? []
  const index = ids.indexOf(ticket.id)
  if (index === -1) return null
  const last = ids.length - 1
  const to = ticket.columnId
  switch (move.kind) {
    case 'up': return index === 0 ? null : { toColumnId: to, afterId: ids[index - 2] ?? null, position: index, count: ids.length }
    case 'down': return index === last ? null : { toColumnId: to, afterId: ids[index + 1] ?? null, position: index + 2, count: ids.length }
    case 'top': return index === 0 ? null : { toColumnId: to, afterId: null, position: 1, count: ids.length }
    case 'bottom': return index === last ? null : { toColumnId: to, afterId: ids.at(-1) ?? null, position: ids.length, count: ids.length }
  }
}

/** Where a drop at `afterId` puts the card in `toColumnId` (whose loaded ids are `ids`), or null when it would not change anything or the neighbour is not there. */
export function dropPlan(toColumnId: string, ids: readonly string[], ticketId: string, afterId: string | null): MovePlan | null {
  const rest = ids.filter((id) => id !== ticketId)
  const at = afterId === null ? 0 : rest.indexOf(afterId) + 1
  if (afterId !== null && at === 0) return null
  if (ids.indexOf(ticketId) === at) return null
  return { toColumnId, afterId, position: at + 1, count: rest.length + 1 }
}

export type Row = { readonly index: number; readonly start: number; readonly size: number }

/** The slot a pointer at `offset` (from the top of the list's content) points at: before the first drawn row whose middle is below it, else after the last drawn row. */
export function dropSlot(offset: number, rows: readonly Row[]): number {
  const last = rows.at(-1)
  if (last === undefined) return 0
  const below = rows.find((row) => offset < row.start + row.size / 2)
  return below === undefined ? last.index + 1 : below.index
}

/** Where the drop line is drawn for a slot: the top edge of the row it points at, else the bottom edge of the row before it. */
export function slotOffset(slot: number, rows: readonly Row[]): number {
  const at = rows.find((row) => row.index === slot)
  if (at !== undefined) return at.start
  const before = rows.find((row) => row.index === slot - 1)
  return before === undefined ? 0 : before.start + before.size
}

export function removeTicket(data: ColumnPages, ticketId: string): ColumnPages {
  return { ...data, pages: data.pages.map((page) => ({ ...page, items: page.items.filter((item) => item.id !== ticketId) })) }
}

/** Swaps a ticket's card for a newer copy of itself, where it sits. */
export function replaceTicket(data: ColumnPages, card: BoardTicketCardOut): ColumnPages {
  return { ...data, pages: data.pages.map((page) => ({ ...page, items: page.items.map((item) => (item.id === card.id ? card : item)) })) }
}

/** Adds `ticket` behind `afterId` on that ticket's page, first when it is null, and last when the neighbour is not loaded. */
export function insertTicket(data: ColumnPages, ticket: BoardTicketCardOut, afterId: string | null): ColumnPages {
  if (afterId === null) return place(data, 0, 0, ticket)
  const pageIndex = data.pages.findIndex((page) => page.items.some((item) => item.id === afterId))
  if (pageIndex === -1) return appendTicket(data, ticket)
  const itemIndex = data.pages[pageIndex]?.items.findIndex((item) => item.id === afterId) ?? -1
  return place(data, pageIndex, itemIndex + 1, ticket)
}

export function appendTicket(data: ColumnPages, ticket: BoardTicketCardOut): ColumnPages {
  const pageIndex = Math.max(0, data.pages.length - 1)
  return place(data, pageIndex, data.pages[pageIndex]?.items.length ?? 0, ticket)
}

function place(data: ColumnPages, pageIndex: number, itemIndex: number, ticket: BoardTicketCardOut): ColumnPages {
  const pages = data.pages.map((page, index) => (index === pageIndex ? { ...page, items: [...page.items.slice(0, itemIndex), ticket, ...page.items.slice(itemIndex)] } : page))
  return { ...data, pages }
}

/** Each row once, first copy wins: a page boundary can repeat a row when rows move between reads. */
export function distinctById<Item extends { readonly id: string }>(pages: readonly { readonly items: readonly Item[] }[] | undefined): Item[] {
  const seen = new Set<string>()
  return (pages ?? []).flatMap((page) => page.items.filter((item) => {
    if (seen.has(item.id)) return false
    seen.add(item.id)
    return true
  }))
}

export const distinctTickets: (pages: readonly BoardTicketsPageOut[] | undefined) => BoardTicketCardOut[] = distinctById

/** A full ticket cut down to what its card shows. */
export function ticketCard(ticket: BoardTicketOut): BoardTicketCardOut {
  const { id, column_id, number, type, priority, title, assignee, author_name, version, created_at, updated_at } = ticket
  return { id, column_id, number, type, priority, title, assignee, author_name, version, created_at, updated_at }
}

/** The ticket to focus after a render: the one just moved, once its card is back on screen (the virtualizer may have rebuilt it). */
export function restoreTarget(pending: string | null, mounted: readonly string[]): string | null {
  return pending !== null && mounted.includes(pending) ? pending : null
}
