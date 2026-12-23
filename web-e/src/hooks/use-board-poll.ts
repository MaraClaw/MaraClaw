import { useEffect } from 'react'

import { refreshAfterRefusal } from '@/hooks/board-options'
import { useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { boardVersionOptions } from '@/lib/board-tickets-query'
import type { VersionStore } from '@/lib/board-versions'

/**
 * Keeps an open board current: one cheap read of the board's version every ten to fifteen seconds. A newer version
 * (someone else's change) reads the columns, their loaded tickets and the open ticket again; an idle board sends nothing else. A board that is gone or
 * turned off ends the poll and refreshes what the page shows about it.
 */
export function useBoardPoll(tenant: string | null, boardId: string, versions: VersionStore) {
  const scope = useWorkspaceSession()
  const { error } = useQuery(boardVersionOptions(scope.client, tenant, boardId, versions))
  useEffect(() => {
    if (error !== null) refreshAfterRefusal(scope.client, tenant, boardId)(error)
  }, [error, scope.client, tenant, boardId])
}
