import type { InfiniteData } from '@tanstack/react-query'

import { listOrgDepartmentOptionsPage, type OrgDepartment, type OrgDepartmentOptionsPage } from './org-departments-api.ts'

/** Prefix of every cached department-name read, so one invalidation reaches every search and page. */
export const orgDepartmentsKey = ['local-departments'] as const

export type OrgDepartmentPages = InfiniteData<OrgDepartmentOptionsPage, string | null>

/** Cursor pages of department names for one search; each search is its own cache entry. */
export function orgDepartmentOptionsQuery(search: string) {
  const term = search.trim()
  return {
    queryKey: [...orgDepartmentsKey, 'page', term] as const,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }: { pageParam: string | null; signal: AbortSignal }) =>
      listOrgDepartmentOptionsPage(term, pageParam, signal),
    getNextPageParam: (page: OrgDepartmentOptionsPage) => page.next_cursor ?? undefined,
  }
}

/** The loaded departments in page order; one a later page repeats (a rename can move a row between reads) keeps its first place. */
export function distinctOrgDepartments(data: OrgDepartmentPages | undefined): readonly OrgDepartment[] {
  const seen = new Set<string>()
  return (data?.pages ?? []).flatMap((page) => page.items.filter((department) => {
    if (seen.has(department.id)) return false
    seen.add(department.id)
    return true
  }))
}

/** `data` with the renamed department's new name on every loaded page, ahead of the refetch that confirms it. */
export function renameOrgDepartmentInPages(data: OrgDepartmentPages | undefined, renamed: OrgDepartment): OrgDepartmentPages | undefined {
  return data && {
    ...data,
    pages: data.pages.map((page) => ({
      ...page,
      items: page.items.map((department) => department.id === renamed.id ? { id: renamed.id, name: renamed.name } : department),
    })),
  }
}
