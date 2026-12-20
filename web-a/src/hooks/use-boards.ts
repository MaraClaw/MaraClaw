import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect } from 'react'

import { boardFailure } from '@/lib/boards-api'
import { canManageBoards } from '@/lib/types/auth-guards'
import { boardsStatusOptions, markBoardsDisabled } from './board-options'
import { useAuth } from './use-auth'

export function useBoardsStatus() {
  const { user, mustChangePassword } = useAuth()
  return useQuery(boardsStatusOptions(user?.tenant_id ?? null, canManageBoards(user) && !mustChangePassword))
}

/** A read that finds boards turned off sends the page back to its turned-off state. */
export function useBoardsDisabledFallback(tenant: string | null, error: Error | null) {
  const client = useQueryClient()
  useEffect(() => {
    if (boardFailure(error).code === 'boards_disabled') markBoardsDisabled(client, tenant)
  }, [client, tenant, error])
}
