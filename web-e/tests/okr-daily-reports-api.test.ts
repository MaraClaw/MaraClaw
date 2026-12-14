import assert from 'node:assert/strict'
import { test } from 'node:test'
import { z } from 'zod'

import { listDailyReportPage } from '../src/lib/okr-api.ts'
import { assertForwardsCancellation } from './cancellation-fixture.ts'

const reportDate = '2026-12-14'
const filedAt = '2026-12-14T08:00:00+00:00'

function row(name: string, status = 'missing', changes: Record<string, unknown> = {}) {
  const filed = status !== 'missing'
  return {
    id: `user:${name}:${reportDate}`, member_type: 'user', member_id: name, display_name: name, avatar_url: null,
    group_label: 'Members', report_date: reportDate, content: filed ? `${name} report` : '', status,
    submitted_at: filed ? filedAt : null, updated_at: filed ? filedAt : null, ...changes,
  }
}

test('daily report pages send the same date with an opaque cursor and forward cancellation', async (t) => {
  const controller = new AbortController()
  const forwarded: (AbortSignal | null | undefined)[] = []
  const requests: Record<string, string>[] = []
  const items = [row('ada'), row('bob', 'submitted'), row('cy', 'revised'), row('di', 'late')]
  t.mock.method(globalThis, 'fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://fixture.test')
    assert.equal(url.pathname, '/api/okr/member-daily-reports/page')
    requests.push(Object.fromEntries(url.searchParams))
    forwarded.push(init?.signal)
    return Response.json({ items, next_cursor: requests.length === 1 ? 'next/+?=' : null })
  })

  const first = await listDailyReportPage({ reportDate, cursor: null, signal: controller.signal })
  const second = await listDailyReportPage({ reportDate, cursor: first.next_cursor, signal: controller.signal })

  assert.deepEqual(requests, [{ report_date: reportDate, limit: '50' }, { report_date: reportDate, limit: '50', cursor: 'next/+?=' }])
  assert.deepEqual(first.items.map((item) => item.status), ['missing', 'submitted', 'revised', 'late'])
  assert.equal(second.next_cursor, null)
  assertForwardsCancellation(forwarded, controller)
})

const malformed = {
  'not an object': [],
  'no fields': {},
  'empty cursor': { items: [], next_cursor: '' },
  'blank position': { items: [row('ada')], next_cursor: '  ' },
  'continuation without a roster row': { items: [], next_cursor: 'more' },
  'numeric cursor': { items: [], next_cursor: 4 },
  'null row': { items: [null], next_cursor: null },
  'row from another day': { items: [row('ada', 'missing', { report_date: '2026-12-13', id: 'user:ada:2026-12-13' })], next_cursor: null },
  'identity that does not match the row': { items: [row('ada', 'missing', { id: `agent:ada:${reportDate}` })], next_cursor: null },
  'unknown member kind': { items: [row('ada', 'missing', { member_type: 'company', id: `company:ada:${reportDate}` })], next_cursor: null },
  'missing member identity': { items: [row('')], next_cursor: null },
  'the same member twice': { items: [row('ada'), row('ada', 'submitted')], next_cursor: null },
  'unknown status': { items: [row('ada', 'pending')], next_cursor: null },
  'missing row with content': { items: [row('ada', 'missing', { content: 'x' })], next_cursor: null },
  'missing row with a time': { items: [row('ada', 'missing', { updated_at: filedAt })], next_cursor: null },
}

for (const [name, body] of Object.entries(malformed)) {
  test(`a daily report page is rejected for ${name}`, async (t) => {
    t.mock.method(globalThis, 'fetch', async () => Response.json(body))
    await assert.rejects(listDailyReportPage({ reportDate, cursor: null }), z.ZodError)
  })
}
