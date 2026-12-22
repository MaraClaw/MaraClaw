import { expect, type Page } from '@playwright/test'
import { z } from 'zod'

import { avatarUrl, serveAvatarImages } from './avatar-fixture'
import {
  originalCompany, originalToken, originalUser, prepareWorkspace, replacementCompany, replacementToken, replacementUser,
} from './session-fencing-fixture'

type Department = { id: string, name: string }
export const orgDepartment: Department = { id: '9ddf213c-41cf-4bce-ad6d-363c2612e750', name: 'Engineering' }
export const siblingDepartment = { id: '8020bd61-452d-42cf-9695-5752abc129a2', name: 'Customer experience and business operations' }
export const directoryPath = '/app/directory?tab=departments'
export const orgMembers = [
  { membership_id: '0c929328-fb2a-4b51-83fc-284bf606a040', display_name: 'Alex Morgan', avatar_url: avatarUrl(2) },
  { membership_id: '91efb1f0-503b-4bb4-8a40-4792f8a8c029', display_name: 'Alex Morgan' },
  { membership_id: '169eb789-1689-49c0-aa96-5da877a58036', display_name: null },
  { membership_id: '1dbec938-cfca-4c75-8dbf-3df663483b89', display_name: '   ' },
]
type Roster = readonly { readonly membership_id: string, readonly display_name: string | null, readonly avatar_url?: string }[]

/** `count` distinct members whose names sort in order, so a page reads as a run such as Member 051 to Member 100. */
export function longRoster(count: number): Roster {
  return Array.from({ length: count }, (_, index) => ({
    membership_id: `00000000-0000-4000-8000-${String(index + 1).padStart(12, '0')}`,
    display_name: `Member ${String(index + 1).padStart(3, '0')}`,
  }))
}

/** `count` departments named Team 001, Team 002, ... so a page of the options list reads as a run such as Team 001 to Team 018. */
export function manyDepartments(count: number): Department[] {
  return Array.from({ length: count }, (_, index) => ({
    id: `00000000-0000-4000-9000-${String(index + 1).padStart(12, '0')}`,
    name: `Team ${String(index + 1).padStart(3, '0')}`,
  }))
}

export const optionsPageSize = 20

/** The query string the client sends for one options page; the fake's position is `<offset>:<search>`. */
export function optionsRequest(search = '', offset?: number) {
  const params = new URLSearchParams({ limit: String(optionsPageSize) })
  if (search !== '') params.set('search', search)
  if (offset !== undefined) params.set('cursor', `${offset}:${search}`)
  return `?${params}`
}

/**
 * The engine's page of department names in list order: `search` is a case-insensitive substring of the name, a
 * position only continues the search that issued it, and nothing else may be sent (no tenant). `null` is the
 * engine's refusal of a bad request.
 */
export function optionsPage(departments: readonly Department[], url: URL) {
  const extra = [...url.searchParams.keys()].filter((key) => !['limit', 'search', 'cursor'].includes(key))
  const search = url.searchParams.get('search')
  const cursor = url.searchParams.get('cursor')
  if (extra.length > 0 || url.searchParams.get('limit') !== String(optionsPageSize)) return null
  if (search !== null && (search === '' || search !== search.trim())) return null
  const match = cursor === null ? null : /^(\d+):(.*)$/.exec(cursor)
  if (cursor !== null && (match === null || match[2] !== (search ?? ''))) return null
  const start = match === null ? 0 : Number(match[1])
  const found = departments.filter((department) => department.name.toLowerCase().includes((search ?? '').toLowerCase()))
  const end = start + optionsPageSize
  return { items: found.slice(start, end), next_cursor: end < found.length ? `${end}:${search ?? ''}` : null }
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
  await serveAvatarImages(page)
  const patches: { name: string }[] = []
  const rosterRequests: string[] = []
  const state = {
    departments: [orgDepartment, siblingDepartment],
    optionsRequests: 0,
    /** The query strings of the option pages read, in browser order. */
    optionPages: [] as string[],
    /** Reads of the unpaged options route, which no screen may make. */
    unpagedRequests: 0,
    /** Option page requests the engine would refuse. */
    refusedOptionPages: [] as string[],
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
        state.unpagedRequests++
        await route.fulfill({ status: 500, json: { detail: 'Screens must read department option pages' } })
        return
      case '/api/departments/options/page': {
        expect(request.method()).toBe('GET')
        state.optionsRequests++
        state.optionPages.push(url.search)
        const body = optionsPage(state.departments, url)
        if (body === null) state.refusedOptionPages.push(url.search)
        await route.fulfill(body === null ? { status: 400, json: { detail: 'Invalid department options request' } } : { json: body })
        return
      }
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
      default: {
        const id = /^\/api\/departments\/([^/]+)$/.exec(url.pathname)?.[1]
        const renamed = state.departments.find((department) => department.id === id)
        if (renamed === undefined) return route.fallback()
        expect(request.method()).toBe('PATCH')
        expect(role).toBe('org_admin')
        const patch = z.object({ name: z.string() }).strict().parse(request.postDataJSON())
        state.patches.push(patch)
        const updated = { ...renamed, name: patch.name }
        state.departments = state.departments.map((department) => department.id === updated.id ? updated : department)
        await route.fulfill({ json: {
          ...updated, tenant_id: originalCompany.id, created_at: '2026-10-18T00:00:00Z',
        } })
      }
    }
  })
  return state
}
