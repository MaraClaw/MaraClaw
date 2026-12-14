import { expect, type Page } from '@playwright/test'
import { ReadSelectedRequestSchema } from '../src/lib/engine-contracts.generated'

import { notificationCategories, NotificationKind, notificationViewSchema, type NotificationCategory, type NotificationRow } from '../src/lib/notifications-api'
import { originalToken, prepareWorkspace, replacementToken } from './session-fencing-fixture'

export const inboxPath = '/app/notifications'
export const replacementNotice: NotificationRow = { id: 'replacement', title: 'Replacement company notification', type: NotificationKind.Broadcast, is_read: false, archived_at: null }
const categoryTypes = {
  all: [], tool: [NotificationKind.AutonomyL2],
  approval: [NotificationKind.ApprovalPending, NotificationKind.ApprovalResolved, NotificationKind.CompanyAdmissionPending, NotificationKind.CompanyAdmissionResolved],
  social: [NotificationKind.ClawbookComment, NotificationKind.ClawbookReply, NotificationKind.Mention, NotificationKind.Broadcast], broadcast: [NotificationKind.Broadcast],
} satisfies Record<NotificationCategory, readonly NotificationKind[]>

export function notice(id: string, type: NotificationKind, is_read = false): NotificationRow {
  return { id, title: id, type, is_read, created_at: '2030-01-01T00:00:00Z', archived_at: null }
}

function matches(row: NotificationRow, category: NotificationCategory) {
  return category === 'all' || categoryTypes[category].some((type) => type === row.type)
}

export async function prepareNotifications(page: Page, initial: readonly NotificationRow[] = []) {
  await prepareWorkspace(page)
  let rows = initial
  let failWrites = false
  let failLists = false
  let failCounts = false
  const requests: { readonly path: string; readonly method: string; readonly category: string; readonly view: string; readonly cursor: string | null; readonly limit: number }[] = []
  await page.route('**/api/notifications**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const category = notificationCategories.find((value) => value === url.searchParams.get('category')) ?? 'all'
    const cursor = url.searchParams.get('cursor')
    const limit = Number(url.searchParams.get('limit') ?? 50)
    const view = notificationViewSchema.parse(url.searchParams.get('view') ?? 'active')
    expect([`Bearer ${originalToken}`, `Bearer ${replacementToken}`]).toContain(request.headers().authorization)
    expect(url.searchParams.has('offset')).toBe(false)
    requests.push({ path: url.pathname, method: request.method(), category, view, cursor, limit })
    if (request.method() === 'POST') {
      if (failWrites) return route.fulfill({ status: 503, json: { detail: 'Unavailable' } })
      if (url.pathname.endsWith('/read-all')) {
        rows = rows.map((row) => ({ ...row, is_read: row.is_read || (row.archived_at === null && matches(row, category)) }))
        return route.fulfill({ status: 204 })
      }
      if (['/api/notifications/read-selected', '/api/notifications/unread-selected', '/api/notifications/archive', '/api/notifications/restore'].includes(url.pathname)) {
        const { ids } = ReadSelectedRequestSchema.parse(request.postDataJSON())
        if (ids.some((id) => !rows.some((row) => row.id === id))) return route.fulfill({ status: 404, json: { detail: 'Notification not found' } })
        rows = rows.map((row) => {
          if (!ids.includes(row.id)) return row
          switch (url.pathname) {
            case '/api/notifications/read-selected': return { ...row, is_read: true }
            case '/api/notifications/unread-selected': return { ...row, is_read: false }
            case '/api/notifications/archive': return { ...row, archived_at: row.archived_at ?? '2030-01-02T00:00:00Z' }
            case '/api/notifications/restore': return { ...row, archived_at: null }
            default: throw new Error(`Unsupported batch action ${url.pathname}`)
          }
        })
        return route.fulfill({ json: { ok: true } })
      }
      const [, id, action] = /^\/api\/notifications\/([^/]+)\/(read|archive|restore)$/.exec(url.pathname) ?? []
      expect(action, 'Unexpected notification write').toBeDefined()
      if (!rows.some((row) => row.id === decodeURIComponent(id ?? ''))) return route.fulfill({ status: 404, json: { detail: 'Not found' } })
      rows = rows.map((row) => {
        if (row.id !== decodeURIComponent(id ?? '')) return row
        switch (action) {
          case 'archive': return { ...row, archived_at: row.archived_at ?? '2030-01-02T00:00:00Z' }
          case 'restore': return { ...row, archived_at: null }
          case 'read': return { ...row, is_read: true }
          default: throw new Error(`Unsupported notification action ${action}`)
        }
      })
      return route.fulfill(action === 'read' ? { status: 204 } : { json: { ok: true } })
    }
    expect(request.method()).toBe('GET')
    const current = request.headers().authorization === `Bearer ${replacementToken}` ? [replacementNotice] : rows
    if (url.pathname === '/api/notifications/unread-counts') {
      if (failCounts) return route.fulfill({ status: 503, json: { detail: 'Unavailable' } })
      const unread = current.filter((row) => row.archived_at === null && !row.is_read)
      return route.fulfill({ json: Object.fromEntries(notificationCategories.map((value) => [value, unread.filter((row) => matches(row, value)).length])) })
    }
    expect(url.pathname).toBe('/api/notifications/page')
    expect(limit).toBeLessThanOrEqual(200)
    if (failLists) return route.fulfill({ status: 503, json: { detail: 'Unavailable' } })
    const visible = current.filter((row) => matches(row, category)).filter((row) => (row.archived_at === null) === (view === 'active'))
    const start = cursor === null ? 0 : visible.findIndex((row) => row.id === cursor) + 1
    const items = visible.slice(start, start + limit)
    return route.fulfill({ json: { items, next_cursor: visible.length > start + limit ? items.at(-1)?.id : null } })
  })
  return {
    requests,
    failWrites: (value: boolean) => { failWrites = value },
    failLists: (value: boolean) => { failLists = value },
    failCounts: (value: boolean) => { failCounts = value },
    insert: (row: NotificationRow) => { rows = [row, ...rows] },
  }
}
