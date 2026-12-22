import type { SessionOwner } from './auth-session.ts'
import { AvatarOutSchema, type AgentAvatar, type AvatarOut, type UserAvatar } from './engine-contracts.generated.ts'
import { apiFormRequest, apiRequest, transferTimeoutMs } from './http.ts'

function imageForm(image: Blob): FormData {
  const form = new FormData()
  form.append('file', image, 'avatar')
  return form
}

/** Where the engine serves one of its own drawings. */
export function builtinAvatarUrl(avatarId: AgentAvatar | UserAvatar): string {
  return `/api/avatars/builtin/${avatarId}`
}

export async function uploadMyAvatar(image: Blob, owner: SessionOwner): Promise<AvatarOut> {
  return AvatarOutSchema.parse(await apiFormRequest<unknown>('/api/avatars/me', imageForm(image), {
    method: 'PUT', owner, timeoutMs: transferTimeoutMs(image.size),
  }))
}

/** Shows one of the engine's drawings in place of the member's image. */
export async function chooseMyAvatar(name: UserAvatar, owner: SessionOwner): Promise<AvatarOut> {
  return apiRequest('/api/avatars/me/builtin', { method: 'PUT', body: { name }, owner, schema: AvatarOutSchema })
}

/** The member goes back to the drawing they started with. */
export async function removeMyAvatar(owner: SessionOwner): Promise<AvatarOut> {
  return apiRequest('/api/avatars/me', { method: 'DELETE', owner, schema: AvatarOutSchema })
}

export async function uploadAgentAvatar(agentId: string, image: Blob): Promise<AvatarOut> {
  return AvatarOutSchema.parse(await apiFormRequest<unknown>(`/api/avatars/agents/${encodeURIComponent(agentId)}`, imageForm(image), {
    method: 'PUT', timeoutMs: transferTimeoutMs(image.size),
  }))
}

/** Shows one of the engine's drawings in place of the agent's image. */
export async function chooseAgentAvatar(agentId: string, name: AgentAvatar): Promise<AvatarOut> {
  return apiRequest(`/api/avatars/agents/${encodeURIComponent(agentId)}/builtin`, { method: 'PUT', body: { name }, schema: AvatarOutSchema })
}

/** The agent goes back to the drawing it started with. */
export async function removeAgentAvatar(agentId: string): Promise<AvatarOut> {
  return apiRequest(`/api/avatars/agents/${encodeURIComponent(agentId)}`, { method: 'DELETE', schema: AvatarOutSchema })
}
