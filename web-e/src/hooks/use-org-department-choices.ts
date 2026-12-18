import { useState } from 'react'

import { useInfiniteQuery } from '@/hooks/session-workspace'
import { useDebouncedValue } from '@/hooks/use-debounced-value'
import type { OrgDepartment } from '@/lib/org-departments-api'
import { distinctOrgDepartments, orgDepartmentOptionsQuery } from '@/lib/org-departments-query'

/**
 * The department choices of the agent-creation form: pages of the own-tenant department names for the typed search,
 * and the chosen department kept apart from them, so a search or page that no longer lists it neither drops nor
 * hides it. It is never an agent grant.
 */
export function useOrgDepartmentChoices(enabled: boolean) {
  const [search, setSearch] = useState('')
  const term = useDebouncedValue(search).trim()
  const query = useInfiniteQuery({ ...orgDepartmentOptionsQuery(term), enabled })
  const [selected, setSelected] = useState<OrgDepartment | null>(null)
  const listed = distinctOrgDepartments(query.data)
  const options = selected === null || listed.some((department) => department.id === selected.id) ? listed : [selected, ...listed]
  return {
    query,
    search,
    setSearch,
    /** The settled search the options answer; empty when no search narrows them. */
    term,
    /** What the search lists, without the retained selection. */
    listed,
    /** `listed` plus the selection when the search does not list it. */
    options,
    /** Nothing can be chosen: no department is selected and none is listed (loading, failed or none match). */
    unavailable: selected === null && listed.length === 0,
    /** Remembers the department with this id from the options, or none for the empty choice. */
    select(id: string) {
      setSelected(options.find((department) => department.id === id) ?? null)
    },
  }
}

export type OrgDepartmentChoices = ReturnType<typeof useOrgDepartmentChoices>
