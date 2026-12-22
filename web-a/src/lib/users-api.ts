import { z } from 'zod'

import { AgentDailyMessagesOutSchema } from './engine-contracts.generated.ts'
import { apiRequest } from './http.ts'

export const agentDailyMessagesSchema = AgentDailyMessagesOutSchema.strip().readonly()
export type AgentDailyMessages = z.infer<typeof agentDailyMessagesSchema>

export type UserAgent = {
  id: string
  name: string
  avatar_url?: string | null
  status: string
  is_expired: boolean
  is_system: boolean
  role_description: string | null
  last_active_at: string | null
  daily_messages?: AgentDailyMessages | null
}

export type UserDetail = AdminUser & {
  quota_message_limit?: number
  quota_message_period?: string
  quota_messages_used?: number
  quota_max_agents?: number
  effective_max_agents?: number | null
  quota_agent_ttl_hours?: number
  agents: UserAgent[]
}

export type AdminUser = {
  id: string
  email: string | null
  display_name: string | null
  avatar_url?: string | null
  role: string
  is_active: boolean
  is_genesis?: boolean
  tenant_id: string | null
  agents_count: number
  created_at: string | null
  source: string
}

export type PlatformAdmin = {
  id: string
  email: string | null
  display_name: string | null
  avatar_url?: string | null
  role: string
  is_active: boolean
  is_genesis: boolean
  created_at: string | null
}

export function isEndUserRole(role: string): boolean {
  return role === 'member' || role === 'agent_admin'
}

export function roleLabel(role: string): string {
  if (role === 'org_admin') return 'Org admin'
  if (role === 'platform_admin') return 'Platform admin'
  if (role === 'agent_admin') return 'Agent admin'
  return 'Member'
}

export function agentStatusLabel(status: string, expired: boolean): string {
  if (expired) return 'Expired'
  if (status === 'running') return 'Running'
  if (status === 'stopped' || status === 'idle') return 'Stopped'
  if (status === 'error') return 'Error'
  if (status === 'creating') return 'Creating'
  return status
}

export function asAdminUser(admin: PlatformAdmin): AdminUser {
  return {
    id: admin.id,
    email: admin.email,
    display_name: admin.display_name,
    avatar_url: admin.avatar_url,
    role: admin.role || 'platform_admin',
    is_active: admin.is_active,
    is_genesis: admin.is_genesis,
    tenant_id: null,
    agents_count: 0,
    created_at: admin.created_at,
    source: 'platform_admin',
  }
}

export async function listUsers(tenantId?: string, signal?: AbortSignal): Promise<AdminUser[]> {
  const suffix = tenantId ? `?tenant_id=${encodeURIComponent(tenantId)}` : ''
  return apiRequest<AdminUser[]>(`/api/users/${suffix}`, { signal })
}

const usersPageSchema = z.object({
  items: z.array(z.object({
    id: z.string(), email: z.string().nullable(),
    display_name: z.string().nullable(), avatar_url: z.string().nullish(), role: z.string(), is_active: z.boolean(),
    is_genesis: z.boolean().optional(), tenant_id: z.string().nullable(),
    agents_count: z.number(), created_at: z.string().nullable(), source: z.string(),
  })),
  next_cursor: z.string().nullable(),
})

export type UsersPage = z.infer<typeof usersPageSchema>
export type UsersPageRequest = {
  readonly tenantId: string
  readonly search: string
  readonly cursor: string | null
  readonly eligibleFor?: 'agent_transfer'
  readonly excludeUserId?: string
}

export async function listUsersPage(input: UsersPageRequest, signal?: AbortSignal): Promise<UsersPage> {
  const params = new URLSearchParams({ tenant_id: input.tenantId, search: input.search, limit: '50' })
  if (input.cursor !== null) params.set('cursor', input.cursor)
  if (input.eligibleFor !== undefined) params.set('eligible_for', input.eligibleFor)
  if (input.excludeUserId !== undefined) params.set('exclude_user_id', input.excludeUserId)
  return apiRequest(`/api/users/page?${params}`, { schema: usersPageSchema, signal })
}

const companyRosterExportSchema = z.object({ ticket: z.string().min(1).max(128), expires_in: z.number().int().positive() }).strict()

export type CompanyRosterRequest = Pick<UsersPageRequest, 'tenantId' | 'search'>

export async function exportCompanyUsers(input: CompanyRosterRequest, signal?: AbortSignal) {
  const params = new URLSearchParams({ tenant_id: input.tenantId, search: input.search })
  return apiRequest(`/api/users/export?${params}`, { method: 'POST', schema: companyRosterExportSchema, signal })
}

export async function getUserDetail(userId: string, signal?: AbortSignal): Promise<UserDetail> {
  return apiRequest<UserDetail>(`/api/users/${userId}`, { signal })
}

export async function resetAgentDailyMessages(userId: string, agentId: string): Promise<AgentDailyMessages> {
  return apiRequest(`/api/users/${encodeURIComponent(userId)}/agents/${encodeURIComponent(agentId)}/daily-messages/reset`, {
    method: 'POST',
    schema: agentDailyMessagesSchema,
  })
}

export async function listPlatformAdmins(signal?: AbortSignal): Promise<PlatformAdmin[]> {
  return apiRequest<PlatformAdmin[]>('/api/admin/platform-admins', { signal })
}

export async function setUserActive(userId: string, isActive: boolean): Promise<AdminUser> {
  return apiRequest<AdminUser>(`/api/users/${userId}/active`, {
    method: 'PATCH',
    body: { is_active: isActive },
  })
}

export async function setPlatformAdminActive(userId: string, isActive: boolean): Promise<PlatformAdmin> {
  return apiRequest<PlatformAdmin>(`/api/admin/platform-admins/${userId}/active`, {
    method: 'PATCH',
    body: { is_active: isActive },
  })
}

export async function setOrgAdminActive(userId: string, isActive: boolean): Promise<AdminUser> {
  const updated = await apiRequest<{
    id: string
    email: string | null
    display_name: string | null
    avatar_url?: string | null
    role: string
    is_active: boolean
    is_genesis?: boolean
    tenant_id: string | null
    created_at: string | null
  }>(`/api/users/org-admins/${userId}/active`, {
    method: 'PATCH',
    body: { is_active: isActive },
  })
  return {
    id: updated.id,
    email: updated.email,
    display_name: updated.display_name,
    avatar_url: updated.avatar_url,
    role: updated.role,
    is_active: updated.is_active,
    is_genesis: updated.is_genesis,
    tenant_id: updated.tenant_id,
    agents_count: 0,
    created_at: updated.created_at,
    source: 'org_admin',
  }
}
