import assert from 'node:assert/strict'
import { test } from 'node:test'

import { canRequestAgentDeletion, isAgentExpired, lifecycleStartBlock, startInProgress } from '../src/lib/agent-lifecycle-policy.ts'
import type { AgentLifecycle } from '../src/lib/agent-lifecycle-api.ts'
import { lifecycle } from './agent-lifecycle-fixture.ts'

type Start = NonNullable<AgentLifecycle['start']>

for (const offset of [-1, 0, 1]) {
  test(`timestamp expiry includes equality at offset ${offset}`, () => {
    // Given
    const now = Date.parse('2030-01-01T00:00:00Z')
    const agent = { is_expired: false, expires_at: new Date(now + offset).toISOString() }
    // When / Then
    assert.equal(isAgentExpired(agent, now), offset <= 0)
  })
}

test('an explicit expiry flag wins over a future or absent timestamp', () => {
  // Given / When / Then
  assert.equal(isAgentExpired({ is_expired: true, expires_at: '2099-01-01T00:00:00Z' }), true)
  assert.equal(isAgentExpired({ is_expired: true }), true)
  assert.equal(isAgentExpired({ is_expired: false }), false)
})

for (const rights of [
  { role: 'member', creator: true, access: 'use', system: false, allowed: true },
  { role: 'org_admin', creator: false, access: 'manage', system: false, allowed: true },
  { role: 'org_admin', creator: false, access: 'use', system: false, allowed: false },
  { role: 'member', creator: false, access: 'manage', system: false, allowed: false },
  { role: 'member', creator: false, access: 'use', system: false, allowed: false },
  { role: 'org_admin', creator: true, access: 'manage', system: true, allowed: false },
]) {
  test(`deletion rights: ${JSON.stringify(rights)}`, () => {
    // Given
    const agent = { creator_id: 'creator', access_level: rights.access, is_system: rights.system }
    const user = { id: rights.creator ? 'creator' : 'other', role: rights.role }
    // When / Then
    assert.equal(canRequestAgentDeletion(agent, user), rights.allowed)
    assert.equal(canRequestAgentDeletion(agent, null), false)
  })
}

const blocked = { availability: { ...lifecycle.availability, can_start: false } }
const startOf = (patch: Partial<Start>): Start => ({
  operation_id: '33333333-3333-4333-8333-333333333333', state: 'pending', attempts: 1, last_attempt_at: '2029-12-31T23:59:40Z',
  next_retry_at: '2030-01-01T00:00:20Z', last_failure_code: null, ...patch,
})
const withStart = (patch: Partial<Start>) => ({ ...lifecycle, start: startOf(patch) })
const armed = withStart({ last_failure_code: 'readiness_failed' })
const parked = withStart({ next_retry_at: null, last_failure_code: 'configuration_failed' })
for (const [label, input, expected] of [
  ['an expired agent during an upgrade', { expired: true, upgrading: true, confirmed: true, lifecycle }, 'expired'],
  ['an upgrade with a confirmed start', { expired: false, upgrading: true, confirmed: true, lifecycle }, 'upgrading'],
  ['an unconfirmed lifecycle', { expired: false, upgrading: false, confirmed: false, lifecycle }, 'unconfirmed'],
  ['no lifecycle result', { expired: false, upgrading: false, confirmed: true, lifecycle: undefined }, 'unconfirmed'],
  ['a confirmed lifecycle that cannot start', { expired: false, upgrading: false, confirmed: true, lifecycle: blocked }, 'unavailable'],
  ['a confirmed lifecycle that can start', { expired: false, upgrading: false, confirmed: true, lifecycle: { ...lifecycle, start: null } }, null],
  ['a pending start with a retry scheduled', { expired: false, upgrading: false, confirmed: true, lifecycle: armed }, 'starting'],
  ['a pending start parked after a failure', { expired: false, upgrading: false, confirmed: true, lifecycle: parked }, null],
  ['a succeeded start', { expired: false, upgrading: false, confirmed: true, lifecycle: withStart({ state: 'succeeded', next_retry_at: null }) }, null],
  ['a cancelled start', { expired: false, upgrading: false, confirmed: true, lifecycle: withStart({ state: 'cancelled', next_retry_at: null }) }, null],
  ['a pending start that policy now blocks', { expired: false, upgrading: false, confirmed: true, lifecycle: { ...armed, ...blocked } }, 'unavailable'],
] as const) {
  test(`start block for ${label} is ${expected}`, () => {
    // Given / When / Then
    assert.equal(lifecycleStartBlock(input), expected)
  })
}

for (const [label, start, expected] of [
  ['no recorded start', null, false],
  ['an unread lifecycle', undefined, false],
  ['a pending start with a retry scheduled', startOf({}), true],
  ['a pending start parked after a failure', startOf({ next_retry_at: null, last_failure_code: 'configuration_failed' }), false],
  ['a succeeded start', startOf({ state: 'succeeded' }), false],
] as const) {
  test(`a start is${expected ? '' : ' not'} in progress for ${label}`, () => {
    // Given / When / Then
    assert.equal(startInProgress(start), expected)
  })
}
