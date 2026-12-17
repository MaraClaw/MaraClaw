import assert from 'node:assert/strict'
import { test } from 'node:test'
import { ZodError } from 'zod'

import { listAgentApprovalPage, resolveAgentApproval } from '../src/lib/agent-approvals-api.ts'
import { authSession } from '../src/lib/auth-session.ts'
import { ApiError, StaleSessionError } from '../src/lib/http.ts'
import { assertForwardsCancellation } from './cancellation-fixture.ts'

const wire = {
  id: 'approval-1', agent_id: 'agent-1', action_type: 'send_email', status: 'approved',
  created_at: '2030-01-01T12:00:00+00:00', resolved_at: '2030-01-01T12:05:00+00:00', resolved_by: 'reviewer-1',
  execution_outcome: 'unknown', details: { recipient: 'private@example.test', body: 'private arguments' },
}
const item = {
  id: wire.id, action_type: wire.action_type, status: wire.status, created_at: wire.created_at,
  resolved_at: wire.resolved_at, execution_outcome: wire.execution_outcome,
}
const page = { items: [wire], next_cursor: 'opaque+/=? older' }
const resolved = { id: 'approval-2', status: 'approved', resolved_at: '2030-01-01T12:05:00+00:00', execution_outcome: 'succeeded' }

const requests = [
  { name: 'defaults', request: {}, query: [['limit', '25']] },
  {
    name: 'cursor and status',
    request: { limit: 1, cursor: 'opaque+/=? older', statusFilter: 'approved' },
    query: [['limit', '1'], ['cursor', 'opaque+/=? older'], ['status_filter', 'approved']],
  },
  { name: 'no cursor, pending', request: { limit: 100, cursor: null, statusFilter: 'pending' }, query: [['limit', '100'], ['status_filter', 'pending']] },
] as const

for (const { name, request, query } of requests) {
  test(`approval pages send only the options that are set: ${name}`, async (context) => {
    // Given
    const caller = new AbortController()
    const forwarded: (AbortSignal | null | undefined)[] = []
    context.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
      const url = new URL(path, 'https://fixture.test')
      assert.equal(url.pathname, '/api/agents/agent%2Fone/approvals/page')
      assert.deepEqual([...url.searchParams], query)
      assert.equal(init.method, 'GET')
      assert.equal(init.body, undefined)
      assert.equal(init.cache, 'no-store')
      forwarded.push(init.signal)
      return Response.json(page)
    })
    // When
    const result = await listAgentApprovalPage('agent/one', { ...request, signal: caller.signal, owner: authSession.capture() })
    // Then
    assert.deepEqual(result, { items: [item], next_cursor: page.next_cursor })
    assertForwardsCancellation(forwarded, caller)
  })
}

for (const execution_outcome of ['not_dispatched', 'unknown', 'succeeded', 'failed', null]) {
  test(`approval pages carry execution outcome ${String(execution_outcome)} for approved, pending and rejected rows`, async (context) => {
    // Given
    const rows = ['approved', 'pending', 'rejected'].map((status, index) => ({ ...wire, id: `row-${index}`, status, execution_outcome }))
    context.mock.method(globalThis, 'fetch', async () => Response.json({ items: rows, next_cursor: null }))
    // When
    const result = await listAgentApprovalPage('agent')
    // Then
    assert.deepEqual(result.items.map((row) => row.execution_outcome), [execution_outcome, execution_outcome, execution_outcome])
  })
}

test('approval pages never retain the private arguments, reviewer or extra fields of a row', async (context) => {
  // Given
  context.mock.method(globalThis, 'fetch', async () => Response.json({ items: [wire], next_cursor: null, debug: 'private' }))
  // When
  const result = await listAgentApprovalPage('agent')
  // Then
  assert.deepEqual(result, { items: [item], next_cursor: null })
  assert.ok(!JSON.stringify(result).includes('private'))
})

test('approval pages accept missing times as null', async (context) => {
  // Given
  const row = { ...wire, status: 'pending', created_at: null, resolved_at: null, resolved_by: null, execution_outcome: null }
  context.mock.method(globalThis, 'fetch', async () => Response.json({ items: [row], next_cursor: null }))
  // When
  const result = await listAgentApprovalPage('agent')
  // Then
  assert.deepEqual(result.items[0], { id: row.id, action_type: row.action_type, status: 'pending', created_at: null, resolved_at: null, execution_outcome: null })
})

for (const malformed of [
  {}, { items: null, next_cursor: null }, { items: [] }, { items: [], next_cursor: 1 }, { items: [], next_cursor: '' },
  ...[
    { ...wire, id: 1 }, { ...wire, id: '' }, { ...wire, action_type: null }, { ...wire, status: null }, { ...wire, status: 'succeeded' },
    { ...wire, created_at: 42 }, { ...wire, resolved_at: {} }, { ...wire, execution_outcome: 'done' },
    { ...wire, execution_outcome: undefined }, { ...wire, execution_outcome: 1 },
  ].map((row) => ({ items: [row], next_cursor: null })),
  { items: Array.from({ length: 101 }, () => wire), next_cursor: null },
]) {
  test(`approval pages reject malformed projection ${JSON.stringify(malformed).slice(0, 90)}`, async (context) => {
    // Given
    context.mock.method(globalThis, 'fetch', async () => Response.json(malformed))
    // When
    const result = listAgentApprovalPage('agent')
    // Then
    await assert.rejects(result, ZodError)
  })
}

for (const limit of [0, 101, 1.5, Number.NaN]) {
  test(`approval pages reject invalid limit ${limit} before I/O`, (context) => {
    // Given
    const fetch = context.mock.method(globalThis, 'fetch')
    // When / Then
    assert.throws(() => listAgentApprovalPage('agent', { limit }), ZodError)
    assert.equal(fetch.mock.callCount(), 0)
  })
}

for (const status of [400, 401, 403, 404, 422, 503]) {
  test(`approval pages preserve HTTP ${status} for authorization, restart and retry handling`, async (context) => {
    // Given
    context.mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'private server detail' }, { status }))
    // When
    const result = listAgentApprovalPage('agent')
    // Then
    await assert.rejects(result, (error: unknown) => error instanceof ApiError && error.status === status)
  })
}

test('approval pages discard an aborted response', async (context) => {
  // Given
  const controller = new AbortController()
  context.mock.method(globalThis, 'fetch', async () => { controller.abort(); return Response.json(page) })
  // When
  const result = listAgentApprovalPage('agent', { signal: controller.signal })
  // Then
  await assert.rejects(result, { name: 'AbortError' })
})

test('approval pages reject retired ownership after response body consumption', async (context) => {
  // Given
  const owner = authSession.capture()
  const response = Response.json(page)
  context.mock.method(response, 'text', async () => {
    authSession.logout(owner)
    return JSON.stringify(page)
  })
  context.mock.method(globalThis, 'fetch', async () => response)
  // When
  const result = listAgentApprovalPage('agent', { owner })
  // Then
  await assert.rejects(result, StaleSessionError)
})

for (const [action, execution_outcome] of [['approve', 'succeeded'], ['reject', null]] as const) {
  test(`resolving ${action} posts only the action and returns the stored outcome`, async (context) => {
    // Given
    context.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
      const url = new URL(path, 'https://fixture.test')
      assert.equal(url.pathname, '/api/agents/agent%2Fone/approvals/approval%2Ftwo/resolve')
      assert.equal(url.search, '')
      assert.equal(init.method, 'POST')
      assert.deepEqual(JSON.parse(String(init.body)), { action })
      return Response.json({ ...resolved, execution_outcome, tool_output: 'private output' })
    })
    // When
    const result = await resolveAgentApproval('agent/one', 'approval/two', action)
    // Then
    assert.deepEqual(result, { ...resolved, execution_outcome })
  })
}

for (const malformed of [{}, { ...resolved, execution_outcome: undefined }, { ...resolved, execution_outcome: 'done' }, { ...resolved, status: 'failed' }, { ...resolved, id: 2 }]) {
  test(`resolving rejects malformed answer ${JSON.stringify(malformed)}`, async (context) => {
    // Given
    context.mock.method(globalThis, 'fetch', async () => Response.json(malformed))
    // When
    const result = resolveAgentApproval('agent', 'approval', 'approve')
    // Then
    await assert.rejects(result, ZodError)
  })
}

test('resolving preserves a refusal for the caller to refresh from', async (context) => {
  // Given
  context.mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'Approval already resolved' }, { status: 400 }))
  // When
  const result = resolveAgentApproval('agent', 'approval', 'reject')
  // Then
  await assert.rejects(result, (error: unknown) => error instanceof ApiError && error.status === 400)
})

test('the workspace facade no longer offers a whole-history approval read or a decision that discards the stored outcome', async () => {
  // Given / When
  const facade = await import('../src/lib/workspace-api.ts')
  // Then
  assert.equal('listAgentApprovals' in facade, false)
  assert.equal('resolveAgentApproval' in facade, false)
})
