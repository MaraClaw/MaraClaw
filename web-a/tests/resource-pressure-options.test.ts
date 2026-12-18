import assert from 'node:assert/strict'
import test from 'node:test'
import { QueryClient } from '@tanstack/react-query'
import { z } from 'zod'

import { resourcePressureSummaryPageOptions } from '../src/hooks/resource-pressure-options.ts'
import { summaryCursor, summaryPage, tenantId } from './resource-pressure-fixtures.ts'

const filters = { since: '2026-11-01T00:00:00.000Z', tier: 'pro', tenantId } as const
const otherFilters = { ...filters, tier: 'max' } as const

function summaryServer(context: import('node:test').TestContext) {
  return context.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json(summaryPage))
}

test('summary page keys tell the applied filters and the page position apart', () => {
  // When
  const first = resourcePressureSummaryPageOptions(filters, null).queryKey
  const second = resourcePressureSummaryPageOptions(filters, summaryCursor).queryKey
  const otherSecond = resourcePressureSummaryPageOptions(otherFilters, summaryCursor).queryKey
  // Then
  assert.deepEqual(first, ['admin-resource-pressure', 'summary-page', filters, null])
  assert.deepEqual(second, ['admin-resource-pressure', 'summary-page', filters, summaryCursor])
  assert.notDeepEqual(second, first)
  assert.notDeepEqual(otherSecond, second)
})

test('each filter set and position is read once and a return to it is served from the cache', async (context) => {
  // Given
  const fetch = summaryServer(context)
  const client = new QueryClient()
  context.after(() => client.clear())
  const read = (applied: typeof filters | typeof otherFilters, cursor: string | null) =>
    client.fetchQuery({ ...resourcePressureSummaryPageOptions(applied, cursor), staleTime: Infinity })
  // When: page 1, page 2, back to page 1, the same positions under other filters
  await read(filters, null)
  await read(filters, summaryCursor)
  await read(filters, null)
  const afterReturn = fetch.mock.callCount()
  await read(otherFilters, null)
  await read(otherFilters, summaryCursor)
  // Then
  assert.equal(afterReturn, 2)
  assert.equal(fetch.mock.callCount(), 4)
  assert.deepEqual(fetch.mock.calls.map((call) => new URL(String(call.arguments[0]), 'https://example.test').pathname), Array(4).fill('/api/admin/resource-pressure/summary/page'))
  assert.deepEqual(fetch.mock.calls.map((call) => new URL(String(call.arguments[0]), 'https://example.test').searchParams.get('cursor')), [null, summaryCursor, null, summaryCursor])
})

test('a page position under unsupported filters never reaches the cache or the engine', (context) => {
  // Given
  const fetch = summaryServer(context)
  // When / Then
  assert.throws(() => resourcePressureSummaryPageOptions({ tier: 'enterprise' } as never, null), z.ZodError)
  assert.equal(fetch.mock.callCount(), 0)
})

test('cancelling one page read aborts only that position and leaves the others running', async (context) => {
  // Given: the first page and the second page of one filter set, both in flight and never answered
  const signals = new Map<string, AbortSignal>()
  const started = new Map(['first', summaryCursor].map((position) => [position, Promise.withResolvers<void>()]))
  context.mock.method(globalThis, 'fetch', (url: RequestInfo | URL, options?: RequestInit) => {
    const position = new URL(String(url), 'https://example.test').searchParams.get('cursor') ?? 'first'
    const signal = options?.signal ?? new AbortController().signal
    signals.set(position, signal)
    started.get(position)?.resolve()
    return new Promise<Response>((_resolve, reject) => signal.addEventListener('abort', () => reject(signal.reason), { once: true }))
  })
  const client = new QueryClient()
  context.after(() => client.clear())
  const reads = [null, summaryCursor].map((cursor) => client.fetchQuery(resourcePressureSummaryPageOptions(filters, cursor)).catch((error: unknown) => error))
  await Promise.all([...started.values()].map((barrier) => barrier.promise))
  // When
  await client.cancelQueries({ queryKey: resourcePressureSummaryPageOptions(filters, summaryCursor).queryKey, exact: true })
  // Then
  assert.equal(signals.get(summaryCursor)?.aborted, true)
  assert.equal(signals.get('first')?.aborted, false)
  await client.cancelQueries()
  assert.equal(signals.get('first')?.aborted, true)
  await Promise.all(reads)
})
