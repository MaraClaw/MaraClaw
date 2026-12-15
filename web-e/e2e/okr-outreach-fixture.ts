import { expect, type Page } from '@playwright/test'

import { originalCompany, originalToken, originalUser, prepareWorkspace, replacementCompany, replacementToken, replacementUser } from './session-fencing-fixture'

export const okrAgentId = '8f3f0c5e-1c43-4a3e-9d0b-6a8f5f0f0a11'
const admins = {
  [originalToken]: { user: { ...originalUser, role: 'org_admin' }, company: originalCompany },
  [replacementToken]: { user: { ...replacementUser, role: 'org_admin' }, company: replacementCompany },
} as const

export const gap = (name: string, type: 'agent' | 'user') => ({
  id: `${type}-${name}`, type, display_name: name, avatar_url: '', channel: null, channel_user_id: null,
})
export type OutreachAnswer = { readonly status?: number; readonly json: unknown }
export type OutreachState = {
  gaps: ReturnType<typeof gap>[]
  failure: { readonly message: string; readonly timestamp: string; readonly is_read: boolean } | null
  posts: number
  reads: number
}

/** An org admin's OKR page whose Nudge button is answered by `answer`; the member list and recorded failure live in the returned state. */
export async function prepareOutreach(page: Page, answer: (state: OutreachState) => OutreachAnswer | Promise<OutreachAnswer>) {
  const state: OutreachState = { gaps: [gap('Ada Bot', 'agent'), gap('Bo Chen', 'user'), gap('Cy Young', 'user')], failure: null, posts: 0, reads: 0 }
  await prepareWorkspace(page)
  const signedIn = (authorization: string | undefined) => admins[authorization === `Bearer ${replacementToken}` ? replacementToken : originalToken]
  await page.route('**/api/member/auth/me', (route) => route.fulfill({ json: signedIn(route.request().headers().authorization).user }))
  await page.route('**/api/tenants/me', (route) => route.fulfill({
    json: { ...signedIn(route.request().headers().authorization).company, is_default_end_user_org: false } }))
  await page.route('**/api/okr/**', async (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    expect([`Bearer ${originalToken}`, `Bearer ${replacementToken}`]).toContain(request.headers().authorization)
    switch (path) {
      case '/api/okr/settings': return route.fulfill({ json: {
        enabled: true, period_frequency: 'quarterly', daily_report_enabled: false,
        daily_report_time: '18:00', weekly_report_day: 5, weekly_report_enabled: false,
      } })
      case '/api/okr/periods': return route.fulfill({ json: [{ start: '2026-10-01', end: '2026-12-31', label: 'Current quarter', is_current: true }] })
      case '/api/okr/objectives/page':
      case '/api/okr/member-daily-reports/page': return route.fulfill({ json: { items: [], next_cursor: null } })
      case '/api/okr/company-reports': return route.fulfill({ json: [] })
      case '/api/okr/members-without-okr':
        expect(request.method()).toBe('GET')
        state.reads++
        return route.fulfill({ json: {
          period_start: '2026-10-01', period_end: '2026-12-31', company_okr_exists: true, okr_agent_id: okrAgentId,
          members_without_okr: state.gaps, tracked_user_ids: [], tracked_agent_ids: [], total: state.gaps.length,
          last_outreach_error: state.failure, channel_warnings: [],
        } })
      case '/api/okr/trigger-member-outreach': {
        expect(request.method()).toBe('POST')
        state.posts++
        const answered = await answer(state)
        return route.fulfill({ status: answered.status ?? 200, json: answered.json })
      }
      default: throw new Error(`Unexpected OKR API request: ${path}`)
    }
  })
  return state
}
