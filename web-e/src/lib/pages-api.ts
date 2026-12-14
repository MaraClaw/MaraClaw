import { authSession, type SessionOwner } from './auth-session.ts'
import { PublishedPageCursorPageSchema } from './engine-contracts.generated.ts'
import { apiRequest } from './http.ts'

export const PUBLISHED_PAGE_SIZE = 20

export type PublishedPage = {
  id: string
  short_id: string
  source_path: string
  title?: string | null
  view_count: number
  created_at?: string | null
  url: string
}

/** The whole published inventory in one response; the Pages tab reads `listPublishedPagesPage` instead. */
export async function listPublishedPages(agentId: string, signal?: AbortSignal): Promise<PublishedPage[]> {
  return apiRequest(`/api/pages/list?agent_id=${agentId}`, { ...(signal === undefined ? {} : { signal }) })
}

/** One newest-first page of the published shelf; `next_cursor` is opaque and only continues this agent's shelf. */
export function listPublishedPagesPage(
  agentId: string,
  request: {
    readonly cursor?: string | null | undefined
    readonly limit?: number
    readonly owner?: SessionOwner
    readonly signal?: AbortSignal
  } = {},
) {
  const params = new URLSearchParams({ agent_id: agentId, limit: String(request.limit ?? PUBLISHED_PAGE_SIZE) })
  if (request.cursor != null) params.set('cursor', request.cursor)
  return apiRequest(`/api/pages/page?${params}`, {
    schema: PublishedPageCursorPageSchema,
    owner: request.owner ?? authSession.capture(),
    ...(request.signal === undefined ? {} : { signal: request.signal }),
  })
}

export async function publishWorkspacePage(agentId: string, path: string): Promise<PublishedPage> {
  return apiRequest('/api/pages/', { method: 'POST', body: { agent_id: agentId, path } })
}

export async function unpublishPage(pageId: string): Promise<void> {
  await apiRequest(`/api/pages/${pageId}`, { method: 'DELETE' })
}
