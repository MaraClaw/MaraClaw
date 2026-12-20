import assert from 'node:assert/strict'
import test from 'node:test'

import type { UserOut } from '../src/lib/types/auth.ts'
import { canManageBoards } from '../src/lib/types/auth-guards.ts'
import { adminUser } from './helpers.ts'

const orgAdmin = adminUser()

const cases: readonly (readonly [string, UserOut | null | undefined, boolean])[] = [
  ['an active organization admin', orgAdmin, true],
  ['the genesis organization admin', { ...orgAdmin, is_genesis: true }, true],
  ['a platform admin by role', { ...orgAdmin, role: 'platform_admin', tenant_id: null }, false],
  ['a platform admin by role that still has a company', { ...orgAdmin, role: 'platform_admin' }, false],
  ['an organization admin flagged as a platform admin by identity', { ...orgAdmin, is_platform_admin: true }, false],
  ['a deactivated organization admin', { ...orgAdmin, is_active: false }, false],
  ['an organization admin without a company', { ...orgAdmin, tenant_id: null }, false],
  ['a member', { ...orgAdmin, role: 'member' }, false],
  ['a signed-out visitor', null, false],
  ['an unknown user', undefined, false],
]

for (const [label, user, expected] of cases) {
  test(`board management for ${label}`, () => {
    assert.equal(canManageBoards(user), expected)
  })
}
