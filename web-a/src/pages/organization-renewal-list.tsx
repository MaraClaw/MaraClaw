import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { Link } from 'react-router-dom'

import { capacityActionClass } from '@/components/capacity/capacity-labels'
import { RenewalCutoff, RenewalStatus } from '@/components/organization-renewal-summary'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { RefreshButton } from '@/components/ui/refresh-button'
import { renewalListOptions } from '@/hooks/organization-renewal-options'
import { useAuth } from '@/hooks/use-auth'
import { useTranslation } from '@/hooks/use-translation'
import { formatVnd } from '@/lib/capacity-format'
import { renewalIdSchema, renewalPageSize, type RenewalLane } from '@/lib/organization-renewal-api'
import { renewalErrorKey } from '@/lib/organization-renewal-errors'
import { canPayOrganizationRenewals, canReviewOrganizationRenewals } from '@/lib/types/auth-guards'

function RenewalInvoiceList({ lane }: { readonly lane: RenewalLane }) {
  const { t, locale, number } = useTranslation()
  const client = useQueryClient()
  const [boundaries, setBoundaries] = useState<readonly (string | null)[]>([null])
  const page = useQuery(renewalListOptions(lane, boundaries.at(-1) ?? null))
  const items = page.isSuccess ? page.data.items : []
  const next = items.length === renewalPageSize ? items.at(-1)?.id : undefined
  const title = lane.kind === 'payer' ? 'Organization billing' : 'Invoices awaiting review'

  return <div className="admission-content mx-auto flex w-full max-w-3xl flex-col gap-6 [overflow-wrap:anywhere]">
    <header className="flex flex-wrap items-center justify-between gap-3">
      {lane.kind === 'payer'
        ? <h1 className="font-display text-2xl font-semibold tracking-tight">{t(title)}</h1>
        : <h2 className="font-display text-lg font-semibold">{t(title)}</h2>}
      <RefreshButton label={t('Refresh invoices')} disabled={page.isFetching} onClick={() => {
        setBoundaries([null])
        void client.invalidateQueries({ queryKey: renewalListOptions(lane, null).queryKey, exact: true })
      }} />
    </header>
    {page.isPending ? <p role="status" className="text-sm text-muted-foreground">{t('Loading invoices…')}</p> : null}
    {page.isError ? <div className="flex flex-col items-start gap-3">
      <p role="alert" className="text-sm text-destructive">{t(renewalErrorKey(page.error))}</p>
      <Button type="button" variant="outline" className={capacityActionClass} disabled={page.isFetching} onClick={() => { void page.refetch() }}>{t('Retry')}</Button>
    </div> : null}
    {page.isSuccess && items.length === 0 ? <p className="text-sm text-muted-foreground">
      {t(boundaries.length > 1 ? 'No invoices on this page. Return to the previous page.'
        : lane.kind === 'payer' ? 'No renewal invoices yet.' : 'No invoices are awaiting review. Refresh to check for new receipts.')}
    </p> : null}
    {items.length > 0 ? <ul aria-label={t(title)} className="flex flex-col gap-4">{items.map((invoice) => {
      const path = lane.kind === 'payer' ? `/organization-billing/invoices/${invoice.id}` : `/organization-billing/review/${invoice.tenant_id}/${invoice.id}`
      return <li key={invoice.id}>
        <Card><CardContent className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="font-medium tabular-nums">{invoice.reference}</p>
            <RenewalStatus invoice={invoice} />
          </div>
          {lane.kind === 'review' ? <p className="text-sm text-muted-foreground">{t('Organization ID')}: {invoice.tenant_id}</p> : null}
          <p className="text-sm font-medium tabular-nums">{formatVnd(invoice.amount_vnd, locale)}</p>
          <p className="text-sm text-muted-foreground">{t('Payment cutoff (local time)')}: <RenewalCutoff deadline={invoice.deadline} /></p>
          <Button asChild variant="outline" className={`self-start ${capacityActionClass}`}>
            <Link to={path} aria-label={t(lane.kind === 'payer' ? 'Open invoice {reference}' : 'Review invoice {reference}', { reference: invoice.reference })}>
              {t(lane.kind === 'payer' ? 'Open invoice' : 'Review invoice')}
            </Link>
          </Button>
        </CardContent></Card>
      </li>
    })}</ul> : null}
    {boundaries.length > 1 || items.length > 0 ? <nav aria-label={t('Invoice pages')} className="flex flex-wrap items-center justify-between gap-3">
      <Button type="button" variant="outline" className={capacityActionClass} disabled={boundaries.length === 1 || page.isFetching}
        onClick={() => setBoundaries((stack) => stack.slice(0, -1))}>{t('Previous')}</Button>
      <p role="status" className="text-xs tabular-nums text-muted-foreground">{t('Page {page}', { page: number(boundaries.length) })}</p>
      <Button type="button" variant="outline" className={capacityActionClass} disabled={next === undefined || page.isFetching}
        onClick={() => { if (next !== undefined) setBoundaries((stack) => [...stack, next]) }}>{t('Next')}</Button>
    </nav> : null}
  </div>
}

export function RenewalHistoryPage() {
  const { user, mustChangePassword } = useAuth()
  const tenant = renewalIdSchema.safeParse(user?.tenant_id)
  return !mustChangePassword && canPayOrganizationRenewals(user) && tenant.success
    ? <RenewalInvoiceList key={tenant.data} lane={{ kind: 'payer', tenantId: tenant.data }} />
    : null
}

export function RenewalReviewPanel() {
  const { user, mustChangePassword } = useAuth()
  return !mustChangePassword && canReviewOrganizationRenewals(user) ? <RenewalInvoiceList lane={{ kind: 'review' }} /> : null
}
