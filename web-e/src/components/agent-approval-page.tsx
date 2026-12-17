import { useEffect } from 'react'

import { RequestErrorToast } from '@/components/request-error-toast'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { useQuery } from '@/hooks/session-workspace'
import { usePageNavigation } from '@/hooks/use-page-navigation'
import { useTranslation } from '@/hooks/use-translation'
import { listAgentApprovalPage, type ApprovalOutcome, type ApprovalStatusFilter } from '@/lib/agent-approvals-api'
import { approvalOutcomeCopy } from '@/lib/approval-outcome'
import { ApiError } from '@/lib/http'
import { relativeTime } from '@/lib/relative-time'

/** A decision sent for a request: `settled` is null while it is in flight, then the count of decisions settled by the time it was. */
export type ApprovalHold = { readonly settled: number | null }

function Outcome({ outcome }: { readonly outcome: ApprovalOutcome | null }) {
  const { t: translate } = useTranslation()
  const copy = approvalOutcomeCopy(outcome)
  return (
    <div className="mt-2 space-y-1">
      <Badge variant={copy.variant}>{translate(copy.label)}</Badge>
      <p className="text-xs text-muted-foreground">{translate(copy.detail)}</p>
    </div>
  )
}

/**
 * One keyset page of an agent's approvals for one status filter; the parent remounts it when the filter changes.
 * A request stays locked while its decision is unconfirmed: until a read that began after the decision settled shows
 * the stored state, so a lost answer can never re-enable a request that was in fact resolved.
 */
export function AgentApprovalPage({ agentId, filter, holds, readStamp, onRead, onDecide }: {
  readonly agentId: string
  readonly filter: 'all' | ApprovalStatusFilter
  readonly holds: ReadonlyMap<string, ApprovalHold>
  readonly readStamp: () => number
  /** Told the stamp of each read shown, so decisions that read has confirmed can be forgotten. */
  readonly onRead: (readAfter: number) => void
  readonly onDecide: (id: string, action: 'approve' | 'reject') => void
}) {
  const { t: translate, owned, formatDate, locale } = useTranslation()
  const prefix = ['approvals', agentId, 'page', filter]
  const navigation = usePageNavigation(prefix)
  const rows = useQuery({
    queryKey: [...prefix, navigation.revision, navigation.cursor],
    queryFn: async ({ signal }) => {
      const readAfter = readStamp()
      const page = await listAgentApprovalPage(agentId, {
        cursor: navigation.cursor, signal, ...(filter === 'all' ? {} : { statusFilter: filter }),
      })
      return { page, readAfter }
    },
    retry: false,
    staleTime: 0,
    gcTime: 0,
    refetchOnMount: 'always',
  })
  const page = rows.data?.page
  const read = rows.data
  const readAfter = read?.readAfter ?? -1
  useEffect(() => { if (read) onRead(read.readAfter) }, [read, onRead])
  const cursorRejected = rows.error instanceof ApiError && rows.error.status === 400
  // A page the last decisions emptied has nothing left to show: continue from the page before it.
  const emptied = page !== undefined && !rows.isFetching && page.items.length === 0 && navigation.page > 1
  useEffect(() => { if (emptied) navigation.previous() }, [emptied, navigation])

  return (
    <div className="space-y-2">
      {rows.isPending ? <p role="status" className="text-sm text-muted-foreground">{translate("Loading approvals…")}</p> : null}
      {rows.isError ? (
        <div className="space-y-2">
          <RequestErrorToast error={rows.error} message="Unable to load approval requests. Try again." />
          <Button size="sm" variant="outline" disabled={rows.isFetching} onClick={() => { void (cursorRejected ? navigation.reset() : rows.refetch()) }}>
            {cursorRejected ? translate("Restart approvals") : translate("Retry approvals")}</Button>
        </div>
      ) : null}
      {page?.items.length === 0 && navigation.page === 1 ? (
        <p className="text-sm text-muted-foreground">{filter === 'all' ? translate("No approval requests.") : translate("No approval requests match this filter.")}</p>
      ) : null}
      <ul aria-label={translate("Approval requests")} aria-busy={rows.isFetching} className="space-y-2">
        {(page?.items ?? []).map((item) => {
          const hold = holds.get(item.id)
          const locked = hold !== undefined && (hold.settled === null || readAfter < hold.settled)
          const created = item.created_at !== null && Number.isFinite(Date.parse(item.created_at)) ? item.created_at : null
          return (
            <li key={item.id} className="rounded-xl border border-border px-3 py-2 text-sm">
              <div className="flex items-center justify-between gap-2">
                <span className="min-w-0 [overflow-wrap:anywhere]">{item.action_type || translate("action")}</span>
                <Badge variant="soft">{owned(item.status)}</Badge>
              </div>
              {created === null ? null : (
                <time className="text-xs text-muted-foreground" dateTime={created} title={formatDate(created, { dateStyle: 'medium', timeStyle: 'short' })}>{relativeTime(created, undefined, locale)}</time>
              )}
              {item.status === 'approved' ? <Outcome outcome={item.execution_outcome} /> : null}
              {item.status === 'pending' ? (
                <div className="mt-2 flex gap-2">
                  <Button size="sm" disabled={locked} onClick={() => onDecide(item.id, 'approve')}>{translate("Approve")}</Button>
                  <Button size="sm" variant="outline" disabled={locked} onClick={() => onDecide(item.id, 'reject')}>{translate("Reject")}</Button>
                </div>
              ) : null}
              {locked ? (
                <p role="status" className="mt-2 text-xs text-muted-foreground">
                  {hold?.settled === null ? translate("Saving decision…") : translate("Confirming the saved decision…")}
                </p>
              ) : null}
            </li>
          )
        })}
      </ul>
      <nav aria-label={translate("Approval pages")} className="flex items-center gap-3">
        <Button size="sm" variant="outline" disabled={navigation.page === 1 || rows.isFetching} onClick={navigation.previous}>{translate("Previous")}</Button>
        <span role="status" className="text-sm text-muted-foreground">{translate("Page")}{' '}{navigation.page}</span>
        <Button size="sm" variant="outline" disabled={!page?.next_cursor || rows.isFetching || rows.isError} onClick={() => {
          if (page?.next_cursor) navigation.next(page.next_cursor)
        }}>{translate("Next")}</Button>
      </nav>
    </div>
  )
}
