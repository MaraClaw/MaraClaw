import { capacityTierLabels } from '@/components/capacity/capacity-labels'
import { CopyField } from '@/components/capacity/copy-field'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardHeader } from '@/components/ui/card'
import { useTranslation } from '@/hooks/use-translation'
import { formatUsd, formatVnd } from '@/lib/capacity-format'
import type { OrganizationBillingInvoice } from '@/lib/organization-renewal-api'
import { dateTimeFormat } from '@/lib/resource-pressure-format'

const cutoffFormat = {
  year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', second: '2-digit',
  timeZoneName: 'shortOffset',
} as const satisfies Intl.DateTimeFormatOptions

export function RenewalCutoff({ deadline }: { readonly deadline: string | null }) {
  const { date, t } = useTranslation()
  return deadline === null ? t('No payment cutoff is set') : <time dateTime={deadline} title={deadline}>{date(deadline, cutoffFormat)}</time>
}

export function RenewalStatus({ invoice }: { readonly invoice: OrganizationBillingInvoice }) {
  const { t } = useTranslation()
  return <div className="flex flex-wrap gap-2">
    {invoice.paid_at !== null ? <Badge variant="success">{t('Invoice paid')}</Badge> : <Badge variant="secondary">{t('Invoice unpaid')}</Badge>}
    {invoice.held ? <Badge variant="soft">{t('Suspension on hold')}</Badge> : null}
    {invoice.overdue ? <Badge variant="warning">{t('Payment overdue')}</Badge> : null}
    {invoice.blocked ? <Badge variant="destructive">{t('Work blocked by billing')}</Badge> : null}
  </div>
}

export function RenewalQuote({ invoice, review }: { readonly invoice: OrganizationBillingInvoice; readonly review: boolean }) {
  const { t, locale, date, number } = useTranslation()
  const amount = formatVnd(invoice.amount_vnd, locale)

  return <Card>
    <CardHeader>
      <h2 className="font-display text-lg font-semibold">{t('Renewal invoice')}</h2>
      <RenewalStatus invoice={invoice} />
    </CardHeader>
    <CardContent className="flex flex-col gap-5">
      <dl className="grid gap-4 text-sm sm:grid-cols-2">
        {review ? <div><dt className="text-muted-foreground">{t('Organization ID')}</dt><dd>{invoice.tenant_id}</dd></div> : null}
        <div>
          <dt className="text-muted-foreground">{t('Plan')}</dt>
          <dd>{capacityTierLabels[invoice.tier]} · {t(invoice.billing === 'monthly' ? 'Monthly' : 'Annual')}</dd>
        </div>
        <div>
          <dt className="text-muted-foreground">{t('Billing period')}</dt>
          <dd className="tabular-nums">
            <time dateTime={invoice.period_start}>{date(invoice.period_start, dateTimeFormat)}</time>
            {' – '}<time dateTime={invoice.period_end}>{date(invoice.period_end, dateTimeFormat)}</time>
          </dd>
        </div>
        <div>
          <dt className="text-muted-foreground">{t('Payment cutoff (local time)')}</dt>
          <dd className="font-medium tabular-nums"><RenewalCutoff deadline={invoice.deadline} /></dd>
        </div>
        {invoice.paid_at !== null ? <div>
          <dt className="text-muted-foreground">{t('Payment approved at')}</dt>
          <dd><time dateTime={invoice.paid_at}>{date(invoice.paid_at, dateTimeFormat)}</time></dd>
        </div> : null}
      </dl>
      {invoice.held ? <p className="text-sm">{t('Work is protected from a new billing suspension while this receipt is under review.')}</p> : null}
      {invoice.blocked ? <p className="text-sm">{t('The billing block stays in place until approval. Approval does not restart work automatically.')}</p> : null}
      {!review && invoice.paid_at === null ? <p className="text-sm">{t('Transfer the exact amount to the bank account below. Include the transfer note so a platform admin can match the payment to this invoice.')}</p> : null}
      <dl className="grid gap-4 sm:grid-cols-2">
        <CopyField className="sm:col-span-2" large label={t('Amount')} value={amount} copyValue={String(invoice.amount_vnd)} />
        <CopyField label={t('Bank name')} value={invoice.recipient.bank_name} />
        <CopyField label={t('Account number')} value={invoice.recipient.account_number} />
        <CopyField label={t('Branch name')} value={invoice.recipient.branch_name} />
        <CopyField label={t('Transfer note')} value={invoice.reference} />
      </dl>
      <p className="text-sm tabular-nums text-muted-foreground">
        {t('{usd} at {rate} VND per USD, the rate saved on this invoice.', { usd: formatUsd(invoice.amount_usd, locale), rate: number(invoice.usd_vnd_rate) })}
      </p>
    </CardContent>
  </Card>
}
