import assert from 'node:assert/strict'
import { test } from 'node:test'

import { isAdmissionAccessPath } from '../src/lib/admission-access.ts'
import { BOARDS_PATH, isTenantGatedPath, tenantAllowsPath, visibleWorkspaceNav } from '../src/lib/workspace-access.ts'

const nav = [
  { to: '/app/agents' }, { to: '/app/clawbook' }, { to: BOARDS_PATH }, { to: '/app/okr' }, { to: '/app/directory' },
  { to: '/app/notifications' }, { to: '/app/settings' },
] as const
const everything = nav.map((item) => item.to)
const withoutBoards = everything.filter((path) => path !== BOARDS_PATH)
const withoutOrganization = ['/app/agents', '/app/clawbook', '/app/notifications', '/app/settings']
const company = { is_default_end_user_org: false }
const paths = (items: readonly { readonly to: string }[]) => items.map((item) => item.to)

test('Given a company whose boards are on, the rail lists Boards right after Clawbook', () => {
  assert.deepEqual(paths(visibleWorkspaceNav(nav, { workspaceAllowed: true, tenant: { ...company, boards_enabled: true } })), everything)
  assert.equal(everything[2], '/app/boards')
})

test('Given boards are off or the flag is anything but true, the rail leaves Boards out', () => {
  for (const flag of [false, undefined, null, 'true', 1, 0, {}, []]) {
    const tenant = flag === undefined ? company : { ...company, boards_enabled: flag }
    assert.deepEqual(paths(visibleWorkspaceNav(nav, { workspaceAllowed: true, tenant })), withoutBoards, String(flag))
  }
})

test('Given the tenant has not loaded or failed to load, neither Boards nor the organization entries show', () => {
  assert.deepEqual(paths(visibleWorkspaceNav(nav, { workspaceAllowed: true, tenant: undefined })), withoutOrganization)
})

test('Given the default end-user organization, Boards stays hidden even when its flag is on', () => {
  const tenant = { is_default_end_user_org: true, boards_enabled: true }
  assert.deepEqual(paths(visibleWorkspaceNav(nav, { workspaceAllowed: true, tenant })), withoutOrganization)
})

test('Given a pending admission applicant, only the admission paths show whatever the tenant says', () => {
  const tenant = { ...company, boards_enabled: true }
  assert.deepEqual(paths(visibleWorkspaceNav(nav, { workspaceAllowed: false, tenant })), ['/app/notifications', '/app/settings'])
  assert.equal(isAdmissionAccessPath(BOARDS_PATH), false)
  assert.equal(isAdmissionAccessPath(`${BOARDS_PATH}/b0a7c4e2-55d1-4a43-9a3b-0c1f2d3e4f50`), false)
})

test('Given a path under /app/boards in any letter case, it is a tenant-gated path; look-alikes are not', () => {
  for (const path of ['/app/boards', '/app/boards/', '/app/boards/b0a7c4e2-55d1-4a43-9a3b-0c1f2d3e4f50', '/app/Boards', '/app/BOARDS/x', '/app/okr', '/app/Directory']) {
    assert.equal(isTenantGatedPath(path), true, path)
  }
  for (const path of ['/app/boardsfoo', '/app/board', '/app/agents/boards', '/app/clawbook', '/app/okrs', '/app']) {
    assert.equal(isTenantGatedPath(path), false, path)
  }
})

test('Given a gated path, the tenant decides: boards flag for Boards, a non-default organization for OKR and Directory', () => {
  const on = { ...company, boards_enabled: true }
  assert.equal(tenantAllowsPath('/app/boards/x', on), true)
  assert.equal(tenantAllowsPath('/app/Boards', { ...company, boards_enabled: false }), false)
  assert.equal(tenantAllowsPath('/app/boards', company), false)
  assert.equal(tenantAllowsPath('/app/boards', undefined), false)
  assert.equal(tenantAllowsPath('/app/boards', { is_default_end_user_org: true, boards_enabled: true }), false)
  assert.equal(tenantAllowsPath('/app/okr', company), true)
  assert.equal(tenantAllowsPath('/app/okr', { is_default_end_user_org: true }), false)
  assert.equal(tenantAllowsPath('/app/Directory/x', undefined), false)
})

test('Given a path the tenant does not gate, every tenant state allows it', () => {
  for (const tenant of [undefined, company, { is_default_end_user_org: true }]) {
    for (const path of ['/app/agents', '/app/clawbook', '/app/notifications', '/app/settings', '/app/boardsfoo']) {
      assert.equal(tenantAllowsPath(path, tenant), true, path)
    }
  }
})
