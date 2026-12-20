import assert from 'node:assert/strict'
import { test } from 'node:test'

import { columnDropData, readColumnDrop, readTicketDrag, ticketDragData } from '../src/lib/board-drag.ts'

test('what a dragged card carries reads back as the same ticket, column and version', () => {
  const data = ticketDragData({ id: 't1', column_id: 'c1', version: 3 })
  assert.deepEqual(readTicketDrag(data), { ticketId: 't1', columnId: 'c1', version: 3 })
})

test('what a column offers a drop reads back as the same column, neighbour and slot, null neighbour included', () => {
  assert.deepEqual(readColumnDrop(columnDropData('c2', 't9', 4)), { columnId: 'c2', afterId: 't9', slot: 4 })
  assert.deepEqual(readColumnDrop(columnDropData('c2', null, 0)), { columnId: 'c2', afterId: null, slot: 0 })
})

test('anything else a drag carries is not a ticket or a column drop', () => {
  assert.equal(readTicketDrag({ type: 'file' }), null)
  assert.equal(readTicketDrag({ type: 'ticket', ticketId: 1, columnId: 'c', version: 1 }), null)
  assert.equal(readTicketDrag({ type: 'ticket', ticketId: 't', columnId: 'c' }), null)
  assert.equal(readColumnDrop({ type: 'ticket' }), null)
  assert.equal(readColumnDrop({ type: 'column', columnId: 'c', afterId: undefined, slot: 1 }), null)
  assert.equal(readColumnDrop({ type: 'column', columnId: 'c', afterId: null, slot: 'x' }), null)
})