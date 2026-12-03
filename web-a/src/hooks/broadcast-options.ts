import { queryOptions } from '@tanstack/react-query'

import { adminSession } from '../lib/admin-session.ts'
import {
  fetchBroadcastEmailStatus, fetchBroadcastJobStatus, type BroadcastEmailStatus, type BroadcastId, type BroadcastJobStatus,
} from '../lib/broadcast-api.ts'
import { polledQuery } from '../lib/poll-resume.ts'
import { runOwned, type SessionOwner } from '../lib/session-policy.ts'

export function broadcastEmailStatusOptions(id: BroadcastId) {
  return queryOptions({
    queryKey: ['admin-broadcast-email', id] as const,
    queryFn: ({ signal }) => fetchBroadcastEmailStatus(id, signal),
    retry: false,
    staleTime: 0,
    refetchOnReconnect: false,
    ...polledQuery((status: BroadcastEmailStatus | undefined) =>
      !status || (status.available && status.queued + status.claimed > 0) ? 5_000 : false),
  })
}

export function broadcastJobStatusOptions(owner: SessionOwner, id: BroadcastId) {
  return queryOptions({
    queryKey: ['admin-broadcast-job', id, owner.generation] as const,
    queryFn: ({ signal }) => runOwned(adminSession, owner, () => fetchBroadcastJobStatus(id, signal)),
    gcTime: 0,
    retry: false,
    refetchOnReconnect: false,
    ...polledQuery((job: BroadcastJobStatus | undefined) => job?.status === 'completed' ? false : 2_000),
  })
}
