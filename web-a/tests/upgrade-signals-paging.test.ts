import assert from 'node:assert/strict'
import test from 'node:test'

import { readUpgradeSignalsForm, writeUpgradeSignalsForm } from '../src/pages/upgrade-signals-filters.ts'
import {
  readUpgradeSignalsCursor, readUpgradeSignalsPaging, upgradeSignalsHistoryState, upgradeSignalsPageAfter,
  upgradeSignalsPageBefore, upgradeSignalsPageNumber, writeUpgradeSignalsCursor, type UpgradeSignalsPaging,
} from '../src/pages/upgrade-signals-paging.ts'
import { tenantId } from './resource-pressure-fixtures.ts'

const everything = { since: '2026-11-01', until: '2026-11-07', tier: 'max', resource: 'cpu', company: tenantId }
const filters = writeUpgradeSignalsForm(everything)
const firstPage = readUpgradeSignalsPaging(filters, null)

/** What the router keeps for one history entry: the search string as text and the state as the browser serializes it. */
function entryFor(paging: UpgradeSignalsPaging) {
  return {
    search: writeUpgradeSignalsCursor(filters, paging.cursor).toString(),
    state: structuredClone(upgradeSignalsHistoryState(paging)),
  }
}
const readEntry = (entry: ReturnType<typeof entryFor>) => readUpgradeSignalsPaging(new URLSearchParams(entry.search), entry.state)

test('a page position is at most one cursor beside the filters', () => {
  // When
  const second = writeUpgradeSignalsCursor(filters, 'c1/+?=')
  const replaced = writeUpgradeSignalsCursor(second, 'c2')
  const first = writeUpgradeSignalsCursor(replaced, null)
  // Then
  assert.deepEqual([...second], [...Object.entries(everything), ['cursor', 'c1/+?=']])
  assert.deepEqual([...replaced].filter(([key]) => key === 'cursor'), [['cursor', 'c2']])
  assert.deepEqual([...first], Object.entries(everything))
  assert.equal(readUpgradeSignalsCursor(new URLSearchParams(second.toString())), 'c1/+?=')
  assert.equal(readUpgradeSignalsCursor(new URLSearchParams()), null)
  assert.deepEqual(readUpgradeSignalsForm(second), everything)
})

test('a repeated, empty or oversized cursor is the first page instead of reaching the engine', () => {
  // When / Then
  assert.equal(readUpgradeSignalsCursor(new URLSearchParams([['cursor', 'c1'], ['cursor', 'c2']])), null)
  assert.equal(readUpgradeSignalsCursor(new URLSearchParams([['cursor', '']])), null)
  assert.equal(readUpgradeSignalsCursor(new URLSearchParams([['cursor', 'x'.repeat(513)]])), null)
  assert.equal(readUpgradeSignalsCursor(new URLSearchParams([['cursor', 'x'.repeat(512)]])), 'x'.repeat(512))
})

test('applying filters starts a fresh result set because the form writes no cursor', () => {
  // Given
  const paged = writeUpgradeSignalsCursor(filters, 'c1')
  // When
  const applied = writeUpgradeSignalsForm(readUpgradeSignalsForm(paged))
  // Then
  assert.equal(readUpgradeSignalsCursor(applied), null)
  assert.deepEqual(readUpgradeSignalsForm(applied), everything)
})

test('paging through many long-token pages keeps the URL one cursor long and the way back in history state', () => {
  // Given: seven pages whose cursors are as long as the engine's tokens get
  const cursors = Array.from({ length: 6 }, (_, index) => `c${index + 2}`.padEnd(400, 'x'))
  const visited = [entryFor(firstPage)]
  // When: forward to the last page
  for (const cursor of cursors) visited.push(entryFor(upgradeSignalsPageAfter(readEntry(visited.at(-1)!), cursor)))
  // Then: every URL carries exactly one cursor and is as long as the second page's, however deep the walk
  const lengths = visited.slice(1).map((entry) => entry.search.length)
  assert.equal(new Set(lengths).size, 1)
  for (const entry of visited) assert.ok(new URLSearchParams(entry.search).getAll('cursor').length <= 1)
  assert.deepEqual(visited.map((entry) => upgradeSignalsPageNumber(readEntry(entry))), [1, 2, 3, 4, 5, 6, 7])
  assert.equal(visited.at(-1)?.state.upgradeSignals.trail.length, 5)
  // When: back to the first page
  let position = readEntry(visited.at(-1)!)
  for (let page = visited.length - 1; page > 0; page--) {
    position = upgradeSignalsPageBefore(position)
    // Then: each page is the one the walk visited, at the URL it had then
    assert.equal(entryFor(position).search, visited[page - 1]?.search)
    assert.equal(upgradeSignalsPageNumber(position), page)
  }
  assert.deepEqual(upgradeSignalsPageBefore(position), firstPage)
})

test('a reload or a history entry restores the page it was made for', () => {
  // Given
  const third = upgradeSignalsPageAfter(upgradeSignalsPageAfter(firstPage, 'c1'), 'c2')
  // When
  const restored = readEntry(entryFor(third))
  // Then
  assert.deepEqual(restored, third)
  assert.deepEqual(third, { cursor: 'c2', trail: ['c1'], anchored: true })
  assert.equal(upgradeSignalsPageNumber(restored), 3)
})

test('from page three a company detail and Back to summary return to page three, and Back reaches page two', () => {
  // Given: the summary's third page; a card links to the detail with the same search and state
  const second = upgradeSignalsPageAfter(firstPage, 'c1')
  const third = upgradeSignalsPageAfter(second, 'c2')
  const summary = entryFor(third)
  const detail = { search: summary.search, state: summary.state }
  // When: the detail reads its filters and Back to summary links to the same search and state
  const back = { search: detail.search, state: detail.state }
  const returned = readEntry(back)
  // Then
  assert.deepEqual(readUpgradeSignalsForm(new URLSearchParams(detail.search)), everything)
  assert.deepEqual(returned, third)
  assert.deepEqual(upgradeSignalsPageBefore(returned), second)
  assert.equal(entryFor(upgradeSignalsPageBefore(returned)).search, entryFor(second).search)
})

test('a direct cursor URL has no known depth: Back goes to the first page and Next can still step back once', () => {
  // Given: someone opens a bookmarked or shared page, so there is no history state
  const direct = readUpgradeSignalsPaging(writeUpgradeSignalsCursor(filters, 'c20'), undefined)
  // When
  const next = upgradeSignalsPageAfter(direct, 'c40')
  // Then
  assert.deepEqual(direct, { cursor: 'c20', trail: [], anchored: false })
  assert.equal(upgradeSignalsPageNumber(direct), null)
  assert.deepEqual(upgradeSignalsPageBefore(direct), firstPage)
  assert.deepEqual(next, { cursor: 'c40', trail: ['c20'], anchored: false })
  assert.equal(upgradeSignalsPageNumber(next), null)
  assert.deepEqual(upgradeSignalsPageBefore(next), direct)
  assert.deepEqual(readEntry(entryFor(next)), next)
})

for (const [name, state] of [
  ['no state', null],
  ['a string', 'upgrade-signals'],
  ['an empty object', {}],
  ['a null section', { upgradeSignals: null }],
  ['an empty cursor in the trail', { upgradeSignals: { trail: ['c1', ''], anchored: true } }],
  ['an oversized cursor in the trail', { upgradeSignals: { trail: ['x'.repeat(513)], anchored: true } }],
  ['a trail that is not a list', { upgradeSignals: { trail: 'c1', anchored: true } }],
  ['a missing anchor flag', { upgradeSignals: { trail: ['c1'] } }],
] as const) test(`history state of ${name} leaves the depth unknown`, () => {
  // When
  const paging = readUpgradeSignalsPaging(writeUpgradeSignalsCursor(filters, 'c2'), state)
  // Then
  assert.deepEqual(paging, { cursor: 'c2', trail: [], anchored: false })
})

test('the first page ignores any history state and is page one', () => {
  // When
  const paging = readUpgradeSignalsPaging(filters, { upgradeSignals: { trail: ['c1'], anchored: false } })
  // Then
  assert.deepEqual(paging, firstPage)
  assert.deepEqual(firstPage, { cursor: null, trail: [], anchored: true })
  assert.equal(upgradeSignalsPageNumber(paging), 1)
  assert.deepEqual(upgradeSignalsPageBefore(firstPage), firstPage)
})
