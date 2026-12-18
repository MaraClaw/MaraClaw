import { useLayoutEffect, useState } from 'react'
import type { UseFormRegisterReturn } from 'react-hook-form'

import { RequestErrorToast } from '@/components/request-error-toast'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select } from '@/components/ui/select'
import { useWorkspaceSession } from '@/hooks/session-workspace'
import { useTranslation } from '@/hooks/use-translation'
import type { OrgDepartmentChoices } from '@/hooks/use-org-department-choices'

/** The Department field of agent creation: a searchable, paged choice of org departments with its retry and focus handling. */
export function AgentCreateDepartmentField({ choices, select, error, focusSelect }: {
  readonly choices: OrgDepartmentChoices
  /** The form's registration of `department_id`, spread onto the select. */
  readonly select: UseFormRegisterReturn<'department_id'>
  readonly error: string | undefined
  readonly focusSelect: () => void
}) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const { query, listed, options, term, unavailable } = choices
  const [retryButton, setRetryButton] = useState<HTMLButtonElement | null>(null)

  useLayoutEffect(() => {
    if (!retryButton || query.isFetching) return
    if (scope.isCurrent() && !unavailable && document.activeElement === retryButton) focusSelect()
  }, [focusSelect, query.isFetching, retryButton, scope, unavailable])

  const status = query.isPending
    ? translate("Loading org departments...")
    : listed.length > 0 || query.isError
      ? ''
      : term === ''
        ? translate("No org departments yet. Ask a company admin to create one, or choose another visibility.")
        : translate("No org departments match “{query}”.", { query: term })

  return (
    <div className="space-y-2">
      <Label htmlFor="department">{translate("Department (required)")}</Label>
      <Input
        type="search"
        aria-label={translate("Search departments")}
        maxLength={100}
        placeholder={translate("Search")}
        value={choices.search}
        onChange={scope.effect((event) => choices.setSearch(event.target.value))}
        onKeyDown={(event) => { if (event.key === 'Enter') event.preventDefault() }}
      />
      <Select
        id="department"
        {...select}
        required
        disabled={unavailable}
        aria-invalid={Boolean(error)}
        aria-describedby={`department-description department-status department-admin-hint${error ? ' department-error' : ''}`}
      >
        <option value="">{translate("Choose a department")}</option>
        {options.map((department) => (
          <option key={department.id} value={department.id}>{department.name}</option>
        ))}
      </Select>
      {query.hasNextPage && !query.isFetchNextPageError ? (
        <Button type="button" variant="outline" disabled={query.isFetching} onClick={() => { void query.fetchNextPage() }}>
          {query.isFetchingNextPage ? translate("Loading more departments…") : translate("Load more departments")}
        </Button>
      ) : null}
      <p id="department-description" className="text-sm text-muted-foreground">
        {translate("Members of this department can use the agent. You remain its creator and can manage it.")}</p>
      <p id="department-status" role="status" className="text-sm text-muted-foreground">{status}</p>
      {query.isError || retryButton ? (
        <>{query.isError ? <RequestErrorToast error={query.error} message="Unable to load org departments. Try again or choose another visibility." /> : null}
        <Button
          type="button"
          variant="outline"
          aria-disabled={query.isFetching}
          aria-busy={query.isFetching}
          onBlur={() => setRetryButton(null)}
          onClick={scope.effect((event) => {
            if (query.isFetching) return
            const button = event.currentTarget
            setRetryButton(button)
            void (query.isFetchNextPageError ? query.fetchNextPage() : query.refetch({ cancelRefetch: false }))?.then(scope.effect(() => {
              if (document.activeElement !== button) setRetryButton(null)
            }))
          })}
        >
          {translate("Retry departments")}</Button></>
      ) : null}
      <p id="department-admin-hint" className="text-sm text-muted-foreground">{translate("Company admins manage org departments and membership.")}</p>
      {error ? <p id="department-error" className="text-sm text-destructive">{error}</p> : null}
    </div>
  )
}
