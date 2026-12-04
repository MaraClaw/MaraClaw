import assert from 'node:assert/strict'
import { test } from 'node:test'
import { QueryClient } from '@tanstack/react-query'
import { ZodError } from 'zod'

import { getAgentLifecycle } from '../src/lib/agent-lifecycle-api.ts'
import {
  canManageAgent, classifyStartNewContainerError, runtimeLossRecovery, runtimeLossSummary, startNewContainerErrorMessage,
  startNewContainerFailureMessage, stopAnsweredBusy, type StartNewContainerFailure,
} from '../src/lib/agent-runtime-loss.ts'
import { getAgent, startNewContainer, type AgentOut } from '../src/lib/agents-api.ts'
import { agentOptions } from '../src/lib/agents-query.ts'
import { ApiError } from '../src/lib/http.ts'
import { vietnamese } from '../src/lib/i18n/catalog.ts'
import { isTranslationKey, loadVietnamese } from '../src/lib/i18n/translation.ts'
import { lifecycle } from './agent-lifecycle-fixture.ts'
import { assertBackedOff, focusRefetch, pageVisibility, pollInterval, throttled } from './poll-fixture.ts'

await loadVietnamese()

const id = '11111111-1111-4111-8111-111111111111'
const agent = {
  id, name: 'Assistant', role_description: 'Assistant', status: 'running', creator_id: id,
  autonomy_policy: {}, tokens_used_today: 0, tokens_used_month: 0, created_at: '2026-10-25T08:00:00Z',
}
const detectedAt = '2026-11-13T09:30:00Z'
const engineText = 'The agent still has a guest container; use Start'

for (const reason of ['container_missing', 'image_unavailable', 'container_stopped'] as const) {
  test(`Given the ${reason} loss reason, When its message is read, Then it is a translated catalog entry`, () => {
    // Given / When
    const message = runtimeLossSummary[reason]
    // Then
    assert.ok(isTranslationKey(message))
    assert.notEqual(vietnamese[message], message)
  })
}

test('Given all loss reasons, When their messages are compared, Then each reason has its own message', () => {
  // Given / When / Then
  const messages = Object.values(runtimeLossSummary)
  assert.equal(new Set(messages).size, messages.length)
})

const known: ReadonlyArray<readonly [string, number, unknown, StartNewContainerFailure]> = [
  ['a non-manager', 403, 'Only manager can start agent', 'forbidden'],
  ['incomplete setup with a plain detail', 409, 'Agent setup is incomplete', 'setup_incomplete'],
  ['incomplete setup with a code', 409, { code: 'guest_setup_incomplete', message: engineText }, 'setup_incomplete'],
  ['a container that still exists', 409, { code: 'guest_container_present', message: engineText }, 'container_present'],
  ['an unavailable runtime image', 409, { code: 'guest_image_unavailable', message: engineText }, 'image_unavailable'],
  ['an ineligible agent', 409, { code: 'guest_start_ineligible', message: engineText }, 'start_ineligible'],
  ['a start stopped before it finished', 409, { code: 'guest_start_cancelled', message: engineText }, 'start_cancelled'],
  ['exhausted memory capacity', 409, { code: 'guest_memory_capacity_exceeded', message: engineText }, 'capacity_exceeded'],
  ['an unbounded memory limit', 409, { code: 'guest_memory_unbounded', message: engineText }, 'runtime_attention'],
  ['a required recreation', 409, { code: 'guest_recreation_required', message: engineText }, 'runtime_attention'],
  ['a failed start', 502, { code: 'guest_start_failed', message: engineText }, 'start_failed'],
  ['a start deferred by an engine restart', 503, { code: 'guest_start_deferred', message: engineText }, 'start_deferred'],
  ['an outstanding OpenClaw upgrade', 423, { code: 'openclaw_update_required', notice_id: id }, 'update_required'],
  ['an OpenClaw upgrade in progress', 409, { code: 'openclaw_update_in_progress' }, 'update_in_progress'],
]

for (const [label, status, detail, expected] of known) {
  test(`Given ${label} (${status}), When the error is classified, Then it maps to ${expected}`, () => {
    // Given
    const error = new ApiError(status, detail)
    // When / Then
    assert.equal(classifyStartNewContainerError(error), expected)
  })
}

const unrecognised: ReadonlyArray<readonly [string, unknown]> = [
  ['an unknown code on 409', new ApiError(409, { code: 'guest_unheard_of', message: engineText })],
  ['a known code on the wrong status', new ApiError(500, { code: 'guest_start_failed', message: engineText })],
  ['a deferred start on the wrong status', new ApiError(502, { code: 'guest_start_deferred', message: engineText })],
  ['an upgrade code on the wrong status', new ApiError(409, { code: 'openclaw_update_required' })],
  ['a plain 409 detail', new ApiError(409, 'Something else is wrong')],
  ['a 502 without a code', new ApiError(502, null)],
  ['a 404', new ApiError(404, 'Agent not found')],
  ['a non-string code', new ApiError(409, { code: 7 })],
  ['a network failure', new TypeError('Failed to fetch')],
  ['a non-error value', 'guest_start_failed'],
]

for (const [label, error] of unrecognised) {
  test(`Given ${label}, When the error is classified, Then the generic fallback applies`, () => {
    // Given / When / Then
    assert.equal(classifyStartNewContainerError(error), 'unknown')
    assert.equal(startNewContainerErrorMessage(error), startNewContainerFailureMessage.unknown)
  })
}

test('Given the engine detail text, When a failure is mapped, Then the message is a catalog entry and never the engine text', () => {
  // Given
  for (const [, status, detail] of known) {
    for (const recovery of Object.values(runtimeLossRecovery)) {
      // When
      const message = recovery.errorMessage(new ApiError(status, detail))
      // Then
      assert.ok(isTranslationKey(message))
      assert.notEqual(vietnamese[message], message)
      assert.notEqual(message, engineText)
      assert.notEqual(message, detail)
    }
  }
})

test('Given a start that Stop ended, When each recovery maps the refusal, Then Start and a new container each say it was stopped', () => {
  // Given
  const stopped = new ApiError(409, { code: 'guest_start_cancelled', message: engineText })
  // When
  const plain = runtimeLossRecovery.container_stopped.errorMessage(stopped)
  const replacement = runtimeLossRecovery.container_missing.errorMessage(stopped)
  // Then
  assert.equal(plain, 'This agent was stopped before it finished starting.')
  assert.equal(replacement, 'The new container was stopped before it finished starting.')
  assert.equal(startNewContainerErrorMessage(stopped), replacement)
  for (const message of [plain, replacement]) assert.notEqual(vietnamese[message], message)
})

test('Given an OpenClaw update gate refusal, When each recovery maps it, Then Start and a new container each name the upgrade', () => {
  // Given
  const required = new ApiError(423, { code: 'openclaw_update_required', notice_id: id })
  const inProgress = new ApiError(409, { code: 'openclaw_update_in_progress' })
  // When
  const messages = [
    runtimeLossRecovery.container_stopped.errorMessage(required), runtimeLossRecovery.container_missing.errorMessage(required),
    runtimeLossRecovery.container_stopped.errorMessage(inProgress), runtimeLossRecovery.container_missing.errorMessage(inProgress),
  ]
  // Then
  assert.deepEqual(messages, [
    'This agent must be upgraded before it can start. Contact your company admin.',
    'This agent must be upgraded before a new container can start. Contact your company admin.',
    'This agent is being upgraded. Start it again once the upgrade finishes.',
    'This agent is being upgraded. Start a new container once the upgrade finishes.',
  ])
  assert.equal(startNewContainerErrorMessage(required), messages[1])
  const fallbacks: readonly string[] = [startNewContainerFailureMessage.unknown, runtimeLossRecovery.container_stopped.errorMessage(null)]
  for (const message of messages) {
    assert.notEqual(vietnamese[message], message)
    assert.equal(fallbacks.includes(message), false)
  }
})

test('Given every failure kind, When the messages are compared, Then each is distinct and translated', () => {
  // Given
  const messages = Object.values(startNewContainerFailureMessage)
  // When / Then
  assert.equal(new Set(messages).size, messages.length)
  for (const message of messages) assert.notEqual(vietnamese[message], message)
})

for (const [label, access, creator, userId, allowed] of [
  ['manage access', 'manage', 'other', 'viewer', true],
  ['the creator with use access', 'use', 'creator', 'creator', true],
  ['the creator without an access level', undefined, 'creator', 'creator', true],
  ['use access only', 'use', 'creator', 'viewer', false],
  ['no access level and another creator', null, 'creator', 'viewer', false],
  ['no signed-in user', 'use', 'creator', undefined, false],
] as const) {
  test(`Given ${label}, When manager rights are checked, Then ${allowed ? 'the member can' : 'the member cannot'} start a new container`, () => {
    // Given / When / Then
    assert.equal(canManageAgent({ access_level: access, creator_id: creator }, userId), allowed)
  })
}

for (const [reason, endpoint, label] of [
  ['container_missing', 'start-new-container', 'Start a new container'],
  ['image_unavailable', 'start-new-container', 'Start a new container'],
  ['container_stopped', 'start', 'Start'],
] as const) test(`Given ${reason}, When its recovery is started, Then ${label} POSTs to ${endpoint} without a body`, async (t) => {
  // Given
  let path: RequestInfo | URL | undefined
  let request: RequestInit | undefined
  const started = { ...agent, runtime_loss: null }
  t.mock.method(globalThis, 'fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    path = input; request = init; return Response.json(started)
  })
  // When
  const recovery = runtimeLossRecovery[reason]
  const result = await recovery.start(id)
  // Then
  assert.deepEqual(result, started)
  assert.equal(path, `/api/agents/${id}/${endpoint}`)
  assert.equal(request?.method, 'POST')
  assert.equal(request?.body, undefined)
  assert.equal(recovery.label, label)
  const announced = recovery.success === null ? [] : [recovery.success]
  for (const message of [recovery.label, recovery.pending, ...announced, recovery.managerMessage, recovery.memberMessage, recovery.errorMessage(new TypeError('network'))]) {
    assert.ok(isTranslationKey(message))
    assert.notEqual(vietnamese[message], message)
  }
})

test('Given a start the engine only accepts, When its recovery succeeds, Then no success message is announced', () => {
  // Given / When / Then
  assert.equal(runtimeLossRecovery.container_stopped.success, null)
  assert.equal(runtimeLossRecovery.container_missing.success, 'New container started')
  assert.equal(runtimeLossRecovery.image_unavailable.success, 'New container started')
})

test('Given a deferred start, When each recovery maps it, Then the restart message shows and is translated', () => {
  // Given
  const deferred = new ApiError(503, { code: 'guest_start_deferred', message: engineText })
  // When
  const messages = Object.values(runtimeLossRecovery).map((recovery) => recovery.errorMessage(deferred))
  // Then
  for (const message of messages) {
    assert.equal(message, startNewContainerFailureMessage.start_deferred)
    assert.notEqual(vietnamese[message], message)
  }
})

for (const [label, error, busy] of [
  ['a busy workspace', new ApiError(409, { code: 'agent_workspace_busy', message: engineText }), true],
  ['the busy code on another status', new ApiError(503, { code: 'agent_workspace_busy' }), false],
  ['another 409 code', new ApiError(409, { code: 'guest_start_cancelled' }), false],
  ['a plain 409 detail', new ApiError(409, 'Agent workspace is busy'), false],
  ['a network failure', new TypeError('Failed to fetch'), false],
] as const) {
  test(`Given ${label}, When a Stop failure is classified, Then busy is ${busy}`, () => {
    // Given / When / Then
    assert.equal(stopAnsweredBusy(error), busy)
  })
}

test('Given an engine refusal, When a new container is requested, Then the ApiError carries the status and code to classify', async (t) => {
  // Given
  t.mock.method(globalThis, 'fetch', async () => Response.json(
    { detail: { code: 'guest_image_unavailable', message: engineText } }, { status: 409 },
  ))
  // When
  const error = await startNewContainer(id).catch((caught: unknown) => caught)
  // Then
  assert.ok(error instanceof ApiError)
  assert.equal(error.status, 409)
  assert.equal(classifyStartNewContainerError(error), 'image_unavailable')
})

for (const reason of ['container_missing', 'image_unavailable', 'container_stopped'] as const) test(`Given ${reason} on the agent, When it is read, Then runtime_loss preserves its reason and time`, async (t) => {
  // Given
  const lost = { ...agent, runtime_loss: { reason, detected_at: detectedAt } }
  t.mock.method(globalThis, 'fetch', async () => Response.json(lost))
  // When
  const result = await getAgent(id)
  // Then
  assert.deepEqual(result.runtime_loss, { reason, detected_at: detectedAt })
})

test('Given an agent without a loss, When it is read, Then runtime_loss is absent or null', async (t) => {
  // Given
  t.mock.method(globalThis, 'fetch', async () => Response.json(agent))
  // When
  const result = await getAgent(id)
  // Then
  assert.equal(result.runtime_loss ?? null, null)
})

test('Given an unknown loss reason, When the agent is read, Then the response fails closed', async (t) => {
  // Given
  t.mock.method(globalThis, 'fetch', async () => Response.json({ ...agent, runtime_loss: { reason: 'unknown-contract-value', detected_at: detectedAt } }))
  // When / Then
  await assert.rejects(getAgent(id), ZodError)
})

test('Given a loss in the lifecycle projection, When it is read, Then runtime.loss is preserved and unknown reasons fail closed', async (t) => {
  // Given
  const loss = { reason: 'container_stopped', detected_at: detectedAt }
  t.mock.method(globalThis, 'fetch', async () => Response.json({ ...lifecycle, runtime: { ...lifecycle.runtime, loss } }))
  // When
  const result = await getAgentLifecycle(id)
  // Then
  assert.deepEqual(result.runtime.loss, loss)
  t.mock.method(globalThis, 'fetch', async () => Response.json({ ...lifecycle, runtime: { ...lifecycle.runtime, loss: { ...loss, reason: 'unknown-contract-value' } } }))
  await assert.rejects(getAgentLifecycle(id), ZodError)
})

const running: AgentOut = { ...agent, status: 'running' }
const lost: AgentOut = { ...running, runtime_loss: { reason: 'container_stopped', detected_at: detectedAt } }

for (const [label, inChat, record, cadence] of [
  ['chat before the agent loads', true, undefined, 30_000],
  ['chat with a running agent', true, running, 30_000],
  ['another tab with a running agent', false, running, false],
  ['another tab while a loss shows', false, lost, 30_000],
] as const) {
  test(`Given ${label}, When the agent query schedules, Then it polls ${String(cadence)} and refetches on focus only while polling`, (t) => {
    // Given
    const client = new QueryClient()
    t.after(() => client.clear())
    const options = agentOptions(id, inChat)
    if (record) client.setQueryData(options.queryKey, record)
    // When / Then
    assert.equal(pollInterval(client, options), cadence)
    assert.equal(focusRefetch(client, options), cadence === false ? false : 'always')
  })
}

test('Given a hidden page, When the chat agent query schedules, Then it waits until the page is visible', (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const page = pageVisibility(t, 'hidden')
  const options = agentOptions(id, true)
  // When / Then
  assert.equal(pollInterval(client, options), false)
  page.show()
  assert.equal(pollInterval(client, options), 30_000)
})

test('Given an outage, When agent reads keep failing, Then the poll backs off to the ceiling and the first success restores 30 s', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  let healthy = false
  t.mock.method(globalThis, 'fetch', async () => healthy ? Response.json(lost) : throttled(503))
  const options = agentOptions(id, true)
  assert.equal(pollInterval(client, options), 30_000)
  // When / Then
  for (let failure = 0; failure < 3; failure++) {
    await assert.rejects(client.fetchQuery(options), ApiError)
    assertBackedOff(pollInterval(client, options), 60_000)
  }
  healthy = true
  await client.fetchQuery(options)
  assert.equal(pollInterval(client, options), 30_000)
})

test('Given a Retry-After on a failed agent read, When the poll schedules, Then it waits at least that long and never past the ceiling', async (t) => {
  // Given
  const client = new QueryClient()
  t.after(() => client.clear())
  const retryAfter = ['50', '3600']
  t.mock.method(globalThis, 'fetch', async () => throttled(429, retryAfter.shift()))
  const options = agentOptions(id, false)
  client.setQueryData(options.queryKey, lost)
  assert.equal(pollInterval(client, options), 30_000)
  // When
  await assert.rejects(client.fetchQuery(options), (error: unknown) => error instanceof ApiError && error.retryAfterMs === 50_000)
  const delay = pollInterval(client, options)
  await assert.rejects(client.fetchQuery(options), (error: unknown) => error instanceof ApiError && error.retryAfterMs === 3_600_000)
  // Then
  assert.ok(typeof delay === 'number' && delay >= 50_000 && delay <= 60_000, String(delay))
  assert.equal(pollInterval(client, options), 60_000)
})
