import { queryOptions, type QueryFunctionContext } from '@tanstack/react-query'

import { listInstalledAgentSkills } from '../lib/agent-skills-api.ts'
import { ApiError } from '../lib/http.ts'
import { searchClawhub } from '../lib/workspace-api.ts'

/** The engine refuses a shorter term (422), so the page never asks. */
const CLAWHUB_MIN_QUERY_LENGTH = 2

export function installedAgentSkillsOptions(agentId: string) {
  // Share Files invalidation without colliding with a directory-listing path.
  const queryKey = ['files', agentId, { view: 'installed-skills' }] as const
  const queryFn = ({ signal }: QueryFunctionContext<typeof queryKey>) => listInstalledAgentSkills(agentId, signal)
  return { ...queryOptions({
    queryKey, queryFn, staleTime: 60_000, refetchOnWindowFocus: true, retry: false,
  }), queryFn }
}

/** The shared one retry, except after a 429: its error surfaces at once and the next search is the member's to start. */
export function retryClawhubSearch(failureCount: number, error: Error): boolean {
  return failureCount < 1 && !(error instanceof ApiError && error.status === 429)
}

export function clawhubSearchOptions(query: string) {
  const term = query.trim()
  const queryKey = ['clawhub', term] as const
  // TanStack aborts `signal` when a newer term supersedes this search, which stops the request upstream of the engine.
  const queryFn = ({ signal }: QueryFunctionContext<typeof queryKey>) => searchClawhub(term, signal)
  return { ...queryOptions({
    queryKey, queryFn, enabled: term.length >= CLAWHUB_MIN_QUERY_LENGTH, retry: retryClawhubSearch,
  }), queryFn }
}
