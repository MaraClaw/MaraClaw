import assert from 'node:assert/strict'
import { test } from 'node:test'

import { membersWithoutOkr, triggerOkrOutreach } from '../src/lib/okr-api.ts'

const okrAgent = '8f3f0c5e-1c43-4a3e-9d0b-6a8f5f0f0a11'
const accepted = { status: 'accepted', message: 'Triggered', okr_agent_id: okrAgent, members_count: 2 }
const noAction = { status: 'no_action', message: 'Nothing to do', okr_agent_id: okrAgent }

function answer(context: import('node:test').TestContext, body: unknown) {
  const requests: { readonly path: string; readonly method: string | undefined }[] = []
  context.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    requests.push({ path, method: init.method })
    return Response.json(body)
  })
  return requests
}

test('Given work to do, when the nudge is accepted, then the engine-counted audience is reported', async (context) => {
  // Given
  const requests = answer(context, accepted)
  // When
  const result = await triggerOkrOutreach()
  // Then
  assert.deepEqual(requests, [{ path: '/api/okr/trigger-member-outreach', method: 'POST' }])
  assert.deepEqual(result, accepted)
})

test('Given nobody to contact, when the nudge answers, then it is no action and carries no count', async (context) => {
  // Given
  answer(context, noAction)
  // When
  const result = await triggerOkrOutreach()
  // Then
  assert.deepEqual(result, noAction)
  assert.equal('members_count' in result, false)
})

for (const [name, body] of [
  ['an accepted answer without its count', { ...accepted, members_count: undefined }],
  ['an accepted answer with a negative count', { ...accepted, members_count: -1 }],
  ['an unknown status', { ...accepted, status: 'queued' }],
  ['a no_action answer without the agent', { status: 'no_action', message: 'Nothing to do' }],
  ['a bare status', { status: 'accepted' }],
] as const) {
  test(`Given ${name}, when the nudge answers, then it is rejected instead of read as acceptance`, async (context) => {
    // Given
    answer(context, body)
    // When / Then
    await assert.rejects(triggerOkrOutreach())
  })
}

test('Given a recorded outreach failure, when members without an OKR load, then the failure rides along', async (context) => {
  // Given
  const failure = { message: 'The OKR agent could not reach Ada Bot.', timestamp: '2026-12-14T08:30:00+00:00', is_read: false }
  answer(context, {
    period_start: '2026-10-01', period_end: '2026-12-31', company_okr_exists: true, okr_agent_id: okrAgent,
    members_without_okr: [{ id: 'agent-1', type: 'agent', display_name: 'Ada Bot', avatar_url: '', channel: null, channel_user_id: null }],
    tracked_user_ids: [], tracked_agent_ids: ['agent-1'], total: 1, last_outreach_error: failure, channel_warnings: [],
  })
  // When
  const gaps = await membersWithoutOkr()
  // Then
  assert.deepEqual(gaps.last_outreach_error, failure)
  assert.equal(gaps.total, 1)
  assert.deepEqual(gaps.members_without_okr.map((member) => member.display_name), ['Ada Bot'])
})

test('Given no recorded failure, when members without an OKR load, then there is none to show', async (context) => {
  // Given
  answer(context, { company_okr_exists: false, okr_agent_id: null, members_without_okr: [], total: 0, last_outreach_error: null })
  // When
  const gaps = await membersWithoutOkr()
  // Then
  assert.equal(gaps.last_outreach_error, null)
})

test('Given a failure record without its message, when members without an OKR load, then the page is rejected', async (context) => {
  // Given
  answer(context, { members_without_okr: [], total: 0, last_outreach_error: { timestamp: '2026-12-14T08:30:00+00:00', is_read: false } })
  // When / Then
  await assert.rejects(membersWithoutOkr())
})
