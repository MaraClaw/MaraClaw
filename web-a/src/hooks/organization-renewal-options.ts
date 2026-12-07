import { queryOptions } from '@tanstack/react-query'

import { fetchRenewalInvoice, fetchRenewalInvoices, type RenewalInvoice, type RenewalLane } from '@/lib/organization-renewal-api'
import { polledQuery } from '@/lib/poll-resume'

const root = ['organization-renewal'] as const

export const renewalKeys = {
  list: (lane: RenewalLane) => lane.kind === 'payer'
    ? [...root, 'payer', lane.tenantId, 'list'] as const
    : [...root, 'review', 'list'] as const,
  detail: ({ kind, tenantId, invoiceId }: RenewalInvoice) => [...root, kind, tenantId, 'detail', invoiceId] as const,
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
