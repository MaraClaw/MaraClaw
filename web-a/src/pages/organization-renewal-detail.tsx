import { useQuery } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { useParams } from 'react-router-dom'

import { capacityActionClass } from '@/components/capacity/capacity-labels'
import { RenewalDecisionForm } from '@/components/organization-renewal-decision'
import { RenewalReceiptHistory, renewalReceiptStatus } from '@/components/organization-renewal-receipts'
import { RenewalQuote } from '@/components/organization-renewal-summary'
import { RenewalUploadForm, type ReceiptDraft } from '@/components/organization-renewal-upload'
import { BackLink } from '@/components/ui/back-button'
import { Button } from '@/components/ui/button'
import { RefreshButton } from '@/components/ui/refresh-button'
import { renewalDetailOptions } from '@/hooks/organization-renewal-options'
import { useAuth } from '@/hooks/use-auth'
import { useRenewalMutation } from '@/hooks/use-organization-renewal-mutation'
import { useTranslation } from '@/hooks/use-translation'
import { canUploadRenewalReceipt, renewalIdSchema, type RenewalInvoice } from '@/lib/organization-renewal-api'
import { renewalAccessRefused, renewalErrorKey } from '@/lib/organization-renewal-errors'
import { canPayOrganizationRenewals, canReviewOrganizationRenewals } from '@/lib/types/auth-guards'

function RenewalDetailContent({ invoice }: { readonly invoice: RenewalInvoice }) {
  const { t } = useTranslation()
  const detail = useQuery(renewalDetailOptions(invoice))
  const change = useRenewalMutation(invoice)
  const [draft, setDraft] = useState<ReceiptDraft | null>(null)
  if (draft !== null && (renewalAccessRefused(detail.error) || renewalAccessRefused(change.error) ||
      (detail.isSuccess && !canUploadRenewalReceipt(detail.data)))) setDraft(null)
  const inFlight = useRef(false)
  const outcome = useRef<HTMLParagraphElement>(null)
  const error = useRef<HTMLParagraphElement>(null)
  const settled = change.isSuccess
  const failed = change.isError
  useEffect(() => { if (settled) outcome.current?.focus() }, [settled])
  useEffect(() => { if (failed) error.current?.focus() }, [failed])

  function submit(input: Parameters<typeof change.mutate>[0]) {
    if (inFlight.current || detail.fetchStatus !== 'idle' || !detail.isSuccess) return
    inFlight.current = true
    change.mutate(input, { onSettled: () => { inFlight.current = false } })
  }

  if (detail.isPending) return <p role="status" className="text-sm text-muted-foreground">{t('Loading invoice…')}</p>
  if (detail.isError) return <div className="flex flex-col items-start gap-3">
    <p role="alert" className="text-sm text-destructive">{t(renewalErrorKey(detail.error))}</p>
    <Button type="button" variant="outline" className={capacityActionClass} disabled={detail.isFetching} onClick={() => { void detail.refetch() }}>{t('Retry')}</Button>
  </div>

  const data = detail.data
  const latest = data.latest_attempt
  const writable = detail.fetchStatus === 'idle'
  const review = invoice.kind === 'review'
  return <>
    <div className="flex flex-wrap items-center justify-between gap-3">
      <p className="font-medium tabular-nums">{data.invoice.reference}</p>
      <RefreshButton label={t('Refresh invoice')} disabled={detail.isFetching} onClick={() => { void detail.refetch() }} />
    </div>
    <p ref={outcome} tabIndex={settled ? -1 : undefined} role="status"
      className={settled ? 'rounded-xl border bg-card p-4 text-sm focus-visible:ring-2 focus-visible:ring-ring' : 'sr-only'}>
      {settled ? t(latest ? renewalReceiptStatus(latest.action) : 'Invoice updated') : ''}
    </p>
    <RenewalQuote invoice={data.invoice} review={review} />
    {failed ? <p ref={error} role="alert" tabIndex={-1} className="text-sm text-destructive focus-visible:ring-2 focus-visible:ring-ring">
      {t(renewalErrorKey(change.error))}
    </p> : null}
    {!review && canUploadRenewalReceipt(data)
      ? <RenewalUploadForm draft={draft} pending={change.isPending} ready={writable} onSelect={setDraft}
          onUpload={(selected) => submit({ kind: 'upload', ...selected })} />
      : null}
    <RenewalReceiptHistory key={`receipts/${latest?.id ?? 'none'}`} detail={data} invoice={invoice} />
    {review && data.invoice.paid_at === null && latest?.action === null
      ? <RenewalDecisionForm key={latest.id} invoice={data.invoice} attempt={latest} pending={change.isPending} ready={writable}
          onDecision={(decision) => submit({ kind: 'decision', attemptId: latest.id, decision })} />
      : null}
  </>
}

function RenewalDetailPage({ kind }: { readonly kind: RenewalInvoice['kind'] }) {
  const { t } = useTranslation()
  const { user, mustChangePassword } = useAuth()
  const params = useParams()
  const heading = useRef<HTMLHeadingElement>(null)
  const invoice = renewalIdSchema.safeParse(params.invoiceId)
  const tenant = renewalIdSchema.safeParse(kind === 'review' ? params.tenantId : user?.tenant_id)
  const allowed = kind === 'review' ? canReviewOrganizationRenewals(user) : canPayOrganizationRenewals(user)
  useEffect(() => { heading.current?.focus() }, [params.invoiceId, params.tenantId])
  if (!allowed || mustChangePassword) return null

  return <div className="admission-content mx-auto flex w-full max-w-3xl flex-col gap-6 [overflow-wrap:anywhere]">
    <header className="flex flex-col gap-3">
      <BackLink className="self-start" to={kind === 'review' ? '/payments?tab=renewals' : '/organization-billing/invoices'}
        label={t(kind === 'review' ? 'Back to renewal reviews' : 'Back to invoices')} />
      <h1 ref={heading} tabIndex={-1} className="font-display text-2xl font-semibold tracking-tight focus-visible:ring-2 focus-visible:ring-ring">
        {t(kind === 'review' ? 'Renewal payment review' : 'Organization renewal invoice')}
      </h1>
    </header>
    {invoice.success && tenant.success
      ? <RenewalDetailContent key={`${kind}/${tenant.data}/${invoice.data}`} invoice={{ kind, tenantId: tenant.data, invoiceId: invoice.data }} />
      : <p role="alert" className="text-sm text-destructive">{t('This invoice link is invalid.')}</p>}
  </div>
}

export function RenewalPayerDetailPage() {
  return <RenewalDetailPage kind="payer" />
}

export function RenewalReviewDetailPage() {
  return <RenewalDetailPage kind="review" />
}
