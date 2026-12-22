import assert from 'node:assert/strict'
import test, { type TestContext } from 'node:test'
import { z } from 'zod'

import { adminSession } from '../src/lib/admin-session.ts'
import { TOKEN_KEY } from '../src/lib/auth-storage.ts'
import { canEditUserAvatar, chooseMyAvatar, chooseUserAvatar, removeMyAvatar, removeUserAvatar, uploadMyAvatar, uploadUserAvatar } from '../src/lib/avatars-api.ts'
import { UserAvatar } from '../src/lib/engine-contracts.generated.ts'
import { ApiError } from '../src/lib/http.ts'
import { asAdminUser, setOrgAdminActive } from '../src/lib/users-api.ts'
import { MemoryStorage, adminUser } from './helpers.ts'

type Call = readonly [url: RequestInfo | URL, init?: RequestInit]
const respond = (body: unknown, status = 200) => async (..._call: Call) => Response.json(body, { status })
const avatarUrl = '/api/avatars/6f1c0000-0000-4000-8000-000000000001'

function signIn(t: TestContext) {
  const storage = new MemoryStorage()
  storage.setItem(TOKEN_KEY, 'token-a')
  Object.defineProperty(globalThis, 'window', { value: { localStorage: storage }, configurable: true })
  adminSession.reconcile()
  t.after(() => {
    Reflect.deleteProperty(globalThis, 'window')
    adminSession.reconcile()
  })
}

test('an upload is one named multipart file on the owner\'s route', async (t) => {
  signIn(t)
  const fetch = t.mock.method(globalThis, 'fetch', respond({ avatar_url: avatarUrl }))
  const image = new Blob([new Uint8Array([1, 2, 3])], { type: 'image/webp' })
  assert.deepEqual(await uploadMyAvatar(image), { avatar_url: avatarUrl })
  await uploadUserAvatar('user/1', image)
  assert.deepEqual(fetch.mock.calls.map((call) => [call.arguments[1]?.method, call.arguments[0]]), [
    ['PUT', '/api/avatars/me'], ['PUT', '/api/avatars/users/user%2F1'],
  ])
  const form = fetch.mock.calls[0]?.arguments[1]?.body
  assert.ok(form instanceof FormData)
  assert.deepEqual([...form.keys()], ['file'])
  const file = form.get('file')
  assert.ok(file instanceof File)
  assert.equal(file.type, 'image/webp')
  assert.notEqual(file.name, '')
  assert.deepEqual(new Uint8Array(await file.arrayBuffer()), new Uint8Array([1, 2, 3]))
})

test('a built-in avatar is chosen by name on the owner\'s route', async (t) => {
  signIn(t)
  const fetch = t.mock.method(globalThis, 'fetch', respond({ avatar_url: '/api/avatars/builtin/rocket' }))
  assert.deepEqual(await chooseMyAvatar(UserAvatar.ROCKET), { avatar_url: '/api/avatars/builtin/rocket' })
  await chooseUserAvatar('user/1', UserAvatar.MOON)
  assert.deepEqual(fetch.mock.calls.map((call) => [call.arguments[1]?.method, call.arguments[0], call.arguments[1]?.body]), [
    ['PUT', '/api/avatars/me/builtin', '{"name":"rocket"}'], ['PUT', '/api/avatars/users/user%2F1/builtin', '{"name":"moon"}'],
  ])
})

test('a removal deletes on the owner\'s route and answers with the built-in avatar', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', respond({ avatar_url: '/api/avatars/builtin/sun' }))
  assert.deepEqual(await removeMyAvatar(), { avatar_url: '/api/avatars/builtin/sun' })
  await removeUserAvatar('user/1')
  assert.deepEqual(fetch.mock.calls.map((call) => [call.arguments[1]?.method, call.arguments[0]]), [
    ['DELETE', '/api/avatars/me'], ['DELETE', '/api/avatars/users/user%2F1'],
  ])
})

test('a refused or malformed answer is not a stored image', async (t) => {
  signIn(t)
  const fetch = t.mock.method(globalThis, 'fetch', respond({ detail: 'The image is too large' }, 413))
  await assert.rejects(uploadMyAvatar(new Blob(['x'])), (error) => error instanceof ApiError && error.status === 413 && error.message === 'The image is too large')
  fetch.mock.mockImplementation(respond({}))
  await assert.rejects(uploadMyAvatar(new Blob(['x'])), z.ZodError)
})

test('an avatar is edited where the engine accepts it', () => {
  const orgAdmin = { ...adminUser(), tenant_id: 'alpha' }
  const platformAdmin = { ...adminUser(), role: 'platform_admin' as const, is_platform_admin: true, tenant_id: null }
  const member = { role: 'member', tenant_id: 'alpha' }
  assert.equal(canEditUserAvatar(orgAdmin, member), true)
  assert.equal(canEditUserAvatar(orgAdmin, { role: 'org_admin', tenant_id: 'alpha' }), true)
  assert.equal(canEditUserAvatar(orgAdmin, { role: 'member', tenant_id: 'beta' }), false)
  assert.equal(canEditUserAvatar(orgAdmin, { role: 'platform_admin', tenant_id: 'alpha' }), false)
  assert.equal(canEditUserAvatar({ ...orgAdmin, tenant_id: null }, { role: 'member', tenant_id: null }), false)
  assert.equal(canEditUserAvatar({ ...orgAdmin, role: 'member' }, member), false)
  assert.equal(canEditUserAvatar(platformAdmin, { role: 'platform_admin', tenant_id: null }), true)
  assert.equal(canEditUserAvatar(platformAdmin, member), true)
  assert.equal(canEditUserAvatar(null, member), false)
})

test('platform and organization admins keep their avatar as rows of the Users page', async (t) => {
  const admin = {
    id: 'pa', email: 'pa@example.test', display_name: 'Platform Admin', role: 'platform_admin', is_active: true, is_genesis: false,
    created_at: null, avatar_url: avatarUrl,
  }
  assert.equal(asAdminUser(admin).avatar_url, avatarUrl)
  t.mock.method(globalThis, 'fetch', respond({ ...admin, role: 'org_admin', tenant_id: 'alpha' }))
  assert.equal((await setOrgAdminActive('pa', true)).avatar_url, avatarUrl)
})
