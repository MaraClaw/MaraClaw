import type { Request } from '@playwright/test'
import { z } from 'zod'
import { uncappedOverview } from '../tests/capacity-fixtures.ts'

export const company = {
  id: '11111111-1111-4111-8111-111111111111', name: 'Synthetic Company', slug: 'synthetic-company',
  is_active: true, sso_enabled: false, sso_domain: null, is_system: false,
  is_default_end_user_org: false, can_disable: true, created_at: null,
  user_count: 1, active_user_count: 1, inactive_user_count: 0, agent_count: 0,
  org_admin_email: 'admin@example.test', phone: '+84912345678', tier: 'pro',
} as const

export type RosterGate = 'replace' | 'create' | 'delete' | 'page'

const secondCompany = { ...company, id: '11111111-1111-4111-8111-222222222222', name: 'Second Company', slug: 'second-company' } as const

export const syntheticDepartment = (index: number, name: string, tenantId: string = company.id) => ({
  id: `55555555-5555-4555-8555-${String(index).padStart(12, '0')}`, tenant_id: tenantId, name, description: '', created_at: '2026-11-01T00:00:00Z',
})
const mergeToken = `v1:${'a'.repeat(64)}`

/**
 * A company roster of `pageCount` cursor pages: user `n` belongs to department `n % 3`. Platform admins and two
 * companies serve the platform-admin Users page; the department directory is served in cursor pages ordered by
 * lower-cased name (`directoryHolds` hold a company's reads, `searchHolds` a search's); `failingPages` (cursors),
 * `failingAssignments` (user ids) and `failingSearches` (department searches) answer 500 until removed, and `lookups`
 * hold a company's by-id lookup.
 */
export function syntheticRoster(pageCount = 20, pageSize = 50) {
  const pad = (value: number) => String(value).padStart(12, '0')
  const departments = ['Operations', 'Engineering', 'Finance'].map((name, index) => syntheticDepartment(index + 1, name))
  const users = Array.from({ length: pageCount * pageSize }, (_, index) => ({
    id: `44444444-4444-4444-8444-${pad(index + 1)}`, email: `member${index + 1}@example.test`,
    display_name: `Member ${String(index + 1).padStart(4, '0')}`, avatar_url: null as string | null, role: 'member', is_active: true, is_genesis: false,
    tenant_id: company.id, agents_count: 1, created_at: '2026-11-01T00:00:00Z', source: 'local',
  }))
  return {
    pageSize, departments, users,
    companies: [company, secondCompany],
    platformAdmins: [] as { id: string; email: string; display_name: string; avatar_url?: string | null; role: 'platform_admin'; is_active: boolean; is_genesis: boolean; created_at: string }[],
    secondDepartments: [] as ReturnType<typeof syntheticDepartment>[],
    directoryRequests: [] as { tenant: string | null; search: string | null; cursor: string | null; limit: string | null }[],
    directoryHolds: new Map<string, Promise<void>>(),
    searchHolds: new Map<string, Promise<void>>(),
    failingSearches: new Set<string>(),
    directoryServed: [] as (string | null)[],
    merges: [] as { sourceId: string; destinationId: string; confirmationToken: string }[],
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

export async function rosterReply(roster: SyntheticRoster, method: string, url: URL, request: Request) {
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
  if (method === 'GET' && path === '/api/departments/page') {
    const tenant = url.searchParams.get('tenant_id')
    const search = url.searchParams.get('search')
    const cursor = url.searchParams.get('cursor')
    const limit = url.searchParams.get('limit')
    roster.directoryRequests.push({ tenant, search, cursor, limit })
    await roster.directoryHolds.get(tenant ?? '')
    await roster.searchHolds.get(search ?? '')
    if (roster.failingSearches.has(search ?? '')) return reply({ detail: 'Departments unavailable' }, 500)
    roster.directoryServed.push(tenant)
    const position = (item: { name: string; id: string }) => `${item.name.toLowerCase()}|${item.id}`
    const needle = (search ?? '').trim().toLowerCase()
    const after = (tenant === secondCompany.id ? roster.secondDepartments : roster.departments)
      .filter((item) => item.name.toLowerCase().includes(needle)).toSorted((a, b) => position(a) < position(b) ? -1 : 1)
      .filter((item) => cursor === null || position(item) > cursor)
    const items = after.slice(0, Number(limit))
    return reply({ items, next_cursor: after.length > items.length ? position(items.at(-1) ?? { name: '', id: '' }) : null })
  }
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
  const merge = /^\/api\/departments\/([^/]+)\/(merge-preview|merge)$/.exec(path)
  if (merge) {
    const source = roster.departments.find((item) => item.id === decodeURIComponent(merge[1] ?? ''))
    const applying = merge[2] === 'merge'
    const body = applying ? z.object({ destination_id: z.string(), confirmation_token: z.string() }).parse(request.postDataJSON()) : null
    const destination = roster.departments.find((item) => item.id === (body?.destination_id ?? url.searchParams.get('destination_id')))
    if (!source || !destination) return reply({ detail: 'Department not found' }, 404)
    const holders = (id: string) => [...roster.assignments].filter(([, ids]) => ids.includes(id)).map(([userId]) => userId)
    const preview = {
      confirmation_token: mergeToken, source, destination,
      source_membership_count: holders(source.id).length, destination_membership_count: holders(destination.id).length,
      overlapping_membership_count: holders(source.id).filter((userId) => holders(destination.id).includes(userId)).length,
      source_agent_grant_count: 0, destination_agent_grant_count: 0, overlapping_agent_grant_count: 0,
    }
    if (!applying || !body) return reply(preview)
    roster.merges.push({ sourceId: source.id, destinationId: destination.id, confirmationToken: body.confirmation_token })
    for (const [userId, ids] of roster.assignments) {
      if (ids.includes(source.id)) roster.assignments.set(userId, [...new Set(ids.map((id) => id === source.id ? destination.id : id))])
    }
    roster.departments = roster.departments.filter((item) => item.id !== source.id)
    return reply(preview)
  }
  const department = /^\/api\/departments\/([^/]+)(\/deletion-preview)?$/.exec(path)
  if (department && method === 'PATCH' && !department[2]) {
    const input = z.object({ name: z.string(), description: z.string().optional() }).parse(request.postDataJSON())
    const id = decodeURIComponent(department[1] ?? '')
    const renamed = roster.departments.find((item) => item.id === id)
    if (!renamed) return reply({ detail: 'Department not found' }, 404)
    const updated = { ...renamed, name: input.name, description: input.description ?? renamed.description }
    roster.departments = roster.departments.map((item) => item.id === id ? updated : item)
    return reply(updated)
  }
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
