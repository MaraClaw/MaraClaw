import { useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { RequestErrorToast } from '@/components/request-error-toast'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select } from '@/components/ui/select'
import { useMutation, useWorkspaceSession } from '@/hooks/session-workspace'
import { useSearchChoices } from '@/hooks/use-search-choices'
import { useTranslation } from '@/hooks/use-translation'
import { handoverAgent } from '@/lib/agents-api'
import { userFacingRequestError } from '@/lib/http'
import { permissionCandidatesQuery } from '@/lib/permission-candidates-query'
import { showRequestError } from '@/lib/request-error-toast'

/** Hands the agent over to a teammate found by name or email. For its creator only: mounting it reads the candidates. */
export function AgentHandover({ agentId }: { readonly agentId: string }) {
  const { t: translate } = useTranslation()
  const session = useWorkspaceSession()
  const queryClient = useQueryClient()
  const { query, search, setSearch, term, listed, options, selected, unavailable, select } = useSearchChoices(
    (text) => permissionCandidatesQuery(agentId, text),
  )
  const transfer = useMutation({
    mutationFn: (newCreatorId: string) => handoverAgent(agentId, newCreatorId),
    // Pending until the agent shows its new creator, which takes this control away.
    onSuccess() {
      toast.success(translate("Ownership transferred"))
      return queryClient.invalidateQueries({ queryKey: ['agent', agentId] })
    },
    onError(error) { showRequestError(userFacingRequestError(error, translate("Unable to transfer ownership.")), error) },
  })
  const status = query.isPending
    ? translate("Loading people…")
    : listed.length > 0 || query.isError
      ? ''
      : term === ''
        ? translate("No one can take over this agent yet.")
        : translate("No people match “{query}”.", { query: term })

  return (
    <div className="space-y-2">
      <Label htmlFor="agent-handover" className="text-sm font-semibold">{translate("Handover ownership")}</Label>
      <Input
        type="search"
        autoComplete="off"
        aria-label={translate("Search by name or email")}
        placeholder={translate("Search by name or email")}
        maxLength={100}
        value={search}
        onChange={session.effect((event) => setSearch(event.target.value))}
      />
      <Select
        id="agent-handover"
        value={selected?.id ?? ''}
        disabled={unavailable || transfer.isPending}
        aria-describedby="agent-handover-status"
        onChange={session.effect((event) => select(event.target.value))}
      >
        <option value="">{translate("Choose a teammate")}</option>
        {options.map((person) => (
          <option key={person.id} value={person.id}>
            {person.email && person.email !== person.name ? `${person.name} (${person.email})` : person.name}
          </option>
        ))}
      </Select>
      {query.hasNextPage && !query.isFetchNextPageError ? (
        <Button variant="outline" disabled={query.isFetching} onClick={() => { void query.fetchNextPage() }}>
          {query.isFetchingNextPage ? translate("Loading more…") : translate("Load more")}
        </Button>
      ) : null}
      <p id="agent-handover-status" role="status" className="text-sm text-muted-foreground">{status}</p>
      {query.isError ? (
        <>
          <RequestErrorToast error={query.error} message="Unable to load handover candidates. Try again." />
          <Button variant="outline" disabled={query.isFetching} onClick={() => {
            void (query.isFetchNextPageError ? query.fetchNextPage() : query.refetch())
          }}>{translate("Retry")}</Button>
        </>
      ) : null}
      <Button variant="outline" disabled={selected === null || transfer.isPending} onClick={() => { if (selected) transfer.mutate(selected.id) }}>
        {translate("Transfer")}
      </Button>
    </div>
  )
}
