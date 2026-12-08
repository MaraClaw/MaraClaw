import type { OrganizationBillingAttempt, OrganizationBillingInvoice } from '../src/lib/engine-contracts.generated.ts'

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
