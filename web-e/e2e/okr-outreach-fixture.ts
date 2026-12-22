import { expect, type Page } from '@playwright/test'

import { relationship } from './dashboard-pages-fixture'
import { originalAgent, originalCompany, originalToken, originalUser, prepareWorkspace, replacementCompany, replacementToken, replacementUser } from './session-fencing-fixture'

export const okrAgentId = '8f3f0c5e-1c43-4a3e-9d0b-6a8f5f0f0a11'
/** The most names the engine's gap preview lists; its `total` counts everyone. */
export const previewSize = 20
export const previewPath = '/api/okr/members-without-okr/preview'

export const gap = (name: string, type: 'agent' | 'user', avatar_url: string | null = null) => ({ id: `${type}-${name}`, type, display_name: name, avatar_url })
export type OutreachAnswer = { readonly status?: number; readonly json: unknown }
export type OutreachState = {
  /** Everyone still without an OKR: the preview counts all of them and lists the first `previewSize`. */
  gaps: ReturnType<typeof gap>[]
  failure: { readonly message: string; readonly timestamp: string; readonly is_read: boolean } | null
  /** Served instead of the computed preview, for a failed or off-contract answer. */
  preview: OutreachAnswer | null
  /** Keeps a preview read in transit after its answer was copied on arrival, so the answer can be stale; `read` counts from 1. */
  hold: ((read: number) => Promise<void>) | null
  /** Keeps the settings read in transit, so the preview is not yet asked for. */
  holdSettings: (() => Promise<void>) | null
  /** The people on the OKR agent's People page, when `people` is set. */
  people: string[]
  posts: number
  reads: number
  syncs: number
  /** The body of each nudge request: the nudge names no one, the engine contacts the full audience. */
  nudged: (string | null)[]
  /** Preview, sync and nudge requests in browser order, as `METHOD /path`, plus `beacon` entries. */
  calls: string[]
  /** Reads the preview must never trigger: the full members-without-okr answer, the directory and relationship pages. */
  violations: string[]
  /** A request no earlier one can overtake: a read that did not appear in `calls` before it was never sent. */
  beacon: () => Promise<void>
}
export type OutreachOptions = {
  readonly role?: 'org_admin' | 'member'
  readonly enabled?: boolean
  /** Also serves the OKR agent's People page, where a relationship can be added and removed. */
  readonly people?: boolean
  /** The answer to Sync relationships; the default succeeds without changing anything. */
  readonly sync?: (state: OutreachState) => OutreachAnswer | Promise<OutreachAnswer>
}

/** An org admin's OKR page whose Nudge button is answered by `answer`; the member list and recorded failure live in the returned state. */
export async function prepareOutreach(
  page: Page, answer: (state: OutreachState) => OutreachAnswer | Promise<OutreachAnswer>, options: OutreachOptions = {},
) {
  const { role = 'org_admin', enabled = true, people = false, sync = (): OutreachAnswer => ({ json: { status: 'synced', okr_agent_id: okrAgentId } }) } = options
  const accounts = {
    [originalToken]: { user: { ...originalUser, role }, company: originalCompany },
    [replacementToken]: { user: { ...replacementUser, role }, company: replacementCompany },
  } as const
  const state: OutreachState = {
    gaps: [gap('Ada Bot', 'agent'), gap('Bo Chen', 'user'), gap('Cy Young', 'user')], failure: null, preview: null, hold: null, holdSettings: null, people: ['First'],
    posts: 0, reads: 0, syncs: 0, nudged: [], calls: [], violations: [],
    beacon: () => page.evaluate(async (token) => {
      await fetch('/api/okr/beacon', { headers: { authorization: `Bearer ${token}` } })
    }, originalToken),
  }
  await prepareWorkspace(page)
  const signedIn = (authorization: string | undefined) => accounts[authorization === `Bearer ${replacementToken}` ? replacementToken : originalToken]
  await page.route('**/api/member/auth/me', (route) => route.fulfill({ json: signedIn(route.request().headers().authorization).user }))
  await page.route('**/api/tenants/me', (route) => route.fulfill({
    json: { ...signedIn(route.request().headers().authorization).company, is_default_end_user_org: false } }))
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname
    if (path === '/api/okr/members-without-okr' || path.startsWith('/api/org/') || (!people && /\/relationships(?:\/|$)/.test(path))) {
      state.violations.push(`${request.method()} ${path}`)
    }
  })
  await page.route('**/api/okr/**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname
    expect([`Bearer ${originalToken}`, `Bearer ${replacementToken}`]).toContain(request.headers().authorization)
    switch (path) {
      case '/api/okr/settings':
        await state.holdSettings?.()
        return route.fulfill({ json: {
          enabled, period_frequency: 'quarterly', daily_report_enabled: false,
          daily_report_time: '18:00', weekly_report_day: 5, weekly_report_enabled: false,
          ...(people && { okr_agent_id: originalAgent.id }),
        } })
      case '/api/okr/periods': return route.fulfill({ json: [{ start: '2026-10-01', end: '2026-12-31', label: 'Current quarter', is_current: true }] })
      case '/api/okr/objectives/page':
      case '/api/okr/member-daily-reports/page': return route.fulfill({ json: { items: [], next_cursor: null } })
      case '/api/okr/company-reports': return route.fulfill({ json: [] })
      case '/api/okr/beacon':
        state.calls.push('beacon')
        return route.fulfill({ json: {} })
      case '/api/okr/members-without-okr':
        // Off-contract: the page asks for the preview, and the `request` listener has recorded this read.
        return route.fulfill({ status: 404, json: { detail: 'Unexpected full members-without-okr read' } })
      case previewPath: {
        expect(request.method()).toBe('GET')
        if (url.search) state.violations.push(`GET ${path}${url.search}`)
        state.calls.push(`GET ${path}`)
        const read = ++state.reads
        const answered = state.preview ?? { json: {
          total: state.gaps.length, members_without_okr: state.gaps.slice(0, previewSize), last_outreach_error: state.failure,
        } }
        await state.hold?.(read)
        return route.fulfill({ status: answered.status ?? 200, json: answered.json })
      }
      case '/api/okr/sync-relationships': {
        expect(request.method()).toBe('POST')
        state.syncs++
        state.calls.push(`POST ${path}`)
        const answered = await sync(state)
        return route.fulfill({ status: answered.status ?? 200, json: answered.json })
      }
      case '/api/okr/trigger-member-outreach': {
        expect(request.method()).toBe('POST')
        state.posts++
        state.calls.push(`POST ${path}`)
        state.nudged.push(request.postData())
        const answered = await answer(state)
        return route.fulfill({ status: answered.status ?? 200, json: answered.json })
      }
      default: throw new Error(`Unexpected OKR API request: ${path}`)
    }
  })
  if (people) {
    await page.route(`**/api/agents/${originalAgent.id}`, (route) => route.fulfill({ json: originalAgent }))
    await page.route(`**/api/agents/${originalAgent.id}/relationships**`, (route) => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      if (path.endsWith('/member-candidates')) return route.fulfill({ json: [{ id: 'Added', name: 'Added', email: 'added@fixture.test' }] })
      if (request.method() === 'POST') {
        state.calls.push(`POST ${path}`)
        state.people.push('Added')
        return route.fulfill({ json: { status: 'ok' } })
      }
      if (request.method() === 'DELETE') {
        state.calls.push(`DELETE ${path}`)
        state.people = state.people.filter((name) => !path.endsWith(`/${name}`))
        return route.fulfill({ json: { status: 'ok' } })
      }
      return route.fulfill({ json: { items: state.people.map((name) => relationship(name)), next_cursor: null, has_more: false } })
    })
  }
  return state
}
