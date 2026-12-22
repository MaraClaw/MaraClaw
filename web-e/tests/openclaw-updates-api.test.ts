import assert from 'node:assert/strict'
import { test } from 'node:test'
import { ZodError } from 'zod'

import { authSession } from '../src/lib/auth-session.ts'
import { ApiError, StaleSessionError } from '../src/lib/http.ts'
import { getAgentOpenClawUpdate, getOpenClawUpdatePage, upgradeAgentOpenClaw } from '../src/lib/openclaw-updates-api.ts'
import { agentId, notice, run, update } from './openclaw-update-fixture.ts'
import { assertForwardsCancellation } from './cancellation-fixture.ts'

const agents = [{ agent_id: agentId, name: 'Helper', avatar_url: '/api/avatars/helper', status: 'stopped', update }]

test('a notice page parses the notice, its agents and the continuation, and encodes the cursor it sends', async (t) => {
  // Given
  const page = { notice, agents, next_cursor: 'gAAAA-_==' }
  const paths: (RequestInfo | URL)[] = []
  t.mock.method(globalThis, 'fetch', async (input: RequestInfo | URL) => { paths.push(input); return Response.json(page) })
  // When
  const first = await getOpenClawUpdatePage(notice.id, null)
  const next = await getOpenClawUpdatePage(notice.id, 'gAAAA-_==')
  // Then
  assert.deepEqual(paths, [
    `/api/openclaw-updates/${notice.id}/page?limit=50`,
    `/api/openclaw-updates/${notice.id}/page?limit=50&cursor=gAAAA-_%3D%3D`,
  ])
  assert.deepEqual([first, next], [page, page])
})

test('the last notice page has a null continuation and an empty page is still a valid result', async (t) => {
  // Given
  const last = { notice, agents: [], next_cursor: null }
  t.mock.method(globalThis, 'fetch', async () => Response.json(last))
  // When / Then
  assert.deepEqual(await getOpenClawUpdatePage(notice.id, 'gAAAA'), last)
})

test('a notice page request preserves the owner and cancellation', async (t) => {
  // Given
  const controller = new AbortController()
  let request: RequestInit | undefined
  t.mock.method(globalThis, 'fetch', async (_input: RequestInfo | URL, init?: RequestInit) => {
    request = init; return Response.json({ notice, agents, next_cursor: null })
  })
  // When
  await getOpenClawUpdatePage(notice.id, null, { owner: authSession.capture(), signal: controller.signal })
  // Then
  assertForwardsCancellation([request?.signal], controller)
})

for (const invalid of [
  { notice, agents },
  { notice, agents, next_cursor: '' },
  { notice, agents, next_cursor: 7 },
  { notice, agents: [{ ...agents[0], agent_id: 'invalid' }], next_cursor: null },
  { notice, agents: [{ ...agents[0], update: { ...update, can_upgrade: 'yes' } }], next_cursor: null },
  { notice: { ...notice, created_at: 'yesterday' }, agents, next_cursor: null },
  { notice: { ...notice, id: agentId }, agents, next_cursor: null },
]) {
  test(`a malformed notice page fails closed at the client boundary: ${JSON.stringify(invalid)}`, async (t) => {
    // Given
    t.mock.method(globalThis, 'fetch', async () => Response.json(invalid))
    // When / Then
    await assert.rejects(getOpenClawUpdatePage(notice.id, null), ZodError)
  })
}

test('status requests preserve owner and cancellation and accept a null notice and run', async (t) => {
  // Given
  const controller = new AbortController()
  let request: RequestInit | undefined
  const empty = { notice: null, run: null, required: false, can_upgrade: false }
  t.mock.method(globalThis, 'fetch', async (_input: RequestInfo | URL, init?: RequestInit) => { request = init; return Response.json(empty) })
  // When
  const result = await getAgentOpenClawUpdate(agentId, { owner: authSession.capture(), signal: controller.signal })
  // Then
  assert.deepEqual(result, empty)
  assertForwardsCancellation([request?.signal], controller)
})

for (const status of [200, 202]) {
  test(`explicit upgrade parses a ${status} run response and sends only notice_id`, async (t) => {
    // Given
    let path: RequestInfo | URL | undefined
    let request: RequestInit | undefined
    t.mock.method(globalThis, 'fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
      path = input; request = init; return Response.json(run, { status })
    })
    // When
    const result = await upgradeAgentOpenClaw(agentId, notice.id)
    // Then
    assert.equal(path, `/api/agents/${agentId}/openclaw-update`)
    assert.equal(request?.method, 'POST')
    assert.equal(request?.body, JSON.stringify({ notice_id: notice.id }))
    assert.deepEqual(result, run)
  })
}

for (const invalid of [
  { ...update, run: { ...run, state: 'restarting' } },
  { ...update, required: 'true' },
  { ...update, notice: { ...notice, id: 'invalid' } },
  { ...update, notice: { ...notice, created_at: 'yesterday' } },
  { ...update, run: { ...run, failure_code: 42 } },
]) {
  test(`malformed status fails closed at the client boundary: ${JSON.stringify(invalid)}`, async (t) => {
    // Given
    t.mock.method(globalThis, 'fetch', async () => Response.json(invalid))
    // When / Then
    await assert.rejects(getAgentOpenClawUpdate(agentId), ZodError)
  })
}

for (const [status, code] of [[423, 'openclaw_update_required'], [409, 'openclaw_update_in_progress']] as const) {
  test(`upgrade preserves actionable ${status} machine details`, async (t) => {
    // Given
    const detail = { code, notice_id: notice.id }
    t.mock.method(globalThis, 'fetch', async () => Response.json({ detail }, { status }))
    // When / Then
    await assert.rejects(upgradeAgentOpenClaw(agentId, notice.id), (error: unknown) => {
      assert.ok(error instanceof ApiError)
      assert.equal(error.status, status)
      assert.deepEqual(error.detail, detail)
      return true
    })
  })
}

test('retired status response cannot be read by a replacement session', async (t) => {
  // Given
  const response = Promise.withResolvers<Response>()
  t.mock.method(globalThis, 'fetch', () => response.promise)
  const request = getAgentOpenClawUpdate(agentId, { owner: authSession.capture() })
  // When
  authSession.logout(authSession.capture())
  response.resolve(Response.json(update))
  // Then
  await assert.rejects(request, StaleSessionError)
})

test('aborted status response cannot release the gate even if fetch resolves', async (t) => {
  // Given
  const controller = new AbortController()
  t.mock.method(globalThis, 'fetch', async () => { controller.abort(); return Response.json(update) })
  // When / Then
  await assert.rejects(getAgentOpenClawUpdate(agentId, { signal: controller.signal }), { name: 'AbortError' })
})

test('a retired session cannot read a notice page response', async (t) => {
  // Given
  const response = Promise.withResolvers<Response>()
  t.mock.method(globalThis, 'fetch', () => response.promise)
  const request = getOpenClawUpdatePage(notice.id, 'gAAAA', { owner: authSession.capture() })
  // When
  authSession.logout(authSession.capture())
  response.resolve(Response.json({ notice, agents, next_cursor: null }))
  // Then
  await assert.rejects(request, StaleSessionError)
})
