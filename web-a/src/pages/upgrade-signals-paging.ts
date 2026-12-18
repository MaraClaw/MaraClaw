import { z } from 'zod'

import { readUpgradeSignalsForm, writeUpgradeSignalsForm } from './upgrade-signals-filters.ts'

const cursorSchema = z.string().min(1).max(512)
const historyStateSchema = z.object({ upgradeSignals: z.object({ trail: z.array(cursorSchema), anchored: z.boolean() }) })

/**
 * Where the company summary is in its pages. Only the current page's cursor lives in the URL, so a long walk never
 * grows it; the cursors of the pages passed on the way are kept in the history entry's state.
 */
export type UpgradeSignalsPaging = {
  /** The engine's opaque cursor for this page; null is the first page. */
  readonly cursor: string | null
  /** Cursors of the pages between the first and this one, oldest first. */
  readonly trail: readonly string[]
  /** The trail starts at page one, so the page number is known; a bookmarked cursor has no known depth. */
  readonly anchored: boolean
}

const firstPage: UpgradeSignalsPaging = { cursor: null, trail: [], anchored: true }

export function readUpgradeSignalsCursor(params: URLSearchParams): string | null {
  const parsed = cursorSchema.safeParse(params.getAll('cursor').length === 1 ? params.get('cursor') : null)
  return parsed.success ? parsed.data : null
}

export function writeUpgradeSignalsCursor(params: URLSearchParams, cursor: string | null): URLSearchParams {
  const next = writeUpgradeSignalsForm(readUpgradeSignalsForm(params))
  if (cursor !== null) next.set('cursor', cursor)
  return next
}

/** History state is untrusted input: anything that does not parse leaves the depth unknown rather than guessing it. */
export function readUpgradeSignalsPaging(params: URLSearchParams, state: unknown): UpgradeSignalsPaging {
  const cursor = readUpgradeSignalsCursor(params)
  if (cursor === null) return firstPage
  const kept = historyStateSchema.safeParse(state)
  return kept.success ? { cursor, ...kept.data.upgradeSignals } : { cursor, trail: [], anchored: false }
}

export function upgradeSignalsHistoryState({ trail, anchored }: UpgradeSignalsPaging) {
  return { upgradeSignals: { trail, anchored } }
}

export function upgradeSignalsPageAfter(paging: UpgradeSignalsPaging, cursor: string): UpgradeSignalsPaging {
  return { cursor, trail: paging.cursor === null ? [] : [...paging.trail, paging.cursor], anchored: paging.anchored }
}

/** An unknown trail has no earlier page to name, so it falls back to the first page. */
export function upgradeSignalsPageBefore(paging: UpgradeSignalsPaging): UpgradeSignalsPaging {
  const previous = paging.trail.at(-1)
  return previous === undefined ? firstPage : { cursor: previous, trail: paging.trail.slice(0, -1), anchored: paging.anchored }
}

export function upgradeSignalsPageNumber(paging: UpgradeSignalsPaging): number | null {
  if (paging.cursor === null) return 1
  return paging.anchored ? paging.trail.length + 2 : null
}
