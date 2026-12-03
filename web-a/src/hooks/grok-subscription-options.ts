import { queryOptions, skipToken } from '@tanstack/react-query'

import { ApiError } from '../lib/http.ts'
import {
  getGrokSubscriptionStatus, type GrokSubscriptionStart, type GrokSubscriptionStatus,
} from '../lib/llm-models-api.ts'
import { nextPollDelay } from '../lib/poll-policy.ts'
import { polledQuery } from '../lib/poll-resume.ts'

// Failed checks in a row before the sign-in is given up on, the number ChatGPT's card tells the admin after.
const FAILED_CHECKS_BEFORE_GIVING_UP = 3

// Another replica, or a restarted engine, never saw the session, so asking again cannot help.
function isUnknownSession(error: Error) {
  return error instanceof ApiError && error.status === 404
}

// Polls the sign-in at the provider's interval while it is pending. A terminal status ends the poll, and so does an
// error that survived the retries (a 404 for an unknown session is not retried): the card then offers a fresh sign-in.
export function grokSubscriptionStatusOptions(session: GrokSubscriptionStart | null) {
  const id = session?.session_id
  const providerInterval = Math.max((session?.interval ?? 5) * 1000, 2_000)
  // The policy says `false` while the page is hidden; TanStack holds a retry until it is visible again, so any delay does.
  const retryDelay = (failures: number, error: Error) => nextPollDelay({
    cadence: providerInterval, failures: failures + 1, retryAfterMs: error instanceof ApiError ? error.retryAfterMs : null,
  }) || providerInterval
  return queryOptions({
    queryKey: ['admin-grok-subscription', id] as const,
    queryFn: id ? ({ signal }) => getGrokSubscriptionStatus(id, signal) : skipToken,
    enabled: Boolean(id),
    retry: (failures, error) => failures < FAILED_CHECKS_BEFORE_GIVING_UP - 1 && !isUnknownSession(error),
    retryDelay,
    ...polledQuery((status: GrokSubscriptionStatus | undefined, error) =>
      error !== null || (status !== undefined && status.status !== 'pending') ? false : providerInterval),
  })
}
