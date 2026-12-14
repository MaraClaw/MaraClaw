import assert from 'node:assert/strict'
import { test } from 'node:test'
import { MutationObserver } from '@tanstack/react-query'

import { agentUpdateKey, agentUpdateOptions, updateDetailPageKey, updateDetailPageOptions, upgradeOpenClawOptions } from '../src/hooks/openclaw-update-options.ts'
import { fenceMutationOptions, RetiredWorkspaceError } from '../src/hooks/session-query-scope.ts'
import { ApiError } from '../src/lib/http.ts'
import { updateWorkGate } from '../src/lib/openclaw-update-policy.ts'
import type { OpenClawRun } from '../src/lib/openclaw-updates-api.ts'
import { agentId, fixture, notice, run, update } from './openclaw-update-fixture.ts'
import { assertBackedOff, focusRefetch, pageVisibility, pollInterval, throttled } from './poll-fixture.ts'

const page = (state: OpenClawRun['state'] | null, nextCursor: string | null) => ({
  notice, agents: [{ agent_id: agentId, name: 'Assistant', status: 'running', update: { ...update, run: state && { ...run, state } } }],
  next_cursor: nextCursor,
})
test('explicit Upgrade immediately caches an active run and blocks even optional work', async (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  client.setQueryData(agentUpdateKey(agentId), { ...update, required: false })
  t.mock.method(globalThis, 'fetch', async () => Response.json(run, { status: 202 }))
  const observer = new MutationObserver(client, fenceMutationOptions(scope, upgradeOpenClawOptions(scope, agentId)))
  // When
  await observer.mutate(notice.id)
  // Then
  const status = client.getQueryData< typeof update >(agentUpdateKey(agentId))
  assert.deepEqual(status?.run, run)
  assert.equal(updateWorkGate({ update: status, error: false, submitting: false }), 'upgrading')
  assert.equal(client.getQueryState(agentUpdateKey(agentId))?.isInvalidated, true)
})

for (const state of ['failed', 'succeeded'] as const) {
  test(`terminal ${state} status refreshes related caches and uses authoritative required flag`, async (t) => {
    // Given
    const { client, scope } = fixture()
    t.after(() => client.clear())
    client.setQueryData(agentUpdateKey(agentId), { ...update, run })
    client.setQueryData(['agent', agentId], { status: 'running' })
    client.setQueryData(['agents'], [])
    client.setQueryData(updateDetailPageKey(notice.id, null), page(null, 'next'))
    client.setQueryData(updateDetailPageKey(notice.id, 'next'), page(null, null))
    const terminal = { ...update, required: state === 'failed', run: { ...run, state, failure_code: state === 'failed' ? 'sandbox_unavailable' : null } }
    t.mock.method(globalThis, 'fetch', async () => Response.json(terminal))
    // When
    const result = await client.fetchQuery(agentUpdateOptions(scope, agentId))
    // Then
    assert.equal(updateWorkGate({ update: result, error: false, submitting: false }), state === 'failed' ? 'required' : 'open')
    for (const key of [['agent', agentId], ['agents'], updateDetailPageKey(notice.id, null), updateDetailPageKey(notice.id, 'next')]) {
      assert.equal(client.getQueryState(key)?.isInvalidated, true)
    }
    assert.deepEqual(client.getQueryData(agentUpdateKey(agentId)), terminal)
  })
}

test('a failed Upgrade retains the notice and requires an authoritative status refresh', async (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  client.setQueryData(agentUpdateKey(agentId), update)
  t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: { code: 'openclaw_update_in_progress' } }, { status: 409 }))
  const observer = new MutationObserver(client, fenceMutationOptions(scope, upgradeOpenClawOptions(scope, agentId)))
  // When / Then
  await assert.rejects(observer.mutate(notice.id), ApiError)
  assert.deepEqual(client.getQueryData(agentUpdateKey(agentId)), update)
  assert.equal(client.getQueryState(agentUpdateKey(agentId))?.isInvalidated, true)
})

test('an older status request cannot overwrite the Upgrade run response', async (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  client.setQueryData(agentUpdateKey(agentId), update)
  const oldResponse = Promise.withResolvers<Response>()
  const started = Promise.withResolvers<void>()
  let oldSignal: AbortSignal | null | undefined
  t.mock.method(globalThis, 'fetch', (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === 'POST') return Promise.resolve(Response.json(run, { status: 202 }))
    oldSignal = init?.signal
    started.resolve()
    return oldResponse.promise
  })
  const oldPoll = client.fetchQuery(agentUpdateOptions(scope, agentId)).catch((error: unknown) => error)
  await started.promise
  const observer = new MutationObserver(client, fenceMutationOptions(scope, upgradeOpenClawOptions(scope, agentId)))
  // When
  await observer.mutate(notice.id)
  oldResponse.resolve(Response.json({ ...update, required: false }))
  // Then
  await oldPoll
  assert.equal(oldSignal?.aborted, true)
  assert.deepEqual(client.getQueryData(agentUpdateKey(agentId)), { ...update, run })
})

test('a retired session cannot install an Upgrade completion or invalidate a new workspace', async (t) => {
  // Given
  const { client, scope, replace } = fixture()
  t.after(() => client.clear())
  client.setQueryData(agentUpdateKey(agentId), update)
  const response = Promise.withResolvers<Response>()
  const started = Promise.withResolvers<void>()
  t.mock.method(globalThis, 'fetch', () => { started.resolve(); return response.promise })
  const observer = new MutationObserver(client, fenceMutationOptions(scope, upgradeOpenClawOptions(scope, agentId)))
  const rejected = assert.rejects(observer.mutate(notice.id))
  await started.promise
  // When
  replace()
  response.resolve(Response.json(run))
  await rejected
  // Then
  assert.deepEqual(client.getQueryData(agentUpdateKey(agentId)), update)
  assert.equal(client.getQueryState(agentUpdateKey(agentId))?.isInvalidated, false)
})

test('a status poll retired before completion cannot refresh agent caches', async (t) => {
  // Given
  const { client, scope, replace } = fixture()
  t.after(() => client.clear())
  client.setQueryData(['agent', agentId], { status: 'running' })
  const response = Promise.withResolvers<Response>()
  t.mock.method(globalThis, 'fetch', () => response.promise)
  const rejected = assert.rejects(client.fetchQuery(agentUpdateOptions(scope, agentId)))
  // When
  replace()
  response.resolve(Response.json({ ...update, required: false, run: { ...run, state: 'succeeded' } }))
  await rejected
  // Then
  assert.equal(client.getQueryData(agentUpdateKey(agentId)), undefined)
  assert.equal(client.getQueryState(['agent', agentId])?.isInvalidated, false)
  assert.throws(scope.assertCurrent, RetiredWorkspaceError)
})

for (const [name, status, cadence] of [['no run', null, 30_000], ['an active run', 'pending', 1500], ['a finished run', 'succeeded', 30_000]] as const) {
  test(`update status polls every ${cadence} ms with ${name} and never in a background tab`, (t) => {
    // Given
    const { client, scope } = fixture()
    t.after(() => client.clear())
    const options = agentUpdateOptions(scope, agentId)
    client.setQueryData(agentUpdateKey(agentId), { ...update, run: status && { ...run, state: status } })
    // When / Then
    assert.equal(pollInterval(client, options), cadence)
    assert.equal('refetchIntervalInBackground' in options, false)
    assert.equal(options.refetchOnWindowFocus, true)
    assert.equal(options.staleTime, 0)
  })
}

test('a hidden page stops the update poll and a visible one restores its cadence', (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  const page = pageVisibility(t, 'hidden')
  const options = agentUpdateOptions(scope, agentId)
  client.setQueryData(agentUpdateKey(agentId), { ...update, run })
  // When / Then
  assert.equal(pollInterval(client, options), false)
  page.show()
  assert.equal(pollInterval(client, options), 1500)
})

test('an outage backs the update poll off with every failed read and the first success restores its cadence', async (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  let healthy = false
  t.mock.method(globalThis, 'fetch', async () => healthy ? Response.json({ ...update, run }) : throttled(503))
  const options = agentUpdateOptions(scope, agentId)
  client.setQueryData(agentUpdateKey(agentId), { ...update, run })
  assert.equal(pollInterval(client, options), 1500)
  // When / Then
  for (const ceiling of [3000, 6000, 12_000, 24_000, 48_000, 60_000, 60_000]) {
    await assert.rejects(client.fetchQuery(options), ApiError)
    assertBackedOff(pollInterval(client, options), ceiling)
  }
  healthy = true
  await client.fetchQuery(options)
  assert.equal(pollInterval(client, options), 1500)
})

test('a Retry-After on the failed update read holds the poll back for that long, but never past the ceiling', async (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  t.mock.method(globalThis, 'fetch', async () => throttled(429, '90'))
  const options = agentUpdateOptions(scope, agentId)
  client.setQueryData(agentUpdateKey(agentId), { ...update, run })
  assert.equal(pollInterval(client, options), 1500)
  // When
  await assert.rejects(client.fetchQuery(options), (error: unknown) => error instanceof ApiError && error.retryAfterMs === 90_000)
  // Then
  assert.equal(pollInterval(client, options), 60_000)
})

for (const [name, state, cadence] of [['no run', null, false], ['an active run', 'cutover', 1500], ['a finished run', 'failed', false]] as const) {
  test(`a notice page ${cadence ? 'polls every 1500 ms' : 'stops polling'} with ${name} and refetches on focus`, (t) => {
    // Given
    const { client, scope } = fixture()
    t.after(() => client.clear())
    const options = updateDetailPageOptions(scope, notice.id, null)
    client.setQueryData(updateDetailPageKey(notice.id, null), page(state, null))
    // When / Then
    assert.equal(pollInterval(client, options), cadence)
    assert.equal(focusRefetch(client, options), 'always')
    assert.equal('refetchIntervalInBackground' in options, false)
  })
}

test('each notice page is cached under its own key and only its own agents decide its poll', (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  const first = updateDetailPageOptions(scope, notice.id, null)
  const second = updateDetailPageOptions(scope, notice.id, 'next')
  client.setQueryData(updateDetailPageKey(notice.id, null), page('pending', 'next'))
  client.setQueryData(updateDetailPageKey(notice.id, 'next'), page(null, null))
  // When / Then
  assert.notDeepEqual(first.queryKey, second.queryKey)
  assert.deepEqual(first.queryKey.slice(0, 2), second.queryKey.slice(0, 2))
  assert.equal(pollInterval(client, first), 1500)
  assert.equal(pollInterval(client, second), false)
  assert.equal(client.getQueryCache().findAll({ queryKey: ['openclaw-update-detail', notice.id] }).length, 2)
})

test('a page left behind is refetched when it is shown again instead of trusting its old snapshot', (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  // When
  const options = updateDetailPageOptions(scope, notice.id, 'next')
  // Then
  assert.equal(options.staleTime, 0)
})

test('a notice page request names its cursor and is aborted when its query is cancelled', async (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  const started = Promise.withResolvers<void>()
  let seen: { path: RequestInfo | URL, signal: AbortSignal | null | undefined } | undefined
  t.mock.method(globalThis, 'fetch', (input: RequestInfo | URL, init?: RequestInit) => {
    seen = { path: input, signal: init?.signal }
    started.resolve()
    return new Promise<Response>(() => undefined)
  })
  const options = updateDetailPageOptions(scope, notice.id, 'gAAAA')
  const pending = client.fetchQuery(options).catch((error: unknown) => error)
  await started.promise
  // When
  await client.cancelQueries({ queryKey: options.queryKey })
  // Then
  await pending
  assert.equal(seen?.path, `/api/openclaw-updates/${notice.id}/page?limit=50&cursor=gAAAA`)
  assert.equal(seen?.signal?.aborted, true)
})

test('a started Upgrade marks every cached notice page stale, not only the one on screen', async (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  client.setQueryData(agentUpdateKey(agentId), update)
  client.setQueryData(updateDetailPageKey(notice.id, null), page('pending', 'next'))
  client.setQueryData(updateDetailPageKey(notice.id, 'next'), page(null, null))
  t.mock.method(globalThis, 'fetch', async () => Response.json(run, { status: 202 }))
  const observer = new MutationObserver(client, fenceMutationOptions(scope, upgradeOpenClawOptions(scope, agentId)))
  // When
  await observer.mutate(notice.id)
  // Then
  for (const cursor of [null, 'next']) assert.equal(client.getQueryState(updateDetailPageKey(notice.id, cursor))?.isInvalidated, true)
})

test('a notice page read retired before completion installs nothing in the cache', async (t) => {
  // Given
  const { client, scope, replace } = fixture()
  t.after(() => client.clear())
  const response = Promise.withResolvers<Response>()
  t.mock.method(globalThis, 'fetch', () => response.promise)
  const rejected = assert.rejects(client.fetchQuery(updateDetailPageOptions(scope, notice.id, 'next')))
  // When
  replace()
  response.resolve(Response.json(page('pending', null)))
  await rejected
  // Then
  assert.equal(client.getQueryData(updateDetailPageKey(notice.id, 'next')), undefined)
  assert.throws(scope.assertCurrent, RetiredWorkspaceError)
})

test('a hidden page stops the notice page poll and a visible one restores its cadence', (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  const visibility = pageVisibility(t, 'hidden')
  const options = updateDetailPageOptions(scope, notice.id, null)
  client.setQueryData(updateDetailPageKey(notice.id, null), page('pending', null))
  // When / Then
  assert.equal(pollInterval(client, options), false)
  visibility.show()
  assert.equal(pollInterval(client, options), 1500)
})

test('an outage backs the notice page poll off with every failed read and the first success restores its cadence', async (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  let healthy = false
  t.mock.method(globalThis, 'fetch', async () => healthy ? Response.json(page('pending', null)) : throttled(503))
  const options = updateDetailPageOptions(scope, notice.id, null)
  client.setQueryData(updateDetailPageKey(notice.id, null), page('pending', null))
  assert.equal(pollInterval(client, options), 1500)
  // When / Then
  for (const ceiling of [3000, 6000, 12_000, 24_000, 48_000, 60_000, 60_000]) {
    await assert.rejects(client.fetchQuery(options), ApiError)
    assertBackedOff(pollInterval(client, options), ceiling)
  }
  healthy = true
  await client.fetchQuery(options)
  assert.equal(pollInterval(client, options), 1500)
})

test('a Retry-After on the failed notice page read holds the poll back for that long', async (t) => {
  // Given
  const { client, scope } = fixture()
  t.after(() => client.clear())
  t.mock.method(globalThis, 'fetch', async () => throttled(503, '25'))
  const options = updateDetailPageOptions(scope, notice.id, null)
  client.setQueryData(updateDetailPageKey(notice.id, null), page('pending', null))
  assert.equal(pollInterval(client, options), 1500)
  // When
  await assert.rejects(client.fetchQuery(options), (error: unknown) => error instanceof ApiError && error.retryAfterMs === 25_000)
  // Then
  assert.equal(pollInterval(client, options), 25_000)
})
