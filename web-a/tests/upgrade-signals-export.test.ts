import assert from 'node:assert/strict'
import test from 'node:test'

import { resourcePressureDownloadUrl } from '../src/lib/resource-pressure-api.ts'
import {
  createResourcePressureExporter, downloadResourcePressureCsv, resourcePressureExportView as exportView,
} from '../src/pages/upgrade-signals-export.ts'
import { agentId, exportTicket, otherTenantId, ownPressureSession, tenantId } from './resource-pressure-fixtures.ts'
import { ownDownloadDocument } from './roster-export-fixtures.ts'

const since = '2026-11-01T00:00:00.000Z'
const alpha = { since, tenantId } as const
const beta = { since, tenantId: otherTenantId, agentId, kind: 'oom_kill', openOnly: true } as const

function open(context: import('node:test').TestContext, filters: typeof alpha | typeof beta = alpha) {
  const policy = ownPressureSession(context)
  const exporter = createResourcePressureExporter(policy, policy.capture())
  const disconnect = exporter.visit(exportView(filters))
  context.after(() => disconnect())
  return { policy, exporter, disconnect }
}

function requestOf(call: { arguments: [RequestInfo | URL, RequestInit?] } | undefined) {
  const [url, options] = call?.arguments ?? []
  return { url: new URL(String(url), 'https://example.test'), options }
}

test('a click issues one ticket for the filters it was made under and hands it to the browser', async (context) => {
  // Given
  const { exporter } = open(context, beta)
  const fetch = context.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _options?: RequestInit) => Response.json(exportTicket))
  const statuses: string[] = []
  exporter.subscribe(() => statuses.push(exporter.getSnapshot().status))
  const downloads: string[] = []
  // When
  await exporter.run(beta, (ticket) => { downloads.push(ticket) })
  // Then
  const { url, options } = requestOf(fetch.mock.calls[0])
  assert.equal(options?.method, 'POST')
  assert.equal(url.pathname, '/api/admin/resource-pressure/export-ticket')
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    since, tenant_id: otherTenantId, agent_id: agentId, kind: 'oom_kill', open_only: 'true',
  })
  assert.deepEqual(downloads, [exportTicket.ticket])
  assert.deepEqual(statuses, ['pending', 'started'])
  assert.equal(fetch.mock.callCount(), 1)
})

test('by default the ticket becomes a native download link and no Blob or object URL is built', async (context) => {
  // Given
  const { exporter } = open(context)
  const { anchor, events } = ownDownloadDocument(context, false)
  context.mock.method(globalThis, 'fetch', async () => Response.json({ ...exportTicket, ticket: 'opaque/+?' }))
  // When
  await exporter.run(alpha)
  // Then
  assert.equal(anchor.href, '/api/admin/resource-pressure/download?ticket=opaque%2F%2B%3F')
  assert.equal(anchor.href, resourcePressureDownloadUrl('opaque/+?'))
  assert.deepEqual(events, ['append', 'click', 'remove'])
  assert.equal(exporter.getSnapshot().status, 'started')
})

for (const fail of [false, true]) test(`the native link carries the filename, no referrer and is removed on ${fail ? 'failure' : 'success'}`, (context) => {
  // Given
  const { anchor, events } = ownDownloadDocument(context, fail)
  // When
  if (fail) assert.throws(() => downloadResourcePressureCsv('opaque/+?'), /Download failed/)
  else downloadResourcePressureCsv('opaque/+?')
  // Then
  assert.deepEqual(events, ['append', 'click', 'remove'])
  assert.equal(anchor.download, 'resource-pressure-episodes.csv')
  assert.equal(anchor.referrerPolicy, 'no-referrer')
  assert.deepEqual([...new URL(anchor.href, 'https://example.test').searchParams], [['ticket', 'opaque/+?']])
})

test('a second click while the ticket is pending sends nothing and the first still downloads once', async (context) => {
  // Given
  const { exporter } = open(context)
  const deferred = Promise.withResolvers<Response>()
  const fetch = context.mock.method(globalThis, 'fetch', () => deferred.promise)
  const downloads: string[] = []
  // When
  const first = exporter.run(alpha, (ticket) => { downloads.push(ticket) })
  const second = exporter.run(alpha, (ticket) => { downloads.push(ticket) })
  deferred.resolve(Response.json(exportTicket))
  await Promise.all([first, second])
  // Then
  assert.equal(fetch.mock.callCount(), 1)
  assert.deepEqual(downloads, [exportTicket.ticket])
})

for (const retirement of ['filters A-B-A', 'session replaced', 'sign out', 'unmount']) for (const status of [200, 403]) {
  test(`a retired export ${status} has no effect after ${retirement}, even if the transport ignores the abort`, async (context) => {
    // Given
    const { policy, exporter, disconnect } = open(context)
    let reconnect = disconnect
    const deferred = Promise.withResolvers<Response>()
    context.mock.method(globalThis, 'fetch', () => deferred.promise)
    if (retirement === 'filters A-B-A' || retirement === 'unmount') context.mock.method(AbortController.prototype, 'abort', () => undefined)
    const downloads: string[] = []
    const pending = exporter.run(alpha, (ticket) => { downloads.push(ticket) })
    // When
    if (retirement === 'session replaced') policy.replace('synthetic-pressure-token')
    else if (retirement === 'sign out') policy.logout()
    else {
      disconnect()
      if (retirement === 'filters A-B-A') {
        exporter.visit(exportView(beta))()
        reconnect = exporter.visit(exportView(alpha))
        context.after(() => reconnect())
      }
    }
    const current = exporter.getSnapshot()
    assert.equal(current.status, 'idle')
    deferred.resolve(Response.json(status === 200 ? exportTicket : { detail: 'Retired error' }, { status }))
    await pending
    // Then
    assert.deepEqual(downloads, [])
    assert.strictEqual(exporter.getSnapshot(), current)
  })
}

test('a new view exports on its own while the request of the view it replaced is still in flight', async (context) => {
  // Given
  const { exporter } = open(context)
  context.mock.method(AbortController.prototype, 'abort', () => undefined)
  const replies = [Promise.withResolvers<Response>(), Promise.withResolvers<Response>()]
  let issued = 0
  const fetch = context.mock.method(globalThis, 'fetch', (_url: RequestInfo | URL, _options?: RequestInit) =>
    replies[issued++]?.promise ?? Promise.reject(new Error('Unexpected request')))
  const downloads: string[] = []
  const stale = exporter.run(alpha, (ticket) => { downloads.push(ticket) })
  // When: the operator edits the filters and exports again before the first ticket arrives
  exporter.visit(exportView(beta))
  const fresh = exporter.run(beta, (ticket) => { downloads.push(ticket) })
  replies[0]?.resolve(Response.json({ ...exportTicket, ticket: 'stale' }))
  await stale
  // Then: the stale ticket neither downloads nor settles the new view's pending state
  assert.deepEqual(downloads, [])
  assert.equal(exporter.getSnapshot().status, 'pending')
  replies[1]?.resolve(Response.json({ ...exportTicket, ticket: 'fresh' }))
  await fresh
  assert.deepEqual(downloads, ['fresh'])
  assert.equal(exporter.getSnapshot().status, 'started')
  assert.deepEqual(fetch.mock.calls.map((call) => requestOf(call).url.searchParams.get('tenant_id')), [tenantId, otherTenantId])
})

for (const failure of ['http', 'schema', 'click']) test(`a ${failure} failure clears pending, is not replayed and the next click starts over`, async (context) => {
  // Given
  const { exporter } = open(context)
  let issued = 0
  const fetch = context.mock.method(globalThis, 'fetch', async () => {
    issued++
    if (failure === 'http' && issued === 1) return Response.json({ detail: 'Export unavailable' }, { status: 503 })
    if (failure === 'schema' && issued === 1) return Response.json({ ticket: 4, expires_in: 60 })
    return Response.json({ ...exportTicket, ticket: `ticket-${issued}` })
  })
  const downloads: string[] = []
  // When
  await exporter.run(alpha, (ticket) => { downloads.push(ticket); if (failure === 'click' && downloads.length === 1) throw new Error('Download failed') })
  // Then
  assert.equal(fetch.mock.callCount(), 1)
  assert.deepEqual(exporter.getSnapshot(), { status: 'failed', detail: failure === 'http' ? 'Export unavailable' : null })
  // When: the operator clicks again
  await exporter.run(alpha, (ticket) => { downloads.push(ticket) })
  // Then
  assert.deepEqual(downloads, failure === 'click' ? ['ticket-1', 'ticket-2'] : ['ticket-2'])
  assert.equal(exporter.getSnapshot().status, 'started')
})
