import { hashKey, useQueries, useQuery, useQueryClient } from '@tanstack/react-query'

import { useSessionMutation as useMutation } from '@/hooks/use-session-mutation'
import { listDepartments } from '@/lib/departments-api'
import {
  assignmentsByPage, assignmentsPageHash, departmentAssignmentsKey, departmentAssignmentsOptions, departmentDirectoryKey,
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
