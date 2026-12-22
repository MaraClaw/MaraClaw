import assert from 'node:assert/strict'
import { test } from 'node:test'
import { ZodError } from 'zod'

import {
  listOrgDepartmentMembersPage, listOrgDepartmentOptionsPage, orgDepartmentNameSchema, renameOrgDepartment,
} from '../src/lib/org-departments-api.ts'
import { assertForwardsCancellation } from './cancellation-fixture.ts'

test('options page asks for the first page with only a limit, forwards the signal and keeps only safe summaries', async (context) => {
  // Given
  const caller = new AbortController()
  const { signal } = caller
  const forwarded: (AbortSignal | null | undefined)[] = []
  const requested: string[] = []
  context.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    requested.push(path)
    forwarded.push(init.signal)
    return Response.json({
      items: [{ id: 'local', name: 'Engineering', tenant_id: 'private', created_at: 'private' }],
      next_cursor: 'gAAAA_next-page=',
    })
  })
  // When
  const page = await listOrgDepartmentOptionsPage('', null, signal)
  // Then
  assert.deepEqual(requested, ['/api/departments/options/page?limit=20'])
  assert.deepEqual(page, { items: [{ id: 'local', name: 'Engineering' }], next_cursor: 'gAAAA_next-page=' })
  assertForwardsCancellation(forwarded, caller)
})

test('options page sends the trimmed search and an opaque cursor encoded, and never a tenant', async (context) => {
  // Given
  const requested: string[] = []
  context.mock.method(globalThis, 'fetch', async (path: string) => {
    requested.push(path)
    return Response.json({ items: [], next_cursor: null })
  })
  const signal = new AbortController().signal
  // When
  await listOrgDepartmentOptionsPage('  R&D / Ops? ', null, signal)
  await listOrgDepartmentOptionsPage('R&D / Ops?', 'gAAAA_this+page/=', signal)
  // Then
  assert.deepEqual(requested, [
    '/api/departments/options/page?limit=20&search=R%26D+%2F+Ops%3F',
    '/api/departments/options/page?limit=20&search=R%26D+%2F+Ops%3F&cursor=gAAAA_this%2Bpage%2F%3D',
  ])
  for (const path of requested) assert.equal(new URL(path, 'http://engine.test').searchParams.has('tenant_id'), false)
})

for (const search of ['', '   ', '\t\n']) {
  test(`options page leaves the search out for blank input ${JSON.stringify(search)}`, async (context) => {
    // Given
    const requested: string[] = []
    context.mock.method(globalThis, 'fetch', async (path: string) => {
      requested.push(path)
      return Response.json({ items: [], next_cursor: null })
    })
    // When
    await listOrgDepartmentOptionsPage(search, 'position', new AbortController().signal)
    // Then
    assert.deepEqual(requested, ['/api/departments/options/page?limit=20&cursor=position'])
  })
}

const departmentRow = { id: 'local', name: 'Engineering' }
for (const response of [
  {}, { items: [departmentRow] }, { next_cursor: null }, { items: null, next_cursor: null },
  { items: [departmentRow], next_cursor: '' }, { items: [departmentRow], next_cursor: 7 },
  { items: [departmentRow], next_cursor: 'x'.repeat(1025) },
  { items: [{ id: 'local' }], next_cursor: null }, { items: [{ name: 'Engineering' }], next_cursor: null },
  { items: [{ ...departmentRow, name: 42 }], next_cursor: null },
  { items: [{ ...departmentRow, id: '' }], next_cursor: null }, { items: [{ ...departmentRow, name: '' }], next_cursor: null },
  { departments: [departmentRow] },
]) {
  test(`options page rejects malformed page ${JSON.stringify(response).slice(0, 80)}`, async (context) => {
    // Given
    context.mock.method(globalThis, 'fetch', async () => Response.json(response))
    // When
    const page = listOrgDepartmentOptionsPage('', null, new AbortController().signal)
    // Then
    await assert.rejects(page, ZodError)
  })
}

test('options page accepts as many rows as it asked for and rejects one more', async (context) => {
  // Given
  const rows = (count: number) => Array.from({ length: count }, (_, index) => ({ id: `team-${index}`, name: `Team ${index}` }))
  let asked = 0
  let extra = 0
  context.mock.method(globalThis, 'fetch', async (path: string) => {
    asked = Number(new URL(path, 'http://engine.test').searchParams.get('limit'))
    return Response.json({ items: rows(asked + extra), next_cursor: null })
  })
  const signal = new AbortController().signal
  // When
  const full = await listOrgDepartmentOptionsPage('', null, signal)
  extra = 1
  const over = listOrgDepartmentOptionsPage('', null, signal)
  // Then
  assert.ok(asked > 0)
  assert.equal(full.items.length, asked)
  await assert.rejects(over, ZodError)
})
test('options page accepts a 1024-character cursor and an empty last page', async (context) => {
  // Given
  const cursor = 'x'.repeat(1024)
  context.mock.method(globalThis, 'fetch', async () => Response.json({ items: [], next_cursor: cursor }))
  // When
  const long = await listOrgDepartmentOptionsPage('', null, new AbortController().signal)
  context.mock.method(globalThis, 'fetch', async () => Response.json({ items: [], next_cursor: null }))
  const last = await listOrgDepartmentOptionsPage('', cursor, new AbortController().signal)
  // Then
  assert.deepEqual(long, { items: [], next_cursor: cursor })
  assert.deepEqual(last, { items: [], next_cursor: null })
})

test('a failed options page is requested again from the same search and position', async (context) => {
  // Given
  const requested: string[] = []
  context.mock.method(globalThis, 'fetch', async (path: string) => {
    requested.push(path)
    return requested.length === 1
      ? Response.json({ detail: 'Unavailable' }, { status: 503 })
      : Response.json({ items: [departmentRow], next_cursor: null })
  })
  const signal = new AbortController().signal
  // When
  await assert.rejects(listOrgDepartmentOptionsPage('eng', 'position', signal), { status: 503 })
  const retried = await listOrgDepartmentOptionsPage('eng', 'position', signal)
  // Then
  assert.equal(requested.length, 2)
  assert.equal(requested[0], requested[1])
  assert.deepEqual(retried, { items: [departmentRow], next_cursor: null })
})

test('options page discards a response when its forwarded signal is aborted', async (context) => {
  // Given
  const controller = new AbortController()
  context.mock.method(globalThis, 'fetch', async () => {
    controller.abort()
    return Response.json({ items: [], next_cursor: null })
  })
  // When
  const page = listOrgDepartmentOptionsPage('', null, controller.signal)
  // Then
  await assert.rejects(page, { name: 'AbortError' })
})
test('members page encodes the id and position, forwards the signal, and strips private fields without merging duplicate names', async (context) => {
  // Given
  const caller = new AbortController()
  const { signal } = caller
  const forwarded: (AbortSignal | null | undefined)[] = []
  const requested: string[] = []
  const members = [
    { membership_id: '0c929328-fb2a-4b51-83fc-284bf606a040', display_name: 'Alex', avatar_url: '/api/avatars/alex' },
    { membership_id: '91efb1f0-503b-4bb4-8a40-4792f8a8c029', display_name: 'Alex', avatar_url: null },
    { membership_id: '169eb789-1689-49c0-aa96-5da877a58036', display_name: null },
  ]
  context.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    requested.push(path)
    forwarded.push(init.signal)
    return Response.json({ items: members.map((member) => ({
      ...member, email: 'private@example.test', username: 'private', user_id: 'private', role: 'member', tenant_id: 'private',
    })), next_cursor: 'gAAAA_next-page=' })
  })
  // When
  const first = await listOrgDepartmentMembersPage('local/one?#', null, signal)
  const second = await listOrgDepartmentMembersPage('local/one?#', 'gAAAA_this+page/=', signal)
  // Then
  assert.deepEqual(requested, [
    '/api/departments/local%2Fone%3F%23/members/page?limit=50',
    '/api/departments/local%2Fone%3F%23/members/page?limit=50&cursor=gAAAA_this%2Bpage%2F%3D',
  ])
  assert.deepEqual(first, { items: members, next_cursor: 'gAAAA_next-page=' })
  assert.deepEqual(second, first)
  assertForwardsCancellation(forwarded, caller)
})

const memberRow = { membership_id: '0c929328-fb2a-4b51-83fc-284bf606a040', display_name: 'Alex' }
for (const response of [
  {}, { items: [memberRow] }, { next_cursor: null }, { items: null, next_cursor: null },
  { items: [memberRow], next_cursor: '' }, { items: [memberRow], next_cursor: 7 },
  { items: [{ ...memberRow, membership_id: 'not-a-uuid' }], next_cursor: null },
  { items: [{ display_name: 'Alex' }], next_cursor: null },
  { items: [{ membership_id: memberRow.membership_id }], next_cursor: null },
  { items: [{ ...memberRow, display_name: 42 }], next_cursor: null },
  { members: [memberRow] },
]) {
  test(`members page rejects malformed page ${JSON.stringify(response)}`, async (context) => {
    // Given
    context.mock.method(globalThis, 'fetch', async () => Response.json(response))
    // When
    const page = listOrgDepartmentMembersPage('local', null, new AbortController().signal)
    // Then
    await assert.rejects(page, ZodError)
  })
}

test('members page accepts an empty last page', async (context) => {
  // Given
  context.mock.method(globalThis, 'fetch', async () => Response.json({ items: [], next_cursor: null }))
  // When
  const page = await listOrgDepartmentMembersPage('local', null, new AbortController().signal)
  // Then
  assert.deepEqual(page, { items: [], next_cursor: null })
})

test('a failed members page is requested again from the same position', async (context) => {
  // Given
  const requested: string[] = []
  context.mock.method(globalThis, 'fetch', async (path: string) => {
    requested.push(path)
    return requested.length === 1
      ? Response.json({ detail: 'Unavailable' }, { status: 503 })
      : Response.json({ items: [memberRow], next_cursor: null })
  })
  const signal = new AbortController().signal
  // When
  await assert.rejects(listOrgDepartmentMembersPage('local', 'position', signal), { status: 503 })
  const retried = await listOrgDepartmentMembersPage('local', 'position', signal)
  // Then
  assert.equal(requested.length, 2)
  assert.equal(requested[0], requested[1])
  assert.deepEqual(retried, { items: [memberRow], next_cursor: null })
})

test('members page discards a response when its forwarded signal is aborted', async (context) => {
  // Given
  const controller = new AbortController()
  context.mock.method(globalThis, 'fetch', async () => {
    controller.abort()
    return Response.json({ items: [], next_cursor: null })
  })
  // When
  const page = listOrgDepartmentMembersPage('local', null, controller.signal)
  // Then
  await assert.rejects(page, { name: 'AbortError' })
})

test('rename encodes the id and sends only the parsed name', async (context) => {
  // Given
  const name = orgDepartmentNameSchema.parse('  Operations  ')
  const department = { id: 'local/one', name: 'Operations', tenant_id: 'tenant', created_at: '2026-10-18T00:00:00Z' }
  context.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    assert.equal(path, '/api/departments/local%2Fone')
    assert.equal(init.method, 'PATCH')
    assert.equal(init.body, JSON.stringify({ name: 'Operations' }))
    return Response.json(department)
  })
  // When
  const renamed = await renameOrgDepartment(department.id, name)
  // Then
  assert.deepEqual(renamed, department)
})

for (const name of ['', '   ', 'x'.repeat(101)]) {
  test(`name parsing rejects invalid input of length ${name.length}`, () => {
    // Given / When
    const result = orgDepartmentNameSchema.safeParse(name)
    // Then
    assert.equal(result.success, false)
  })
}

test('name parsing accepts the trimmed 100-character boundary', () => {
  // Given
  const name = 'x'.repeat(100)
  // When
  const parsed = orgDepartmentNameSchema.parse(` ${name} `)
  // Then
  assert.equal(parsed, name)
})
