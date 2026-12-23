import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect } from 'react'

import { refreshAfterRefusal } from '@/hooks/board-options'
import { boardVersionOptions } from '@/lib/board-tickets-query'
import type { VersionStore } from '@/lib/board-versions'

/**
 * Keeps an open board current: one cheap read of the board's version every ten to fifteen seconds. A newer version
 * (someone else's change) reads the columns, their loaded tickets and the open ticket again; an idle board sends nothing else. A board that is gone or
 * turned off ends the poll and refreshes what the page shows about it.
 */
export function useBoardPoll(tenant: string | null, boardId: string, versions: VersionStore) {
  const client = useQueryClient()
  const { error } = useQuery(boardVersionOptions(client, tenant, boardId, versions))
  useEffect(() => {
    if (error !== null) refreshAfterRefusal(client, tenant, boardId)(error)
  }, [error, client, tenant, boardId])
}
