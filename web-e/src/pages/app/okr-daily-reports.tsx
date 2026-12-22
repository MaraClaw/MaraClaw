import { Loader2 } from 'lucide-react'
import { useState } from 'react'
import { toast } from 'sonner'

import { RequestErrorToast } from '@/components/request-error-toast'
import { Avatar } from '@/components/ui/avatar'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { useMutation, useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { usePageNavigation } from '@/hooks/use-page-navigation'
import { useTranslation } from '@/hooks/use-translation'
import { ApiError, userFacingRequestError } from '@/lib/http'
import { listDailyReportPage, submitDailyReport } from '@/lib/okr-api'

function todayIso() {
  return new Date().toISOString().slice(0, 10)
}

export function OkrDailyReports() {
  const { t: translate, owned } = useTranslation()
  const scope = useWorkspaceSession()
  const [day] = useState(todayIso)
  const [report, setReport] = useState('')
  const prefix = ['okr', 'daily', 'page', day]
  const navigation = usePageNavigation(prefix)
  const reports = useQuery({
    queryKey: [...prefix, navigation.revision, navigation.cursor],
    queryFn: ({ signal }) => listDailyReportPage({ reportDate: day, cursor: navigation.cursor, signal }),
    retry: false,
  })
  const submit = useMutation({
    mutationFn: (content: string) => submitDailyReport({ report_date: day, content }),
    async onSuccess() {
      if (navigation.isCurrent()) {
        setReport('')
        toast.success(translate("Report submitted"))
      }
      // A read still pending from before the write would be reused by the refresh and land stale, so retire it first.
      await scope.client.cancelQueries({ queryKey: prefix })
      void scope.client.invalidateQueries({ queryKey: prefix })
    },
    onError(error) {
      if (navigation.isCurrent()) toast.error(userFacingRequestError(error, owned('Could not submit report')))
    },
  })
  const cursorRejected = reports.error instanceof ApiError && reports.error.status === 400
  return (
    <section className="space-y-3">
      <h2 className="font-display text-lg font-semibold">{translate("Today’s reports")}</h2>
      <Textarea value={report} onChange={(event) => setReport(event.target.value)} placeholder={translate("What did you finish today?")} />
      <Button size="sm" disabled={!report.trim() || submit.isPending} onClick={() => submit.mutate(report.trim())}>
        {translate("Submit my report")}</Button>
      {reports.isLoading ? <Loader2 aria-label={translate("Loading reports")} className="size-4 animate-spin text-muted-foreground" /> : null}
      {reports.isError ? (
        <div className="space-y-2">
          <RequestErrorToast error={reports.error} message={userFacingRequestError(reports.error, translate("Unable to load today’s reports."))} />
          <Button size="sm" variant="outline" disabled={reports.isFetching} onClick={() => cursorRejected ? navigation.reset() : reports.refetch()}>
            {cursorRejected ? translate("Restart reports") : translate("Retry reports")}
          </Button>
        </div>
      ) : null}
      {reports.data?.items.length === 0 ? <p className="text-sm text-muted-foreground">{translate("No members are tracked yet.")}</p> : null}
      <ul className="space-y-2" aria-label={translate("Today’s reports")}>
        {(reports.data?.items ?? []).map((item) => (
          <li key={item.id} className="rounded-xl border border-border px-3 py-2 text-sm">
            <div className="flex items-center gap-2">
              <Avatar name={item.display_name} src={item.avatar_url} kind={item.member_type === 'agent' ? 'agent' : 'person'} />
              <p className="min-w-0">
                <span className="font-medium">{item.display_name}</span>{' '}
                <span className="text-muted-foreground">{owned(item.status)}</span>
              </p>
            </div>
            {item.content ? <p className="mt-1 whitespace-pre-wrap">{item.content}</p> : null}
          </li>
        ))}
      </ul>
      <nav aria-label={translate("Report pages")} className="flex flex-wrap items-center gap-3">
        <Button variant="outline" className="disabled:opacity-70" disabled={navigation.page === 1 || reports.isFetching} onClick={navigation.previous}>{translate("Previous")}</Button>
        <span role="status" className="text-sm text-muted-foreground">{translate("Page")}{' '}{navigation.page}</span>
        <Button variant="outline" className="disabled:opacity-70" disabled={!reports.data?.next_cursor || reports.isFetching} onClick={() => {
          if (reports.data?.next_cursor) navigation.next(reports.data.next_cursor)
        }}>{translate("Next")}</Button>
        {navigation.page > 1 && reports.data && !reports.data.next_cursor ? (
          <span className="text-sm text-muted-foreground">{translate("End of reports")}</span>
        ) : null}
      </nav>
    </section>
  )
}
