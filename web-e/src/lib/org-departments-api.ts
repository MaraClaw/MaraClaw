import { z } from 'zod'

import { DepartmentOptionsPageOutSchema } from './engine-contracts.generated.ts'
import { apiRequest } from './http.ts'

const OPTIONS_PAGE_SIZE = 20
const departmentSchema = z.object({ id: z.string(), name: z.string() })
const optionsSchema = z.object({ departments: z.array(departmentSchema.readonly()).readonly() })
const departmentOptionSchema = z.object({ id: z.string().min(1), name: z.string().min(1) })
const optionsPageSchema = DepartmentOptionsPageOutSchema.strip().extend({
  items: z.array(departmentOptionSchema.readonly()).max(OPTIONS_PAGE_SIZE).readonly(),
}).readonly()
const departmentMemberSchema = z.object({
  membership_id: z.uuid(),
  display_name: z.string().nullable(),
}).readonly()
const membersPageSchema = z.object({
  items: z.array(departmentMemberSchema).readonly(),
  next_cursor: z.string().min(1).nullable(),
}).readonly()
const ROSTER_PAGE_SIZE = 50
const renamedDepartmentSchema = departmentSchema.extend({
  tenant_id: z.string(),
  created_at: z.string(),
}).readonly()

export const orgDepartmentNameSchema = z.string().trim()
  .min(1, 'Enter a department name.')
  .max(100, 'Use 100 characters or fewer.')
  .brand<'OrgDepartmentName'>()

export type OrgDepartment = Readonly<z.infer<typeof departmentSchema>>
export type OrgDepartmentOptionsPage = z.infer<typeof optionsPageSchema>
type OrgDepartmentName = z.infer<typeof orgDepartmentNameSchema>

export async function listOrgDepartments(signal: AbortSignal): Promise<readonly OrgDepartment[]> {
  const response = await apiRequest('/api/departments/options', { schema: optionsSchema, signal })
  return response.departments
}

/** One page of the own-tenant department names, optionally narrowed by `search`; the cursor is the engine's opaque position. */
export async function listOrgDepartmentOptionsPage(search: string, cursor: string | null, signal: AbortSignal) {
  const params = new URLSearchParams({ limit: String(OPTIONS_PAGE_SIZE) })
  const term = search.trim()
  if (term !== '') params.set('search', term)
  if (cursor !== null) params.set('cursor', cursor)
  return apiRequest(`/api/departments/options/page?${params}`, { schema: optionsPageSchema, signal })
}

export async function listOrgDepartmentMembersPage(departmentId: string, cursor: string | null, signal: AbortSignal) {
  const params = new URLSearchParams({ limit: String(ROSTER_PAGE_SIZE) })
  if (cursor !== null) params.set('cursor', cursor)
  return apiRequest(`/api/departments/${encodeURIComponent(departmentId)}/members/page?${params}`, { schema: membersPageSchema, signal })
}

export async function renameOrgDepartment(departmentId: string, name: OrgDepartmentName) {
  return apiRequest(`/api/departments/${encodeURIComponent(departmentId)}`, {
    schema: renamedDepartmentSchema, method: 'PATCH', body: { name },
  })
}
