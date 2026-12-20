import assert from 'node:assert/strict'
import { test } from 'node:test'

import { ApiError } from '../src/lib/http.ts'
import {
  boardVersionInterval, freshVersions, isStaleRead, noteOwnWrite, notePageRead, observeVersion, versionStore,
} from '../src/lib/board-versions.ts'

test('the first version read only sets the baseline, a newer one asks for a refresh and an equal one changes nothing', () => {
  const first = observeVersion(freshVersions, 5)
  assert.equal(first.action, 'same')
  assert.equal(first.next.seen, 5)
  assert.equal(observeVersion(first.next, 5).action, 'same')
  const newer = observeVersion(first.next, 7)
  assert.equal(newer.action, 'refresh')
  assert.equal(newer.next.seen, 7)
})

test('a read older than my own newest write is ignored and leaves the tracker as it was', () => {
  const mine = noteOwnWrite(notePageRead(freshVersions, 5), 9)
  assert.equal(isStaleRead(mine, 8), true)
  assert.equal(isStaleRead(mine, 9), false)
  const verdict = observeVersion(mine, 8)
  assert.equal(verdict.action, 'ignore')
  assert.deepEqual(verdict.next, mine)
  assert.equal(observeVersion(mine, 9).action, 'refresh')
})

test('my own write that follows what I last saw by exactly one needs no refresh, a gap does', () => {
  const quiet = noteOwnWrite(notePageRead(freshVersions, 5), 6)
  assert.equal(quiet.seen, 6)
  assert.equal(observeVersion(quiet, 6).action, 'same')
  const crowded = noteOwnWrite(notePageRead(freshVersions, 5), 8)
  assert.equal(crowded.seen, 5)
  assert.equal(observeVersion(crowded, 8).action, 'refresh')
})

test('a page read sets the baseline once and never lowers a version already seen', () => {
  const based = notePageRead(freshVersions, 5)
  assert.equal(based.seen, 5)
  assert.equal(notePageRead(based, 3).seen, 5)
  assert.equal(notePageRead(noteOwnWrite(based, 6), 4).seen, 6)
})

test('a version that goes backwards is ignored', () => {
  const based = notePageRead(freshVersions, 5)
  assert.equal(observeVersion(based, 4).action, 'ignore')
})

const query = (error: Error | null, errors = 0) => ({ state: { data: undefined, error, dataUpdateCount: 1, errorUpdateCount: errors } })
const env = (hidden: boolean, random: number) => ({ hidden: () => hidden, random: () => random })

test('a visible board polls every ten to fifteen seconds, a hidden one every minute', () => {
  assert.equal(boardVersionInterval(env(false, 0))(query(null)), 10_000)
  assert.equal(boardVersionInterval(env(false, 0.5))(query(null)), 12_500)
  assert.equal(boardVersionInterval(env(false, 1))(query(null)), 15_000)
  assert.equal(boardVersionInterval(env(true, 0.5))(query(null)), 60_000)
})

test('polling stops when the board is gone or turned off, and backs off, capped at a minute, on other failures', () => {
  const interval = boardVersionInterval(env(false, 1))
  assert.equal(interval(query(new ApiError(404, 'Board not found'), 1)), false)
  assert.equal(interval(query(new ApiError(403, { code: 'boards_disabled' }), 1)), false)
  const failing = query(new ApiError(500, 'down'))
  interval(failing)
  failing.state.errorUpdateCount = 1
  const delay = interval(failing)
  assert.ok(typeof delay === 'number' && delay > 15_000 && delay <= 60_000)
})
test('a store keeps one tracker per client and board, and starts fresh', () => {
  const client = {}
  const store = versionStore(client, 'tenant', 'board-1')
  assert.deepEqual(store.read(), freshVersions)
  store.apply((tracker) => noteOwnWrite(tracker, 4))
  assert.equal(versionStore(client, 'tenant', 'board-1').read().newestOwn, 4)
  assert.deepEqual(versionStore(client, 'tenant', 'board-2').read(), freshVersions)
  assert.deepEqual(versionStore(client, 'other', 'board-1').read(), freshVersions)
  assert.deepEqual(versionStore({}, 'tenant', 'board-1').read(), freshVersions)
})
