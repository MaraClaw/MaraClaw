import assert from 'node:assert/strict'
import { test } from 'node:test'
import type { InfiniteData } from '@tanstack/react-query'

import {
  afterIdAt, appendTicket, distinctById, distinctTickets, dropPlan, dropSlot, insertTicket, planMove, removeTicket, replaceTicket, restoreTarget, slotOffset, ticketCard,
} from '../src/lib/board-ordering.ts'
import type { BoardTicketCardOut, BoardTicketOut, BoardTicketsPageOut } from '../src/lib/board-tickets-api.ts'

const col1 = '3f2c9d51-7b0e-4e0b-8f61-2a6b1c9d7e11'
const col2 = '4a3d0e62-8c1f-4f1c-9a72-3b7c2d0e8f22'
const card = (id: string, column = col1): BoardTicketCardOut => ({
  id, column_id: column, number: 1, type: 'task', priority: 'medium', title: `Ticket ${id}`, assignee: null, author_name: 'Ada', version: 1,
  created_at: '2030-01-01T00:00:00Z', updated_at: '2030-01-01T00:00:00Z',
})
const page = (ids: readonly string[], next: string | null = null, column = col1): BoardTicketsPageOut => ({
  items: ids.map((id) => card(id, column)), next_cursor: next, board_version: 4,
})
const data = (...pages: BoardTicketsPageOut[]): InfiniteData<BoardTicketsPageOut, string | null> => ({
  pages, pageParams: pages.map((_, index) => (index === 0 ? null : `cursor-${index}`)),
})
const ids = (value: InfiniteData<BoardTicketsPageOut, string | null>) => value.pages.map((entry) => entry.items.map((item) => item.id))

test('a slot becomes the ticket it follows once the moved ticket is out of the list', () => {
  const list = ['a', 'b', 'c']
  assert.equal(afterIdAt(list, 'b', 0), null)
  assert.equal(afterIdAt(list, 'b', 1), 'a')
  assert.equal(afterIdAt(list, 'b', 2), 'a')
  assert.equal(afterIdAt(list, 'b', 3), 'c')
  assert.equal(afterIdAt(list, 'x', 2), 'b')
  assert.equal(afterIdAt([], 'x', 0), null)
})

test('up, down, top and bottom name the neighbour the ticket ends up behind, and refuse a move that changes nothing', () => {
  const columns = { [col1]: ['a', 'b', 'c'], [col2]: [] }
  const at = (id: string) => ({ id, columnId: col1 })
  assert.deepEqual(planMove({ kind: 'up' }, at('c'), columns), { toColumnId: col1, afterId: 'a', position: 2, count: 3 })
  assert.deepEqual(planMove({ kind: 'up' }, at('b'), columns), { toColumnId: col1, afterId: null, position: 1, count: 3 })
  assert.equal(planMove({ kind: 'up' }, at('a'), columns), null)
  assert.deepEqual(planMove({ kind: 'down' }, at('a'), columns), { toColumnId: col1, afterId: 'b', position: 2, count: 3 })
  assert.deepEqual(planMove({ kind: 'down' }, at('b'), columns), { toColumnId: col1, afterId: 'c', position: 3, count: 3 })
  assert.equal(planMove({ kind: 'down' }, at('c'), columns), null)
  assert.deepEqual(planMove({ kind: 'top' }, at('c'), columns), { toColumnId: col1, afterId: null, position: 1, count: 3 })
  assert.equal(planMove({ kind: 'top' }, at('a'), columns), null)
  assert.deepEqual(planMove({ kind: 'bottom' }, at('a'), columns), { toColumnId: col1, afterId: 'c', position: 3, count: 3 })
  assert.equal(planMove({ kind: 'bottom' }, at('c'), columns), null)
})

test('moving to another column lands at its bottom, or at the top of an empty one, and never to the column it is already in', () => {
  const columns = { [col1]: ['a', 'b'], [col2]: ['x', 'y'], other: [] }
  const ticket = { id: 'a', columnId: col1 }
  assert.deepEqual(planMove({ kind: 'column', columnId: col2 }, ticket, columns), { toColumnId: col2, afterId: 'y', position: 3, count: 3 })
  assert.deepEqual(planMove({ kind: 'column', columnId: 'other' }, ticket, columns), { toColumnId: 'other', afterId: null, position: 1, count: 1 })
  assert.equal(planMove({ kind: 'column', columnId: col1 }, ticket, columns), null)
  assert.deepEqual(planMove({ kind: 'column', columnId: 'unloaded' }, ticket, columns), { toColumnId: 'unloaded', afterId: null, position: 1, count: 1 })
})

test('a move to a column that already lists the card never puts it behind itself', () => {
  // The mover still holds a copy from before someone else moved the ticket to col2.
  const columns = { [col1]: ['b'], [col2]: ['x', 'a'] }
  assert.deepEqual(planMove({ kind: 'column', columnId: col2 }, { id: 'a', columnId: col1 }, columns), { toColumnId: col2, afterId: 'x', position: 2, count: 2 })
})

test('the pointer picks the slot whose middle it has not passed, and the slot below the last row past the end', () => {
  const rows = [{ index: 30, start: 2640, size: 80 }, { index: 31, start: 2728, size: 80 }]
  assert.equal(dropSlot(2600, rows), 30)
  assert.equal(dropSlot(2679, rows), 30)
  assert.equal(dropSlot(2681, rows), 31)
  assert.equal(dropSlot(2900, rows), 32)
  assert.equal(dropSlot(10, []), 0)
})

test('the drop line sits on the top edge of the row the slot points at, or the bottom edge of the row before it', () => {
  const rows = [{ index: 0, start: 0, size: 80 }, { index: 1, start: 88, size: 60 }]
  assert.equal(slotOffset(0, rows), 0)
  assert.equal(slotOffset(1, rows), 88)
  assert.equal(slotOffset(2, rows), 148)
  assert.equal(slotOffset(0, []), 0)
})

test('removing a ticket finds it on whichever page holds it, and removing one that is not loaded changes nothing', () => {
  const before = data(page(['a', 'b'], 'next'), page(['c', 'd']))
  assert.deepEqual(ids(removeTicket(before, 'c')), [['a', 'b'], ['d']])
  assert.deepEqual(ids(removeTicket(before, 'zzz')), [['a', 'b'], ['c', 'd']])
  assert.deepEqual(ids(before), [['a', 'b'], ['c', 'd']])
})

test('inserting puts a ticket first, after a named ticket on its page, or last when the neighbour is not loaded', () => {
  const before = data(page(['a', 'b'], 'next'), page(['c']))
  assert.deepEqual(ids(insertTicket(before, card('n'), null)), [['n', 'a', 'b'], ['c']])
  assert.deepEqual(ids(insertTicket(before, card('n'), 'b')), [['a', 'b', 'n'], ['c']])
  assert.deepEqual(ids(insertTicket(before, card('n'), 'c')), [['a', 'b'], ['c', 'n']])
  assert.deepEqual(ids(insertTicket(before, card('n'), 'gone')), [['a', 'b'], ['c', 'n']])
  assert.deepEqual(ids(appendTicket(before, card('n'))), [['a', 'b'], ['c', 'n']])
  assert.deepEqual(ids(insertTicket(data(page([])), card('n'), null)), [['n']])
})

test('replacing a ticket swaps its card where it sits and leaves the order alone', () => {
  const before = data(page(['a', 'b'], 'next'), page(['c']))
  const renamed = { ...card('c'), title: 'Renamed', version: 2 }
  assert.deepEqual(replaceTicket(before, renamed).pages[1]?.items, [renamed])
  assert.deepEqual(ids(replaceTicket(before, renamed)), [['a', 'b'], ['c']])
  assert.deepEqual(ids(replaceTicket(before, card('zzz'))), [['a', 'b'], ['c']])
})

test('a ticket repeated across pages shows once, where it first appears', () => {
  const merged = distinctTickets(data(page(['a', 'b'], 'next'), page(['b', 'c'])).pages)
  assert.deepEqual(merged.map((item) => item.id), ['a', 'b', 'c'])
  assert.deepEqual(distinctTickets(undefined), [])
})

test('any paged list of rows with ids shows each row once, first copy wins', () => {
  const pages = [{ items: [{ id: 'a', body: 1 }, { id: 'b', body: 2 }] }, { items: [{ id: 'b', body: 3 }, { id: 'c', body: 4 }] }]
  assert.deepEqual(distinctById(pages), [{ id: 'a', body: 1 }, { id: 'b', body: 2 }, { id: 'c', body: 4 }])
  assert.deepEqual(distinctById(undefined), [])
})

test('the card keeps only what a card shows', () => {
  const shown: BoardTicketCardOut = { ...card('a'), number: 12, type: 'bug', priority: 'high' }
  const full: BoardTicketOut = {
    ...shown, board_id: 'b', author_id: 'u', description: 'long text', mentions: [{ kind: 'user', id: 'u', label: 'Ada' }],
  }
  assert.deepEqual(ticketCard(full), shown)
})

test('focus returns to the moved card only while its element is on screen', () => {
  assert.equal(restoreTarget('a', ['b', 'a']), 'a')
  assert.equal(restoreTarget('a', ['b']), null)
  assert.equal(restoreTarget(null, ['a']), null)
})
test('a drop names where the card lands in the column, and refuses the spot the card already holds', () => {
  const list = ['a', 'b', 'c']
  assert.deepEqual(dropPlan(col1, list, 'a', 'c'), { toColumnId: col1, afterId: 'c', position: 3, count: 3 })
  assert.deepEqual(dropPlan(col1, list, 'b', null), { toColumnId: col1, afterId: null, position: 1, count: 3 })
  assert.equal(dropPlan(col1, list, 'b', 'a'), null)
  assert.equal(dropPlan(col1, list, 'a', null), null)
  assert.equal(dropPlan(col1, list, 'c', 'b'), null)
  assert.equal(dropPlan(col1, list, 'a', 'gone'), null)
})

test('a drop into another column lands behind the named card, or first when it names none', () => {
  assert.deepEqual(dropPlan(col2, ['x', 'y'], 'a', 'x'), { toColumnId: col2, afterId: 'x', position: 2, count: 3 })
  assert.deepEqual(dropPlan(col2, ['x', 'y'], 'a', null), { toColumnId: col2, afterId: null, position: 1, count: 3 })
  assert.deepEqual(dropPlan(col2, [], 'a', null), { toColumnId: col2, afterId: null, position: 1, count: 1 })
})
