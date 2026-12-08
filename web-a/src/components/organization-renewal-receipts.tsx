import { useQueryClient } from '@tanstack/react-query'
import { useLayoutEffect, useRef, useState } from 'react'

import { capacityActionClass } from '@/components/capacity/capacity-labels'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader } from '@/components/ui/card'
import { renewalKeys } from '@/hooks/organization-renewal-options'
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
      const queryKey = renewalKeys.detail(invoice)
      if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
        void client.resetQueries({ queryKey })
      } else if (error instanceof ApiError && error.status === 404) {
        void client.invalidateQueries({ queryKey })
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

export function RenewalReceiptHistory({ detail, invoice }: {
  readonly detail: OrganizationBillingInvoiceDetail; readonly invoice: RenewalInvoice
}) {
  const { t, date, locale, number } = useTranslation()
  return <Card>
    <CardHeader><h2 className="font-display text-lg font-semibold">{t('Transfer receipts')}</h2></CardHeader>
    <CardContent>
      {detail.attempts.length === 0 ? <p className="text-sm text-muted-foreground">{t('No receipt has been submitted.')}</p> : <ol className="divide-y divide-border">
        {detail.attempts.slice().reverse().map((attempt) => <li key={attempt.id} className="flex flex-col gap-2 py-4 first:pt-0 last:pb-0">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold">{t('Receipt attempt {number}', { number: number(attempt.number) })}</h3>
            {attempt.id === detail.invoice.latest_attempt_id ? <Badge variant="outline">{t('Latest attempt')}</Badge> : null}
            <Badge variant={attempt.action === 'approve' ? 'success' : attempt.action === 'reject' ? 'destructive' : 'soft'}>{t(renewalReceiptStatus(attempt.action))}</Badge>
          </div>
          <p className="text-sm">{attempt.filename} · {formatFileSize(attempt.size_bytes, locale)}</p>
          <p className="text-sm text-muted-foreground">{t('Submitted')}: <time dateTime={attempt.submitted_at}>{date(attempt.submitted_at, dateTimeFormat)}</time></p>
          {attempt.reviewed_at ? <p className="text-sm text-muted-foreground">{t('Reviewed')}: <time dateTime={attempt.reviewed_at}>{date(attempt.reviewed_at, dateTimeFormat)}</time></p> : null}
          {attempt.note ? <p className="whitespace-pre-wrap text-sm"><span className="font-medium">{t('Reviewer note')}: </span>{attempt.note}</p> : null}
          <ReceiptDownload invoice={invoice} attempt={attempt} />
        </li>)}
      </ol>}
    </CardContent>
  </Card>
}
