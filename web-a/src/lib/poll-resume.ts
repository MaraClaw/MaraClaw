import { browserPollEnvironment, queryPollInterval, type PollEnvironment } from './poll-policy.ts'

type ResumableQuery<TData> = {
  readonly state: {
    readonly data: TData | undefined
    readonly error: Error | null
    readonly dataUpdateCount: number
    readonly errorUpdateCount: number
    readonly dataUpdatedAt: number
    readonly errorUpdatedAt: number
  }
}

type ResumablePoll<TData> = {
  readonly refetchInterval: (query: ResumableQuery<TData>) => number | false
  readonly refetchOnWindowFocus: (query: ResumableQuery<TData>) => 'always' | false
}

type Cadence<TData> = (data: TData | undefined, error: Error | null) => number | false

// The query client never refetches on window focus, so a poll the policy stopped while the page was hidden would stay
// stopped, and a timer tick TanStack skipped while hidden would wait a whole cadence more. Each query's last scheduled
// delay is kept so that, when the page is visible again, only a poll that was paused (stopped, or due while hidden)
// asks for a refetch; a poll whose next tick is still ahead, or that has nothing to poll for, does not.
// The cadence is the healthy delay, or `false` when the latest data (or an error that ended the poll) asks to stop.
export function polledQuery(cadence: number, env?: PollEnvironment, now?: () => number): ResumablePoll<unknown>
export function polledQuery<TData>(cadence: Cadence<TData>, env?: PollEnvironment, now?: () => number): ResumablePoll<TData>
export function polledQuery<TData>(
  cadence: number | Cadence<TData>,
  env: PollEnvironment = browserPollEnvironment,
  now: () => number = () => Date.now(),
): ResumablePoll<TData> {
  const healthy = typeof cadence === 'number' ? () => cadence : cadence
  const scheduled = new WeakMap<object, { readonly delay: number | false; readonly stoppedWhileHidden: boolean }>()
  return {
    refetchInterval: (query) => {
      const { data, error } = query.state
      const delay = queryPollInterval<TData>((latest) => healthy(latest, error), env)(query)
      scheduled.set(query, { delay, stoppedWhileHidden: delay === false && healthy(data, error) !== false })
      return delay
    },
    refetchOnWindowFocus: (query) => {
      const last = scheduled.get(query)
      if (!last) return false
      if (last.stoppedWhileHidden) return 'always'
      const { dataUpdatedAt, errorUpdatedAt } = query.state
      return last.delay !== false && now() - Math.max(dataUpdatedAt, errorUpdatedAt) >= last.delay ? 'always' : false
    },
  }
}
