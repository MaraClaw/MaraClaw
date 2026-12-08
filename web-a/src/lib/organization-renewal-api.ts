import { z } from 'zod'

import {
  OrganizationBillingDecisionSchema, OrganizationBillingInvoiceDetailSchema, OrganizationBillingInvoicePageSchema,
  type OrganizationBillingAttempt, type OrganizationBillingDecision, type OrganizationBillingInvoiceDetail,
} from './engine-contracts.generated.ts'
import { ApiError, apiBinaryRequest, apiFormRequest, apiRequest, transferTimeoutMs } from './http.ts'

export type { OrganizationBillingAttempt, OrganizationBillingDecision, OrganizationBillingInvoice, OrganizationBillingInvoiceDetail } from './engine-contracts.generated.ts'

export const renewalPageSize = 50
export const renewalNoteLimit = 1000
export const renewalIdSchema = z.uuid().transform((id) => id.toLowerCase())

export type RenewalLane = { readonly kind: 'payer'; readonly tenantId: string } | { readonly kind: 'review' }
export type RenewalInvoice = {
  readonly kind: 'payer' | 'review'
  readonly tenantId: string
  readonly invoiceId: string
}
export type RenewalReceipt = { readonly invoice: RenewalInvoice; readonly attemptId: string }

export function latestRenewalAttempt(detail: OrganizationBillingInvoiceDetail): OrganizationBillingAttempt | undefined {
  return detail.attempts.find((attempt) => attempt.id === detail.invoice.latest_attempt_id)
}

export function canUploadRenewalReceipt(detail: OrganizationBillingInvoiceDetail): boolean {
  return detail.invoice.paid_at === null &&
    (detail.invoice.latest_attempt_id === null || latestRenewalAttempt(detail)?.action === 'reject')
}

function checkDetailScope({ tenantId, invoiceId }: RenewalInvoice, detail: OrganizationBillingInvoiceDetail) {
  if (detail.invoice.tenant_id !== tenantId || detail.invoice.id !== invoiceId) throw new ApiError(404, null)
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

export async function fetchRenewalInvoice(invoice: RenewalInvoice, signal?: AbortSignal) {
  const invoiceId = renewalIdSchema.parse(invoice.invoiceId)
  const tenantId = renewalIdSchema.parse(invoice.tenantId)
  const detail = await (invoice.kind === 'payer'
    ? apiRequest(`/api/organization-billing/invoices/${invoiceId}`, { schema: OrganizationBillingInvoiceDetailSchema, signal })
    : apiRequest(`/api/admin/organization-billing/invoices/${tenantId}/${invoiceId}`, { schema: OrganizationBillingInvoiceDetailSchema, signal }))
  return checkDetailScope(invoice, detail)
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
  return checkDetailScope(invoice, OrganizationBillingInvoiceDetailSchema.parse(detail))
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
  return checkDetailScope(invoice, detail)
}
