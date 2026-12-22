import { expect, type Page } from '@playwright/test'

import type { AgentUpdate, OpenClawNotice } from '../src/lib/openclaw-updates-api'
import { originalAgent, originalToken } from './session-fencing-fixture'

export type NoticeRow = { readonly agent_id: string, readonly name: string, readonly avatar_url?: string, readonly status: string, readonly update: AgentUpdate }

export function noticeRow(
  index: number, update: AgentUpdate, agentId = `00000000-0000-4000-8000-${String(index).padStart(12, '0')}`,
): NoticeRow {
  return { agent_id: agentId, name: `Agent ${index}`, status: 'running', update }
}

/**
 * Serves the notice page endpoint `size` agents at a time with cursors `p<offset>`. `held` delays an answer until its
 * promise settles and `failing` answers a cursor with 503; the first page's cursor is the empty string.
 */
export async function routeNoticePages(page: Page, notice: OpenClawNotice, rows: () => readonly NoticeRow[], size: number) {
  const control = { held: new Map<string, Promise<void>>(), failing: new Set<string>() }
  await page.route((url) => url.pathname === `/api/openclaw-updates/${notice.id}/page`, async (route) => {
    const params = new URL(route.request().url()).searchParams
    expect(route.request().headers().authorization).toBe(`Bearer ${originalToken}`)
    expect(params.get('limit')).toBe('50')
    const cursor = params.get('cursor') ?? ''
    await control.held.get(cursor)
    if (control.failing.has(cursor)) return route.fulfill({ status: 503, json: { detail: 'Unavailable' } })
    const all = rows()
    const start = cursor === '' ? 0 : Number(cursor.slice(1))
    return route.fulfill({ json: { notice, agents: all.slice(start, start + size), next_cursor: start + size < all.length ? `p${start + size}` : null } })
  })
  return control
}

/** The notice page requests in the order the browser sent them; `beacon` marks a point no earlier request can pass. */
export function recordCalls(page: Page) {
  const calls: string[] = []
  page.on('request', (request) => {
    const url = new URL(request.url())
    if (url.pathname.startsWith('/api/openclaw-updates/')) calls.push(`page:${url.searchParams.get('cursor') ?? 'first'}`)
    if (url.pathname === `/api/agents/${originalAgent.id}/metrics`) calls.push('beacon')
  })
  const beacon = () => page.evaluate(
    async ([agent, token]) => (await fetch(`/api/agents/${agent}/metrics`, { headers: { Authorization: `Bearer ${token}` } })).status,
    [originalAgent.id, originalToken],
  )
  return { calls, beacon }
}