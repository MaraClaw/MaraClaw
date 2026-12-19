import { ApiError } from './http.ts'
import { queryPollInterval, type PollEnvironment } from './poll-policy.ts'

/** What this tab knows of the board's change counter: the newest version one of its own writes produced, and the last version its columns are known to match. */
export type VersionTracker = { readonly newestOwn: number; readonly seen: number | null }

export const freshVersions: VersionTracker = { newestOwn: 0, seen: null }

/** A read that is older than something this tab itself wrote cannot show that write, so it is thrown away. */
export function isStaleRead(tracker: VersionTracker, version: number): boolean {
  return version < tracker.newestOwn
}

/** A column page read: the first one says which version the columns match. */
export function notePageRead(tracker: VersionTracker, version: number): VersionTracker {
  return tracker.seen === null ? { ...tracker, seen: version } : tracker
}

/** One of this tab's writes landed at `version`. When it is exactly one past what the tab had seen, nobody else wrote in between and the columns still match. */
export function noteOwnWrite(tracker: VersionTracker, version: number): VersionTracker {
  const seen = tracker.seen !== null && version === tracker.seen + 1 ? version : tracker.seen
  return { newestOwn: Math.max(tracker.newestOwn, version), seen }
}

export type VersionStore = {
  readonly read: () => VersionTracker
  readonly apply: (change: (tracker: VersionTracker) => VersionTracker) => VersionTracker
}

const trackers = new WeakMap<object, Map<string, VersionTracker>>()

/** The tracker of one board in one tab, kept per query client (the client is the owner) so queries, mutations and the poll all see the same writes. */
export function versionStore(owner: object, tenant: string | null, boardId: string): VersionStore {
  const key = `${tenant ?? ''}/${boardId}`
  const read = () => trackers.get(owner)?.get(key) ?? freshVersions
  return {
    read,
    apply(change) {
      const next = change(read())
      trackers.set(owner, (trackers.get(owner) ?? new Map()).set(key, next))
      return next
    },
  }
}

export type VersionVerdict = { readonly action: 'ignore' | 'same' | 'refresh'; readonly next: VersionTracker }

/** What a poll answer means: ignore it (older than my own write, or older than what I saw), nothing changed, or someone else changed the board. */
export function observeVersion(tracker: VersionTracker, version: number): VersionVerdict {
  if (isStaleRead(tracker, version) || (tracker.seen !== null && version < tracker.seen)) return { action: 'ignore', next: tracker }
  if (tracker.seen === null || version === tracker.seen) return { action: 'same', next: { ...tracker, seen: version } }
  return { action: 'refresh', next: { ...tracker, seen: version } }
}

const VISIBLE_MIN_MS = 10_000
const VISIBLE_SPREAD_MS = 5_000
const HIDDEN_MS = 60_000

/** The version poll's cadence: 10 to 15 seconds while the tab is visible, a minute while hidden, backed off on failures, and stopped once the board is gone (404) or turned off (403). */
export function boardVersionInterval(env: PollEnvironment) {
  const pace = queryPollInterval<unknown>(() => (env.hidden() ? HIDDEN_MS : VISIBLE_MIN_MS + env.random() * VISIBLE_SPREAD_MS), { hidden: () => false, random: env.random })
  return (query: Parameters<typeof pace>[0]): number | false => {
    const { error } = query.state
    if (error instanceof ApiError && (error.status === 403 || error.status === 404)) return false
    return pace(query)
  }
}
