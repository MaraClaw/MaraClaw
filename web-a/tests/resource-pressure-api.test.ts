import assert from 'node:assert/strict'
import test from 'node:test'
import { z } from 'zod'

import { ApiError } from '../src/lib/http.ts'
import {
  getResourcePressureEpisodes,
  getResourcePressureSummary,
  getResourcePressureSummaryPage,
  issueResourcePressureExportTicket,
  RESOURCE_PRESSURE_EPISODE_PAGE_SIZE,
  RESOURCE_PRESSURE_SUMMARY_PAGE_SIZE,
  resourcePressureDownloadUrl,
} from '../src/lib/resource-pressure-api.ts'
import {
  agentId, cpuEpisodeRow, episodeCursor, episodeRow, exportTicket, otherTenantId, ownPressureSession,
  pressureToken, quietSummaryRow, summaryCursor, summaryPage, summaryRow, tenantId,
} from './resource-pressure-fixtures.ts'

const range = { since: '2026-11-01T00:00:00.000Z', until: '2026-11-08T00:00:00.000Z' }
const everyFilter = { ...range, tier: 'pro', resource: 'memory', tenantId, agentId, kind: 'oom_kill', openOnly: true } as const

function requestOf(call: { arguments: [RequestInfo | URL, RequestInit?] } | undefined) {
  const [url, options] = call?.arguments ?? []
  return { url: new URL(String(url), 'https://example.test'), options }
}

test('summary sends only the summary filters with the admin bearer token and validates every row', async (context) => {
  // Given
  ownPressureSession(context)
  const fetch = context.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json([summaryRow, quietSummaryRow]))
  // When
  const rows = await getResourcePressureSummary(everyFilter)
  // Then
  const { url, options } = requestOf(fetch.mock.calls[0])
  assert.equal(url.pathname, '/api/admin/resource-pressure/summary')
  assert.deepEqual([...url.searchParams], [
    ['since', range.since], ['until', range.until], ['tier', 'pro'], ['resource', 'memory'], ['tenant_id', tenantId],
  ])
  assert.equal(options?.method, 'GET')
  assert.deepEqual(options?.headers, { Accept: 'application/json', Authorization: `Bearer ${pressureToken}` })
  assert.deepEqual(rows, [summaryRow, quietSummaryRow])
  assert.equal(rows[1]?.current_tier, 'ultra')
  assert.equal(rows[1]?.suggested_tier, null)
})

test('summary without filters has no query string and drops unknown response keys', async (context) => {
  // Given
  const fetch = context.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json([{ ...summaryRow, internal_note: 'x' }]))
  // When
  const rows = await getResourcePressureSummary({})
  // Then
  assert.equal(fetch.mock.calls[0]?.arguments[0], '/api/admin/resource-pressure/summary')
  assert.deepEqual(rows, [summaryRow])
})

test('episodes add the episode filters, the page size and the cursor', async (context) => {
  // Given
  const fetch = context.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json({ items: [episodeRow, cpuEpisodeRow], next_cursor: episodeCursor }))
  // When
  const page = await getResourcePressureEpisodes(everyFilter, episodeCursor)
  // Then
  const { url } = requestOf(fetch.mock.calls[0])
  assert.equal(url.pathname, '/api/admin/resource-pressure/episodes')
  assert.deepEqual([...url.searchParams], [
    ['since', range.since], ['until', range.until], ['tier', 'pro'], ['resource', 'memory'], ['tenant_id', tenantId],
    ['agent_id', agentId], ['kind', 'oom_kill'], ['open_only', 'true'], ['limit', String(RESOURCE_PRESSURE_EPISODE_PAGE_SIZE)], ['cursor', episodeCursor],
  ])
  assert.deepEqual(page, { items: [episodeRow, cpuEpisodeRow], next_cursor: episodeCursor })
  assert.equal(page.items[1]?.agent_id, null)
})

test('episodes omit open_only when false and the cursor on the first page', async (context) => {
  // Given
  const fetch = context.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json({ items: [], next_cursor: null }))
  // When
  const page = await getResourcePressureEpisodes({ tenantId, openOnly: false }, null)
  // Then
  assert.deepEqual([...requestOf(fetch.mock.calls[0]).url.searchParams], [['tenant_id', tenantId], ['limit', '25']])
  assert.deepEqual(page, { items: [], next_cursor: null })
})

for (const [name, filters] of [
  ['unknown tier', { tier: 'enterprise' }],
  ['unknown resource', { resource: 'gpu' }],
  ['unknown kind', { kind: 'crash' }],
  ['non-UUID tenant', { tenantId: 'acme' }],
  ['non-UUID agent', { agentId: 'sales' }],
  ['date without an offset', { since: '2026-11-01T00:00:00' }],
  ['unexpected key', { limit: 500 }],
] as const) test(`${name} is rejected before transport`, async (context) => {
  // Given
  const fetch = context.mock.method(globalThis, 'fetch', async () => Response.json([]))
  // When / Then
  await assert.rejects(getResourcePressureSummary(filters as never), z.ZodError)
  await assert.rejects(getResourcePressureSummaryPage(filters as never, null), z.ZodError)
  await assert.rejects(getResourcePressureEpisodes(filters as never), z.ZodError)
  await assert.rejects(issueResourcePressureExportTicket(filters as never), z.ZodError)
  assert.equal(fetch.mock.callCount(), 0)
})

test('an oversized cursor is rejected before transport', async (context) => {
  // Given
  const fetch = context.mock.method(globalThis, 'fetch', async () => Response.json({ items: [], next_cursor: null }))
  // When / Then
  await assert.rejects(getResourcePressureEpisodes({}, 'x'.repeat(513)), z.ZodError)
  await assert.rejects(getResourcePressureSummaryPage({}, 'x'.repeat(513)), z.ZodError)
  assert.equal(fetch.mock.callCount(), 0)
})

for (const [name, body] of [
  ['a missing tenant', [{ ...summaryRow, tenant_id: undefined }]],
  ['a non-numeric ratio', [{ ...summaryRow, max_peak_ratio: '0.97' }]],
  ['an unknown suggested tier', [{ ...summaryRow, suggested_tier: 'enterprise' }]],
  ['missing resource counts', [{ ...summaryRow, episode_counts: { memory: 1 } }]],
  ['an object instead of a list', { items: [] }],
] as const) test(`summary rejects ${name} instead of inventing defaults`, async (context) => {
  // Given
  context.mock.method(globalThis, 'fetch', async () => Response.json(body))
  // When / Then
  await assert.rejects(getResourcePressureSummary({}), z.ZodError)
})

for (const [name, body] of [
  ['an unknown kind', { items: [{ ...episodeRow, kind: 'crash' }], next_cursor: null }],
  ['a missing agent name', { items: [{ ...episodeRow, agent_name: undefined }], next_cursor: null }],
  ['an empty cursor', { items: [], next_cursor: '' }],
  ['a bare list', [episodeRow]],
] as const) test(`episodes reject ${name}`, async (context) => {
  // Given
  context.mock.method(globalThis, 'fetch', async () => Response.json(body))
  // When / Then
  await assert.rejects(getResourcePressureEpisodes({}), z.ZodError)
})

test('summary pages send the summary filters, the page size and the cursor and return the overall totals', async (context) => {
  // Given
  ownPressureSession(context)
  const fetch = context.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json(summaryPage))
  // When
  const page = await getResourcePressureSummaryPage(everyFilter, summaryCursor)
  // Then
  const { url, options } = requestOf(fetch.mock.calls[0])
  assert.equal(url.pathname, '/api/admin/resource-pressure/summary/page')
  assert.deepEqual([...url.searchParams], [
    ['since', range.since], ['until', range.until], ['tier', 'pro'], ['resource', 'memory'], ['tenant_id', tenantId],
    ['limit', String(RESOURCE_PRESSURE_SUMMARY_PAGE_SIZE)], ['cursor', summaryCursor],
  ])
  assert.equal(RESOURCE_PRESSURE_SUMMARY_PAGE_SIZE, 20)
  assert.equal(options?.method, 'GET')
  assert.deepEqual(options?.headers, { Accept: 'application/json', Authorization: `Bearer ${pressureToken}` })
  assert.deepEqual(page, summaryPage)
  assert.equal(page.total_companies, 45)
  assert.equal(page.total_upgrades, 12)
})

test('the first summary page has no cursor and never carries episode-only filters', async (context) => {
  // Given
  const fetch = context.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) =>
    Response.json({ items: [], next_cursor: null, total_companies: 0, total_upgrades: 0 }))
  // When
  const page = await getResourcePressureSummaryPage({ ...everyFilter, tenantId: undefined }, null)
  await getResourcePressureSummaryPage({}, null)
  // Then
  assert.deepEqual([...requestOf(fetch.mock.calls[0]).url.searchParams], [
    ['since', range.since], ['until', range.until], ['tier', 'pro'], ['resource', 'memory'], ['limit', '20'],
  ])
  assert.deepEqual([...requestOf(fetch.mock.calls[1]).url.searchParams], [['limit', '20']])
  assert.deepEqual(page, { items: [], next_cursor: null, total_companies: 0, total_upgrades: 0 })
})

test('summary pages drop unknown keys and keep a null continuation on the last page', async (context) => {
  // Given
  context.mock.method(globalThis, 'fetch', async () => Response.json({
    items: [{ ...summaryRow, internal_note: 'x' }], next_cursor: null, total_companies: 1, total_upgrades: 1, scanned: 99,
  }))
  // When / Then
  assert.deepEqual(await getResourcePressureSummaryPage({}, null), { items: [summaryRow], next_cursor: null, total_companies: 1, total_upgrades: 1 })
})

for (const [name, body] of [
  ['a missing total', { ...summaryPage, total_companies: undefined }],
  ['a negative total', { ...summaryPage, total_companies: -1 }],
  ['a fractional total', { ...summaryPage, total_upgrades: 1.5 }],
  ['more upgrades than companies', { ...summaryPage, total_companies: 3, total_upgrades: 4 }],
  ['more rows than the page size', { ...summaryPage, items: Array.from({ length: 21 }, () => summaryRow) }],
  ['an empty cursor', { ...summaryPage, next_cursor: '' }],
  ['an oversized cursor', { ...summaryPage, next_cursor: 'x'.repeat(513) }],
  ['a continuation after an empty page', { ...summaryPage, items: [] }],
  ['an unknown suggested tier', { ...summaryPage, items: [{ ...summaryRow, suggested_tier: 'enterprise' }] }],
  ['a bare list', [summaryRow]],
] as const) test(`summary pages reject ${name}`, async (context) => {
  // Given
  context.mock.method(globalThis, 'fetch', async () => Response.json(body))
  // When / Then
  await assert.rejects(getResourcePressureSummaryPage({}, null), z.ZodError)
})

test('a summary page 403 surfaces its detail without a retry and cancellation reaches the transport', async (context) => {
  // Given
  const fetch = context.mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'Insufficient permissions' }, { status: 403 }))
  // When / Then
  await assert.rejects(getResourcePressureSummaryPage({}, null), (error) => error instanceof ApiError && error.status === 403 && error.message === 'Insufficient permissions')
  assert.equal(fetch.mock.callCount(), 1)
  const response = Promise.withResolvers<Response>()
  let signal: AbortSignal | null | undefined
  fetch.mock.mockImplementation((_url: RequestInfo | URL, options?: RequestInit) => { signal = options?.signal; return response.promise })
  const controller = new AbortController()
  const rejected = assert.rejects(getResourcePressureSummaryPage({}, null, controller.signal), (error) => error instanceof DOMException && error.name === 'AbortError')
  controller.abort()
  response.resolve(Response.json(summaryPage))
  await rejected
  assert.equal(signal?.aborted, true)
})

test('a platform-admin-only 403 surfaces its detail without a retry', async (context) => {
  // Given
  const fetch = context.mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'Insufficient permissions' }, { status: 403 }))
  // When / Then
  await assert.rejects(getResourcePressureSummary({}), (error) => error instanceof ApiError && error.status === 403 && error.message === 'Insufficient permissions')
  assert.equal(fetch.mock.callCount(), 1)
})

test('episode reads forward cancellation to the transport', async (context) => {
  // Given
  const response = Promise.withResolvers<Response>()
  let signal: AbortSignal | null | undefined
  context.mock.method(globalThis, 'fetch', (_url: RequestInfo | URL, options?: RequestInit) => {
    signal = options?.signal
    return response.promise
  })
  const controller = new AbortController()
  const pending = getResourcePressureEpisodes({}, null, controller.signal)
  const rejected = assert.rejects(pending, (error) => error instanceof DOMException && error.name === 'AbortError')
  // When
  controller.abort()
  response.resolve(Response.json({ items: [], next_cursor: null }))
  // Then
  await rejected
  assert.equal(signal?.aborted, true)
})

test('the export ticket is a bodiless POST that carries every episode filter and the bearer token', async (context) => {
  // Given
  ownPressureSession(context)
  const fetch = context.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json(exportTicket))
  // When
  const issued = await issueResourcePressureExportTicket({ ...everyFilter, tenantId: otherTenantId })
  // Then
  const { url, options } = requestOf(fetch.mock.calls[0])
  assert.equal(url.pathname, '/api/admin/resource-pressure/export-ticket')
  assert.deepEqual([...url.searchParams], [
    ['since', range.since], ['until', range.until], ['tier', 'pro'], ['resource', 'memory'], ['tenant_id', otherTenantId],
    ['agent_id', agentId], ['kind', 'oom_kill'], ['open_only', 'true'],
  ])
  assert.equal(options?.method, 'POST')
  assert.equal(options?.body, undefined)
  assert.deepEqual(options?.headers, { Accept: 'application/json', Authorization: `Bearer ${pressureToken}` })
  assert.deepEqual(issued, exportTicket)
})

test('an unfiltered export ticket has no query string and one request is all a click sends', async (context) => {
  // Given
  const fetch = context.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json(exportTicket))
  // When
  await issueResourcePressureExportTicket({})
  // Then
  assert.equal(fetch.mock.calls[0]?.arguments[0], '/api/admin/resource-pressure/export-ticket')
  assert.equal(fetch.mock.callCount(), 1)
})

for (const [name, body] of [
  ['an empty body', {}],
  ['a numeric ticket', { ...exportTicket, ticket: 1 }],
  ['an empty ticket', { ...exportTicket, ticket: '' }],
  ['an oversized ticket', { ...exportTicket, ticket: 'x'.repeat(129) }],
  ['a zero lifetime', { ...exportTicket, expires_in: 0 }],
  ['a fractional lifetime', { ...exportTicket, expires_in: 1.5 }],
  ['inline CSV', { ...exportTicket, csv: 'id\r\n' }],
] as const) test(`the export ticket rejects ${name}`, async (context) => {
  // Given
  context.mock.method(globalThis, 'fetch', async () => Response.json(body))
  // When / Then
  await assert.rejects(issueResourcePressureExportTicket({}), z.ZodError)
})

test('an export ticket failure keeps the server detail and is never replayed', async (context) => {
  // Given
  const fetch = context.mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'Export temporarily unavailable' }, { status: 503 }))
  // When / Then
  await assert.rejects(issueResourcePressureExportTicket({}), (error) => error instanceof ApiError && error.status === 503 && error.message === 'Export temporarily unavailable')
  assert.equal(fetch.mock.callCount(), 1)
})

test('export ticket requests forward cancellation to the transport', async (context) => {
  // Given
  const response = Promise.withResolvers<Response>()
  let signal: AbortSignal | null | undefined
  context.mock.method(globalThis, 'fetch', (_url: RequestInfo | URL, options?: RequestInit) => { signal = options?.signal; return response.promise })
  const controller = new AbortController()
  const rejected = assert.rejects(issueResourcePressureExportTicket({}, controller.signal), (error) => error instanceof DOMException && error.name === 'AbortError')
  // When
  controller.abort()
  response.resolve(Response.json(exportTicket))
  // Then
  await rejected
  assert.equal(signal?.aborted, true)
})

test('the download URL carries only the encoded ticket, never a token or a filter', () => {
  // When / Then
  assert.equal(resourcePressureDownloadUrl('opaque/+?'), '/api/admin/resource-pressure/download?ticket=opaque%2F%2B%3F')
})
