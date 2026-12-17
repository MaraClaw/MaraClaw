import type { ChunkEvent } from '../engine-contracts.generated.ts'

const FINISHED_TURN_LIMIT = 64

// A turn that lost an update, and the newest `seq` seen for it. It may have no preview yet, so it binds no turn.
type LiveGap = { readonly turnId: string; readonly seen: number }

export type LiveStream = {
  readonly text: string
  readonly turnId: string | null
  /** The `seq` of the update the preview shows; the next append must name it as its base. */
  readonly lastSeq: number
  /** Whether an append of this turn named its base, so an append that does not cannot be proven to follow. */
  readonly based: boolean
  readonly gap: LiveGap | null
  readonly finishedTurnIds: readonly string[]
}

export function createLiveStream(): LiveStream {
  return { text: '', turnId: null, lastSeq: -1, based: false, gap: null, finishedTurnIds: [] }
}

export function applyLiveChunk(state: LiveStream, chunk: ChunkEvent): LiveStream {
  const content = chunk.content ?? ''
  // Uncorrelated servers retain their append-only behavior, except that a paused turn takes nothing from a frame that names no turn.
  if (chunk.turn_id == null) return state.gap === null ? { ...state, text: state.text + content } : state
  const turnId = chunk.turn_id
  if (state.finishedTurnIds.includes(turnId)) return state
  if (state.turnId !== null && state.turnId !== turnId) return state

  const bound = state.turnId === turnId
  const head = bound ? state.lastSeq : -1
  const gap = state.gap?.turnId === turnId ? state.gap : null
  const { seq } = chunk
  // Anything at or below the newest update seen is a duplicate or arrived out of order, even if it matches an older preview.
  if (seq != null && seq <= (gap?.seen ?? head)) return state
  if (chunk.replace === true) {
    // A paused turn resumes only on a replacement that stands alone and is provably newer: one with no `seq` cannot be
    // ordered against the update that was lost, and one that names a base may be an append mislabeled as a replacement.
    if (gap !== null && (seq == null || chunk.base_seq != null)) return state
    return { ...state, text: content, turnId, lastSeq: seq ?? head, based: bound && state.based, gap: null }
  }

  // The engine coalesces updates, so `seq` skips numbers and only `base_seq` says which preview an append extends. Once an
  // append cannot be placed the turn is latched: nothing is appended until a replacement or the final answer, so a
  // delayed frame cannot undo the gap. An older engine sends no base; only the next update after one shown is provable.
  const based = chunk.base_seq != null
  const placed = seq != null && gap === null
    && (based ? chunk.base_seq === head : !(bound && state.based) && seq === head + 1)
  if (!placed) return { ...state, gap: { turnId, seen: seq ?? gap?.seen ?? head } }
  return { ...state, text: (bound ? state.text : '') + content, turnId, lastSeq: seq, based: (bound && state.based) || based, gap: null }
}

export function clearLiveStream(state: LiveStream, finishedTurnId?: string | null): LiveStream {
  const finishedTurnIds = finishedTurnId == null || state.finishedTurnIds.includes(finishedTurnId)
    ? state.finishedTurnIds
    : [...state.finishedTurnIds, finishedTurnId].slice(-FINISHED_TURN_LIMIT)
  const active = state.turnId ?? state.gap?.turnId ?? null
  if (finishedTurnId != null && active !== null && finishedTurnId !== active) {
    return { ...state, finishedTurnIds }
  }
  return { ...createLiveStream(), finishedTurnIds }
}

export type LiveStreamStore = ReturnType<typeof createLiveStreamStore>

export type FrameScheduler = {
  readonly request: (callback: () => void) => number
  readonly cancel: (handle: number) => void
}

// Resolves the globals per call so an installed or mocked frame clock is honored.
export const animationFrames: FrameScheduler = {
  request: (callback) => requestAnimationFrame(() => callback()),
  cancel: (handle) => cancelAnimationFrame(handle),
}

/**
 * Chunks are accepted synchronously into `latest()`, so sequence and turn checks never wait for a paint.
 * Subscribers only see them through `getSnapshot()`, which advances at most once per frame.
 * A terminal clear or reset publishes at once and invalidates the pending frame.
 */
export function createLiveStreamStore(frames: FrameScheduler = animationFrames) {
  let accepted = createLiveStream()
  let snapshot = accepted
  let pending: { handle: number } | null = null
  const listeners = new Set<() => void>()
  function publish() {
    if (snapshot === accepted) return
    snapshot = accepted
    for (const listener of listeners) listener()
  }
  function cancelFrame() {
    if (!pending) return
    frames.cancel(pending.handle)
    pending = null
  }
  function schedule() {
    if (pending) return
    const frame = { handle: 0 }
    pending = frame
    frame.handle = frames.request(() => {
      // A scheduler that ignores `cancel` must not publish for a frame that was already invalidated.
      if (pending !== frame) return
      pending = null
      publish()
    })
  }
  return {
    getSnapshot: () => snapshot,
    latest: () => accepted,
    hasLive: () => Boolean(snapshot.text),
    subscribe: (listener: () => void) => {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    chunk: (chunk: ChunkEvent) => {
      const next = applyLiveChunk(accepted, chunk)
      if (next === accepted) return false
      // A refusal only records the gap: there is nothing to paint, and the turn is not shown to be alive by it.
      const refused = next.gap !== null && next.gap !== accepted.gap
      accepted = next
      if (refused) return false
      schedule()
      return true
    },
    clear: (finishedTurnId?: string | null) => {
      const next = clearLiveStream(accepted, finishedTurnId)
      // Finishing another turn keeps the active text; its unpublished chunks still wait for their frame.
      const foreign = next.turnId !== null && next.turnId === accepted.turnId
      accepted = next
      if (foreign && pending) return
      cancelFrame()
      publish()
    },
    reset: () => {
      cancelFrame()
      accepted = createLiveStream()
      publish()
    },
  }
}
