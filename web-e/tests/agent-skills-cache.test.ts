import assert from 'node:assert/strict'
import { test } from 'node:test'
import { QueryClient } from '@tanstack/react-query'

import { installedAgentSkillsOptions } from '../src/hooks/agent-skills-options.ts'
import { createSessionQueryScope } from '../src/hooks/session-query-scope.ts'
import { authSession } from '../src/lib/auth-session.ts'
import { DiscoveryBodyResponse } from './discovery-fixture.ts'

const inventoryPath = (agentId: string) => `/api/agents/${agentId}/files/installed-skills`
const inventory = (items: readonly { readonly name: string; readonly path: string }[]) => Response.json({ items })

test('fresh installed queries reuse their agent cache instead of repeating the inventory request', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const paths: string[] = []
  t.mock.method(globalThis, 'fetch', async (input: string | URL | Request) => {
    const url = new URL(String(input), 'http://fixture.test')
    paths.push(`${url.pathname}${url.search}`)
    return inventory([{ name: 'report', path: 'skills/report.md' }])
  })
  const first = await client.fetchQuery(installedAgentSkillsOptions('agent-a'))
  // When
  const reopened = await client.fetchQuery(installedAgentSkillsOptions('agent-a'))
  await client.fetchQuery(installedAgentSkillsOptions('agent-b'))
  // Then
  assert.deepEqual(reopened, first)
  assert.deepEqual(paths, [inventoryPath('agent-a'), inventoryPath('agent-b')])
})

for (const refresh of ['invalidated', 'expired'] as const) {
  test(`${refresh} installed queries refetch the inventory, so a skill written in Files appears, without touching another agent`, async (t) => {
    // Given
    const client = new QueryClient()
    t.after(() => client.clear())
    const options = installedAgentSkillsOptions('agent-a')
    const other = installedAgentSkillsOptions('agent-b')
    const before = [{ name: 'report', path: 'skills/report.md' }]
    client.setQueryData(options.queryKey, before, { updatedAt: Date.now() - (refresh === 'expired' ? 61_000 : 0) })
    client.setQueryData(other.queryKey, before)
    const written = { name: 'written-in-files', path: 'skills/written-in-files/SKILL.md' }
    const fetch = t.mock.method(globalThis, 'fetch', async () => inventory([...before, written]))
    // Files saves, uploads, deletes and restores and catalog installs all invalidate the agent's Files prefix.
    if (refresh === 'invalidated') await client.invalidateQueries({ queryKey: ['files', 'agent-a'] })
    // When
    const result = await client.fetchQuery(options)
    const retained = await client.fetchQuery(other)
    // Then
    assert.deepEqual(result, [...before, written])
    assert.deepEqual(retained, before)
    assert.equal(fetch.mock.callCount(), 1)
    assert.equal(new URL(String(fetch.mock.calls[0]?.arguments[0]), 'http://fixture.test').pathname, inventoryPath('agent-a'))
  })
}

test('replacement session owners cannot reuse the previous owner installed cache', async (t) => {
  // Given
  const client = new QueryClient()
  const scope = createSessionQueryScope(authSession, authSession.capture(), client)
  const unsubscribe = scope.subscribe()
  t.after(() => { unsubscribe(); client.clear() })
  const options = installedAgentSkillsOptions('agent-a')
  client.setQueryData(options.queryKey, [{ name: 'old-owner-only', path: 'skills/old-owner-only.md' }])
  const fetch = t.mock.method(globalThis, 'fetch', async () => inventory([]))
  // When
  authSession.adoptStoredSession(authSession.capture())
  const result = await client.fetchQuery(options)
  // Then
  assert.deepEqual(result, [])
  assert.equal(fetch.mock.callCount(), 1)
})

for (const interruption of ['cancel-query', 'replace-owner'] as const) {
  test(`${interruption} aborts the installed inventory request and isolates another live query`, async (t) => {
    const client = new QueryClient()
    const scope = createSessionQueryScope(authSession, authSession.capture(), client)
    const unsubscribe = scope.subscribe()
    const replacementClient = new QueryClient()
    const body = new DiscoveryBodyResponse()
    const other = Promise.withResolvers<Response>()
    const options = installedAgentSkillsOptions('agent-a')
    const signals = new Map<string, AbortSignal | null | undefined>()
    t.after(() => { body.result.resolve('{"items":[]}'); other.resolve(inventory([])); unsubscribe(); client.clear(); replacementClient.clear() })
    t.mock.method(globalThis, 'fetch', async (input: string | URL | Request, init?: RequestInit) => {
      const url = new URL(String(input), 'http://fixture.test')
      signals.set(url.pathname, init?.signal)
      return url.pathname.includes('agent-a') ? body : other.promise
    })
    const rejected = assert.rejects(client.fetchQuery(options), { name: 'Error' })
    await body.started.promise
    const liveOther = interruption === 'cancel-query' ? client.fetchQuery(installedAgentSkillsOptions('agent-b')) : undefined
    if (interruption === 'cancel-query') await client.cancelQueries({ queryKey: options.queryKey })
    else authSession.adoptStoredSession(authSession.capture())
    const otherResult = liveOther ?? replacementClient.fetchQuery(installedAgentSkillsOptions('agent-b'))
    body.result.resolve(JSON.stringify({ items: [{ name: 'old-owner', path: 'skills/old-owner.md' }] }))
    other.resolve(inventory([{ name: 'current', path: 'skills/current.md' }]))
    await rejected
    assert.deepEqual(await otherResult, [{ name: 'current', path: 'skills/current.md' }])
    assert.equal(signals.get(inventoryPath('agent-a'))?.aborted, true)
    assert.equal(signals.get(inventoryPath('agent-b'))?.aborted, false)
    assert.equal(client.getQueryData(options.queryKey), undefined)
  })
}