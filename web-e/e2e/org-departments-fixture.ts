import { expect, type Page } from '@playwright/test'
import { z } from 'zod'

import {
  originalCompany, originalToken, originalUser, prepareWorkspace, replacementCompany, replacementToken, replacementUser,
} from './session-fencing-fixture'

export const orgDepartment = { id: '9ddf213c-41cf-4bce-ad6d-363c2612e750', name: 'Engineering' }
export const siblingDepartment = { id: '8020bd61-452d-42cf-9695-5752abc129a2', name: 'Customer experience and business operations' }
export const directoryPath = '/app/directory?tab=departments'
export const orgMembers = [
  { membership_id: '0c929328-fb2a-4b51-83fc-284bf606a040', display_name: 'Alex Morgan' },
  { membership_id: '91efb1f0-503b-4bb4-8a40-4792f8a8c029', display_name: 'Alex Morgan' },
  { membership_id: '169eb789-1689-49c0-aa96-5da877a58036', display_name: null },
  { membership_id: '1dbec938-cfca-4c75-8dbf-3df663483b89', display_name: '   ' },
]
type Roster = readonly { readonly membership_id: string, readonly display_name: string | null }[]

/** `count` distinct members whose names sort in order, so a page reads as a run such as Member 051 to Member 100. */
export function longRoster(count: number): Roster {
  return Array.from({ length: count }, (_, index) => ({
    membership_id: `00000000-0000-4000-8000-${String(index + 1).padStart(12, '0')}`,
    display_name: `Member ${String(index + 1).padStart(3, '0')}`,
  }))
}

/** The request path the client sends for one roster page; the fake's position is `<department id>:<offset>`. */
export function rosterRequest(department: { readonly id: string }, offset?: number) {
  const params = new URLSearchParams({ limit: '50' })
  if (offset !== undefined) params.set('cursor', `${department.id}:${offset}`)
  return `/api/departments/${department.id}/members/page?${params}`
}

function rosterPage(department: string, members: Roster, url: URL) {
  expect(url.searchParams.get('limit')).toBe('50')
  const cursor = url.searchParams.get('cursor')
  if (cursor !== null) expect(cursor).toMatch(new RegExp(`^${department}:\\d+$`))
  const start = cursor === null ? 0 : Number(cursor.slice(department.length + 1))
  const end = start + 50
  return { items: members.slice(start, end), next_cursor: end < members.length ? `${department}:${end}` : null }
}

export async function prepareOrgDepartments(page: Page, role = 'member', switchToken = replacementToken) {
  await prepareWorkspace(page, switchToken === originalToken ? { ...originalUser, tenant_id: replacementCompany.id } : replacementUser, switchToken)
  const patches: { name: string }[] = []
  const rosterRequests: string[] = []
  const state = {
    departments: [orgDepartment, siblingDepartment],
    optionsRequests: 0,
    privilegedRequests: 0,
    patches,
    rosterRequests,
    rosters: { [orgDepartment.id]: orgMembers, [siblingDepartment.id]: [] } as Record<string, Roster>,
  }
  await page.route('**/api/**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    switch (url.pathname) {
      case '/api/member/auth/me':
        if (role === 'member') return route.fallback()
        await route.fulfill({ json: { ...originalUser, role } })
        return
      case '/api/org/users/page':
        expect(request.method()).toBe('GET')
        expect(url.searchParams.get('limit')).toBe('50')
        await route.fulfill({ json: { items: [], next_cursor: null } })
        return
      case '/api/departments':
        state.privilegedRequests++
        await route.fulfill({ status: 403, json: { detail: 'Privileged department list' } })
        return
      case '/api/departments/options':
        expect(request.method()).toBe('GET')
        expect(url.search).toBe('')
        state.optionsRequests++
        await route.fulfill({ json: { departments: state.departments } })
        return
      case `/api/departments/${orgDepartment.id}/members/page`:
      case `/api/departments/${siblingDepartment.id}/members/page`: {
        expect(request.method()).toBe('GET')
        state.rosterRequests.push(url.pathname + url.search)
        const department = url.pathname.split('/')[3] ?? ''
        const { items, next_cursor } = rosterPage(department, state.rosters[department] ?? [], url)
        await route.fulfill({ json: { items: items.map((member) => ({
          ...member, email: 'private-roster@example.test', username: 'private-roster', user_id: 'private-roster-user',
        })), next_cursor } })
        return
      }
      case `/api/departments/${orgDepartment.id}/members`:
      case `/api/departments/${siblingDepartment.id}/members`:
        // The whole-roster route stays for other callers; the card must never reach it.
        state.rosterRequests.push(url.pathname + url.search)
        await route.fulfill({ status: 500, json: { detail: 'The card must read roster pages' } })
        return
      case `/api/departments/${orgDepartment.id}`: {
        expect(request.method()).toBe('PATCH')
        expect(role).toBe('org_admin')
        const patch = z.object({ name: z.string() }).strict().parse(request.postDataJSON())
        state.patches.push(patch)
        const updated = { ...orgDepartment, name: patch.name }
        state.departments = state.departments.map((department) => department.id === updated.id ? updated : department)
        await route.fulfill({ json: {
          ...updated, tenant_id: originalCompany.id, created_at: '2026-10-18T00:00:00Z',
        } })
        return
      }
      default:
        await route.fallback()
    }
  })
  return state
}
