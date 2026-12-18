import { hashKey, keepPreviousData, useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'

import { useDebouncedValue } from '@/hooks/use-debounced-value'
import { useSessionMutation as useMutation } from '@/hooks/use-session-mutation'
import { listDepartments } from '@/lib/departments-api'
import {
  assignmentsByPage, assignmentsPageHash, departmentAssignmentsKey, departmentAssignmentsOptions, departmentDirectoryKey, departmentPageOptions,
  observedAssignmentPages,
} from './users-department-assignment-options'
import { createDepartmentOptions, deleteDepartmentOptions, mergeDepartmentOptions, replaceUserDepartmentsOptions, renameDepartmentOptions } from './users-department-mutations'

export function useMergeDepartment() {
  return useMutation(mergeDepartmentOptions(useQueryClient()))
}

export function useRenameDepartment() {
  return useMutation(renameDepartmentOptions(useQueryClient()))
}

export function useDeleteDepartment() {
  return useMutation(deleteDepartmentOptions(useQueryClient()))
}

export function useDepartments(tenantId: string) {
  const queryClient = useQueryClient()
  const departments = useQuery({
    queryKey: departmentDirectoryKey(tenantId),
    queryFn: ({ signal }) => listDepartments(tenantId, signal),
  })

  const create = useMutation(createDepartmentOptions(queryClient))

  const assign = useMutation(replaceUserDepartmentsOptions(queryClient))

  return { departments, create, assign }
}

export function useCreateDepartment() {
  return useMutation(createDepartmentOptions(useQueryClient()))
}

export function useReplaceUserDepartments() {
  return useMutation(replaceUserDepartmentsOptions(useQueryClient()))
}

const searchDelayMs = 300
const firstPage: readonly (string | null)[] = [null]

/**
 * One page of the tenant's department directory for a typed search, read through a stack of server cursors (the first
 * is `null`). A new search starts again from its first page; the previous page stays on screen while the next loads.
 */
export function useDepartmentPages(tenantId: string) {
  const [input, setInput] = useState('')
  const search = useDebouncedValue(input.trim(), searchDelayMs)
  const [position, setPosition] = useState({ search, cursors: firstPage })
  // Navigation belongs to one search: a new search (even back to an earlier one) starts from its first page.
  if (position.search !== search) setPosition({ search, cursors: firstPage })
  const cursors = position.search === search ? position.cursors : firstPage
  const page = useQuery({ ...departmentPageOptions(tenantId, search, cursors.at(-1) ?? null), placeholderData: keepPreviousData })
  const next = page.data?.next_cursor ?? null
  return {
    input, setInput, search, page,
    pageNumber: cursors.length,
    paged: next !== null || cursors.length > 1,
    hasNext: next !== null && !page.isPlaceholderData,
    goNext: () => { if (next !== null && !page.isPlaceholderData) setPosition({ search, cursors: [...cursors, next] }) },
    goPrevious: () => setPosition({ search, cursors: cursors.slice(0, -1) }),
  }
}

export type DepartmentPages = ReturnType<typeof useDepartmentPages>

/**
 * Subscribes only to the assignment pages of rendered (visible, overscan and pinned) roster `rows`, plus pages whose
 * assignments failed to load: those stay subscribed until a retry loads them, so their Retry stays on screen wherever
 * the window moves (only failed pages are added).
 */
export function useDepartmentAssignments(tenantId: string, pages: readonly (readonly string[])[], rows: readonly number[]) {
  // Failed = the last settled load was an error. Not `status`: a retry of a page without data is `pending` while it
  // runs, and dropping the page then would cancel the retry and revert it to the error.
  const failed = new Set(useQueryClient().getQueryCache()
    .findAll({ queryKey: departmentAssignmentsKey(tenantId), predicate: ({ state }) => state.errorUpdatedAt > state.dataUpdatedAt })
    .map((query) => hashKey(query.queryKey)))
  const observedPages = observedAssignmentPages(pages, rows, (userIds) => failed.size > 0 && failed.has(assignmentsPageHash(tenantId, userIds)))
  const results = useQueries({
    queries: observedPages.map((userIds) => departmentAssignmentsOptions(tenantId, userIds)),
  })
  return { assignmentsFor: assignmentsByPage(tenantId, observedPages, results), error: results.find((page) => page.isError) }
}
