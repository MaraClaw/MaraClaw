import type { QueryClient, QueryFilters } from '@tanstack/react-query'

import { createDepartment, deleteDepartment, mergeDepartment, renameDepartment, setUserDepartments, type Department, type DepartmentAssignments, type DepartmentInput, type DepartmentMergeApply, type DepartmentMergePreview, type DepartmentsPage, type UserDepartments } from '../lib/departments-api.ts'

import { departmentAssignmentsKey, departmentDirectoryKey, departmentPagesKey } from './users-department-assignment-options.ts'

/** Rewrites the departments of every cached directory page of one tenant; other tenants' pages are never visited. */
function patchDirectoryPages(queryClient: QueryClient, tenantId: string, patch: (departments: readonly Department[]) => readonly Department[]) {
  queryClient.setQueriesData<DepartmentsPage>({ queryKey: departmentPagesKey(tenantId) }, (page) => page ? { ...page, items: patch(page.items) } : undefined)
}

type CreateDepartmentInput = DepartmentInput & { readonly tenantId: string }

export function createDepartmentOptions(queryClient: QueryClient) {
  return {
    mutationFn: ({ tenantId, ...input }: CreateDepartmentInput) => createDepartment(tenantId, input),
    // The server orders and filters the directory: the new department is read back into whichever page holds it.
    onSuccess: async (_created: Department, input: CreateDepartmentInput) => {
      await queryClient.invalidateQueries({ queryKey: departmentPagesKey(input.tenantId) })
    },
  }
}

type RenameDepartmentInput = DepartmentInput & {
  readonly tenantId: string
  readonly departmentId: string
}

export function renameDepartmentOptions(queryClient: QueryClient) {
  return {
    mutationFn: ({ tenantId, departmentId, ...input }: RenameDepartmentInput) => renameDepartment(tenantId, departmentId, input),
    onSuccess: (updated: Department, input: RenameDepartmentInput) => {
      patchDirectoryPages(queryClient, input.tenantId, (departments) => departments.map((department) => department.id === updated.id ? updated : department))
      void queryClient.invalidateQueries({ queryKey: departmentPagesKey(input.tenantId) })
    },
  }
}

type ReplaceUserDepartmentsInput = {
  readonly tenantId: string
  readonly userId: string
  readonly departmentIds: readonly string[]
}

type DeleteDepartmentInput = {
  readonly tenantId: string
  readonly departmentId: string
}

function refreshDepartmentMemberships(queryClient: QueryClient, tenantId: string) {
  void queryClient.invalidateQueries({ queryKey: departmentDirectoryKey(tenantId) })
  void queryClient.invalidateQueries({ queryKey: ['admin-users', tenantId] })
  void queryClient.invalidateQueries({ queryKey: ['admin-user'] })
}

export function deleteDepartmentOptions(queryClient: QueryClient) {
  return {
    mutationFn: (input: DeleteDepartmentInput) => deleteDepartment(input.tenantId, input.departmentId),
    onSuccess: (_deleted: void, input: DeleteDepartmentInput) => {
      void queryClient.cancelQueries({ queryKey: departmentDirectoryKey(input.tenantId) })
      patchDirectoryPages(queryClient, input.tenantId, (departments) => departments.filter((department) => department.id !== input.departmentId))
      refreshDepartmentMemberships(queryClient, input.tenantId)
    },
  }
}

export function mergeDepartmentOptions(queryClient: QueryClient) {
  return {
    mutationFn: (input: DepartmentMergeApply) => mergeDepartment(input),
    retry: false,
    onSuccess: (merged: DepartmentMergePreview, input: DepartmentMergeApply) => {
      void queryClient.cancelQueries({ queryKey: departmentDirectoryKey(input.tenantId) })
      patchDirectoryPages(queryClient, input.tenantId, (departments) => departments.filter((department) => department.id !== input.sourceId)
        .map((department) => department.id === input.destinationId ? merged.destination : department))
      refreshDepartmentMemberships(queryClient, input.tenantId)
    },
  }
}

export function replaceUserDepartmentsOptions(queryClient: QueryClient) {
  return {
    mutationFn: (input: ReplaceUserDepartmentsInput) => setUserDepartments(input.tenantId, input.userId, input.departmentIds),
    onSuccess: (updated: UserDepartments, input: ReplaceUserDepartmentsInput) => {
      const filters = {
        queryKey: departmentAssignmentsKey(input.tenantId),
        predicate: ({ queryKey: [, , , userIds] }) => Array.isArray(userIds) && userIds.includes(input.userId),
      } satisfies QueryFilters
      // Preserve any reconciliation already required for other rows on these pages.
      const refresh = new Set(queryClient.getQueryCache().findAll(filters)
        .filter(({ state }) => state.isInvalidated || state.fetchStatus !== 'idle')
        .map(({ queryHash }) => queryHash))
      void queryClient.cancelQueries(filters)
      const replacement = updated.department_ids.map((department_id) => ({
        user_id: updated.user_id,
        tenant_id: updated.tenant_id,
        department_id,
      }))
      queryClient.setQueriesData<DepartmentAssignments>(filters, (current) => current
        ? [...current.filter((row) => row.user_id !== input.userId), ...replacement]
        : undefined)
      void queryClient.invalidateQueries({ ...filters, predicate: ({ queryHash }) => refresh.has(queryHash) })
      // The detail DTO does not carry department IDs; refresh just this user's entry.
      return queryClient.invalidateQueries({ queryKey: ['admin-user', input.userId], exact: true })
    },
  }
}
