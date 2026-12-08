import { apiRequest } from './http.ts'

export type PublishedPage = {
  id: string
  short_id: string
  source_path: string
  title?: string | null
  view_count: number
  created_at?: string | null
  url: string
}

export async function listPublishedPages(agentId: string, signal?: AbortSignal): Promise<PublishedPage[]> {
  return apiRequest(`/api/pages/list?agent_id=${agentId}`, { ...(signal === undefined ? {} : { signal }) })
}

export async function publishWorkspacePage(agentId: string, path: string): Promise<PublishedPage> {
  return apiRequest('/api/pages/', { method: 'POST', body: { agent_id: agentId, path } })
}

export async function unpublishPage(pageId: string): Promise<void> {
  await apiRequest(`/api/pages/${pageId}`, { method: 'DELETE' })
}
