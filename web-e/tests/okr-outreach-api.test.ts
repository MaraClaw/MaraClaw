import assert from 'node:assert/strict'
import { test } from 'node:test'

import { okrGapPreview, triggerOkrOutreach } from '../src/lib/okr-api.ts'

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

const previewPath = '/api/okr/members-without-okr/preview'
const previewMember = (name: string, type: 'agent' | 'user' = 'user') => ({ id: `${type}-${name}`, type, display_name: name, avatar_url: null })
const preview = (overrides: Record<string, unknown> = {}) => ({
  total: 1, members_without_okr: [previewMember('Ada Bot', 'agent')], last_outreach_error: null, ...overrides,
})

test('Given a roster far larger than the preview, when the preview loads, then the total is the engine count and the names are the bounded page', async (context) => {
  // Given
  const names = Array.from({ length: 20 }, (_, index) => previewMember(`Member ${index}`))
  const requests = answer(context, preview({ total: 57, members_without_okr: names }))
  // When
  const gaps = await okrGapPreview()
  // Then
  assert.deepEqual(requests.map((request) => request.path), [previewPath])
  assert.equal(gaps.total, 57)
  assert.deepEqual(gaps.members_without_okr, names)
})

for (const [name, body] of [
  ['more names than the preview bound', preview({ total: 57, members_without_okr: Array.from({ length: 21 }, (_, index) => previewMember(`Member ${index}`)) })],
  ['a member type other than user or agent', preview({ members_without_okr: [previewMember('Ada Bot', 'team' as 'agent')] })],
  ['a member without a display name', preview({ members_without_okr: [{ id: 'agent-1', type: 'agent' }] })],
  ['a total below the names listed', preview({ total: 1, members_without_okr: [previewMember('Ada Bot'), previewMember('Bo Chen')] })],
  ['the same member twice', preview({ total: 2, members_without_okr: [previewMember('Ada Bot'), previewMember('Ada Bot')] })],
  ['a negative total', preview({ total: -1, members_without_okr: [] })],
  ['a fractional total', preview({ total: 1.5 })],
  ['no total', { members_without_okr: [], last_outreach_error: null }],
  ['no last_outreach_error field, which the engine always sends as the failure or null', { total: 1, members_without_okr: [previewMember('Ada Bot', 'agent')] }],
] as const) {
  test(`Given ${name}, when the preview loads, then it is rejected instead of drawn`, async (context) => {
    // Given
    answer(context, body)
    // When / Then
    await assert.rejects(okrGapPreview())
  })
}

test('Given an answer that still carries the roster fields, when the preview loads, then only the preview fields are kept', async (context) => {
  // Given
  answer(context, {
    ...preview(),
    okr_agent_id: okrAgent, company_okr_exists: true, period_start: '2026-10-01', period_end: '2026-12-31',
    tracked_user_ids: ['user-1'], tracked_agent_ids: ['agent-1'], channel_warnings: [{ detail: 'Zalo is offline' }],
    members_without_okr: [{ ...previewMember('Ada Bot', 'agent'), avatar_url: '/api/avatars/ada', channel: null, channel_user_id: null }],
  })
  // When
  const gaps = await okrGapPreview()
  // Then
  assert.deepEqual(Object.keys(gaps).sort(), ['last_outreach_error', 'members_without_okr', 'total'])
  assert.deepEqual(gaps.members_without_okr, [{ ...previewMember('Ada Bot', 'agent'), avatar_url: '/api/avatars/ada' }])
})

test('Given a recorded outreach failure, when the preview loads, then the failure rides along', async (context) => {
  // Given
  const failure = { message: 'The OKR agent could not reach Ada Bot.', timestamp: '2026-12-14T08:30:00+00:00', is_read: false }
  answer(context, preview({ last_outreach_error: failure }))
  // When
  const gaps = await okrGapPreview()
  // Then
  assert.deepEqual(gaps.last_outreach_error, failure)
  assert.equal(gaps.total, 1)
  assert.deepEqual(gaps.members_without_okr.map((member) => member.display_name), ['Ada Bot'])
})

test('Given a period with no gaps, when the preview loads, then there are no names, a zero total and no failure', async (context) => {
  // Given
  answer(context, preview({ total: 0, members_without_okr: [] }))
  // When
  const gaps = await okrGapPreview()
  // Then
  assert.deepEqual(gaps, { total: 0, members_without_okr: [], last_outreach_error: null })
})

test('Given a failure record without its message, when the preview loads, then the page is rejected', async (context) => {
  // Given
  answer(context, preview({ last_outreach_error: { timestamp: '2026-12-14T08:30:00+00:00', is_read: false } }))
  // When / Then
  await assert.rejects(okrGapPreview())
})
