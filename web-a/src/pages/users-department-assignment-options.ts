import { hashKey, queryOptions } from '@tanstack/react-query'

import { groupDepartmentAssignments, listDepartmentAssignments, listDepartmentsPage } from '../lib/departments-api.ts'

export const departmentDirectoryKey = (tenantId: string) => ['admin-departments', tenantId] as const

export const departmentPagesKey = (tenantId: string) => [...departmentDirectoryKey(tenantId), 'page'] as const

export const departmentPageKey = (tenantId: string, search: string, cursor: string | null) =>
  [...departmentPagesKey(tenantId), search, cursor] as const

export function departmentPageOptions(tenantId: string, search: string, cursor: string | null) {
  return queryOptions({
    queryKey: departmentPageKey(tenantId, search, cursor),
    queryFn: ({ signal }) => listDepartmentsPage({ tenantId, search, cursor }, signal),
  })
}

export const departmentAssignmentsKey = (tenantId: string) => [...departmentDirectoryKey(tenantId), 'assignments'] as const

export function departmentAssignmentsOptions(tenantId: string, userIds: readonly string[]) {
  const sortedIds = [...new Set(userIds)].sort()
  return queryOptions({
    queryKey: [...departmentAssignmentsKey(tenantId), sortedIds] as const,
    queryFn: ({ signal }) => listDepartmentAssignments(tenantId, sortedIds, signal),
    select: groupDepartmentAssignments,
    enabled: sortedIds.length > 0,
  })
}

/**
 * Roster pages (user ids per page) holding at least one of the rendered row indexes, plus the pages `kept` (their
 * assignments failed to load), in roster order.
 */
export function observedAssignmentPages(
  pages: readonly (readonly string[])[],
  rows: readonly number[],
  kept: (userIds: readonly string[]) => boolean = () => false,
) {
  const observed: (readonly string[])[] = []
  let start = 0
  for (const userIds of pages) {
    const end = start + userIds.length
    if (rows.some((row) => row >= start && row < end) || kept(userIds)) observed.push(userIds)
    start = end
  }
  return observed
}

/** The hashed assignment query key of a roster page (its sorted ids), as the query cache hashes it. */
export const assignmentsPageHash = (tenantId: string, userIds: readonly string[]) =>
  hashKey(departmentAssignmentsOptions(tenantId, userIds).queryKey)

/** Look up the result requested for a page by that page's own sorted ids; `results` pairs with `pages` by position. */
export function assignmentsByPage<Result>(tenantId: string, pages: readonly (readonly string[])[], results: readonly Result[]) {
  const byPage = new Map(pages.map((userIds, index) => [assignmentsPageHash(tenantId, userIds), results[index]]))
  return (userIds: readonly string[]) => byPage.get(assignmentsPageHash(tenantId, userIds))
}
