import { apiRequest } from './http.ts'

export type GogcliStatus = {
  authenticated: boolean
  account_hint?: string | null
  detail: string
}

export async function setGogcliKeyring(agentId: string, password: string): Promise<void> {
  await apiRequest(`/api/agents/${agentId}/gogcli/keyring-secret`, { method: 'POST', body: { password } })
}

export async function startGogcliAuth(agentId: string, accountEmail: string): Promise<{ auth_url: string; detail: string }> {
  return apiRequest(`/api/agents/${agentId}/gogcli/auth/start`, { method: 'POST', body: { account_email: accountEmail } })
}

export async function getGogcliStatus(agentId: string, signal: AbortSignal): Promise<GogcliStatus> {
  return apiRequest(`/api/agents/${agentId}/gogcli/auth/status`, { signal })
}
