import { expect, type Page, type WebSocketRoute } from '@playwright/test'
import { createHash } from 'node:crypto'
import { z } from 'zod'
import type { ChatMessage } from '../src/lib/chat/message'
import { DoneEventSchema } from '../src/lib/engine-contracts.generated'
import type { UserOut } from '../src/lib/types/auth'
import { originalAgent, originalToken, originalUser, prepareWorkspace, replacementAgent, replacementToken } from './session-fencing-fixture'

export const firstSession = '387b65d4-6a8d-42f4-9677-12d4caaf6d31'
export const secondSession = 'c47bd538-b299-41eb-b6eb-cf0c28f6bc46'
export const readOnlySession = '647085d3-c393-487c-9c9f-021a493ed319'
export const peerMember = { id: 'b1c5e7a2-6f0d-4c3e-9a41-2d8f6e5b7c90', username: 'Peer member' } as const
export const firstMessage = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
export const secondMessage = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
export const chatPath = (session = firstSession, agent = originalAgent) => `/app/agents/${agent.id}/chat/${session}`
export const message = (entry_id: string, content: string, role = 'assistant'): ChatMessage & { readonly message_id: string; readonly entry_id: string } => {
  const hash = createHash('sha256').update(entry_id).digest('hex')
  const message_id = z.uuid().safeParse(entry_id).success ? entry_id
    : `${hash.slice(0, 8)}-${hash.slice(8, 12)}-4${hash.slice(13, 16)}-8${hash.slice(17, 20)}-${hash.slice(20, 32)}`
  return { message_id, entry_id, role, content, created_at: '2030-01-01T00:00:00Z' }
}

export async function navigateChat(page: Page, path: string) {
  // Exercise BrowserRouter in the same document now that chat has no session picker.
  const marker = await page.evaluate((path) => {
    const marker = crypto.randomUUID()
    document.documentElement.dataset.chatNavigation = marker
    const state = { ...window.history.state, key: marker, idx: (window.history.state?.idx ?? 0) + 1 }
    window.history.pushState(state, '', path)
    window.dispatchEvent(new PopStateEvent('popstate', { state }))
    return marker
  }, path)
  await expect(page).toHaveURL(path)
  expect(await page.evaluate(() => document.documentElement.dataset.chatNavigation)).toBe(marker)
}

export type SessionRow = {
  readonly id: string; readonly agent_id: string; readonly user_id: string; readonly title: string
  readonly source_channel: string; readonly is_primary: boolean; readonly writable: boolean; readonly created_at: string
  readonly username?: string; readonly is_group?: boolean; readonly user_avatar_url?: string | null
  readonly peer_agent_id?: string; readonly peer_agent_name?: string; readonly peer_agent_avatar_url?: string | null
  readonly last_message_at?: string; readonly message_count: number; readonly unread_count: number
}
export const sessionRow = (index: number, agent_id = originalAgent.id): SessionRow => ({
  id: `00000000-0000-4000-8000-${String(index).padStart(12, '0')}`, agent_id, user_id: originalUser.id,
  title: `Older thread ${index}`, source_channel: 'web', is_primary: false, writable: false, created_at: '2029-06-01T00:00:00Z',
  last_message_at: new Date(Date.UTC(2029, 5, 1) - index * 60_000).toISOString(), message_count: 1, unread_count: 0,
})

export async function prepareChat(page: Page, initial: readonly ChatMessage[] = [], { role = originalUser.role }: { readonly role?: UserOut['role'] } = {}) {
  await prepareWorkspace(page)
  if (role !== originalUser.role) await page.route('**/api/member/auth/me', (route) => route.fulfill({ json: { ...originalUser, role } }))
  let history = initial
  let revision = 1
  const historySnapshots = new Map([[String(revision), initial]])
  let sessionRows: readonly SessionRow[] | undefined
  const sessionRequests: { readonly scope: string | null; readonly limit: string | null; readonly cursor: string | null }[] = []
  const lookups: string[] = []
  let onboarded = originalAgent.onboarded_for_me
  let requests = 0
  let ensures = 0
  let deferred: { readonly release: ReturnType<typeof Promise.withResolvers<void>>; readonly finished: ReturnType<typeof Promise.withResolvers<void>> } | undefined
  let delayedTicket: { readonly requested: ReturnType<typeof Promise.withResolvers<void>>; readonly response: ReturnType<typeof Promise.withResolvers<number>>; readonly finished: ReturnType<typeof Promise.withResolvers<void>> } | undefined
  const tickets: { readonly ticket: string; readonly session_id: string; readonly agent_id: string }[] = []
  const used = new Set<string>()
  const sockets: { readonly route: WebSocketRoute; readonly session: string | null; readonly ticket: string | null; readonly sent: string[] }[] = []
  await page.route('**/api/auth/chat-ticket', async (route) => {
    expect(route.request().method()).toBe('POST')
    const body = z.object({ agent_id: z.string(), session_id: z.string().optional() }).parse(route.request().postDataJSON())
    expect([`Bearer ${originalToken}`, `Bearer ${replacementToken}`]).toContain(route.request().headers().authorization)
    const issued = { ticket: `opaque-chat-${tickets.length + 1}`, session_id: body.session_id ?? firstSession, agent_id: body.agent_id }
    tickets.push(issued)
    const gate = delayedTicket
    delayedTicket = undefined
    gate?.requested.resolve()
    const status = gate ? await gate.response.promise : 200
    await route.fulfill({ status, json: status === 200 ? { ticket: issued.ticket, session_id: issued.session_id } : { detail: 'Retired ticket denied' } })
    gate?.finished.resolve()
  })
  await page.route('**/api/agents/**', async (route) => {
    const path = new URL(route.request().url()).pathname
    const agent = path.includes(replacementAgent.id) ? replacementAgent : originalAgent
    if (path === `/api/agents/${agent.id}`) return route.fulfill({ json: { ...agent, onboarded_for_me: onboarded } })
    if (path.endsWith('/metrics')) return route.fulfill({ json: { status: agent.status, tasks: { total: 0, done: 0, pending: 0 } } })
    const own: SessionRow = {
      id: firstSession, agent_id: agent.id, user_id: originalUser.id, title: 'Identity thread 1', source_channel: 'web',
      is_primary: true, writable: true, created_at: '2029-01-01T00:00:00Z', message_count: history.length, unread_count: 0,
    }
    if (path.endsWith('/sessions') && route.request().method() === 'POST') {
      ensures++
      return route.fulfill({ json: own })
    }
    const defaults: readonly SessionRow[] = [{
      id: readOnlySession, agent_id: agent.id, user_id: peerMember.id, username: peerMember.username, title: 'Peer member conversation',
      source_channel: 'web', is_primary: true, writable: false, created_at: '2031-01-01T00:00:00Z', message_count: 1, unread_count: 0,
    }, {
      id: secondSession, agent_id: agent.id, user_id: originalUser.id, title: 'Identity thread 2',
      source_channel: 'agent', is_primary: false, writable: true, created_at: '2030-01-01T00:00:00Z', message_count: 1, unread_count: 0,
    }]
    const rows = sessionRows ?? defaults
    if (path.endsWith('/sessions/page')) {
      // Keyset paging in the engine's shape: the caller's own conversation leads the first page only; cursors are opaque.
      // Only a company admin may list every member's conversations; a member sees their own, peer-agent and group rows.
      expect(route.request().method()).toBe('GET')
      const params = new URL(route.request().url()).searchParams
      const scope = params.get('scope')
      sessionRequests.push({ scope, limit: params.get('limit'), cursor: params.get('cursor') })
      if (scope === 'all' && role !== 'org_admin') return route.fulfill({ status: 403, json: { detail: 'Only company admins can list every conversation' } })
      const visible = scope === 'all' ? rows : rows.filter((row) => row.user_id === originalUser.id || row.source_channel === 'agent' || row.is_group === true)
      const limit = Number(params.get('limit'))
      const start = params.get('cursor') === null ? 0 : Number(params.get('cursor')?.replace('after-', ''))
      const end = Math.min(visible.length, start + limit)
      return route.fulfill({ json: {
        items: [...(start === 0 ? [own] : []), ...visible.slice(start, end)],
        next_cursor: end < visible.length ? `after-${end}` : null, has_more: end < visible.length,
      } })
    }
    const lookup = /\/sessions\/([^/]+)$/.exec(path)
    if (lookup?.[1] && route.request().method() === 'GET') {
      lookups.push(lookup[1])
      const found = [own, ...rows].find((row) => row.id === lookup[1])
      return found ? route.fulfill({ json: found }) : route.fulfill({ status: 404, json: { detail: 'Session not found' } })
    }
    if (path.endsWith('/messages/page')) {
      const params = new URL(route.request().url()).searchParams
      expect(route.request().method()).toBe('GET')
      expect(params.get('limit')).toBe('50')
      requests++
      const snapshot = path.includes(firstSession) ? history : path.includes(readOnlySession)
        ? [message('read-only-reply', 'Peer member history')] : [message('other-session', 'Current second session')]
      const cursor = params.get('cursor')
      const end = cursor === null ? snapshot.length : snapshot.findIndex((row) => row.entry_id === cursor)
      expect(end).toBeGreaterThanOrEqual(0)
      const start = Math.max(0, end - 50)
      const currentRevision = String(revision)
      const latestPage = { items: snapshot.slice(start, end), next_cursor: start > 0 ? snapshot[start]?.entry_id : null,
        has_more: start > 0, revision: currentRevision }
      const heldRevision = params.get('revision')
      let response: unknown = latestPage
      if (heldRevision !== null) {
        const previous = historySnapshots.get(heldRevision)
        const boundary = snapshot.findIndex((row) => row.message_id === params.get('after_message_id'))
        const changed = snapshot.filter((row) => JSON.stringify(row) !== JSON.stringify(previous?.find((held) => held.message_id === row.message_id)))
        const delta = snapshot.filter((row, index) => index >= boundary || changed.includes(row))
        response = heldRevision === currentRevision ? { kind: 'unchanged', revision: currentRevision }
          : previous && boundary >= 0 && delta.length <= 50 ? { kind: 'delta', revision: currentRevision, items: delta }
          : { kind: 'reset', page: latestPage }
      }
      const gate = deferred
      deferred = undefined
      if (gate) await gate.release.promise
      try {
        return await route.fulfill({ json: response })
      } finally {
        gate?.finished.resolve()
      }
    }
    if (path.endsWith('/files/installed-skills') && route.request().method() === 'GET') return route.fulfill({ json: { items: [] } })
    return route.fallback()
  })
  await page.routeWebSocket('**/ws/chat/**', (route) => {
    const url = new URL(route.url())
    const issued = tickets.find((item) => item.ticket === url.searchParams.get('ticket'))
    expect(issued).toBeDefined()
    expect([...url.searchParams.keys()].sort()).toEqual(['heartbeat', 'lang', 'session_id', 'ticket'])
    expect(url.searchParams.get('heartbeat')).toBe('1')
    expect(url.searchParams.get('session_id')).toBe(issued?.session_id)
    expect(url.pathname).toBe(`/ws/chat/${issued?.agent_id}`)
    expect(used.has(issued?.ticket ?? '')).toBe(false)
    used.add(issued?.ticket ?? '')
    const sent: string[] = []
    sockets.push({ route, session: url.searchParams.get('session_id'), ticket: url.searchParams.get('ticket'), sent })
    route.onMessage((data) => sent.push(String(data)))
    route.send(JSON.stringify({ type: 'connected', session_id: url.searchParams.get('session_id') }))
  })
  return {
    sockets, tickets, sessionRequests, lookups, requests: () => requests, ensures: () => ensures,
    setSessions: (rows: readonly SessionRow[]) => { sessionRows = rows },
    holdNextTicket: () => {
      const gate = { requested: Promise.withResolvers<void>(), response: Promise.withResolvers<number>(), finished: Promise.withResolvers<void>() }
      delayedTicket = gate
      return { requested: gate.requested.promise, release: async (status = 200) => { gate.response.resolve(status); await gate.finished.promise } }
    },
    setHistory: (rows: readonly ChatMessage[]) => { history = rows; historySnapshots.set(String(++revision), rows) },
    setOnboarded: (value: boolean) => { onboarded = value },
    holdNextHistory: () => {
      const gate = { release: Promise.withResolvers<void>(), finished: Promise.withResolvers<void>() }
      deferred = gate
      return async () => { gate.release.resolve(); await gate.finished.promise }
    },
    socket: async (index = 0) => {
      await expect.poll(() => sockets.length).toBeGreaterThan(index)
      const socket = sockets[index]
      if (!socket) throw new Error('Expected routed chat socket')
      return socket
    },
  }
}

export function complete(socket: WebSocketRoute, row: ChatMessage) {
  socket.send(JSON.stringify(DoneEventSchema.parse({ type: 'done', message_id: row.message_id,
    content: row.content, role: row.role, ...(row.attachments ? { attachments: row.attachments } : {}) })))
}

export function submitted(socket: { readonly sent: readonly string[] }, index = 0) {
  return z.object({ client_submission_id: z.uuid(), content: z.string(), display_content: z.string().optional(),
    file_name: z.string().optional(), attachments: z.array(z.object({ path: z.string(), name: z.string() })).optional(),
    model_id: z.string().optional() }).parse(JSON.parse(socket.sent[index] ?? 'null'))
}

export function accept(socket: { readonly route: WebSocketRoute; readonly session: string | null }, client_submission_id: string, message_id = firstMessage) {
  socket.route.send(JSON.stringify({ type: 'turn_accepted', client_submission_id, message_id, session_id: socket.session }))
}
