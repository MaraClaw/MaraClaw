import { listPermissionCandidatesPage } from './agents-api.ts'
import type { PermissionCandidatesPageOut } from './engine-contracts.generated.ts'

/** Cursor pages of the people an agent can be handed over to for one search; each search is its own cache entry. */
export function permissionCandidatesQuery(agentId: string, search: string) {
  const term = search.trim()
  return {
    queryKey: ['perm-candidates', agentId, term] as const,
    initialPageParam: null as string | null,
    async queryFn({ pageParam, signal }: { pageParam: string | null; signal: AbortSignal }) {
      let page = await listPermissionCandidatesPage(agentId, { search: term, cursor: pageParam, signal })
      // The engine leaves out member records without an account, so a page can be empty while people follow it.
      while (page.items.length === 0 && page.next_cursor !== null) {
        page = await listPermissionCandidatesPage(agentId, { search: term, cursor: page.next_cursor, signal })
      }
      return page
    },
    getNextPageParam: (page: Pick<PermissionCandidatesPageOut, 'next_cursor'>) => page.next_cursor ?? undefined,
  }
}
