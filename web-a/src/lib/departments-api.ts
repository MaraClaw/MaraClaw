import { z } from 'zod'

import { apiRequest } from './http.ts'
import { DepartmentMergePreviewOutSchema, DepartmentsPageOutSchema } from './engine-contracts.generated.ts'

const departmentSchema = z.object({
  id: z.string().min(1),
  tenant_id: z.string(),
  name: z.string().min(1),
  description: z.string(),
  created_at: z.string(),
}).readonly()

const assignmentSchema = z.object({
  user_id: z.string(),
  tenant_id: z.string(),
  department_id: z.string(),
})

const departmentsSchema = z.object({
  departments: z.array(departmentSchema).readonly(),
}).readonly()

export const departmentsPageLimit = 20

const departmentsPageSchema = DepartmentsPageOutSchema.strip().extend({
  items: z.array(departmentSchema).max(departmentsPageLimit).readonly(),
}).readonly()

const departmentsPageOf = (tenantId: string) => departmentsPageSchema.refine(
  (page) => page.items.every((item) => item.tenant_id === tenantId),
  'A department page holds a department of another company',
)

const departmentAssignmentsSchema = z.array(assignmentSchema.readonly()).readonly()

const userDepartmentSchema = assignmentSchema.extend({
  department_id: z.string().nullable(),
}).readonly()

const userDepartmentsSchema = z.object({
  user_id: z.string(),
  tenant_id: z.string(),
  department_ids: z.array(z.string()).readonly(),
}).readonly()

const deletionPreviewSchema = z.object({
  membership_count: z.number().int().nonnegative(),
  agent_grant_count: z.number().int().nonnegative(),
}).readonly()

export type DepartmentsResponse = z.infer<typeof departmentsSchema>
export type DepartmentsPage = z.infer<typeof departmentsPageSchema>
export type DepartmentsPageRequest = { readonly tenantId: string; readonly search: string; readonly cursor: string | null }
export type DepartmentAssignments = z.infer<typeof departmentAssignmentsSchema>
export type Department = z.infer<typeof departmentSchema>
export type DepartmentInput = { readonly name: string; readonly description?: string }
export type UserDepartments = z.infer<typeof userDepartmentsSchema>
export type DepartmentMergePreview = z.infer<typeof DepartmentMergePreviewOutSchema>
export type DepartmentMergeSelection = {
  readonly tenantId: string
  readonly sourceId: string
  readonly destinationId: string
}
export type DepartmentMergeApply = DepartmentMergeSelection & {
  readonly confirmationToken: DepartmentMergePreview['confirmation_token']
}

export async function previewDepartmentMerge(selection: DepartmentMergeSelection, signal?: AbortSignal) {
  const query = new URLSearchParams({ tenant_id: selection.tenantId, destination_id: selection.destinationId })
  return apiRequest(`/api/departments/${encodeURIComponent(selection.sourceId)}/merge-preview?${query}`, {
    schema: DepartmentMergePreviewOutSchema, signal,
  })
}

export async function mergeDepartment(selection: DepartmentMergeApply) {
  const query = new URLSearchParams({ tenant_id: selection.tenantId })
  return apiRequest(`/api/departments/${encodeURIComponent(selection.sourceId)}/merge?${query}`, {
    schema: DepartmentMergePreviewOutSchema,
    method: 'POST',
    body: { destination_id: selection.destinationId, confirmation_token: selection.confirmationToken },
  })
}

export function groupDepartmentAssignments(assignments: DepartmentAssignments): ReadonlyMap<string, readonly string[]> {
  const grouped = new Map<string, readonly string[]>()
  for (const assignment of assignments) {
    grouped.set(assignment.user_id, [...grouped.get(assignment.user_id) ?? [], assignment.department_id])
  }
  return grouped
}

export async function listDepartments(tenantId: string, signal?: AbortSignal) {
  const query = new URLSearchParams({ tenant_id: tenantId })
  return apiRequest(`/api/departments?${query}`, { schema: departmentsSchema, signal })
}

export async function listDepartmentsPage(request: DepartmentsPageRequest, signal?: AbortSignal) {
  const query = new URLSearchParams({ limit: String(departmentsPageLimit) })
  if (request.search !== '') query.set('search', request.search)
  if (request.cursor !== null) query.set('cursor', request.cursor)
  query.set('tenant_id', request.tenantId)
  return apiRequest(`/api/departments/page?${query}`, { schema: departmentsPageOf(request.tenantId), signal })
}

export async function listDepartmentAssignments(tenantId: string, userIds: readonly string[], signal?: AbortSignal) {
  const query = new URLSearchParams({ tenant_id: tenantId })
  for (const userId of userIds) query.append('user_id', userId)
  return apiRequest(`/api/departments/assignments?${query}`, { schema: departmentAssignmentsSchema, signal })
}

export async function createDepartment(tenantId: string, input: DepartmentInput) {
  const query = new URLSearchParams({ tenant_id: tenantId })
  return apiRequest(`/api/departments?${query}`, {
    schema: departmentSchema,
    method: 'POST',
    body: input,
  })
}

export async function renameDepartment(tenantId: string, departmentId: string, input: DepartmentInput) {
  const query = new URLSearchParams({ tenant_id: tenantId })
  return apiRequest(`/api/departments/${encodeURIComponent(departmentId)}?${query}`, {
    schema: departmentSchema,
    method: 'PATCH',
    body: input,
  })
}

export async function deleteDepartment(tenantId: string, departmentId: string): Promise<void> {
  const query = new URLSearchParams({ tenant_id: tenantId })
  await apiRequest<void>(`/api/departments/${encodeURIComponent(departmentId)}?${query}`, { method: 'DELETE' })
}

export async function previewDepartmentDeletion(tenantId: string, departmentId: string, signal?: AbortSignal) {
  const query = new URLSearchParams({ tenant_id: tenantId })
  return apiRequest(`/api/departments/${encodeURIComponent(departmentId)}/deletion-preview?${query}`, {
    schema: deletionPreviewSchema, signal,
  })
}

export async function setUserDepartment(
  tenantId: string,
  userId: string,
  departmentId: string | null,
) {
  const query = new URLSearchParams({ tenant_id: tenantId })
  return apiRequest(`/api/users/${encodeURIComponent(userId)}/department?${query}`, {
    schema: userDepartmentSchema,
    method: 'PUT',
    body: { department_id: departmentId },
  })
}

export async function setUserDepartments(tenantId: string, userId: string, departmentIds: readonly string[]) {
  const query = new URLSearchParams({ tenant_id: tenantId })
  return apiRequest(`/api/users/${encodeURIComponent(userId)}/departments?${query}`, {
    schema: userDepartmentsSchema,
    method: 'PUT',
    body: { department_ids: departmentIds },
  })
}
