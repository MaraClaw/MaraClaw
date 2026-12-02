import assert from 'node:assert/strict'
import { test } from 'node:test'

import { ApiError } from '../src/lib/http.ts'
import { polledQuery } from '../src/lib/poll-resume.ts'

type Probe = {
  state: {
    data: string | undefined
    error: Error | null
    dataUpdateCount: number
    errorUpdateCount: number
    dataUpdatedAt: number
    errorUpdatedAt: number
  }
}

const probe = (): Probe => ({ state: { data: undefined, error: null, dataUpdateCount: 0, errorUpdateCount: 0, dataUpdatedAt: 0, errorUpdatedAt: 0 } })
const succeed = ({ state }: Probe, data: string, at: number) => { state.data = data; state.error = null; state.dataUpdateCount++; state.dataUpdatedAt = at }
const fail = ({ state }: Probe, error: Error, at: number) => { state.error = error; state.errorUpdateCount++; state.errorUpdatedAt = at }

function page(cadence: number | ((data: string | undefined, error: Error | null) => number | false)) {
  let isHidden = false
  let now = 0
  const poll = polledQuery<string>(
    typeof cadence === 'number' ? () => cadence : cadence, { hidden: () => isHidden, random: () => 1 }, () => now,
  )
  return {
    poll,
    hide: () => { isHidden = true },
    show: () => { isHidden = false },
    at: (time: number) => { now = time },
  }
}

test('a poll the policy stopped while the page was hidden is refetched when the page is visible', () => {
  const { poll, hide, show, at } = page(30_000)
  const query = probe()
  succeed(query, 'ok', 0)
  hide()
  assert.equal(poll.refetchInterval(query), false)
  show()
  at(1_000)
  assert.equal(poll.refetchOnWindowFocus(query), 'always')
  assert.equal(poll.refetchInterval(query), 30_000)
  assert.equal(poll.refetchOnWindowFocus(query), false)
})

test('a tick that fell due while the page was hidden is refetched at once, one still ahead is not', () => {
  const { poll, hide, show, at } = page(30_000)
  const query = probe()
  succeed(query, 'ok', 100_000)
  assert.equal(poll.refetchInterval(query), 30_000)
  hide()
  show()
  at(129_999)
  assert.equal(poll.refetchOnWindowFocus(query), false)
  at(130_000)
  assert.equal(poll.refetchOnWindowFocus(query), 'always')
})

test('a poll whose cadence asks for no polling is never resumed', () => {
  const { poll, hide, show, at } = page((data) => data === 'busy' ? 5_000 : false)
  const query = probe()
  succeed(query, 'idle', 0)
  hide()
  assert.equal(poll.refetchInterval(query), false)
  show()
  at(1_000_000)
  assert.equal(poll.refetchOnWindowFocus(query), false)
  succeed(query, 'busy', 1_000_000)
  hide()
  assert.equal(poll.refetchInterval(query), false)
  show()
  assert.equal(poll.refetchOnWindowFocus(query), 'always')
})

test('a poll that has not been scheduled yet is not resumed', () => {
  const { poll, at } = page(30_000)
  at(1_000_000)
  assert.equal(poll.refetchOnWindowFocus(probe()), false)
})

test('a Retry-After keeps a failed poll from resuming before the wait is over', () => {
  const { poll, at } = page(5_000)
  const query = probe()
  succeed(query, 'ok', 0)
  poll.refetchInterval(query)
  fail(query, new ApiError(429, null, undefined, 40_000), 10_000)
  assert.equal(poll.refetchInterval(query), 40_000)
  at(49_999)
  assert.equal(poll.refetchOnWindowFocus(query), false)
  at(50_000)
  assert.equal(poll.refetchOnWindowFocus(query), 'always')
})

test('a poll that ended on an error is not resumed, and its cadence sees the error', () => {
  const { poll, hide, show, at } = page((_data, error) => error === null ? 5_000 : false)
  const query = probe()
  succeed(query, 'ok', 0)
  assert.equal(poll.refetchInterval(query), 5_000)
  fail(query, new Error('gone'), 1_000)
  hide()
  assert.equal(poll.refetchInterval(query), false)
  show()
  at(1_000_000)
  assert.equal(poll.refetchOnWindowFocus(query), false)
})

test('a number cadence polls at that interval', () => {
  const poll = polledQuery(30_000, { hidden: () => false, random: () => 1 })
  const query = probe()
  assert.equal(poll.refetchInterval(query), 30_000)
  fail(query, new Error('offline'), 1)
  assert.equal(poll.refetchInterval(query), 60_000)
})
