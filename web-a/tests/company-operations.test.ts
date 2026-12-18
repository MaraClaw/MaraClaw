import assert from 'node:assert/strict'
import test from 'node:test'
import { MutationObserver, QueryClient } from '@tanstack/react-query'
import { z } from 'zod'

import { companyActivationOptions, companyRuntimeOptions, companyTierChangeOptions, companyTierPreviewOptions } from '../src/hooks/company-options.ts'
import { changeCompanyTier, getCompanyRuntime, previewCompanyTier, toggleCompany } from '../src/lib/companies-api.ts'
import { ApiError } from '../src/lib/http.ts'
import { loadVietnamese, localeTag, translate, type Locale, type Translator } from '../src/lib/i18n.ts'
import { managedStorageFields } from '../src/pages/company-runtime-storage.ts'
import { companyId, emptyManagedStorage, runtimePage, tierPreview, unsettledManagedStorage } from './company-operations-fixtures.ts'
import { assertForwardsCancellation } from './helpers.ts'

await loadVietnamese()

test('desired activation sends an encoded id and explicit state, and validates restore counts', async t => {
  const result = { ok: true, is_active: true, restored_members: 3, inactive_members: 2 }
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _init?: RequestInit) => Response.json(result))
  assert.deepEqual(await toggleCompany({ companyId: 'company/+', isActive: true }), result)
  const [url, init] = fetch.mock.calls[0]?.arguments ?? []
  assert.equal(url, '/api/admin/companies/company%2F%2B/toggle')
  assert.equal(init?.method, 'PUT')
  assert.deepEqual(JSON.parse(String(init?.body)), { is_active: true })
  fetch.mock.mockImplementation(async () => Response.json({ ok: true, is_active: true }))
  await assert.rejects(toggleCompany({ companyId, isActive: true }), z.ZodError)
})

test('tier preview and apply use independent validated endpoints and preserve expected tier', async t => {
  const caller = new AbortController()
  const { signal } = caller
  const fetch = t.mock.method(globalThis, 'fetch', async (url: RequestInfo | URL, _init?: RequestInit) => Response.json(String(url).endsWith('/preview')
    ? tierPreview : { tenant_id: companyId, previous_tier: 'max', tier: 'pro', changed: true, closed_pressure_episodes: 2 }))
  const preview = await previewCompanyTier('company/+', 'pro', signal)
  assert.equal(preview.accounts.over_limit, 4)
  assert.equal(preview.running_guests.length, 1)
  assertForwardsCancellation(fetch.mock.calls[0]?.arguments[1]?.signal, caller)
  await changeCompanyTier('company/+', { target_tier: 'pro', expected_tier: 'max' })
  assert.deepEqual(fetch.mock.calls.map(call => [call.arguments[0], call.arguments[1]?.method, JSON.parse(String(call.arguments[1]?.body))]), [
    ['/api/admin/companies/company%2F%2B/tier/preview', 'POST', { target_tier: 'pro' }],
    ['/api/admin/companies/company%2F%2B/tier', 'PATCH', { target_tier: 'pro', expected_tier: 'max' }],
  ])
  fetch.mock.mockImplementation(async () => Response.json({ ...tierPreview, accounts: { used: 'seven' } }))
  await assert.rejects(previewCompanyTier(companyId, 'pro'), z.ZodError)
})

test('runtime pages bind company and opaque cursor, forward cancellation and preserve zero diagnostics', async t => {
  const caller = new AbortController()
  const { signal } = caller
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _init?: RequestInit) => Response.json(runtimePage))
  const result = await getCompanyRuntime('company/+', 'opaque/+ ?=', signal)
  const [url, init] = fetch.mock.calls[0]?.arguments ?? []
  const request = new URL(String(url), 'https://example.test')
  assert.equal(request.pathname, '/api/admin/companies/company%2F%2B/runtime')
  assert.deepEqual(Object.fromEntries(request.searchParams), { limit: '50', cursor: 'opaque/+ ?=' })
  assertForwardsCancellation(init?.signal, caller)
  assert.equal(result.items[0]?.observation.exit_code, 0)
  assert.equal(result.items[0]?.observation.running, false)
  assert.equal(result.items[0]?.observation.oom_killed_since_last_start, false)
  assert.equal(result.items[0]?.workspace?.used_bytes, 0)
  fetch.mock.mockImplementation(async () => Response.json({ ...runtimePage, items: [{ ...runtimePage.items[0], observation: { state: 'stopped' } }] }))
  await assert.rejects(getCompanyRuntime(companyId, null), z.ZodError)
})

const [healthy] = runtimePage.items
const runtimeWith = (managed_storage: unknown) => ({ ...runtimePage, items: [{ ...healthy, managed_storage }] })

test('runtime pages keep the managed storage breakdown, with null for local storage and zeros for an empty managed one', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, _init?: RequestInit) => Response.json(runtimePage))
  assert.deepEqual((await getCompanyRuntime(companyId, null)).items[0]?.managed_storage, emptyManagedStorage)
  fetch.mock.mockImplementation(async () => Response.json(runtimeWith(null)))
  assert.equal((await getCompanyRuntime(companyId, null)).items[0]?.managed_storage, null)
})

test('a runtime agent without a managed storage breakdown is refused rather than read as local storage', async t => {
  const { managed_storage: _omitted, ...withoutStorage } = healthy
  t.mock.method(globalThis, 'fetch', async () => Response.json({ ...runtimePage, items: [withoutStorage] }))
  await assert.rejects(getCompanyRuntime(companyId, null), z.ZodError)
})

for (const counter of Object.keys(emptyManagedStorage)) {
  test(`a managed storage breakdown whose ${counter} is missing or not a number is refused`, async t => {
    const { [counter as keyof typeof emptyManagedStorage]: _omitted, ...missing } = emptyManagedStorage
    const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(runtimeWith(missing)))
    await assert.rejects(getCompanyRuntime(companyId, null), z.ZodError)
    fetch.mock.mockImplementation(async () => Response.json(runtimeWith({ ...emptyManagedStorage, [counter]: '1024' })))
    await assert.rejects(getCompanyRuntime(companyId, null), z.ZodError)
  })
}

function formattersFor(locale: Locale) {
  const t: Translator = (key, ...values) => translate(locale, key, values[0])
  return { t, number: (value: number, options?: Intl.NumberFormatOptions) => new Intl.NumberFormat(localeTag[locale], options).format(value) }
}
const en = formattersFor('en')
const MIB = 1024 ** 2
const storageRows = (input: Parameters<typeof managedStorageFields>[0], formatters = en) =>
  managedStorageFields(input, formatters).map(({ key, label, value }) => [key, label, value])
const managed = (counters: Partial<typeof emptyManagedStorage>) => ({ ...emptyManagedStorage, ...counters })

for (const [name, input, expected] of [
  ['local storage has no managed charges to report', null, [['local', 'Managed storage', 'Local storage']]],
  ['an empty managed bucket reads as zeros and nothing pending', emptyManagedStorage, [
    ['charged', 'Managed storage charged', '0 B'], ['pending', 'Pending storage charges', 'None'], ['unknown', 'Of which unknown outcome', 'None'],
  ]],
  ['pending and unknown keys together count each key and byte once', unsettledManagedStorage, [
    ['charged', 'Managed storage charged', '1 GiB'], ['pending', 'Pending storage charges', '256 MiB of 1 GiB charged (25%) on 5 keys'],
    ['unknown', 'Of which unknown outcome', '64 MiB on 2 keys'],
  ]],
  ['in-flight keys alone leave the unknown subset empty', managed({ charged_bytes: 2048 * MIB, pending_keys: 1, pending_bytes: 256 * MIB }), [
    ['charged', 'Managed storage charged', '2 GiB'], ['pending', 'Pending storage charges', '256 MiB of 2 GiB charged (12.5%) on 1 key'],
    ['unknown', 'Of which unknown outcome', 'None'],
  ]],
  ['unknown keys alone are the whole affected figure', managed({ charged_bytes: 512 * MIB, unknown_keys: 1, unknown_bytes: 128 * MIB }), [
    ['charged', 'Managed storage charged', '512 MiB'], ['pending', 'Pending storage charges', '128 MiB of 512 MiB charged (25%) on 1 key'],
    ['unknown', 'Of which unknown outcome', '128 MiB on 1 key'],
  ]],
  ['a key that reserves nothing still counts as a pending key', managed({ charged_bytes: 1024 * MIB, pending_keys: 1 }), [
    ['charged', 'Managed storage charged', '1 GiB'], ['pending', 'Pending storage charges', '0 B of 1 GiB charged (0%) on 1 key'],
    ['unknown', 'Of which unknown outcome', 'None'],
  ]],
  ['keys with nothing charged have no share to divide by', managed({ pending_keys: 2, unknown_keys: 1 }), [
    ['charged', 'Managed storage charged', '0 B'], ['pending', 'Pending storage charges', '0 B of 0 B charged on 3 keys'],
    ['unknown', 'Of which unknown outcome', '0 B on 1 key'],
  ]],
  ['small figures stay in bytes', managed({ charged_bytes: 4096, pending_keys: 1, pending_bytes: 512 }), [
    ['charged', 'Managed storage charged', '4,096 B'], ['pending', 'Pending storage charges', '512 B of 4,096 B charged (12.5%) on 1 key'],
    ['unknown', 'Of which unknown outcome', 'None'],
  ]],
] as const) test(`${name}`, () => {
  assert.deepEqual(storageRows(input), expected)
})

test('a breakdown that charges less than it affects never shows NaN, Infinity or a share', () => {
  const rows = storageRows(managed({ pending_keys: 1, pending_bytes: 1024 }))
  assert.deepEqual(rows[1], ['pending', 'Pending storage charges', '1,024 B of 0 B charged on 1 key'])
  assert.equal(rows.every(([, , value]) => !/NaN|Infinity|%/.test(value ?? '')), true)
})

test('Vietnamese storage figures keep the English structure and the local number format', () => {
  assert.deepEqual(storageRows(unsettledManagedStorage, formattersFor('vi')), [
    ['charged', 'Dung lượng lưu trữ được quản lý đã tính', '1 GiB'],
    ['pending', 'Khoản tính dung lượng đang chờ', '256 MiB trên tổng 1 GiB đã tính (25%), 5 khóa đối tượng'],
    ['unknown', 'Trong đó chưa rõ kết quả', '64 MiB, 2 khóa đối tượng'],
  ])
  assert.deepEqual(storageRows(null, formattersFor('vi')), [['local', 'Dung lượng lưu trữ được quản lý', 'Lưu trữ cục bộ']])
  assert.equal(storageRows(emptyManagedStorage, formattersFor('vi'))[1]?.[2], 'Không có')
})

test('inventory caches isolate companies and pages; preview is idle until a target is reviewed', async t => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(runtimePage))
  const first = companyRuntimeOptions(companyId, null)
  const second = companyRuntimeOptions(companyId, 'next')
  const foreign = companyRuntimeOptions('another-company', null)
  client.setQueryData(first.queryKey, runtimePage)
  assert.equal(client.getQueryData(second.queryKey), undefined)
  assert.equal(client.getQueryData(foreign.queryKey), undefined)
  assert.notDeepEqual(companyTierPreviewOptions(companyId, 'pro').queryKey, companyTierPreviewOptions(companyId, 'ultra').queryKey)
  assert.equal(typeof companyTierPreviewOptions(companyId, null).queryFn, 'symbol')
  await client.fetchQuery(second)
  assert.equal(fetch.mock.calls.length, 1)
})

for (const operation of ['activation', 'tier'] as const) {
  test(`${operation} success invalidates the shared company family and its affected adjacent surfaces`, async t => {
    const client = new QueryClient()
    t.after(() => client.clear())
    for (const family of ['admin-companies', 'admin-users', 'admin-user', 'admin-resource-pressure', 'admin-capacity', 'unrelated']) client.setQueryData([family, 'detail'], {})
    t.mock.method(globalThis, 'fetch', async () => Response.json(operation === 'activation'
      ? { ok: true, is_active: true, restored_members: 3, inactive_members: 2 }
      : { tenant_id: companyId, previous_tier: 'max', tier: 'pro', changed: true, closed_pressure_episodes: 2 }))
    if (operation === 'activation') await new MutationObserver(client, companyActivationOptions(client)).mutate({ companyId, isActive: true })
    else await new MutationObserver(client, companyTierChangeOptions(client, companyId)).mutate({ target_tier: 'pro', expected_tier: 'max' })
    const affected = operation === 'activation' ? ['admin-companies', 'admin-users', 'admin-user'] : ['admin-companies', 'admin-resource-pressure', 'admin-capacity']
    for (const family of affected) assert.equal(client.getQueryState([family, 'detail'])?.isInvalidated, true)
    assert.equal(client.getQueryState(['unrelated', 'detail'])?.isInvalidated, false)
  })
}

test('a tier conflict refreshes company stats and preview without retrying or invalidating pressure', async t => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const stats = ['admin-companies', 'stats', companyId]
  const preview = companyTierPreviewOptions(companyId, 'pro').queryKey
  for (const key of [stats, preview, ['admin-resource-pressure']]) client.setQueryData(key, {})
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: { code: 'company_tier_changed', message: 'Tier changed' } }, { status: 409 }))
  await assert.rejects(new MutationObserver(client, companyTierChangeOptions(client, companyId)).mutate({ target_tier: 'pro', expected_tier: 'max' }), error => error instanceof ApiError && error.status === 409)
  assert.equal(fetch.mock.calls.length, 1)
  assert.equal(client.getQueryState(stats)?.isInvalidated, true)
  assert.equal(client.getQueryState(preview)?.isInvalidated, true)
  assert.equal(client.getQueryState(['admin-resource-pressure'])?.isInvalidated, false)
})
