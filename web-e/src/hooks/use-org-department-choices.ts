import { useSearchChoices } from '@/hooks/use-search-choices'
import { orgDepartmentOptionsQuery } from '@/lib/org-departments-query'

/** The department choices of the agent-creation form: the own-tenant department names. Never an agent grant. */
export function useOrgDepartmentChoices(enabled: boolean) {
  return useSearchChoices(orgDepartmentOptionsQuery, enabled)
}

export type OrgDepartmentChoices = ReturnType<typeof useOrgDepartmentChoices>
