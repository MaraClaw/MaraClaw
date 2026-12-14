import type { BrowserContext, Request } from '@playwright/test'
import { z } from 'zod'
import { purchaseOrder, uncappedOverview } from '../tests/capacity-fixtures.ts'
import { pendingTransfer } from '../tests/transfer-review-fixtures.ts'
import { organizationAdmission } from '../tests/organization-admission-fixtures.ts'
import { capacityPaymentSettingsRequestSchema, capacityPaymentSettingsSchema, type CapacityOrder } from '../src/lib/capacity-api.ts'
import { organizationAdmissionDecisionSchema } from '../src/lib/organization-admissions-api.ts'
import type { CompanyRuntimePageOut } from '../src/lib/engine-contracts.generated.ts'

export type Actor = 'platform_admin' | 'genesis_platform_admin' | 'org_admin' | 'member' | 'forced' | 'anonymous'
export const paymentAliases = [
  { path: `/transfer-payments/${pendingTransfer.id}`, heading: 'Transfer payment' },
  { path: `/capacity-payments/${purchaseOrder.id}`, heading: 'Capacity payment' },
] as const

export type CapacityQueuePage = { readonly items: readonly CapacityOrder[]; readonly next_cursor: string | null }
export const capacityQueueKey = (status: string, cursor: string | null) => `${status}|${cursor ?? ''}`

const company = {
  id: '11111111-1111-4111-8111-111111111111', name: 'Synthetic Company', slug: 'synthetic-company',
  is_active: true, sso_enabled: false, sso_domain: null, is_system: false,
  is_default_end_user_org: false, can_disable: true, created_at: null,
  user_count: 1, active_user_count: 1, inactive_user_count: 0, agent_count: 0,
  org_admin_email: 'admin@example.test', phone: '+84912345678', tier: 'pro',
} as const

export type RosterGate = 'replace' | 'create' | 'delete' | 'page'

const secondCompany = { ...company, id: '11111111-1111-4111-8111-222222222222', name: 'Second Company', slug: 'second-company' } as const

/**
 * A company roster of `pageCount` cursor pages: user `n` belongs to department `n % 3`. Platform admins and two
 * companies serve the platform-admin Users page; `failingPages` (cursors) and `failingAssignments` (user ids) answer
 * 500 until removed, and `lookups` hold a company's by-id lookup.
 */
export function syntheticRoster(pageCount = 20, pageSize = 50) {
  const pad = (value: number) => String(value).padStart(12, '0')
  const departments = ['Operations', 'Engineering', 'Finance'].map((name, index) => ({
    id: `55555555-5555-4555-8555-${pad(index + 1)}`, tenant_id: company.id, name, description: '', created_at: '2026-11-01T00:00:00Z',
  }))
  const users = Array.from({ length: pageCount * pageSize }, (_, index) => ({
    id: `44444444-4444-4444-8444-${pad(index + 1)}`, email: `member${index + 1}@example.test`,
    display_name: `Member ${String(index + 1).padStart(4, '0')}`, role: 'member', is_active: true, is_genesis: false,
    tenant_id: company.id, agents_count: 1, created_at: '2026-11-01T00:00:00Z', source: 'local',
  }))
  return {
    pageSize, departments, users,
    companies: [company, secondCompany],
    platformAdmins: [] as { id: string; email: string; display_name: string; role: 'platform_admin'; is_active: boolean; is_genesis: boolean; created_at: string }[],
    failingPages: new Set<string>(),
    failingAssignments: new Set<string>(),
    lookups: new Map<string, Promise<void>>(),
    assignments: new Map(users.map((user, index) => [user.id, departments.slice(index % 3, index % 3 + 1).map((department) => department.id)])),
    pageRequests: [] as (string | null)[],
    assignmentRequests: [] as string[][],
    gates: new Map<RosterGate, Promise<void>>(),
  }
}
export type SyntheticRoster = ReturnType<typeof syntheticRoster>

async function rosterReply(roster: SyntheticRoster, method: string, url: URL, request: Request) {
  const path = url.pathname
  const reply = (body: unknown, status = 200) => ({ status, body })
  if (method === 'GET' && path === '/api/users/page') {
    if (url.searchParams.has('eligible_for')) {
      return reply({ items: roster.users.filter((row) => row.id !== url.searchParams.get('exclude_user_id')).slice(0, 3), next_cursor: null })
    }
    const cursor = url.searchParams.get('cursor')
    roster.pageRequests.push(cursor)
    await roster.gates.get('page')
    if (cursor !== null && roster.failingPages.has(cursor)) return reply({ detail: 'Users unavailable' }, 500)
    const needle = (url.searchParams.get('search') ?? '').trim().toLowerCase()
    const rows = roster.users.filter((row) => `${row.display_name} ${row.email}`.toLowerCase().includes(needle))
    const index = cursor === null ? 0 : Number(cursor.slice('page-'.length))
    const end = (index + 1) * roster.pageSize
    return reply({ items: rows.slice(index * roster.pageSize, end), next_cursor: end < rows.length ? `page-${index + 1}` : null })
  }
  if (method === 'GET' && path === '/api/departments') return reply({ departments: roster.departments })
  if (method === 'GET' && path === '/api/departments/assignments') {
    const ids = url.searchParams.getAll('user_id')
    roster.assignmentRequests.push(ids)
    if (ids.some((id) => roster.failingAssignments.has(id))) return reply({ detail: 'Assignments unavailable' }, 500)
    return reply(ids.flatMap((user_id) => (roster.assignments.get(user_id) ?? []).map((department_id) => ({ user_id, tenant_id: company.id, department_id }))))
  }
  if (method === 'POST' && path === '/api/departments') {
    await roster.gates.get('create')
    const input = z.object({ name: z.string(), description: z.string().optional() }).parse(request.postDataJSON())
    const created = {
      id: `55555555-5555-4555-8555-${String(roster.departments.length + 1).padStart(12, '0')}`, tenant_id: company.id,
      name: input.name, description: input.description ?? '', created_at: '2026-11-02T00:00:00Z',
    }
    roster.departments.push(created)
    return reply(created)
  }
  const department = /^\/api\/departments\/([^/]+)(\/deletion-preview)?$/.exec(path)
  if (department && method === 'GET' && department[2]) return reply({ membership_count: 1, agent_grant_count: 0 })
  if (department && method === 'DELETE' && !department[2]) {
    await roster.gates.get('delete')
    const id = decodeURIComponent(department[1] ?? '')
    roster.departments = roster.departments.filter((item) => item.id !== id)
    for (const [user_id, ids] of roster.assignments) roster.assignments.set(user_id, ids.filter((value) => value !== id))
    return reply(null, 204)
  }
  if (method === 'GET' && path === '/api/admin/platform-admins') return reply(roster.platformAdmins)
  if (method === 'GET' && path === '/api/admin/companies/options') {
    return reply({ items: roster.companies.map(({ id, name, slug, is_active, can_disable }) => ({ id, name, slug, is_active, can_disable })), next_cursor: null })
  }
  const tenant = /^\/api\/tenants\/([^/]+)$/.exec(path)
  if (tenant && method === 'GET') {
    const id = decodeURIComponent(tenant[1] ?? '')
    await roster.lookups.get(id)
    const found = roster.companies.find((item) => item.id === id)
    return found ? reply({ id, name: found.name, slug: found.slug, is_active: true, tier: found.tier }) : reply({ detail: 'Company not found' }, 404)
  }
  const user = /^\/api\/users\/([^/]+)(\/departments)?$/.exec(path)
  const admins = roster.platformAdmins.map((admin) => ({ ...admin, tenant_id: null, agents_count: 0, source: 'platform_admin' }))
  const row = [...roster.users, ...admins].find((item) => item.id === decodeURIComponent(user?.[1] ?? ''))
  if (user && method === 'PUT' && user[2]) {
    await roster.gates.get('replace')
    const { department_ids } = z.object({ department_ids: z.array(z.string()) }).parse(request.postDataJSON())
    roster.assignments.set(decodeURIComponent(user[1] ?? ''), department_ids)
    return reply({ user_id: decodeURIComponent(user[1] ?? ''), tenant_id: company.id, department_ids })
  }
  if (user && method === 'GET' && !user[2]) {
    if (!row) return reply({ detail: 'User not found' }, 404)
    return reply({
      ...row, quota_messages_used: 0,
      agents: [{ id: row.id.replace('44444444-4444-4444-8444', '66666666-6666-4666-8666'), name: `${row.display_name} agent`, status: 'running', is_expired: false, is_system: false, role_description: null, last_active_at: null }],
    })
  }
  if (method === 'GET' && path === '/api/capacity/overview') return reply({ ...uncappedOverview, tenant_id: company.id })
  if (method === 'GET' && path === '/api/capacity/orders') return reply({ items: [], has_more: false, next_cursor: null })
  return null
}
export function syntheticState(actor: Actor = 'platform_admin', theme: 'light' | 'dark' = 'light') {
  const platform = actor === 'platform_admin' || actor === 'genesis_platform_admin' || actor === 'forced'
  const requests: { method: string; path: string; body: unknown }[] = []
  const unexpected: string[] = []
  const companies: (typeof company)[] = []
  return {
    actor,
    theme,
    user: {
      id: '22222222-2222-4222-8222-222222222222', identity_id: '33333333-3333-4333-8333-333333333333',
      email: 'operator@example.test', display_name: 'Operator', avatar_url: null,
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
    roster: null as SyntheticRoster | null,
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
    state.requests.push({ method, path, body: request.postData() ? request.postDataJSON() : null })
    const rostered = state.roster ? await rosterReply(state.roster, method, url, request) : null
    if (rostered?.status === 204) return route.fulfill({ status: 204 })
    if (rostered) return route.fulfill({ status: rostered.status, contentType: 'application/json', body: JSON.stringify(rostered.body) })
    let body: unknown
    let status = 200
    if (method === 'GET' && path === '/api/auth/me' && state.actor !== 'anonymous') body = state.user
    else if (method === 'GET' && path === '/api/notifications/unread-count') body = { unread_count: 0 }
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
