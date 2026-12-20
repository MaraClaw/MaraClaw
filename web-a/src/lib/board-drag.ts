/** The data a dragged card carries, and the data a column offers a drop: plain records the drag library hands back untouched. */
export type TicketDrag = { readonly ticketId: string; readonly columnId: string; readonly version: number }
export type ColumnDrop = { readonly columnId: string; readonly afterId: string | null; readonly slot: number }

export function ticketDragData(ticket: { readonly id: string; readonly column_id: string; readonly version: number }): Record<string, unknown> {
  return { type: 'ticket', ticketId: ticket.id, columnId: ticket.column_id, version: ticket.version }
}

export function columnDropData(columnId: string, afterId: string | null, slot: number): Record<string, unknown> {
  return { type: 'column', columnId, afterId, slot }
}

export function readTicketDrag(data: Readonly<Record<string, unknown>>): TicketDrag | null {
  const { type, ticketId, columnId, version } = data
  return type === 'ticket' && typeof ticketId === 'string' && typeof columnId === 'string' && typeof version === 'number'
    ? { ticketId, columnId, version } : null
}

export function readColumnDrop(data: Readonly<Record<string, unknown>>): ColumnDrop | null {
  const { type, columnId, afterId, slot } = data
  return type === 'column' && typeof columnId === 'string' && (afterId === null || typeof afterId === 'string') && typeof slot === 'number'
    ? { columnId, afterId, slot } : null
}
