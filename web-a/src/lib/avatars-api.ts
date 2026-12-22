import { AvatarOutSchema, type AgentAvatar, type AvatarOut, type UserAvatar } from './engine-contracts.generated.ts'
import { apiFormRequest, apiRequest, transferTimeoutMs } from './http.ts'
import type { UserOut } from './types/auth.ts'
import { isPlatformAdminUser } from './types/auth-guards.ts'
import type { AdminUser } from './users-api.ts'

/** Whether the engine takes an avatar change from `viewer`: platform admins for anyone, organization admins within their company. */
export function canEditUserAvatar(viewer: UserOut | null | undefined, person: Pick<AdminUser, 'role' | 'tenant_id'>): boolean {
  if (isPlatformAdminUser(viewer)) return true
  return viewer?.role === 'org_admin' && viewer.tenant_id != null && person.tenant_id === viewer.tenant_id && person.role !== 'platform_admin'
}

function imageForm(image: Blob): FormData {
  const form = new FormData()
  form.append('file', image, 'avatar')
  return form
}

/** Where the engine serves one of its own drawings. */
export function builtinAvatarUrl(avatarId: AgentAvatar | UserAvatar): string {
  return `/api/avatars/builtin/${avatarId}`
}

export async function uploadMyAvatar(image: Blob): Promise<AvatarOut> {
  return AvatarOutSchema.parse(await apiFormRequest<unknown>('/api/avatars/me', imageForm(image), {
    method: 'PUT', timeoutMs: transferTimeoutMs(image.size),
  }))
}

export async function chooseMyAvatar(name: UserAvatar): Promise<AvatarOut> {
  return apiRequest('/api/avatars/me/builtin', { method: 'PUT', body: { name }, schema: AvatarOutSchema })
}

/** You go back to the drawing you started with. */
export async function removeMyAvatar(): Promise<AvatarOut> {
  return apiRequest('/api/avatars/me', { method: 'DELETE', schema: AvatarOutSchema })
}

export async function uploadUserAvatar(userId: string, image: Blob): Promise<AvatarOut> {
  return AvatarOutSchema.parse(await apiFormRequest<unknown>(`/api/avatars/users/${encodeURIComponent(userId)}`, imageForm(image), {
    method: 'PUT', timeoutMs: transferTimeoutMs(image.size),
  }))
}

export async function chooseUserAvatar(userId: string, name: UserAvatar): Promise<AvatarOut> {
  return apiRequest(`/api/avatars/users/${encodeURIComponent(userId)}/builtin`, { method: 'PUT', body: { name }, schema: AvatarOutSchema })
}

export async function removeUserAvatar(userId: string): Promise<AvatarOut> {
  return apiRequest(`/api/avatars/users/${encodeURIComponent(userId)}`, { method: 'DELETE', schema: AvatarOutSchema })
}
