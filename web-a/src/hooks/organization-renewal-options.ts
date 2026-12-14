import { queryOptions, type QueryClient } from '@tanstack/react-query'

import { ApiError } from '../lib/http.ts'
import {
  fetchRenewalHistory, fetchRenewalInvoice, fetchRenewalInvoices, type RenewalHistoryWindow, type RenewalInvoice, type RenewalLane,
} from '../lib/organization-renewal-api.ts'
import { polledQuery } from '../lib/poll-resume.ts'

const root = ['organization-renewal'] as const

export const renewalKeys = {
  list: (lane: RenewalLane) => lane.kind === 'payer'
    ? [...root, 'payer', lane.tenantId, 'list'] as const
    : [...root, 'review', 'list'] as const,
  detail: ({ kind, tenantId, invoiceId }: RenewalInvoice) => [...root, kind, tenantId, 'detail', invoiceId] as const,
  history: ({ kind, tenantId, invoiceId }: RenewalInvoice) => [...root, kind, tenantId, 'history', invoiceId] as const,
}

export function renewalListOptions(lane: RenewalLane, cursor: string | null) {
  return queryOptions({
    queryKey: [...renewalKeys.list(lane), cursor] as const,
    queryFn: ({ signal }) => fetchRenewalInvoices(lane, cursor, signal),
    retry: false,
    staleTime: 0,
    gcTime: 0,
  })
}

export function renewalDetailOptions(invoice: RenewalInvoice) {
  return queryOptions({
    queryKey: renewalKeys.detail(invoice),
    queryFn: ({ signal }) => fetchRenewalInvoice(invoice, signal),
    ...polledQuery(30_000),
    retry: false,
    staleTime: 0,
    gcTime: 0,
  })
}

// An older window of the history: read once when opened, never polled, and keyed by the latest attempt it was opened under.
// A window answered under a newer latest attempt makes the open case stale, so the detail is read again.
export function renewalHistoryOptions(position: RenewalHistoryWindow) {
  return queryOptions({
    queryKey: [...renewalKeys.history(position.invoice), position.latestAttemptId, position.before] as const,
    queryFn: async ({ client, signal }) => {
      try {
        return await fetchRenewalHistory(position, signal)
      } catch (error) {
        if (error instanceof ApiError && error.status === 409) void invalidateRenewalCase(client, position.invoice)
        throw error
      }
    },
    retry: false,
    staleTime: 0,
    gcTime: 0,
  })
}

// A write or conflict makes the open case stale; only the window on display is read again, older ones when next opened.
export function invalidateRenewalCase(client: QueryClient, invoice: RenewalInvoice) {
  return Promise.all([
    client.invalidateQueries({ queryKey: renewalKeys.detail(invoice) }),
    client.invalidateQueries({ queryKey: renewalKeys.history(invoice), refetchType: 'none' }),
  ])
}

export function resetRenewalCase(client: QueryClient, invoice: RenewalInvoice) {
  return Promise.all([
    client.resetQueries({ queryKey: renewalKeys.detail(invoice) }),
    client.resetQueries({ queryKey: renewalKeys.history(invoice) }),
  ])
}