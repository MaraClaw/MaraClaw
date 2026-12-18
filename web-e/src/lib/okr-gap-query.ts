import type { QueryClient } from '@tanstack/react-query'

/** The missing-OKR preview the OKR page reads; anything that changes who is tracked or who has an objective refreshes it. */
export const okrGapKey = ['okr', 'gaps'] as const

/**
 * Cancels before it invalidates: a first read still in flight has no data to replace, so a bare refetch joins it and the
 * answer it carries, which predates the change, would land as the current one. Idle or unmounted previews are only marked stale.
 */
export async function refreshOkrGaps(client: QueryClient) {
  await client.cancelQueries({ queryKey: okrGapKey })
  await client.invalidateQueries({ queryKey: okrGapKey })
}
