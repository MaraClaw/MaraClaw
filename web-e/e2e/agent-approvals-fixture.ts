import { expect, type Page, type Route } from '@playwright/test'

import { originalAgent, originalToken, originalUser, prepareWorkspace } from './session-fencing-fixture'

export type ApprovalOutcome = 'not_dispatched' | 'unknown' | 'succeeded' | 'failed' | null
export type ApprovalStatus = 'pending' | 'approved' | 'rejected'
export type ApprovalRow = {
  id: string
  agent_id: string
  action_type: string
  status: ApprovalStatus
  created_at: string
  resolved_at: string | null
  resolved_by: string | null
  execution_outcome: ApprovalOutcome
  details: { readonly arguments: string }
}
type Agent = typeof originalAgent
type PageRequest = { readonly number: number; readonly filter: string | null; readonly cursor: string | null }
type Hold = {
  readonly kind: 'page' | 'resolve'
  readonly match: (request: PageRequest) => boolean
  readonly requested: PromiseWithResolvers<void>
  readonly release: PromiseWithResolvers<void>
  used: boolean
}
type ResolveScript =
  | { readonly kind: 'refuse'; readonly status: number; readonly detail: string }
  | { readonly kind: 'lost'; readonly applied: boolean }

export const privateArguments = 'private tool arguments'
export const permissionsPath = (agent: Agent = originalAgent) => `/app/agents/${agent.id}/permissions`

export function approvalRow(index: number, overrides: Partial<ApprovalRow> = {}, agent: Agent = originalAgent): ApprovalRow {
  const number = String(index).padStart(3, '0')
  return {
    id: `approval-${agent.id.slice(0, 4)}-${number}`, agent_id: agent.id, action_type: `send_email_${agent.id.slice(0, 4)}_${number}`, status: 'pending',
    created_at: new Date(Date.UTC(2026, 11, 1, 12) - index * 60_000).toISOString(), resolved_at: null, resolved_by: null,
    execution_outcome: null, details: { arguments: privateArguments }, ...overrides,
  }
}
export const rowsOf = (count: number, agent: Agent = originalAgent) => Array.from({ length: count }, (_, index) => approvalRow(index, {}, agent))
export const cursorAfter = (row: ApprovalRow) => `opaque+/=? ${row.created_at}|${row.id}`
export const label = (row: ApprovalRow) => row.action_type

function newest(a: ApprovalRow, b: ApprovalRow) {
  return a.created_at === b.created_at ? (a.id < b.id ? 1 : -1) : (a.created_at < b.created_at ? 1 : -1)
}

/** A permissions page for a creator: the agent, its access, its handover candidates and nothing else. */
async function routeAgentPermissions(page: Page, agent: Agent) {
  await page.route(`**/api/agents/${agent.id}`, (route) => route.fulfill({ json: { ...agent, creator_id: originalUser.id, access_level: 'manage' } }))
  await page.route(`**/api/agents/${agent.id}/metrics`, (route) => route.fulfill({ json: {} }))
  await page.route(`**/api/agents/${agent.id}/permissions`, (route) => {
    expect(route.request().method()).toBe('GET')
    return route.fulfill({ json: {
      can_manage: true, is_owner: true, access_level: 'manage', effective_access_level: 'manage', scope_type: 'company',
      scope_ids: [], user_access: [], department_ids: [], department_access: [],
    } })
  })
  await page.route(`**/api/agents/${agent.id}/permissions/departments`, (route) => route.fulfill({ json: { departments: [] } }))
  await page.route(`**/api/agents/${agent.id}/permissions/candidates?*`, (route) => route.fulfill({ json: { items: [], next_cursor: null } }))
}

/**
 * The engine's approval routes for one agent, answering from `rows`.
 * Pages are keyset pages over `(created_at, id)`: the answer is read when the request arrives and may be held, so a
 * response can land after later writes, as a slow network would deliver it.
 */
export async function routeApprovals(page: Page, agent: Agent, rows: ApprovalRow[]) {
  const calls: string[] = []
  const requests: Record<string, string>[] = []
  const legacy: string[] = []
  const violations: string[] = []
  const holds: Hold[] = []
  const failures: number[] = []
  const resolves: ResolveScript[] = []
  const state = { approveOutcome: 'succeeded' as ApprovalOutcome, number: 0 }

  async function gate(kind: Hold['kind'], request: PageRequest) {
    const hold = holds.find((candidate) => candidate.kind === kind && !candidate.used && candidate.match(request))
    if (!hold) return
    hold.used = true
    hold.requested.resolve()
    await hold.release.promise
  }

  async function answerPage(route: Route) {
    const request = route.request()
    const url = new URL(request.url())
    const params = url.searchParams
    if (request.method() !== 'GET' || request.headers().authorization !== `Bearer ${originalToken}`) violations.push(`page ${request.method()}`)
    if (![...params.keys()].every((key) => ['limit', 'cursor', 'status_filter'].includes(key))) violations.push(`page options ${url.search}`)
    if (params.get('limit') !== '25') violations.push(`page limit ${params.get('limit')}`)
    const filter = params.get('status_filter')
    const cursor = params.get('cursor')
    if (filter !== null && !['pending', 'approved', 'rejected'].includes(filter)) violations.push(`page filter ${filter}`)
    const received: PageRequest = { number: calls.length + 1, filter, cursor }
    requests.push(Object.fromEntries(params))
    calls.push(`page ${filter ?? 'all'} ${cursor === null ? 'first' : `after ${cursor.split('|')[1]}`}`)
    const failure = failures.shift()
    const ordered = rows.filter((row) => row.agent_id === agent.id && (filter === null || row.status === filter)).sort(newest)
    const after = cursor === null ? ordered : ordered.filter((row) => `${row.created_at}|${row.id}` < cursor.slice('opaque+/=? '.length))
    // A copy: the answer is what was read now, however long it is held.
    const items = after.slice(0, 25).map((row) => ({ ...row }))
    const body = { items, next_cursor: after.length > 25 ? cursorAfter(items[24]!) : null }
    await gate('page', received)
    // The browser abandons a request the page cancelled, so the late answer may have nowhere to go.
    await (failure === undefined ? route.fulfill({ json: body }) : route.fulfill({ status: failure, json: { detail: 'private backend error' } })).catch(() => undefined)
  }

  async function answerResolve(route: Route, approvalId: string) {
    const request = route.request()
    const body = request.postDataJSON() as { action?: string }
    if (request.method() !== 'POST' || request.headers().authorization !== `Bearer ${originalToken}`) violations.push(`resolve ${request.method()}`)
    if (Object.keys(body).join() !== 'action' || !['approve', 'reject'].includes(body.action ?? '')) violations.push(`resolve body ${JSON.stringify(body)}`)
    calls.push(`resolve ${approvalId} ${body.action}`)
    const script = resolves.shift()
    // A held decision is still on its way to the engine: nothing is stored until it is let go.
    await gate('resolve', { number: calls.length, filter: null, cursor: null })
    const row = rows.find((candidate) => candidate.id === approvalId)
    const stored = script === undefined || (script.kind === 'lost' && script.applied)
    if (stored && row?.status === 'pending') {
      row.status = body.action === 'approve' ? 'approved' : 'rejected'
      row.resolved_at = '2030-01-02T00:00:00.000Z'
      row.execution_outcome = body.action === 'approve' ? state.approveOutcome : null
    }
    if (script?.kind === 'lost') return route.abort('connectionreset')
    if (script?.kind === 'refuse') return route.fulfill({ status: script.status, json: { detail: script.detail } })
    if (!row) return route.fulfill({ status: 404, json: { detail: 'Approval not found' } })
    return route.fulfill({ json: { id: row.id, status: row.status, resolved_at: row.resolved_at, execution_outcome: row.execution_outcome } })
  }

  await routeAgentPermissions(page, agent)
  await page.route(new RegExp(`/api/agents/${agent.id}/approvals(/|\\?|$)`), (route) => {
    const path = new URL(route.request().url()).pathname
    const resolve = /\/approvals\/([^/]+)\/resolve$/.exec(path)
    if (path.endsWith('/approvals/page')) return answerPage(route)
    if (resolve) return answerResolve(route, decodeURIComponent(resolve[1]!))
    legacy.push(route.request().url())
    return route.fulfill({ status: 410, json: { detail: 'The whole-history approval list is retired' } })
  })

  function hold(kind: Hold['kind'], match: Hold['match'] = () => true) {
    const entry: Hold = { kind, match, requested: Promise.withResolvers<void>(), release: Promise.withResolvers<void>(), used: false }
    holds.push(entry)
    return { requested: entry.requested.promise, release: () => entry.release.resolve() }
  }

  return {
    rows, calls, requests, legacy, violations,
    /** Wait until a matching request has arrived; release it to let the answer go. */
    holdPage: (match?: Hold['match']) => hold('page', match),
    holdResolve: () => hold('resolve'),
    failNextPage: (status = 503) => { failures.push(status) },
    /** The next decision is refused (nothing changes) or its answer is lost, with or without the engine having stored it. */
    refuseNextResolve: (status = 503, detail = 'Unable to resolve') => { resolves.push({ kind: 'refuse', status, detail }) },
    loseNextResolve: (applied: boolean) => { resolves.push({ kind: 'lost', applied }) },
    approveWith: (outcome: ApprovalOutcome) => { state.approveOutcome = outcome },
    /** Another reviewer changes the list. */
    external: (change: (rows: ApprovalRow[]) => void) => change(rows),
    clean: () => { expect({ violations, legacy }).toEqual({ violations: [], legacy: [] }) },
  }
}

export async function prepareApprovals(page: Page, rows: ApprovalRow[], agent: Agent = originalAgent) {
  await prepareWorkspace(page)
  await page.route('**/api/agent-deletion-requests?*', (route) => route.fulfill({ json: { items: [], next_cursor: null } }))
  return routeApprovals(page, agent, rows)
}

export const history = (page: Page) => page.getByRole('list', { name: 'Approval requests' })
export const entries = (page: Page) => history(page).getByRole('listitem')
export const entry = (page: Page, row: ApprovalRow) => entries(page).filter({ hasText: label(row) })
export const pager = (page: Page) => page.getByRole('navigation', { name: 'Approval pages' })
export const filter = (page: Page) => page.getByLabel('Approval status', { exact: true })
export const toast = (page: Page, text: string) => page.locator('[data-sonner-toast]').filter({ hasText: text })
export const decide = (page: Page, row: ApprovalRow, action: 'Approve' | 'Reject') => entry(page, row).getByRole('button', { name: action, exact: true })
export const stored = (row: ApprovalRow, outcome: ApprovalOutcome) =>
  ({ ...row, status: 'approved', resolved_at: '2026-12-01T13:00:00.000Z', execution_outcome: outcome }) satisfies ApprovalRow

/** A client-side navigation, as history back and forward make between two permissions pages. */
export async function navigateInApp(page: Page, path: string) {
  await page.evaluate((target) => {
    window.history.pushState(null, '', target)
    window.dispatchEvent(new PopStateEvent('popstate'))
  }, path)
}
