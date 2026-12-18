import { keepPreviousData } from '@tanstack/react-query'
import { useState } from 'react'

import { OrgDepartmentCard } from '@/components/org-department-card'
import { RequestErrorToast } from '@/components/request-error-toast'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useInfiniteQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { useAuth } from '@/hooks/use-auth'
import { useDebouncedValue } from '@/hooks/use-debounced-value'
import { useTranslation } from '@/hooks/use-translation'
import { userFacingRequestError } from '@/lib/http'
import { distinctOrgDepartments, orgDepartmentOptionsQuery } from '@/lib/org-departments-query'

export function OrgDepartments() {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const { user } = useAuth()
  const [draft, setDraft] = useState('')
  const search = useDebouncedValue(draft).trim()
  // The previous list stays on screen while a new search loads, so a card that the new search keeps (and its open roster) stays mounted.
  const departments = useInfiniteQuery({ ...orgDepartmentOptionsQuery(search), placeholderData: keepPreviousData })
  const loaded = distinctOrgDepartments(departments.data)

  return (
    <section aria-labelledby="local-departments-heading" className="space-y-4">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div className="space-y-1">
          <h2 id="local-departments-heading" className="font-display text-lg font-semibold">{translate("Org departments")}</h2>
          <p className="text-sm text-muted-foreground">{translate("Departments managed in this company.")}</p>
        </div>
        <Input
          type="search"
          className="h-9 max-w-xs"
          placeholder={translate("Search")}
          aria-label={translate("Search org departments")}
          maxLength={100}
          value={draft}
          onChange={scope.effect((event) => setDraft(event.target.value))}
        />
      </div>
      {departments.isError ? (
        <div className="space-y-3">
          <RequestErrorToast error={departments.error} message={userFacingRequestError(departments.error, departments.isFetchNextPageError
            ? translate("Unable to load more org departments.")
            : translate("Unable to load org departments. Try again."))} />
          <Button variant="outline" disabled={departments.isFetching} onClick={() => {
            void (departments.isFetchNextPageError ? departments.fetchNextPage() : departments.refetch())
          }}>{translate("Retry")}</Button>
        </div>
      ) : null}
      {departments.isPending ? (
        <p role="status" className="text-sm text-muted-foreground">{translate("Loading org departments...")}</p>
      ) : loaded.length > 0 ? (
        <ul aria-busy={departments.isPlaceholderData} className="grid grid-cols-1 items-start gap-4 sm:grid-cols-2 xl:grid-cols-3">
          {loaded.map((department) => (
            <li key={department.id} className="min-w-0" aria-label={department.name}>
              <OrgDepartmentCard department={department} canEdit={user?.role === 'org_admin'} />
            </li>
          ))}
        </ul>
      ) : departments.data && !departments.isPlaceholderData ? (
        <p className="text-sm text-muted-foreground">
          {search !== ''
            ? translate("No org departments match “{query}”.", { query: search })
            : <>{translate("No org departments yet.")}{' '}{user?.role === 'org_admin'
              ? translate("Add departments in the admin console on Users.")
              : translate("Ask an org admin to add departments.")}</>}
        </p>
      ) : null}
      {departments.hasNextPage && !departments.isFetchNextPageError && !departments.isPlaceholderData ? (
        <Button variant="outline" className="min-h-11 min-w-32" disabled={departments.isFetching} onClick={() => { void departments.fetchNextPage() }}>
          {departments.isFetchingNextPage ? translate("Loading more departments…") : translate("Load more departments")}
        </Button>
      ) : null}
    </section>
  )
}
