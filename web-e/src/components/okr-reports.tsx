import { useTranslation } from '@/hooks/use-translation'
import { useRef, useState } from 'react'
import { toast } from 'sonner'
import { Avatar } from '@/components/ui/avatar'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useMutation, useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { userFacingRequestError } from '@/lib/http'
import { showRequestError } from '@/lib/request-error-toast'
import { RequestErrorToast } from '@/components/request-error-toast'
import { createKeyResult, listCompanyReports, okrGapPreview, syncOkrRelationships, triggerOkrOutreach } from '@/lib/okr-api'
import type { OutreachResponse } from '@/lib/okr-api'
import { okrGapKey, refreshOkrGaps } from '@/lib/okr-gap-query'

function OutreachNotice({ outreach }: { readonly outreach: OutreachResponse }) {
  const { t: translate, formatNumber } = useTranslation()
  switch (outreach.status) {
    case 'accepted':
      return <p role="status" className="text-base sm:text-sm">{translate("Outreach accepted. Members to contact: {count}.", { count: formatNumber(outreach.members_count) })}</p>
    case 'no_action':
      return <p role="status" className="text-base sm:text-sm">{translate("Nobody to contact. No new reminders were queued.")}</p>
    default:
      return outreach satisfies never
  }
}

export function OkrReports({ isAdmin, enabled }: { readonly isAdmin: boolean; readonly enabled: boolean }) {
  const { t: translate, owned, formatNumber, formatDate } = useTranslation()
  const scope = useWorkspaceSession()
  const company = useQuery({ queryKey: ['okr', 'company'], queryFn: listCompanyReports })
  const adminTools = isAdmin && enabled
  const gaps = useQuery({ queryKey: okrGapKey, queryFn: okrGapPreview, enabled: adminTools })
  // Blocks a second click before React renders the pending state; one nudge runs at a time.
  const nudging = useRef(false)
  const nudge = useMutation({
    mutationFn: triggerOkrOutreach,
    onSettled() {
      nudging.current = false
      void refreshOkrGaps(scope.client)
    },
  })
  function fail(error: unknown, fallback: string) {
    if (!scope.isCurrent()) return
    toast.error(userFacingRequestError(error, owned(fallback)))
  }
  function nudgeMissing() {
    if (!scope.isCurrent() || nudging.current) return
    nudging.current = true
    nudge.mutate()
  }
  const failure = gaps.data?.last_outreach_error
  return (
    <>
      <section className="space-y-3">
        <h2 className="font-display text-lg font-semibold">{translate("Company reports")}</h2>
        {company.isError ? <RequestErrorToast error={company.error} message="Unable to load company reports. Try again." /> : null}
        {(company.data ?? []).map((item) => (
          <article key={item.id} className="rounded-xl border border-border p-3 text-sm">
            <p className="font-medium">
              {item.period_label} · {owned(item.report_type)}
            </p>
            <p className="text-xs text-muted-foreground">
              {formatNumber(item.submitted_count)} {translate("submitted ·")}{' '}{formatNumber(item.missing_count)} {translate("missing")}</p>
            <p className="mt-2 line-clamp-6 whitespace-pre-wrap text-muted-foreground">{item.content}</p>
          </article>
        ))}
      </section>
      {adminTools ? (
        <section className="space-y-3">
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              variant="outline"
              onClick={() => scope.isCurrent() &&
                void syncOkrRelationships().then(scope.effect(() => {
                  toast.success(translate("Relationships synced"))
                  void refreshOkrGaps(scope.client)
                })).catch((error) => fail(error, 'Sync failed'))
              }
            >
              {translate("Sync relationships")}</Button>
            <Button
              size="sm"
              variant="outline"
              className="aria-disabled:pointer-events-none aria-disabled:opacity-70"
              aria-disabled={nudge.isPending}
              onClick={nudgeMissing}
            >
              {translate("Nudge missing OKRs")}</Button>
          </div>
          {/* Height floors keep the Nudge button from moving when feedback or the list shrinks. */}
          <div className="min-h-18 space-y-3 sm:min-h-10">
            {nudge.isSuccess ? <OutreachNotice outreach={nudge.data} /> : null}
            {nudge.isError ? <p role="alert" className="max-w-[60ch] wrap-anywhere text-base text-destructive sm:text-sm">{userFacingRequestError(nudge.error, translate("Outreach failed"))}</p> : null}
            {failure ? <p role="status" className="max-w-[60ch] wrap-anywhere text-base text-destructive sm:text-sm">
              {translate("The last outreach did not finish: {message}", { message: failure.message })}
              {Number.isNaN(Date.parse(failure.timestamp)) ? null : <>{' '}<time dateTime={failure.timestamp} className="text-muted-foreground">{formatDate(failure.timestamp, { dateStyle: 'medium', timeStyle: 'short' })}</time></>}
            </p> : null}
          </div>
          {gaps.isError ? <RequestErrorToast error={gaps.error} message="Unable to load members without OKRs. Try again." /> : gaps.data ? <p className="text-sm text-muted-foreground">
            {formatNumber(gaps.data.total)} {translate("tracked members without an OKR this period.")}</p> : <p role="status" className="text-sm text-muted-foreground">{translate("Loading members without OKRs…")}</p>}
          <ul className="min-h-5 space-y-1 text-sm">
            {(gaps.data?.members_without_okr ?? []).map((member) => (
              <li key={`${member.type}-${member.id}`} className="flex items-center gap-2">
                <Avatar name={member.display_name} src={member.avatar_url} kind={member.type === 'agent' ? 'agent' : 'person'} />
                <span className="min-w-0">{member.display_name} <span className="text-muted-foreground">{owned(member.type)}</span></span>
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </>
  )
}

export function AddKeyResult({ objectiveId, onAdded }: { readonly objectiveId: string; readonly onAdded: () => void }) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const [title, setTitle] = useState('')
  return (
    <div className="mt-3 flex gap-2">
      <Input
        className="h-9"
        placeholder={translate("Add a key result")}
        value={title}
        onChange={scope.effect((event) => setTitle(event.target.value))}
      />
      <Button
        size="sm"
        variant="outline"
        onClick={() => {
          if (!scope.isCurrent() || !title.trim()) return
          void createKeyResult(objectiveId, { title: title.trim(), target_value: 100 }).then(scope.effect(() => {
            setTitle('')
            onAdded()
          })).catch(scope.effect((error: unknown) => showRequestError(userFacingRequestError(error, translate("Unable to add this key result. Try again.")), error)))
        }}
      >
        {translate("KR")}</Button>
    </div>
  )
}
