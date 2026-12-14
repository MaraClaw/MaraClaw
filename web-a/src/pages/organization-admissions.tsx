import { zodResolver } from '@hookform/resolvers/zod'
import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useId, useRef, useState } from 'react'
import { useForm } from 'react-hook-form'
import { z } from 'zod'
import { useTranslation } from '@/hooks/use-translation'

import { Badge } from '@/components/ui/badge'
import { ErrorToast } from '@/components/error-toast'
import { PaymentEvidencePreview } from '@/components/payment-evidence-preview'
import { Button } from '@/components/ui/button'
import { BackButton } from '@/components/ui/back-button'
import { RefreshButton } from '@/components/ui/refresh-button'
import { Card, CardContent, CardHeader } from '@/components/ui/card'
import { Label } from '@/components/ui/label'
import { Select } from '@/components/ui/select'
import { organizationAdmissionKeys } from '@/hooks/organization-admission-options'
import { useOrganizationAdmissionDecision, useOrganizationAdmissionEmailRetry, useOrganizationAdmissions } from '@/hooks/use-organization-admissions'
import { formatFileSize, formatVnd } from '@/lib/capacity-format'
import { ApiError } from '@/lib/http'
import { formatPhone } from '@/lib/phone'
import {
  ORGANIZATION_ADMISSION_NOTE_LIMIT,
  fetchOrganizationAdmissionEvidence, organizationAdmissionNoteSchema, organizationAdmissionStatusSchema,
  type OrganizationAdmission, type OrganizationAdmissionDecision, type OrganizationAdmissionStatus,
} from '@/lib/organization-admissions-api'

const statusLabels = { pending: 'Pending', approved: 'Approved', rejected: 'Rejected' } as const
const billingLabels = { monthly: 'Monthly', annual: 'Annual' } as const
const actionClass = 'h-auto min-h-11 whitespace-normal'
const pagerClass = `${actionClass} disabled:opacity-70`
const noteDraftSchema = z.object({ note: organizationAdmissionNoteSchema })
const credentialEmailLabels = {
  pending: 'Initial credentials email is queued for delivery.',
  sent: 'The SMTP server accepted the initial credentials email. This does not guarantee inbox delivery.',
  failed: 'Initial credentials email delivery failed.',
} as const

function DetailFields({ rows }: { readonly rows: readonly (readonly [label: string, value: string])[] }) {
  return <dl className="grid gap-4 sm:grid-cols-2">
    {rows.map(([label, value]) => <div key={label} className="min-w-0">
      <dt className="text-xs text-muted-foreground">{label}</dt><dd className="mt-1 text-sm tabular-nums">{value}</dd>
    </div>)}
  </dl>
}

function OrganizationAdmissionReview({ request, ready, onBack }: {
  readonly request: OrganizationAdmission; readonly ready: boolean; readonly onBack: () => void
}) {
  const { t, locale, date, number, owned } = useTranslation()
  const usd = (amount: number) => number(amount, { style: 'currency', currency: 'USD' })
  const noteId = useId()
  const submitting = useRef(false)
  const retryingEmail = useRef(false)
  const resultHeading = useRef<HTMLHeadingElement>(null)
  const [confirmed, setConfirmed] = useState(false)
  useEffect(() => { resultHeading.current?.focus() }, [])
  const decision = useOrganizationAdmissionDecision(request.id)
  const emailRetry = useOrganizationAdmissionEmailRetry(request.id)
  const form = useForm<z.infer<typeof noteDraftSchema>>({ resolver: zodResolver(noteDraftSchema), defaultValues: { note: '' } })
  const detail = emailRetry.data ?? decision.data ?? request
  const busy = decision.isPending || emailRetry.isPending
  const conflict = decision.error instanceof ApiError && decision.error.status === 409
  const canDecide = ready && detail.status === 'pending' && !decision.isPending && !conflict
  const canApprove = canDecide && detail.organization_name !== null
  const paymentFields = [
    [t('Billing'), t(billingLabels[detail.billing])], [t('Amount'), formatVnd(detail.amount_vnd, locale)],
    [t('Amount in USD'), usd(detail.amount_usd)], [t('Exchange rate'), t('{rate} VND per USD', { rate: number(detail.usd_vnd_rate) })],
    [t('Transfer note'), detail.payment_reference], [t('Bank name'), detail.recipient.bank_name],
    [t('Account number'), detail.recipient.account_number], [t('Branch name'), detail.recipient.branch_name],
    [t('Payment evidence'), `${detail.evidence.filename} (${formatFileSize(detail.evidence.size_bytes, locale)})`],
  ] as const
  const fields = [
    ['Requested tier', detail.tier.toUpperCase()], ['Quoted plan', detail.plan.name],
    ['Plan ID', detail.plan.id], ['Currency', detail.plan.currency],
    ['Monthly price', usd(detail.plan.monthly_price_usd)], ['Annual price', usd(detail.plan.annual_price_usd)],
    ['Included accounts', number(detail.plan.included_accounts)],
    ['Additional account / month', usd(detail.plan.additional_account_monthly_usd)],
    ['Included agents', number(detail.plan.included_agents)],
    ['Additional agent / month', usd(detail.plan.additional_agent_monthly_usd)],
    ['Storage add-on', t('{size} GiB for {price} per month', { size: number(detail.plan.storage_addon_bytes / (1024 ** 3)), price: usd(detail.plan.storage_addon_monthly_usd) })],
    ['Workspace disk add-on', t('{size} GiB for {price} per month', { size: number(detail.plan.workspace_disk_addon_bytes / (1024 ** 3)), price: usd(detail.plan.workspace_disk_addon_monthly_usd) })],
    ['Maximum agents per account', number(detail.plan.max_agents_per_account)],
    ['Daily messages per agent', number(detail.plan.daily_messages_per_agent)],
    ['Managed S3 storage per agent', `${number(detail.plan.storage_limit_bytes / (1024 ** 3))} GiB`],
    ['Maximum managed S3 file size', `${number(detail.plan.max_file_size_bytes / (1024 ** 2))} MiB`],
    ['Requested', date(detail.created_at)],
    ['Reviewed', detail.reviewed_at ? date(detail.reviewed_at) : t('Not reviewed')],
    ['Reviewed by', detail.reviewed_by ?? t('Not reviewed')],
  ] as const

  function submit(value: OrganizationAdmissionDecision['decision'], note: string) {
    if (!canDecide || (value === 'approve' && (!canApprove || !confirmed)) || submitting.current) return
    submitting.current = true
    decision.mutate({ decision: value, ...(note ? { note } : {}) }, {
      onSuccess: () => { resultHeading.current?.focus() },
      onSettled: () => { submitting.current = false; setConfirmed(false) },
    })
  }

  return <>
    <BackButton label={t('Back to requests')} className="self-start" disabled={busy} onClick={onBack} />
    <Card>
      <CardHeader className="gap-3">
        <h2 ref={resultHeading} tabIndex={-1} className="font-display text-lg font-semibold outline-none">{detail.organization_name ?? t('Organization name not provided')}</h2>
        <p className="text-sm">{detail.email}</p>
        <p className="text-sm tabular-nums">{formatPhone(detail.phone)}</p>
        <Badge variant="secondary">{t(statusLabels[detail.status])}</Badge>
      </CardHeader>
      <CardContent className="flex flex-col gap-6">
        <section aria-labelledby={`${noteId}-payment`} className="flex flex-col gap-4">
          <h3 id={`${noteId}-payment`} className="font-medium">{t('Payment')}</h3>
          <DetailFields rows={paymentFields} />
          <PaymentEvidencePreview loadKey={detail.id} load={(signal) => fetchOrganizationAdmissionEvidence(detail.id, signal)} evidence={detail.evidence} />
        </section>
        <DetailFields rows={fields.map(([label, value]) => [t(label), value] as const)} />
        <p className="max-w-prose text-sm leading-relaxed text-muted-foreground">{t('Storage allowances count the agent\'s files in managed S3: uploads, and the workspace files the agent writes, which are mirrored there. The agent\'s runtime state and caches are not counted. Some upload tools have stricter limits.')}</p>
        {detail.review_note !== null ? <div><h3 className="font-medium">{t('Saved review note')}</h3><p className="mt-2 whitespace-pre-wrap text-sm">{detail.review_note || t('No note provided.')}</p></div> : null}
        <p className="max-w-prose text-sm leading-relaxed text-muted-foreground">{t('Approval creates the named organization and its genesis administrator account, then queues an email with initial sign-in credentials to the applicant. The administrator must change the password at first sign-in. Approve only after you have checked that a transfer of the amount above, with its transfer note, arrived in the bank account.')}</p>
        {detail.status === 'approved' && detail.credential_email_status !== null ? <section aria-labelledby={`${noteId}-email`} className="flex flex-col items-start gap-3">
          <h3 id={`${noteId}-email`} className="font-medium">{t('Initial credentials email')}</h3>
          <p role="status" className="text-sm">{t(credentialEmailLabels[detail.credential_email_status])}</p>
          {detail.credential_email_status === 'failed' ? <>
            {detail.credential_email_error !== null ? <p className="text-sm">{t('Delivery error:')} {detail.credential_email_error}</p> : null}
            <p id={`${noteId}-retry-hint`} className="text-sm text-muted-foreground">{t('Retry queues the same credentials. It does not create another organization or change the password. If the administrator has already changed the password, the original credentials will not be resent.')}</p>
            <Button type="button" variant="outline" className={actionClass} disabled={!ready || busy} aria-describedby={`${noteId}-retry-hint`} onClick={() => {
              if (!ready || busy || retryingEmail.current) return
              retryingEmail.current = true
              emailRetry.mutate(undefined, { onSettled: () => { retryingEmail.current = false } })
            }}>{t('Retry credentials email')}</Button>
          </> : null}
          <p role="status" className="text-sm">{emailRetry.isPending ? t('Queueing credentials email...') : ''}</p>
        {emailRetry.isError ? <ErrorToast error={emailRetry.error} message={emailRetry.error instanceof ApiError ? emailRetry.error.message : t('Unable to queue the credentials email. Try again.')} /> : null}
          <p className="text-xs text-muted-foreground">{t('Return to requests, refresh, and reopen this request to see the latest delivery status.')}</p>
        </section> : null}
        {detail.status === 'pending' && detail.organization_name === null ? <p id={`${noteId}-organization`} className="text-sm">{t('This request cannot be approved without an organization name. Reject it and ask the applicant to resubmit with an organization name.')}</p> : null}
        <p role="status" className="text-sm">{decision.isPending ? t('Saving decision...') : decision.isSuccess ? t('Request {status}.', { status: t(statusLabels[detail.status]).toLowerCase() }) : ''}</p>
    {decision.isError ? <div className="flex flex-col gap-2"><ErrorToast error={decision.error} message={decision.error instanceof ApiError ? decision.error.message : t('Unable to save your decision. Try again.')} />{conflict ? <p className="text-sm">{t('Return to requests and refresh before reviewing again.')}</p> : null}</div> : null}
        {detail.status === 'pending' ? <form noValidate className="flex flex-col gap-4" onSubmit={form.handleSubmit(({ note }) => submit('approve', note))}>
          <div className="flex flex-col gap-2">
            <Label htmlFor={noteId}>{t('Review note (optional)')}</Label>
            <textarea id={noteId} rows={4} maxLength={ORGANIZATION_ADMISSION_NOTE_LIMIT} disabled={!canDecide}
              className="w-full min-w-0 resize-y rounded-xl border border-muted-foreground bg-card px-3 py-3 text-base text-foreground caret-primary outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50 sm:text-sm"
              aria-invalid={Boolean(form.formState.errors.note)} aria-describedby={`${noteId}-hint${form.formState.errors.note ? ` ${noteId}-error` : ''}`} {...form.register('note')} />
            <p id={`${noteId}-hint`} className="text-xs text-muted-foreground">{t('Up to 1,000 characters, saved with the decision.')}</p>
            {form.formState.errors.note ? <p id={`${noteId}-error`} role="alert" className="text-sm text-destructive">{owned(form.formState.errors.note.message)}</p> : null}
          </div>
          <label htmlFor={`${noteId}-confirm`} className="flex min-h-11 cursor-pointer items-start gap-3 py-2 text-sm leading-relaxed">
            <input id={`${noteId}-confirm`} type="checkbox" checked={confirmed} disabled={!canDecide} onChange={(event) => setConfirmed(event.currentTarget.checked)} className="mt-1 size-5 shrink-0 accent-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:opacity-50" />
            {t('I checked that {amount} with transfer note {reference} arrived in the bank account. I understand that approval creates the organization and its genesis administrator account and queues their initial sign-in credentials by email, and that a saved decision cannot be changed.', { amount: formatVnd(detail.amount_vnd, locale), reference: detail.payment_reference })}
          </label>
          <div className="flex flex-wrap gap-3">
            <Button type="submit" className={actionClass} disabled={!canApprove || !confirmed} aria-describedby={detail.organization_name === null ? `${noteId}-organization` : undefined}>{t('Approve request')}</Button>
            <Button type="button" variant="outline" className={`${actionClass} text-destructive hover:text-destructive`} disabled={!canDecide} onClick={form.handleSubmit(({ note }) => submit('reject', note))}>{t('Reject request')}</Button>
          </div>
        </form> : null}
      </CardContent>
    </Card>
  </>
}

export function OrganizationAdmissionsPanel() {
  const { t, locale, date, number } = useTranslation()
  const filterId = useId()
  const queueHeading = useRef<HTMLHeadingElement>(null)
  const client = useQueryClient()
  const [status, setStatus] = useState<OrganizationAdmissionStatus>('pending')
  const [cursors, setCursors] = useState<readonly string[]>([])
  const [selected, setSelected] = useState<OrganizationAdmission | null>(null)
  const reviews = useOrganizationAdmissions(status, cursors.at(-1) ?? null)
  const items = reviews.data?.items ?? []
  const nextCursor = reviews.data?.next_cursor ?? null

  return <div className="admission-content mx-auto flex w-full max-w-3xl flex-col gap-6 [overflow-wrap:anywhere]">
    <h2 ref={queueHeading} tabIndex={-1} className="font-display text-lg font-semibold outline-none">{t('Organization admissions')}</h2>
    {selected && reviews.isFetching ? <p role="status" className="text-sm">{t('Refreshing request status...')}</p> : null}
    {reviews.isError ? <div className="flex flex-col items-start gap-3"><ErrorToast error={reviews.error} message={reviews.error instanceof ApiError ? reviews.error.message : t('Unable to load organization requests.')} /><Button variant="outline" disabled={reviews.isFetching} onClick={() => { void reviews.refetch() }}>{t('Retry')}</Button></div> : null}
    {selected ? <OrganizationAdmissionReview key={selected.id} request={items.find((item) => item.id === selected.id) ?? selected} ready={reviews.isSuccess && reviews.fetchStatus === 'idle' && items.some((item) => item.id === selected.id)} onBack={() => {
      setSelected(null)
      queueMicrotask(() => queueHeading.current?.focus())
    }} /> : <>
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div className="flex flex-col gap-2"><Label htmlFor={filterId}>{t('Request status')}</Label>
          <Select id={filterId} fit value={status} onChange={(event) => { setStatus(organizationAdmissionStatusSchema.parse(event.currentTarget.value)); setCursors([]) }}>
            {organizationAdmissionStatusSchema.options.map((value) => <option key={value} value={value}>{t(statusLabels[value])}</option>)}
          </Select>
        </div>
        <RefreshButton label={t('Refresh requests')} disabled={reviews.isFetching} onClick={() => { setCursors([]); void client.invalidateQueries({ queryKey: organizationAdmissionKeys.all }) }} />
      </div>
      {reviews.isPending ? <p role="status" className="text-sm">{t('Loading organization requests...')}</p> : null}
      {reviews.isSuccess && items.length === 0 ? <p role="status" className="text-sm">{t('No {status} requests', { status: t(statusLabels[status]).toLowerCase() })}. {t(cursors.length > 0 ? 'Return to the previous page.' : 'New requests will appear here after submission.')}</p> : null}
      {reviews.isSuccess && items.length > 0 ? <ul aria-label={t('Organization admission requests')} className="flex flex-col gap-4">
        {items.map((request) => <li key={request.id}><Card><CardContent className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-3"><h2 className="font-display text-lg font-semibold">{request.organization_name ?? t('Organization name not provided')}</h2><Badge variant="secondary">{t(statusLabels[request.status])}</Badge></div>
          <p className="text-sm">{request.email}</p>
          <p className="text-sm tabular-nums">{formatPhone(request.phone)}</p>
          <p className="text-sm">{request.plan.name} · {t(billingLabels[request.billing])} · <span className="tabular-nums">{formatVnd(request.amount_vnd, locale)}</span> · <span className="tabular-nums">{request.payment_reference}</span></p>
          <time dateTime={request.created_at} className="text-xs text-muted-foreground">{date(request.created_at)}</time>
          <Button variant="outline" className={`self-start ${actionClass}`} onClick={() => setSelected(request)} aria-label={t('Review request from {email}', { email: request.email })}>{t('Review request')}</Button>
        </CardContent></Card></li>)}
      </ul> : null}
      <nav aria-label={t('Organization admission pages')} className="flex flex-wrap items-center justify-between gap-3">
        <Button variant="outline" className={pagerClass} disabled={cursors.length === 0 || reviews.isFetching} onClick={() => setCursors(cursors.slice(0, -1))}>{t('Previous')}</Button>
        <Button variant="outline" className={pagerClass} disabled={cursors.length === 0 || reviews.isFetching} onClick={() => setCursors([])}>{t('Newest requests')}</Button>
        <p role="status" className="text-xs tabular-nums">{t('Page {page}', { page: number(cursors.length + 1) })}</p>
        <Button variant="outline" className={pagerClass} disabled={nextCursor === null || !reviews.isSuccess || reviews.isFetching} onClick={() => { if (nextCursor !== null) setCursors([...cursors, nextCursor]) }}>{t('Next')}</Button>
      </nav>
    </>}
  </div>
}
