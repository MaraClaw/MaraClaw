import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { ZodError } from 'zod'

import { permissionCandidatesQuery } from '../src/lib/permission-candidates-query.ts'
import { assertForwardsCancellation } from './cancellation-fixture.ts'

const agentId = '5458ec51-a954-4306-8626-68e16921d95f'
const path = `/api/agents/${agentId}/permissions/candidates`
const person = {
  id: '47f8d9a9-17eb-4b58-a0e3-fbc6a00d18db', name: 'Dana Woods', username: 'Dana Woods', email: 'dana@example.test',
  title: null, avatar_url: null,
}

/** Answers the requests in turn and records each path and the signal it carried. */
function serve(context: TestContext, ...answers: unknown[]) {
  const requested: string[] = []
  const signals: (AbortSignal | null | undefined)[] = []
  context.mock.method(globalThis, 'fetch', async (url: string, init: RequestInit) => {
    signals.push(init.signal)
    return Response.json(answers[requested.push(url) - 1])
  })
  return { requested, signals }
}

test('each agent and trimmed search owns one cache entry under the agent', () => {
  const everyone = permissionCandidatesQuery(agentId, '')
  assert.deepEqual(permissionCandidatesQuery(agentId, '  dana ').queryKey, permissionCandidatesQuery(agentId, 'dana').queryKey)
  assert.notDeepEqual(everyone.queryKey, permissionCandidatesQuery(agentId, 'dana').queryKey)
  assert.notDeepEqual(everyone.queryKey, permissionCandidatesQuery('another-agent', '').queryKey)
  assert.deepEqual(everyone.queryKey.slice(0, 2), ['perm-candidates', agentId])
})

test('a page is read for its search from the position the previous page returned', async (context) => {
  // Given
  const { requested, signals } = serve(context, { items: [person], next_cursor: 'gAAAA_next+page/=' }, { items: [], next_cursor: null })
  const options = permissionCandidatesQuery(agentId, ' R&D ')
  const caller = new AbortController()
  // When
  const first = await options.queryFn({ pageParam: options.initialPageParam, signal: caller.signal })
  const following = options.getNextPageParam(first)
  assert.ok(following !== undefined)
  const last = await options.queryFn({ pageParam: following, signal: caller.signal })
  // Then
  assert.deepEqual(requested, [`${path}?limit=50&search=R%26D`, `${path}?limit=50&search=R%26D&cursor=gAAAA_next%2Bpage%2F%3D`])
  assert.deepEqual(first.items, [person])
  assert.equal(options.getNextPageParam(last), undefined)
  assertForwardsCancellation(signals, caller)
})

test('a page without people that continues is passed over, so it never reads as the end of the list', async (context) => {
  // Given
  const { requested } = serve(context,
    { items: [], next_cursor: 'second' }, { items: [], next_cursor: 'third' }, { items: [person], next_cursor: 'fourth' })
  // When
  const page = await permissionCandidatesQuery(agentId, '').queryFn({ pageParam: null, signal: new AbortController().signal })
  // Then
  assert.deepEqual(requested, [`${path}?limit=50`, `${path}?limit=50&cursor=second`, `${path}?limit=50&cursor=third`])
  assert.deepEqual(page, { items: [person], next_cursor: 'fourth' })
})

for (const answer of [{ users: [person], agents: [] }, { items: [person] }, { items: [{ ...person, name: null }], next_cursor: null }, { items: [], next_cursor: '' }]) {
  test(`a malformed page is refused ${JSON.stringify(answer).slice(0, 60)}`, async (context) => {
    serve(context, answer)
    await assert.rejects(permissionCandidatesQuery(agentId, '').queryFn({ pageParam: null, signal: new AbortController().signal }), ZodError)
  })
}
