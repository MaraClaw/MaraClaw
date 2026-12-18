import assert from 'node:assert/strict'
import { test } from 'node:test'
import type { InfiniteData } from '@tanstack/react-query'

import {
  distinctOrgDepartments, orgDepartmentOptionsQuery, orgDepartmentsKey, renameOrgDepartmentInPages,
} from '../src/lib/org-departments-query.ts'
import type { OrgDepartmentOptionsPage } from '../src/lib/org-departments-api.ts'

const engineering = { id: 'engineering', name: 'Engineering' }
const sales = { id: 'sales', name: 'Sales' }
const support = { id: 'support', name: 'Support' }
const pages = (...items: OrgDepartmentOptionsPage['items'][]): InfiniteData<OrgDepartmentOptionsPage, string | null> => ({
  pages: items.map((page, index) => ({ items: page, next_cursor: index < items.length - 1 ? `page-${index + 2}` : null })),
  pageParams: items.map((_, index) => index === 0 ? null : `page-${index + 1}`),
})

test('each search owns one cache entry under the department prefix, whatever its surrounding spaces', () => {
  // Given / When
  const padded = orgDepartmentOptionsQuery('  eng ')
  const exact = orgDepartmentOptionsQuery('eng')
  const everything = orgDepartmentOptionsQuery('')
  // Then
  assert.deepEqual(padded.queryKey, exact.queryKey)
  assert.notDeepEqual(everything.queryKey, exact.queryKey)
  for (const options of [padded, exact, everything]) assert.deepEqual(options.queryKey.slice(0, orgDepartmentsKey.length), orgDepartmentsKey)
})

test('a page is read for its search from the position the previous page returned', async (context) => {
  // Given
  const requested: string[] = []
  context.mock.method(globalThis, 'fetch', async (path: string) => {
    requested.push(path)
    return Response.json({ items: [engineering], next_cursor: 'following' })
  })
  const options = orgDepartmentOptionsQuery(' eng ')
  const signal = new AbortController().signal
  // When
  const first = await options.queryFn({ pageParam: options.initialPageParam, signal })
  const following = options.getNextPageParam(first)
  assert.ok(following !== undefined)
  const second = await options.queryFn({ pageParam: following, signal })
  // Then
  assert.deepEqual(requested, [
    '/api/departments/options/page?limit=20&search=eng',
    '/api/departments/options/page?limit=20&search=eng&cursor=following',
  ])
  assert.deepEqual(second.items, [engineering])
})

test('the last page ends the traversal', () => {
  // Given
  const options = orgDepartmentOptionsQuery('')
  // When / Then
  assert.equal(options.getNextPageParam({ items: [], next_cursor: null }), undefined)
  assert.equal(options.getNextPageParam({ items: [], next_cursor: 'more' }), 'more')
})

test('a department a later page repeats is listed once, in its first position', () => {
  // Given
  const data = pages([engineering, sales], [sales, support])
  // When / Then
  assert.deepEqual(distinctOrgDepartments(data), [engineering, sales, support])
  assert.deepEqual(distinctOrgDepartments(undefined), [])
})

test('a rename reaches every loaded page and leaves the cursors and other departments alone', () => {
  // Given
  const data = pages([engineering, sales], [support])
  // When
  const renamed = renameOrgDepartmentInPages(data, { id: 'support', name: 'Customer support' })
  // Then
  assert.deepEqual(renamed?.pages.map((page) => page.items), [[engineering, sales], [{ id: 'support', name: 'Customer support' }]])
  assert.deepEqual(renamed?.pages.map((page) => page.next_cursor), ['page-2', null])
  assert.deepEqual(renamed?.pageParams, data.pageParams)
  assert.equal(renameOrgDepartmentInPages(undefined, engineering), undefined)
})
