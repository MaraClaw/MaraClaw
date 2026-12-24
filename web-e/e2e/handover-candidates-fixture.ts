import type { Page } from '@playwright/test'

import type { PermissionCandidateOut } from '../src/lib/engine-contracts.generated'
import { originalAgent } from './session-fencing-fixture'

export const candidatesPageSize = 50

export function person(id: string, name: string, email: string | null = null): PermissionCandidateOut {
  return { id, name, username: name, email, title: null, avatar_url: null }
}

/** `count` people named Person 001, Person 002, ... with an address of their own, in list order. */
export function manyPeople(count: number) {
  return Array.from({ length: count }, (_, index) => {
    const number = String(index + 1).padStart(3, '0')
    return person(`00000000-0000-4000-a000-${number.padStart(12, '0')}`, `Person ${number}`, `mail${number}@example.test`)
  })
}

/** The query string the client sends for one page; the fake's position is `<offset>:<search>`. */
export function candidatesRequest(search = '', offset?: number) {
  const params = new URLSearchParams({ limit: String(candidatesPageSize) })
  if (search !== '') params.set('search', search)
  if (offset !== undefined) params.set('cursor', `${offset}:${search}`)
  return `?${params}`
}

/**
 * The engine's page of the people an agent can be handed over to. `records` are the member records in list order: null
 * is one without an account, which takes its place on a page and is not shown, and a person may have two. `requests` logs
 * the query strings in browser order; `refused` holds what the engine would answer 400 or 422.
 */
export async function serveCandidates(page: Page, records: readonly (PermissionCandidateOut | null)[], agentId = originalAgent.id) {
  const requests: string[] = []
  const refused: string[] = []
  const failures: number[] = []
  await page.route(`**/api/agents/${agentId}/permissions/candidates?*`, (route) => {
    const url = new URL(route.request().url())
    requests.push(url.search)
    const failure = failures.shift()
    if (failure !== undefined) return route.fulfill({ status: failure, json: { detail: 'Not available' } })
    const search = url.searchParams.get('search')
    const cursor = url.searchParams.get('cursor')
    const position = cursor === null ? null : /^(\d+):(.*)$/.exec(cursor)
    if (url.searchParams.get('limit') !== String(candidatesPageSize) || search === '' || search !== (search?.trim() ?? null)
      || (cursor !== null && position?.[2] !== (search ?? ''))) {
      refused.push(url.search)
      return route.fulfill({ status: 400, json: { detail: 'Invalid page cursor' } })
    }
    const term = (search ?? '').toLowerCase()
    const found = records.filter((record) => record === null || `${record.name}\n${record.email ?? ''}`.toLowerCase().includes(term))
    const start = Number(position?.[1] ?? 0)
    const end = start + candidatesPageSize
    return route.fulfill({ json: {
      items: found.slice(start, end).filter((record) => record !== null), next_cursor: end < found.length ? `${end}:${search ?? ''}` : null,
    } })
  })
  return { requests, refused, failNext: (...statuses: number[]) => { failures.push(...statuses) } }
}
