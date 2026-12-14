import { z } from 'zod'

import {
  OrganizationBillingDecisionSchema, OrganizationBillingInvoiceDetailSchema, OrganizationBillingInvoicePageSchema,
  type OrganizationBillingDecision, type OrganizationBillingInvoiceDetail,
} from './engine-contracts.generated.ts'
import { ApiError, apiBinaryRequest, apiFormRequest, apiRequest, transferTimeoutMs } from './http.ts'

export type { OrganizationBillingAttempt, OrganizationBillingDecision, OrganizationBillingInvoice, OrganizationBillingInvoiceDetail } from './engine-contracts.generated.ts'

export const renewalPageSize = 50
export const renewalHistoryLimit = 10
export const renewalNoteLimit = 1000
export const renewalIdSchema = z.uuid().transform((id) => id.toLowerCase())

export type RenewalLane = { readonly kind: 'payer'; readonly tenantId: string } | { readonly kind: 'review' }
export type RenewalInvoice = {
  readonly kind: 'payer' | 'review'
  readonly tenantId: string
  readonly invoiceId: string
}
export type RenewalReceipt = { readonly invoice: RenewalInvoice; readonly attemptId: string }
export type RenewalHistoryWindow = {
  readonly invoice: RenewalInvoice
  readonly latestAttemptId: string
  readonly before: string
}

export function canUploadRenewalReceipt({ invoice, latest_attempt: latest }: OrganizationBillingInvoiceDetail): boolean {
  return invoice.paid_at === null && (latest === null || latest.action === 'reject')
}

// The latest attempt is the invoice's, never whatever the window shows. A window stays within the requested size and ascends,
// continues from its own oldest attempt, ends at the latest on the first window, and holds neither its boundary nor the latest when older.
function checkDetail({ tenantId, invoiceId }: RenewalInvoice, before: string | null, detail: OrganizationBillingInvoiceDetail) {
  const { invoice, attempts, latest_attempt: latest, next_before_attempt_id: next } = detail
  const inScope = invoice.tenant_id === tenantId && invoice.id === invoiceId
  const latestKnown = (latest?.id ?? null) === invoice.latest_attempt_id
  const bounded = attempts.length <= renewalHistoryLimit &&
    attempts.every(({ number }, index) => number > (attempts[index - 1]?.number ?? 0)) &&
    (next === null || next === attempts[0]?.id)
  const positioned = before === null
    ? attempts.at(-1)?.id === latest?.id
    : latest !== null && !attempts.some(({ id }) => id === before || id === latest.id)
  if (!inScope || !latestKnown || !bounded || !positioned) throw new ApiError(404, null)
  return detail
}

export async function fetchRenewalInvoices(lane: RenewalLane, after: string | null, signal?: AbortSignal) {
  const params = new URLSearchParams({ limit: String(renewalPageSize) })
  if (after !== null) params.set('after', renewalIdSchema.parse(after))
  const page = await (lane.kind === 'payer'
    ? apiRequest(`/api/organization-billing/invoices?${params}`, { schema: OrganizationBillingInvoicePageSchema, signal })
    : apiRequest(`/api/admin/organization-billing/invoices?${params}`, { schema: OrganizationBillingInvoicePageSchema, signal }))
  if (lane.kind === 'payer' && page.items.some(({ tenant_id }) => tenant_id !== lane.tenantId)) {
    throw new ApiError(404, null)
  }
  return page
}

async function readRenewalDetail(invoice: RenewalInvoice, before: string | null, signal?: AbortSignal) {
  const invoiceId = renewalIdSchema.parse(invoice.invoiceId)
  const tenantId = renewalIdSchema.parse(invoice.tenantId)
  const params = new URLSearchParams({ limit: String(renewalHistoryLimit) })
  if (before !== null) params.set('before_attempt_id', renewalIdSchema.parse(before))
  const detail = await (invoice.kind === 'payer'
    ? apiRequest(`/api/organization-billing/invoices/${invoiceId}?${params}`, { schema: OrganizationBillingInvoiceDetailSchema, signal })
    : apiRequest(`/api/admin/organization-billing/invoices/${tenantId}/${invoiceId}?${params}`, { schema: OrganizationBillingInvoiceDetailSchema, signal }))
  return checkDetail(invoice, before, detail)
}

export function fetchRenewalInvoice(invoice: RenewalInvoice, signal?: AbortSignal) {
  return readRenewalDetail(invoice, null, signal)
}

export async function fetchRenewalHistory({ invoice, latestAttemptId, before }: RenewalHistoryWindow, signal?: AbortSignal) {
  const detail = await readRenewalDetail(invoice, before, signal)
  if (detail.invoice.latest_attempt_id !== latestAttemptId) throw new ApiError(409, null)
  return detail
}

export async function uploadRenewalReceipt({ invoice, attemptId: rawAttemptId }: RenewalReceipt, file: File) {
  if (invoice.kind !== 'payer') throw new ApiError(403, null)
  const invoiceId = renewalIdSchema.parse(invoice.invoiceId)
  const attemptId = renewalIdSchema.parse(rawAttemptId)
  const form = new FormData()
  form.append('file', file)
  const detail = await apiFormRequest<unknown>(`/api/organization-billing/invoices/${invoiceId}/attempts/${attemptId}/evidence`, form, {
    timeoutMs: transferTimeoutMs(file.size),
  })
  return checkDetail(invoice, null, OrganizationBillingInvoiceDetailSchema.parse(detail))
}

export function downloadRenewalReceipt({ invoice, attemptId: rawAttemptId }: RenewalReceipt, signal: AbortSignal) {
  const invoiceId = renewalIdSchema.parse(invoice.invoiceId)
  const attemptId = renewalIdSchema.parse(rawAttemptId)
  const tenantId = renewalIdSchema.parse(invoice.tenantId)
  return invoice.kind === 'payer'
    ? apiBinaryRequest(`/api/organization-billing/invoices/${invoiceId}/attempts/${attemptId}/evidence`, { signal })
    : apiBinaryRequest(`/api/admin/organization-billing/invoices/${tenantId}/${invoiceId}/attempts/${attemptId}/evidence`, { signal })
}

export async function decideRenewalReceipt({ invoice, attemptId: rawAttemptId }: RenewalReceipt, decision: OrganizationBillingDecision) {
  if (invoice.kind !== 'review') throw new ApiError(403, null)
  const invoiceId = renewalIdSchema.parse(invoice.invoiceId)
  const tenantId = renewalIdSchema.parse(invoice.tenantId)
  const attemptId = renewalIdSchema.parse(rawAttemptId)
  const detail = await apiRequest(`/api/admin/organization-billing/invoices/${tenantId}/${invoiceId}/attempts/${attemptId}/decision`, {
    method: 'POST', body: OrganizationBillingDecisionSchema.parse(decision), schema: OrganizationBillingInvoiceDetailSchema,
  })
  return checkDetail(invoice, null, detail)
}
