import type { OrganizationBillingAttempt, OrganizationBillingInvoice, OrganizationBillingInvoiceDetail } from '../src/lib/engine-contracts.generated.ts'

export const tenantId = '11111111-1111-4111-8111-111111111111'
export const foreignTenantId = '11111111-1111-4111-8111-222222222222'
export const invoiceId = '11111111-1111-4111-8111-333333333333'
export const firstAttemptId = '11111111-1111-4111-8111-444444444444'
export const secondAttemptId = '11111111-1111-4111-8111-555555555555'
export const deadline = '2026-12-05T02:13:45Z'

export const renewalInvoice = {
  id: invoiceId, tenant_id: tenantId, term_sequence: 2, tier: 'pro', billing: 'monthly',
  period_start: '2026-11-28T02:13:45Z', period_end: '2026-12-28T02:13:45Z',
  amount_usd: 39, usd_vnd_rate: 25000, amount_vnd: 975000,
  recipient: { bank_name: 'Synthetic Bank', account_number: '0123456789', branch_name: 'Synthetic Branch' },
  reference: 'RENEWAL-SYNTHETIC', available_at: '2026-11-28T02:13:45Z',
  paid_at: null, latest_attempt_id: null, deadline, held: false, overdue: true, blocked: true,
} satisfies OrganizationBillingInvoice

export const renewalAttempt = {
  id: firstAttemptId, number: 1, submitted_by: '22222222-2222-4222-8222-222222222222',
  submitted_at: '2026-12-04T12:00:00Z', filename: 'synthetic.pdf', content_type: 'application/pdf',
  size_bytes: 22, action: null, reviewed_at: null, reviewed_by: null, note: null,
} satisfies OrganizationBillingAttempt

export const renewalHistoryLimit = 10

export function renewalAttemptAt(number: number, action: OrganizationBillingAttempt['action'] = 'reject'): OrganizationBillingAttempt {
  return {
    ...renewalAttempt, id: `11111111-1111-4111-8111-66666666${String(number).padStart(4, '0')}`, number,
    filename: `receipt-${number}.pdf`, action,
    ...(action === null ? {} : { reviewed_at: deadline, reviewed_by: '33333333-3333-4333-8333-333333333333', note: `Checked ${number}` }),
  }
}

/** What the engine answers for a detail read over `attempts` (ascending): the newest slice before the exclusive boundary. */
export function renewalDetailPage(attempts: readonly OrganizationBillingAttempt[], { before = null, limit = renewalHistoryLimit, invoice }: {
  readonly before?: string | null; readonly limit?: number; readonly invoice?: OrganizationBillingInvoice
} = {}): OrganizationBillingInvoiceDetail {
  const latest = attempts.at(-1) ?? null
  const end = before === null ? attempts.length : attempts.findIndex(({ id }) => id === before)
  if (end < 0) throw new Error('The boundary is not an attempt of this invoice')
  const page = attempts.slice(Math.max(0, end - limit), end)
  return {
    invoice: invoice ?? { ...renewalInvoice, latest_attempt_id: latest?.id ?? null },
    attempts: page, latest_attempt: latest, next_before_attempt_id: end > limit ? (page[0]?.id ?? null) : null,
  }
}
