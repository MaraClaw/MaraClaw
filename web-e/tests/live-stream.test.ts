import assert from 'node:assert/strict'
import { test } from 'node:test'
import { applyLiveChunk, clearLiveStream, createLiveStream, createLiveStreamStore, type FrameScheduler } from '../src/lib/chat/live-stream.ts'
import { ChunkEventSchema, DoneEventSchema, type ChunkEvent } from '../src/lib/engine-contracts.generated.ts'

const turnA = '11111111-1111-4111-8111-111111111111'
const turnB = '22222222-2222-4222-8222-222222222222'

function frameClock(options: { readonly honorsCancel?: boolean } = {}) {
  const queue = new Map<number, () => void>()
  let issued = 0
  const scheduler: FrameScheduler = {
    request: (callback) => {
      queue.set(++issued, callback)
      return issued
    },
    cancel: (handle) => {
      if (options.honorsCancel !== false) queue.delete(handle)
    },
  }
  return {
    scheduler,
    requested: () => issued,
    pending: () => queue.size,
    tick: () => {
      const due = [...queue.values()]
      queue.clear()
      for (const callback of due) callback()
    },
    run: (handle: number) => {
      const callback = queue.get(handle)
      queue.delete(handle)
      callback?.()
    },
  }
}

function watched(options?: { readonly honorsCancel?: boolean }) {
  const clock = frameClock(options)
  const store = createLiveStreamStore(clock.scheduler)
  const published: string[] = []
  const stop = store.subscribe(() => published.push(store.getSnapshot().text))
  return { clock, store, published, stop }
}

test('a burst of chunks is accepted in order and published once on the next frame', (t) => {
  const { clock, store, published, stop } = watched()
  t.after(stop)
  const initial = store.getSnapshot()
  for (const [seq, content] of ['One ', 'two ', 'three'].entries()) {
    assert.equal(store.chunk({ type: 'chunk', turn_id: turnA, seq, content }), true)
  }
  assert.equal(clock.requested(), 1)
  assert.equal(store.getSnapshot(), initial)
  assert.equal(store.hasLive(), false)
  assert.equal(store.latest().text, 'One two three')
  assert.deepEqual(published, [])

  clock.tick()

  assert.deepEqual(published, ['One two three'])
  assert.equal(store.hasLive(), true)
  assert.equal(store.getSnapshot(), store.latest())
  clock.tick()
  assert.equal(published.length, 1)
})

test('snapshots stay referentially stable between frames and each frame publishes one new snapshot', (t) => {
  const { clock, store, published, stop } = watched()
  t.after(stop)
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'First' })
  clock.tick()
  const first = store.getSnapshot()
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 1, content: ' second' })
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 2, content: ' third' })
  assert.equal(store.getSnapshot(), first)
  assert.equal(first.text, 'First')
  clock.tick()
  assert.notEqual(store.getSnapshot(), first)
  assert.deepEqual(published, ['First', 'First second third'])
  assert.equal(clock.requested(), 2)
})

test('acceptance stays synchronous for stale, duplicate and foreign chunks and schedules no frame for them', (t) => {
  const { clock, store, published, stop } = watched()
  t.after(stop)
  assert.equal(store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'First' }), true)
  clock.tick()
  assert.equal(store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'Duplicate' }), false)
  assert.equal(store.chunk({ type: 'chunk', turn_id: turnA, seq: -3, content: 'Stale' }), false)
  assert.equal(store.chunk({ type: 'chunk', turn_id: turnB, seq: 1, content: 'Foreign' }), false)
  assert.equal(clock.pending(), 0)
  assert.equal(store.latest().text, 'First')
  assert.equal(store.chunk({ type: 'chunk', turn_id: turnA, seq: 1, content: ' next' }), true)
  assert.equal(store.chunk({ type: 'chunk', turn_id: turnA, seq: 1, content: ' replay' }), false)
  assert.equal(store.latest().text, 'First next')
  clock.tick()
  assert.deepEqual(published, ['First', 'First next'])
})

test('a replacement swaps the pending text and legacy chunks without a turn keep appending', (t) => {
  const { clock, store, published, stop } = watched()
  t.after(stop)
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'Draft ' })
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 1, content: 'more' })
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 2, replace: true, content: 'Revised' })
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 3, content: ' text' })
  clock.tick()
  assert.deepEqual(published, ['Revised text'])
  const legacy = watched()
  assert.equal(legacy.store.chunk(ChunkEventSchema.parse({ type: 'chunk', replace: true, content: 'Hello' })), true)
  assert.equal(legacy.store.chunk(ChunkEventSchema.parse({ type: 'chunk', replace: true, content: ' legacy' })), true)
  legacy.clock.tick()
  assert.deepEqual(legacy.published, ['Hello legacy'])
  legacy.stop()
})

test('a terminal clear publishes at once, cancels the pending frame and blocks that turn afterwards', (t) => {
  const { clock, store, published, stop } = watched()
  t.after(stop)
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'Visible' })
  clock.tick()
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 1, content: ' unpainted' })
  assert.equal(store.latest().text, 'Visible unpainted')

  store.clear(turnA)

  assert.deepEqual(published, ['Visible', ''])
  assert.equal(store.hasLive(), false)
  assert.equal(store.latest().text, '')
  assert.equal(clock.pending(), 0)
  assert.equal(store.chunk({ type: 'chunk', turn_id: turnA, seq: 2, content: ' late' }), false)
  clock.tick()
  assert.deepEqual(published, ['Visible', ''])
})

test('a terminal clear before the first paint leaves nothing to publish', (t) => {
  const { clock, store, published, stop } = watched()
  t.after(stop)
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'Never painted' })
  assert.equal(store.latest().text, 'Never painted')

  store.clear(turnA)
  clock.tick()

  assert.equal(store.getSnapshot().text, '')
  assert.equal(published.every((text) => text === ''), true)
  assert.equal(store.chunk({ type: 'chunk', turn_id: turnA, seq: 1, content: 'Late' }), false)
})

test('a frame the scheduler failed to cancel cannot repopulate after a clear or a reset', (t) => {
  for (const [name, invalidate] of [['clear', (store: ReturnType<typeof createLiveStreamStore>) => store.clear(turnA)], ['reset', (store: ReturnType<typeof createLiveStreamStore>) => store.reset()]] as const) {
    const { clock, store, published, stop } = watched({ honorsCancel: false })
    t.after(stop)
    store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'Old turn' })
    invalidate(store)
    const afterInvalidation = published.length
    assert.equal(clock.pending(), 1, `${name} leaves the cancelled frame queued`)

    clock.tick()

    assert.equal(published.length, afterInvalidation, name)
    assert.equal(store.getSnapshot().text, '', name)
  }
})

test('a stale frame firing ahead of the live one neither publishes early nor lets a second frame be scheduled', (t) => {
  const { clock, store, published, stop } = watched({ honorsCancel: false })
  t.after(stop)
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'Old' })
  store.reset()
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'New' })
  assert.equal(clock.requested(), 2)
  const beforeStale = published.length

  clock.run(1)

  assert.equal(published.length, beforeStale)
  assert.equal(store.getSnapshot().text, '')
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 1, content: ' more' })
  assert.equal(clock.requested(), 2)
  clock.run(2)
  assert.equal(store.getSnapshot().text, 'New more')
  assert.equal(published.length, beforeStale + 1)
})

test('reset cancels pending work immediately and the next conversation starts on its own frame', (t) => {
  const { clock, store, published, stop } = watched()
  t.after(stop)
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'Old conversation' })

  store.reset()

  assert.equal(clock.pending(), 0)
  assert.equal(store.latest().text, '')
  assert.equal(store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'New conversation' }), true)
  assert.equal(clock.pending(), 1)
  clock.tick()
  assert.equal(store.getSnapshot().text, 'New conversation')
  assert.equal(published.at(-1), 'New conversation')
})

test('finishing another turn keeps the active text and still publishes its unpainted chunks on their frame', (t) => {
  const { clock, store, published, stop } = watched()
  t.after(stop)
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'Active' })
  clock.tick()
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 1, content: ' still going' })

  store.clear(turnB)

  assert.equal(store.getSnapshot().text, 'Active')
  assert.equal(store.latest().text, 'Active still going')
  assert.equal(store.latest().turnId, turnA)
  assert.equal(clock.pending(), 1)
  assert.equal(store.chunk({ type: 'chunk', turn_id: turnB, seq: 9, content: 'Late foreign' }), false)
  clock.tick()
  assert.deepEqual(published, ['Active', 'Active still going'])
})

test('finishing another turn with nothing pending keeps the published active text', (t) => {
  const { clock, store, stop } = watched()
  t.after(stop)
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'Active' })
  clock.tick()

  store.clear(turnB)

  assert.equal(store.getSnapshot().text, 'Active')
  assert.equal(store.getSnapshot().turnId, turnA)
  assert.equal(store.getSnapshot(), store.latest())
  assert.equal(clock.pending(), 0)
})

test('listeners are released on unsubscribe and an unsubscribed listener sees no frame', () => {
  const { clock, store, published, stop } = watched()
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'Heard' })
  clock.tick()
  stop()
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 1, content: ' unheard' })
  clock.tick()
  store.clear()
  assert.deepEqual(published, ['Heard'])
  assert.equal(store.getSnapshot().text, '')
})

test('the default scheduler uses requestAnimationFrame and cancels with cancelAnimationFrame', (t) => {
  const frames = new Map<number, FrameRequestCallback>()
  const cancelled: number[] = []
  let issued = 0
  Object.defineProperty(globalThis, 'requestAnimationFrame', { configurable: true, value: (callback: FrameRequestCallback) => { frames.set(++issued, callback); return issued } })
  Object.defineProperty(globalThis, 'cancelAnimationFrame', { configurable: true, value: (handle: number) => { cancelled.push(handle); frames.delete(handle) } })
  t.after(() => {
    Reflect.deleteProperty(globalThis, 'requestAnimationFrame')
    Reflect.deleteProperty(globalThis, 'cancelAnimationFrame')
  })
  const store = createLiveStreamStore()

  store.chunk({ type: 'chunk', turn_id: turnA, seq: 0, content: 'One' })
  store.chunk({ type: 'chunk', turn_id: turnA, seq: 1, content: ' two' })
  assert.equal(frames.size, 1)
  assert.equal(store.getSnapshot().text, '')
  const callback = frames.get(1)
  frames.delete(1)
  callback?.(16)
  assert.equal(store.getSnapshot().text, 'One two')

  store.chunk({ type: 'chunk', turn_id: turnA, seq: 2, content: ' three' })
  store.reset()
  assert.deepEqual(cancelled, [2])
  assert.equal(frames.size, 0)
})

test('increasing correlated chunks append to the live text', () => {
  const state = applyLiveChunk(createLiveStream(), { type: 'chunk', turn_id: turnA, seq: 0, content: 'Hello' })

  const next = applyLiveChunk(state, { type: 'chunk', turn_id: turnA, seq: 1, content: ' world' })

  assert.equal(next.text, 'Hello world')
})

for (const content of ['Revised answer', '', null, undefined]) {
  test(`a replacing chunk sets the whole live text with content ${JSON.stringify(content)}`, () => {
    const state = applyLiveChunk(createLiveStream(), { type: 'chunk', turn_id: turnA, seq: 0, content: 'Draft' })
    const chunk = ChunkEventSchema.parse({ type: 'chunk', turn_id: turnA, seq: 1, replace: true, content })

    const next = applyLiveChunk(state, chunk)

    assert.equal(next.text, content ?? '')
  })
}

for (const seq of [0, 2]) {
  test(`sequence ${seq} cannot overwrite live text after sequence 2`, () => {
    const state = applyLiveChunk(createLiveStream(), { type: 'chunk', turn_id: turnA, seq: 2, content: 'Current' })

    const next = applyLiveChunk(state, { type: 'chunk', turn_id: turnA, seq, replace: true, content: 'Stale' })

    assert.equal(next, state)
  })
}

test('a different turn cannot replace the active stream', () => {
  const state = applyLiveChunk(createLiveStream(), { type: 'chunk', turn_id: turnA, seq: 99, content: 'Old turn', base_seq: -1 })

  const next = applyLiveChunk(state, { type: 'chunk', turn_id: turnB, seq: 0, content: 'New turn' })

  assert.equal(next, state)
})

test('a new turn binds its first chunk after the active turn completes', () => {
  const state = applyLiveChunk(createLiveStream(), { type: 'chunk', turn_id: turnA, seq: 99, content: 'Old turn', base_seq: -1 })
  const completed = clearLiveStream(state, turnA)

  const next = applyLiveChunk(completed, { type: 'chunk', turn_id: turnB, seq: 0, content: 'New turn' })

  assert.equal(next.text, 'New turn')
  assert.equal(next.turnId, turnB)
  assert.equal(next.lastSeq, 0)
})

test('a foreign completion preserves active text and blocks its own late chunks', () => {
  const state = applyLiveChunk(createLiveStream(), { type: 'chunk', turn_id: turnA, seq: 2, content: 'Active', base_seq: -1 })

  const next = clearLiveStream(state, turnB)

  assert.equal(next.text, 'Active')
  assert.equal(next.turnId, turnA)
  assert.equal(next.lastSeq, 2)
  const completed = clearLiveStream(next, turnA)
  assert.equal(applyLiveChunk(completed, { type: 'chunk', turn_id: turnB, seq: 99, content: 'Late foreign' }), completed)
})

for (const turn_id of [undefined, null]) {
  test(`a legacy chunk with turn_id ${turn_id} appends despite replace and sequence metadata`, () => {
    const state = applyLiveChunk(createLiveStream(), { type: 'chunk', turn_id: turnA, seq: 2, content: 'Hello', base_seq: -1 })
    const chunk = ChunkEventSchema.parse({ type: 'chunk', turn_id, seq: 0, replace: true, content: ' legacy' })

    const next = applyLiveChunk(state, chunk)

    assert.equal(next.text, 'Hello legacy')
    assert.equal(next.lastSeq, 2)
  })
}

for (const seq of [undefined, null]) {
  test(`a correlated chunk with seq ${seq} cannot be placed, so it is held back without losing the last known sequence`, () => {
    const state = applyLiveChunk(createLiveStream(), { type: 'chunk', turn_id: turnA, seq: 2, content: 'Hello', base_seq: -1 })
    const chunk = ChunkEventSchema.parse({ type: 'chunk', turn_id: turnA, seq, replace: null, content: ' again' })

    const next = applyLiveChunk(state, chunk)

    assert.equal(next.text, 'Hello')
    assert.equal(next.lastSeq, 2)
  })
}

test('done clears live correlation and blocks late chunks for its turn', () => {
  const state = applyLiveChunk(createLiveStream(), { type: 'chunk', turn_id: turnA, seq: 0, content: 'Partial' })
  const done = DoneEventSchema.parse({ type: 'done', turn_id: turnA, content: 'Authoritative answer' })

  const cleared = clearLiveStream(state, done.turn_id)
  const next = applyLiveChunk(cleared, { type: 'chunk', turn_id: turnA, seq: 1, content: 'Late' })

  assert.equal(cleared.text, '')
  assert.equal(cleared.turnId, null)
  assert.equal(cleared.lastSeq, -1)
  assert.equal(next, cleared)
})

test('a finished foreign turn cannot replace the active turn', () => {
  const finished = clearLiveStream(createLiveStream(), turnA)
  const state = applyLiveChunk(finished, { type: 'chunk', turn_id: turnB, seq: 0, content: 'Active' })

  const next = applyLiveChunk(state, { type: 'chunk', turn_id: turnA, seq: 999, replace: true, content: 'Late foreign' })

  assert.equal(next, state)
})

test('clearing a rejected turn resets correlation but retains completed-turn protection', () => {
  const finished = clearLiveStream(createLiveStream(), turnA)
  const state = applyLiveChunk(finished, { type: 'chunk', turn_id: turnB, seq: 99, content: 'Rejected' })

  const cleared = clearLiveStream(state)
  const next = applyLiveChunk(cleared, { type: 'chunk', turn_id: turnB, seq: 0, content: 'Restarted' })

  assert.equal(cleared.text, '')
  assert.equal(cleared.turnId, null)
  assert.equal(next.text, 'Restarted')
  assert.equal(applyLiveChunk(next, { type: 'chunk', turn_id: turnA, seq: 0, content: 'Late' }), next)
})

test('completed-turn protection evicts the oldest ID after 64 distinct completions', () => {
  let state = clearLiveStream(createLiveStream(), turnA)
  for (let index = 0; index < 64; index++) {
    state = clearLiveStream(state, `00000000-0000-4000-8000-${index.toString().padStart(12, '0')}`)
  }

  const next = applyLiveChunk(state, { type: 'chunk', turn_id: turnA, seq: 0, content: 'Evicted' })

  assert.equal(next.text, 'Evicted')
  assert.equal(state.finishedTurnIds.length, 64)
  assert.equal(applyLiveChunk(next, { type: 'chunk', turn_id: '00000000-0000-4000-8000-000000000063', seq: 0, content: 'Late' }), next)
})

// `base` is the seq of the preview an append extends; leaving it out is a frame from an engine that predates it.
function frame(seq: number, content: string, base?: number, extra: Partial<ChunkEvent> = {}): ChunkEvent {
  return { type: 'chunk', turn_id: turnA, seq, content, ...(base === undefined ? {} : { base_seq: base }), ...extra }
}

test('an append naming the preview it extends is accepted even when the sequence skipped numbers', () => {
  const first = applyLiveChunk(createLiveStream(), frame(0, 'Hello', -1))

  const next = applyLiveChunk(first, frame(5, ' world', 0))

  assert.equal(next.text, 'Hello world')
  assert.equal(next.lastSeq, 5)
})

test('an append whose base is a preview this browser never held is refused until a replacement arrives', () => {
  const state = applyLiveChunk(createLiveStream(), frame(0, 'The key ', -1))

  const missed = applyLiveChunk(state, frame(2, 'caveat ', 1))
  const chained = applyLiveChunk(missed, frame(3, 'applies', 2))

  assert.equal(missed.text, state.text)
  assert.equal(missed.lastSeq, state.lastSeq)
  assert.equal(chained.text, state.text)
  assert.equal(chained.lastSeq, state.lastSeq)
  const replaced = applyLiveChunk(chained, frame(4, 'The key caveat applies', undefined, { replace: true }))
  assert.equal(replaced.text, 'The key caveat applies')
  assert.equal(replaced.lastSeq, 4)
  assert.equal(applyLiveChunk(replaced, frame(5, '.', 4)).text, 'The key caveat applies.')
})

test('a member joining mid-turn never sees a suffix as the start of the answer', () => {
  const joined = applyLiveChunk(createLiveStream(), frame(7, 'ing the answer', 6))

  assert.equal(joined.text, '')
  assert.equal(joined.turnId, null)
  const resumed = applyLiveChunk(joined, frame(9, 'The whole answer so far', undefined, { replace: true }))
  assert.equal(resumed.text, 'The whole answer so far')
  assert.equal(resumed.turnId, turnA)
})

test('a lost update latches the turn: a delayed append matching an older preview cannot undo the gap', () => {
  const state = applyLiveChunk(createLiveStream(), frame(0, 'a', -1))
  const gap = applyLiveChunk(state, frame(2, 'c', 1))

  const delayed = applyLiveChunk(gap, frame(1, 'b', 0))
  const after = applyLiveChunk(delayed, frame(3, 'd', 2))

  assert.equal(gap.text, 'a')
  assert.equal(delayed.text, 'a')
  assert.equal(after.text, 'a')
  assert.equal(applyLiveChunk(after, frame(1, 'x', -1)).text, 'a')
})

test('a replacement older than an update this browser has already seen is stale, a newer one resumes the turn', () => {
  const gap = applyLiveChunk(applyLiveChunk(createLiveStream(), frame(0, 'a', -1)), frame(5, 'f', 4))

  const stale = applyLiveChunk(gap, frame(4, 'abcde', undefined, { replace: true }))
  const equal = applyLiveChunk(gap, frame(5, 'abcdef', undefined, { replace: true }))
  const resumed = applyLiveChunk(gap, frame(6, 'abcdefg', undefined, { replace: true }))

  assert.equal(stale.text, 'a')
  assert.equal(equal.text, 'a')
  assert.equal(resumed.text, 'abcdefg')
  assert.equal(applyLiveChunk(resumed, frame(7, 'h', 6)).text, 'abcdefgh')
  assert.equal(applyLiveChunk(resumed, frame(3, 'x', 0)).text, 'abcdefg')
})

test('a refusal before any preview binds no turn but is remembered, so a delayed start cannot follow it', () => {
  const joined = applyLiveChunk(createLiveStream(), frame(7, 'ing the answer', 6))

  const delayedStart = applyLiveChunk(joined, frame(0, 'Start', -1))
  const foreign = applyLiveChunk(joined, { type: 'chunk', turn_id: turnB, seq: 0, content: 'Next turn', base_seq: -1 })

  assert.equal(joined.turnId, null)
  assert.equal(delayedStart.turnId, null)
  assert.equal(delayedStart.text, '')
  assert.equal(foreign.turnId, turnB)
  assert.equal(foreign.text, 'Next turn')
  assert.equal(applyLiveChunk(joined, frame(7, 'Whole answer', undefined, { replace: true })).turnId, null)
  assert.equal(applyLiveChunk(joined, frame(8, 'Whole answer', undefined, { replace: true })).text, 'Whole answer')
})

test('an append without a base cannot extend a stream whose appends name theirs', () => {
  const verified = applyLiveChunk(applyLiveChunk(createLiveStream(), frame(0, 'a', -1)), frame(1, 'b', 0))

  const unproven = applyLiveChunk(verified, frame(2, 'c'))
  const after = applyLiveChunk(unproven, frame(3, 'd', 2))

  assert.equal(verified.text, 'ab')
  assert.equal(unproven.text, 'ab')
  assert.equal(after.text, 'ab')
})

test('a stream from an engine that predates the base is followed only while its updates are consecutive from the start', () => {
  const consecutive = [0, 1, 2].reduce((state, seq) => applyLiveChunk(state, frame(seq, String(seq))), createLiveStream())
  const skipped = applyLiveChunk(consecutive, frame(4, '4'))
  const afterSkip = applyLiveChunk(skipped, frame(5, '5'))
  const midTurn = applyLiveChunk(createLiveStream(), frame(3, 'ing'))
  const notFromStart = applyLiveChunk(createLiveStream(), frame(1, 'ing'))

  assert.equal(consecutive.text, '012')
  assert.equal(skipped.text, '012')
  assert.equal(afterSkip.text, '012')
  assert.equal(applyLiveChunk(afterSkip, frame(6, 'Whole', undefined, { replace: true })).text, 'Whole')
  assert.equal(midTurn.text, '')
  assert.equal(notFromStart.text, '')
})

test('a correlated chunk with no sequence cannot be placed: a replacement stands, an append is held back', () => {
  const state = applyLiveChunk(createLiveStream(), frame(0, 'Hello', -1))

  const appended = applyLiveChunk(state, ChunkEventSchema.parse({ type: 'chunk', turn_id: turnA, content: ' again' }))
  const replaced = applyLiveChunk(state, ChunkEventSchema.parse({ type: 'chunk', turn_id: turnA, replace: true, content: 'Whole' }))

  assert.equal(appended.text, 'Hello')
  assert.equal(replaced.text, 'Whole')
})

test('a replacement consults no base and an append without one follows the consecutive rule of older engines', () => {
  const state = applyLiveChunk(createLiveStream(), frame(0, 'Hello'))

  assert.equal(applyLiveChunk(state, frame(1, ' older engine')).text, 'Hello older engine')
  const nulled = ChunkEventSchema.parse({ type: 'chunk', turn_id: turnA, seq: 1, base_seq: null, content: ' older engine' })
  assert.equal(applyLiveChunk(state, nulled).text, 'Hello older engine')
  assert.equal(applyLiveChunk(state, frame(3, 'Fresh', 99, { replace: true })).text, 'Fresh')
})

test('a refused append schedules no frame and paints nothing until a replacement resumes the preview', (t) => {
  const { clock, store, published, stop } = watched()
  t.after(stop)
  store.chunk(frame(0, 'Shown ', -1))
  clock.tick()

  assert.equal(store.chunk(frame(2, 'gap', 1)), false)
  assert.equal(clock.pending(), 0)
  assert.equal(store.chunk(frame(3, 'Shown in full', undefined, { replace: true })), true)
  clock.tick()
  assert.equal(store.chunk(frame(4, '!', 3)), true)
  clock.tick()

  assert.deepEqual(published, ['Shown ', 'Shown in full', 'Shown in full!'])
})

test('a reset viewer is paused by the first append of a turn that is already under way', (t) => {
  const { store, stop } = watched()
  t.after(stop)
  store.chunk(frame(0, 'Old', -1))

  store.reset()

  assert.equal(store.chunk(frame(1, ' tail', 0)), false)
  assert.equal(store.latest().text, '')
  assert.equal(store.latest().turnId, null)
})

test('a refusal before any preview is no sign the turn is alive: nothing is painted, published or bound', (t) => {
  const { clock, store, published, stop } = watched()
  t.after(stop)

  assert.equal(store.chunk(frame(7, 'ing the answer', 6)), false)
  assert.equal(store.chunk(frame(8, ' more', 7)), false)

  assert.equal(clock.pending(), 0)
  assert.deepEqual(published, [])
  assert.equal(store.latest().turnId, null)
  assert.equal(store.hasLive(), false)
  assert.equal(store.chunk({ type: 'chunk', turn_id: turnB, seq: 0, content: 'Next turn', base_seq: -1 }), true)
})

test('a new conversation starts without the gap the old one had', (t) => {
  const { store, stop } = watched()
  t.after(stop)
  store.chunk(frame(0, 'Old', -1))
  store.chunk(frame(2, 'gap', 1))

  store.reset()

  assert.equal(store.chunk(frame(0, 'New', -1)), true)
  assert.equal(store.latest().text, 'New')
})

test('the final answer releases a latched turn and its late chunks stay out', (t) => {
  const { store, stop } = watched()
  t.after(stop)
  store.chunk(frame(0, 'Partial', -1))
  store.chunk(frame(2, 'gap', 1))

  store.clear(turnA)

  assert.equal(store.latest().turnId, null)
  assert.equal(store.chunk(frame(3, 'Whole answer', undefined, { replace: true })), false)
  assert.equal(store.latest().text, '')
})

test('an uncorrelated chunk cannot append to a paused turn, whether or not it ever showed a preview', (t) => {
  const legacy = ChunkEventSchema.parse({ type: 'chunk', content: ' legacy' })
  const paused = applyLiveChunk(applyLiveChunk(createLiveStream(), frame(0, 'a', -1)), frame(2, 'c', 1))
  const unshown = applyLiveChunk(createLiveStream(), frame(7, 'ing the answer', 6))

  assert.equal(applyLiveChunk(paused, legacy), paused)
  assert.equal(applyLiveChunk(unshown, legacy), unshown)

  const { clock, store, published, stop } = watched()
  t.after(stop)
  store.chunk(frame(0, 'Shown ', -1))
  clock.tick()
  store.chunk(frame(2, 'gap', 1))
  assert.equal(store.chunk(legacy), false)
  assert.equal(clock.pending(), 0)
  assert.equal(store.latest().text, 'Shown ')
  assert.deepEqual(published, ['Shown '])
})

for (const [name, setup] of [
  ['an update was lost after a preview', () => applyLiveChunk(applyLiveChunk(createLiveStream(), frame(0, 'a', -1)), frame(3, 'd', 2))],
  ['the first frame was refused before any preview', () => applyLiveChunk(createLiveStream(), frame(3, 'ing', 2))],
] as const) {
  test(`only a newer replacement that stands alone lifts the pause once ${name}`, () => {
    const paused = setup()
    const orderless = ChunkEventSchema.parse({ type: 'chunk', turn_id: turnA, replace: true, content: 'Whole' })

    const unordered = applyLiveChunk(paused, orderless)
    const namesBase = applyLiveChunk(paused, frame(4, 'Whole', 3, { replace: true }))

    assert.equal(unordered, paused)
    assert.equal(namesBase, paused)
    assert.equal(applyLiveChunk(unordered, frame(1, 'b', 0)).text, paused.text)
    assert.equal(applyLiveChunk(namesBase, frame(5, 'e', 4)).text, paused.text)
    const resumed = applyLiveChunk(namesBase, frame(5, 'Whole', undefined, { replace: true }))
    assert.equal(resumed.text, 'Whole')
    assert.equal(applyLiveChunk(resumed, frame(6, '!', 5)).text, 'Whole!')
  })
}

test('a completion of another turn cannot unlock a turn paused before it showed a preview', (t) => {
  const joined = applyLiveChunk(createLiveStream(), frame(7, 'ing the answer', 6))

  const other = clearLiveStream(joined, turnB)

  assert.deepEqual(other.finishedTurnIds, [turnB])
  assert.equal(applyLiveChunk(other, frame(0, 'Start', -1)).turnId, null)
  assert.equal(applyLiveChunk(other, frame(7, 'Stale', undefined, { replace: true })).turnId, null)
  assert.equal(applyLiveChunk(other, frame(8, 'Whole', undefined, { replace: true })).text, 'Whole')
  assert.equal(applyLiveChunk(clearLiveStream(joined, turnA), frame(8, 'Whole', undefined, { replace: true })).turnId, null)

  const { store, stop } = watched()
  t.after(stop)
  store.chunk(frame(7, 'ing the answer', 6))
  store.clear(turnB)
  assert.equal(store.chunk(frame(0, 'Start', -1)), false)
  assert.equal(store.latest().turnId, null)
  assert.equal(store.chunk(frame(8, 'Whole', undefined, { replace: true })), true)
})