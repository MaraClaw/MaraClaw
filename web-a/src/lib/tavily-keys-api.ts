import { ApiError, apiRequest } from './http.ts'

export type TavilyKey = {
  id: string
  label: string
  fingerprint: string
  position: number
  status: string
  exhausted_until: string | null
  last_used_at: string | null
  created_at: string | null
}

export type CreateTavilyKeyInput = {
  label: string
  api_key: string
}

export type TavilyKeyConflict = 'label_taken' | 'already_stored'

/** The engine refuses a duplicate label (any case) or secret with `409 {code, message}`. */
export function tavilyKeyConflict(error: unknown): TavilyKeyConflict | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  const detail = error.detail
  if (typeof detail !== 'object' || detail === null || !('code' in detail)) return null
  switch (detail.code) {
    case 'tavily_key_label_taken': return 'label_taken'
    case 'tavily_key_already_stored': return 'already_stored'
    default: return null
  }
}

export async function listTavilyKeys(signal?: AbortSignal): Promise<TavilyKey[]> {
  return apiRequest<TavilyKey[]>('/api/admin/tavily-keys', { signal })
}

export async function createTavilyKey(input: CreateTavilyKeyInput): Promise<TavilyKey> {
  return apiRequest<TavilyKey>('/api/admin/tavily-keys', {
    method: 'POST',
    body: input,
  })
}

export async function deleteTavilyKey(keyId: string): Promise<TavilyKey> {
  return apiRequest<TavilyKey>(`/api/admin/tavily-keys/${keyId}`, { method: 'DELETE' })
}
