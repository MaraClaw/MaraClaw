import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react'

import { capacityActionClass } from '@/components/capacity/capacity-labels'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader } from '@/components/ui/card'
import { invalidateRenewalCase, renewalHistoryOptions, resetRenewalCase } from '@/hooks/organization-renewal-options'
import { useSessionCurrent } from '@/hooks/use-auth'
import { useTranslation } from '@/hooks/use-translation'
import { formatFileSize } from '@/lib/capacity-format'
import { ApiError } from '@/lib/http'
import { downloadRenewalReceipt, type OrganizationBillingAttempt, type OrganizationBillingInvoiceDetail, type RenewalInvoice } from '@/lib/organization-renewal-api'
import { renewalErrorKey } from '@/lib/organization-renewal-errors'
import { dateTimeFormat } from '@/lib/resource-pressure-format'

export function renewalReceiptStatus(action: OrganizationBillingAttempt['action']) {
  switch (action) {
    case 'approve': return 'Approved'
    case 'reject': return 'Rejected'
    case null: return 'Sent for review'
  }
}

function ReceiptDownload({ invoice, attempt }: { readonly invoice: RenewalInvoice; readonly attempt: OrganizationBillingAttempt }) {
  const { t } = useTranslation()
  const sessionCurrent = useSessionCurrent()
  const client = useQueryClient()
  const active = useRef<AbortController | null>(null)
  const [state, setState] = useState<{ readonly kind: 'ready' | 'pending' | 'started' } | { readonly kind: 'error'; readonly error: unknown }>({ kind: 'ready' })
  useLayoutEffect(() => () => { active.current?.abort() }, [])

  async function download() {
    if (active.current !== null || !sessionCurrent()) return
    const request = new AbortController()
    active.current = request
    setState({ kind: 'pending' })
    try {
      const bytes = await downloadRenewalReceipt({ invoice, attemptId: attempt.id }, request.signal)
      if (request.signal.aborted || !sessionCurrent()) return
      const url = URL.createObjectURL(new Blob([bytes], { type: 'application/octet-stream' }))
      const link = document.createElement('a')
      link.href = url
      link.download = attempt.filename
      try {
        document.body.append(link)
        link.click()
        setState({ kind: 'started' })
      } finally {
        link.remove()
        window.setTimeout(() => URL.revokeObjectURL(url), 10_000)
      }
    } catch (error) {
      if (request.signal.aborted || !sessionCurrent()) return
      setState({ kind: 'error', error })
      if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
        void resetRenewalCase(client, invoice)
      } else if (error instanceof ApiError && error.status === 404) {
        void invalidateRenewalCase(client, invoice)
      }
    } finally {
      active.current = null
    }
  }

  return <div className="flex flex-col items-start gap-2">
    <Button type="button" variant="outline" className={capacityActionClass} disabled={state.kind === 'pending'}
      aria-label={t('Download receipt {name}', { name: attempt.filename })} onClick={() => { void download() }}>
      {t('Download receipt')}
    </Button>
    <p role="status" className="text-sm text-muted-foreground">{state.kind === 'pending' ? t('Loading payment evidence...')
      : state.kind === 'started' ? t('Receipt download started.') : ''}</p>
    {state.kind === 'error' ? <p role="alert" className="text-sm text-destructive">{t(renewalErrorKey(state.error))}</p> : null}
  </div>
}

function ReceiptRow({ invoice, attempt, latest }: {
  readonly invoice: RenewalInvoice; readonly attempt: OrganizationBillingAttempt; readonly latest: boolean
}) {
  const { t, date, locale, number } = useTranslation()
  return <li className="flex flex-col gap-2 py-4 first:pt-0 last:pb-0">
    <div className="flex flex-wrap items-center gap-2">
      <h3 className="text-sm font-semibold">{t('Receipt attempt {number}', { number: number(attempt.number) })}</h3>
      {latest ? <Badge variant="outline">{t('Latest attempt')}</Badge> : null}
      <Badge variant={attempt.action === 'approve' ? 'success' : attempt.action === 'reject' ? 'destructive' : 'soft'}>{t(renewalReceiptStatus(attempt.action))}</Badge>
    </div>
    <p className="text-sm">{attempt.filename} · {formatFileSize(attempt.size_bytes, locale)}</p>
    <p className="text-sm text-muted-foreground">{t('Submitted')}: <time dateTime={attempt.submitted_at}>{date(attempt.submitted_at, dateTimeFormat)}</time></p>
    {attempt.reviewed_at ? <p className="text-sm text-muted-foreground">{t('Reviewed')}: <time dateTime={attempt.reviewed_at}>{date(attempt.reviewed_at, dateTimeFormat)}</time></p> : null}
    {attempt.note ? <p className="whitespace-pre-wrap text-sm"><span className="font-medium">{t('Reviewer note')}: </span>{attempt.note}</p> : null}
    <ReceiptDownload invoice={invoice} attempt={attempt} />
  </li>
}

// The latest attempt leads whichever window is open, so the evidence the decision applies to is never off screen.
function ReceiptRows({ invoice, latest, attempts }: {
  readonly invoice: RenewalInvoice; readonly latest: OrganizationBillingAttempt; readonly attempts: readonly OrganizationBillingAttempt[]
}) {
  const earlier = attempts.filter(({ id }) => id !== latest.id).reverse()
  return <ol className="divide-y divide-border">
    <ReceiptRow invoice={invoice} attempt={latest} latest />
    {earlier.map((attempt) => <ReceiptRow key={attempt.id} invoice={invoice} attempt={attempt} latest={false} />)}
  </ol>
}

function ReceiptPages({ page, statusRef, onNewer, onOlder }: {
  readonly page: number; readonly statusRef: RefObject<HTMLParagraphElement | null>
  readonly onNewer: (() => void) | null; readonly onOlder: (() => void) | null
}) {
  const { t, number } = useTranslation()
  if (onNewer === null && onOlder === null) return null
  return <nav aria-label={t('Receipt pages')} className="mt-4 grid grid-cols-[1fr_auto_1fr] items-center gap-3">
    {onNewer === null ? null : <Button type="button" variant="outline" className={`justify-self-start ${capacityActionClass}`} onClick={onNewer}>{t('Newer receipts')}</Button>}
    <p ref={statusRef} tabIndex={-1} className="col-start-2 text-xs tabular-nums text-muted-foreground focus-visible:outline-2 focus-visible:outline-ring">{t('Page {page}', { page: number(page) })}</p>
    {onOlder === null ? null : <Button type="button" variant="outline" className={`col-start-3 justify-self-end ${capacityActionClass}`} onClick={onOlder}>{t('Older receipts')}</Button>}
  </nav>
}

function OlderReceipts({ invoice, latest, before, page, statusRef, onNewer, onOlder, onRetry }: {
  readonly invoice: RenewalInvoice
  readonly latest: OrganizationBillingAttempt
  readonly before: string
  readonly page: number
  readonly statusRef: RefObject<HTMLParagraphElement | null>
  readonly onNewer: () => void
  readonly onOlder: (before: string) => void
  readonly onRetry: () => void
}) {
  const { t } = useTranslation()
  const older = useQuery(renewalHistoryOptions({ invoice, latestAttemptId: latest.id, before }))
  const next = older.data?.next_before_attempt_id ?? null
  return <>
    <ReceiptRows invoice={invoice} latest={latest} attempts={older.data?.attempts ?? []} />
    {older.isPending ? <p role="status" className="mt-4 text-sm text-muted-foreground">{t('Loading earlier receipts…')}</p> : null}
    {older.isError ? <div className="mt-4 flex flex-col items-start gap-3">
      <p role="alert" className="text-sm text-destructive">{t(renewalErrorKey(older.error))}</p>
      <Button type="button" variant="outline" className={capacityActionClass} disabled={older.isFetching} onClick={() => { onRetry(); void older.refetch() }}>{t('Retry')}</Button>
    </div> : null}
    <ReceiptPages page={page} statusRef={statusRef} onNewer={onNewer} onOlder={next === null ? null : () => onOlder(next)} />
  </>
}

export function RenewalReceiptHistory({ detail, invoice }: {
  readonly detail: OrganizationBillingInvoiceDetail; readonly invoice: RenewalInvoice
}) {
  const { t } = useTranslation()
  const [opened, setOpened] = useState<readonly string[]>([])
  const [moves, setMoves] = useState(0)
  const pageStatus = useRef<HTMLParagraphElement>(null)
  const { latest_attempt: latest, next_before_attempt_id: next } = detail
  const before = opened.at(-1)
  // The pressed button is replaced by the new page, so focus moves to the page indicator beside the controls.
  useEffect(() => { if (moves > 0) pageStatus.current?.focus() }, [moves])
  const moved = () => setMoves((count) => count + 1)
  const open = (boundary: string) => { setOpened((stack) => [...stack, boundary]); moved() }
  const back = () => { setOpened((stack) => stack.slice(0, -1)); moved() }
  return <Card>
    <CardHeader><h2 className="font-display text-lg font-semibold">{t('Transfer receipts')}</h2></CardHeader>
    <CardContent>
      {latest === null ? <p className="text-sm text-muted-foreground">{t('No receipt has been submitted.')}</p>
        : before === undefined ? <>
          <ReceiptRows invoice={invoice} latest={latest} attempts={detail.attempts} />
          <ReceiptPages page={1} statusRef={pageStatus} onNewer={null} onOlder={next === null ? null : () => open(next)} />
        </>
        : <OlderReceipts invoice={invoice} latest={latest} before={before} page={opened.length + 1} statusRef={pageStatus}
            onNewer={back} onOlder={open} onRetry={moved} />}
    </CardContent>
  </Card>
}