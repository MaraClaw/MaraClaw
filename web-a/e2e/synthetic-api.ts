import type { BrowserContext } from '@playwright/test'
import { purchaseOrder } from '../tests/capacity-fixtures.ts'
import { pendingTransfer } from '../tests/transfer-review-fixtures.ts'
import { organizationAdmission } from '../tests/organization-admission-fixtures.ts'
import { capacityPaymentSettingsRequestSchema, capacityPaymentSettingsSchema, type CapacityOrder } from '../src/lib/capacity-api.ts'
import { organizationAdmissionDecisionSchema } from '../src/lib/organization-admissions-api.ts'
import type { CompanyRuntimePageOut } from '../src/lib/engine-contracts.generated.ts'
import { avatarsReply, type SyntheticAvatars } from './synthetic-avatars.ts'
import { boardsReply, type SyntheticBoards } from './synthetic-boards.ts'
import { company, rosterReply, type SyntheticRoster } from './synthetic-roster.ts'

/** The signed-in operator of every actor but anonymous; the author of what the board view tests create. */
export const operator = { id: '22222222-2222-4222-8222-222222222222', displayName: 'Operator' } as const

export type Actor = 'platform_admin' | 'genesis_platform_admin' | 'org_admin' | 'member' | 'forced' | 'anonymous'
export const paymentAliases = [
  { path: `/transfer-payments/${pendingTransfer.id}`, heading: 'Transfer payment' },
  { path: `/capacity-payments/${purchaseOrder.id}`, heading: 'Capacity payment' },
] as const

export type CapacityQueuePage = { readonly items: readonly CapacityOrder[]; readonly next_cursor: string | null }
export const capacityQueueKey = (status: string, cursor: string | null) => `${status}|${cursor ?? ''}`

export function syntheticState(actor: Actor = 'platform_admin', theme: 'light' | 'dark' = 'light') {
  const platform = actor === 'platform_admin' || actor === 'genesis_platform_admin' || actor === 'forced'
  const requests: { method: string; path: string; body: unknown }[] = []
  const unexpected: string[] = []
  const companies: (typeof company)[] = []
  return {
    actor,
    theme,
    user: {
      id: operator.id, identity_id: '33333333-3333-4333-8333-333333333333',
      email: 'operator@example.test', display_name: operator.displayName, avatar_url: null as string | null,
      role: platform || actor === 'anonymous' ? 'platform_admin' : actor,
      is_platform_admin: platform, tenant_id: platform ? null : company.id,
      is_genesis: actor === 'genesis_platform_admin',
      is_active: true, email_verified: true, must_change_password: actor === 'forced',
      created_at: '2026-11-01T00:00:00Z',
    },
    requests,
    unexpected,
    companies,
    createGate: Promise.withResolvers<void>(),
    holdCreate: false,
    createStatus: 200,
    admission: organizationAdmission,
    capacityQueue: new Map<string, CapacityQueuePage>(),
    capacityQueueRequests: [] as { status: string | null; cursor: string | null; offset: string | null; limit: string | null }[],
    runtime: null as CompanyRuntimePageOut | null,
    avatars: null as SyntheticAvatars | null,
    roster: null as SyntheticRoster | null,
    boards: null as SyntheticBoards | null,
    paymentSettings: capacityPaymentSettingsSchema.parse({
      configured: true, bank_name: 'Example Bank', account_number: '0123456789',
      branch_name: 'District 1 Branch', usd_vnd_rate: 25000,
    }),
  }
}

export async function installSyntheticApi(context: BrowserContext, baseURL: string, state: ReturnType<typeof syntheticState>) {
  await context.addInitScript(({ actor, theme, origin }) => {
    if (location.origin !== origin) return
    if (actor !== 'anonymous') localStorage.setItem('maraclaw-admin-token', 'synthetic-selected-admin-token')
    localStorage.setItem('maraclaw-admin-theme', theme)
  }, { actor: state.actor, theme: state.theme, origin: new URL(baseURL).origin })
  await context.route('**/*', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const method = request.method()
    const path = url.pathname
    if (url.origin === new URL(baseURL).origin && !/^\/(api|ws|p)(\/|$)/.test(path)) return route.continue()
    // Before the request is recorded: an upload has no JSON body to read.
    const pictured = state.avatars && path.startsWith('/api/avatars/')
      ? avatarsReply(state.avatars, request, path, state.user, [...(state.roster?.users ?? []), ...(state.roster?.platformAdmins ?? [])])
      : null
    if (pictured) return route.fulfill(pictured)
    state.requests.push({ method, path, body: request.postData() ? request.postDataJSON() : null })
    const boarded = state.boards ? boardsReply(state.boards, method, url, request) : null
    if (boarded?.status === 204) return route.fulfill({ status: 204 })
    if (boarded) return route.fulfill({ status: boarded.status, contentType: 'application/json', body: JSON.stringify(boarded.body) })
    const rostered = state.roster ? await rosterReply(state.roster, method, url, request) : null
    if (rostered?.status === 204) return route.fulfill({ status: 204 })
    if (rostered) return route.fulfill({ status: rostered.status, contentType: 'application/json', body: JSON.stringify(rostered.body) })
    let body: unknown
    let status = 200
    if (method === 'GET' && path === '/api/auth/me' && state.actor !== 'anonymous') body = state.user
    else if (method === 'GET' && path === '/api/notifications/unread-count') body = { unread_count: 0 }
    else if (method === 'GET' && path === '/api/admin/search-analytics/summary') body = { scope: 'system' }
    else if (method === 'GET' && path === '/api/admin/search-analytics/orgs') body = []
    else if (method === 'GET' && path === '/api/admin/tavily-keys') body = []
    else if (method === 'GET' && path === `/api/tenants/${company.id}/email-domains`) body = []
    else if (method === 'GET' && path === `/api/admin/companies/${company.id}/agent-sections`) body = { sections: ['chat', 'files'], hidden_sections: [] }
    else if (method === 'GET' && path === '/api/organization-plans') body = { plans: [] }
    else if (method === 'GET' && path === '/api/admin/companies/page') body = { items: state.companies, next_cursor: null }
    else if (method === 'GET' && path === `/api/admin/companies/${company.id}/stats`) body = company
    else if (method === 'GET' && state.runtime && path === `/api/admin/companies/${state.runtime.company_id}/runtime`) body = state.runtime
    else if (method === 'POST' && path === '/api/admin/companies') {
      if (state.holdCreate) await state.createGate.promise
      status = state.createStatus
      if (status === 200) {
        state.companies = [company]
        body = { company, org_admin_email: company.org_admin_email, must_change_password: true }
      } else body = { detail: status === 409 ? 'Admin email already registered.' : 'Only a platform admin can create a company.' }
    } else if (method === 'GET' && path === `/api/company-admissions/transfers/${pendingTransfer.id}`) body = pendingTransfer
    else if (method === 'GET' && path === `/api/admin/capacity-orders/${purchaseOrder.id}`) body = purchaseOrder
    else if (method === 'GET' && path === '/api/users/admin-audit-logs/page') body = { items: [], next_cursor: null }
    else if (method === 'GET' && path === '/api/company-admissions/transfers/review/page') body = { items: [], next_cursor: null }
    else if (method === 'GET' && path === '/api/admin/capacity-orders') {
      const queueStatus = url.searchParams.get('status')
      const cursor = url.searchParams.get('cursor')
      state.capacityQueueRequests.push({ status: queueStatus, cursor, offset: url.searchParams.get('offset'), limit: url.searchParams.get('limit') })
      const queued = state.capacityQueue.get(capacityQueueKey(queueStatus ?? '', cursor))
      if (queued) body = { items: queued.items, has_more: queued.next_cursor !== null, next_cursor: queued.next_cursor }
      else if (cursor === null) body = { items: [], has_more: false, next_cursor: null }
      else { status = 400; body = { detail: 'Invalid cursor' } }
    } else if (path === '/api/admin/capacity-payment-settings' && state.actor === 'genesis_platform_admin' && (method === 'GET' || method === 'PUT')) {
      if (method === 'PUT') state.paymentSettings = capacityPaymentSettingsSchema.parse({
        ...capacityPaymentSettingsRequestSchema.parse(request.postDataJSON()), configured: true,
      })
      body = state.paymentSettings
    } else if (method === 'GET' && path === '/api/admin/organization-billing/invoices' && state.actor === 'genesis_platform_admin') {
      body = { items: [] }
    } else if (method === 'GET' && path === '/api/admin/organization-admissions' && state.actor === 'genesis_platform_admin') {
      body = { items: state.admission.status === url.searchParams.get('status') ? [state.admission] : [], has_more: false, next_cursor: null }
    } else if (method === 'POST' && path === `/api/admin/organization-admissions/${state.admission.id}/decision` && state.actor === 'genesis_platform_admin') {
      const decision = organizationAdmissionDecisionSchema.parse(request.postDataJSON())
      state.admission = { ...state.admission, status: decision.decision === 'approve' ? 'approved' : 'rejected',
        credential_email_status: decision.decision === 'approve' ? 'pending' : null,
        review_note: decision.note ?? null, reviewed_at: '2026-11-15T00:00:00Z', reviewed_by: state.user.id }
      body = state.admission
    } else if (method === 'GET' && path === `/api/admin/organization-admissions/${state.admission.id}/evidence` && state.actor === 'genesis_platform_admin') {
      await route.fulfill({ contentType: 'image/png', body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=', 'base64') })
      return
    }
    else {
      state.unexpected.push(`${method} ${url.href}`)
      await route.abort('blockedbyclient')
      return
    }
    await route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
  })
}
