import { zodResolver } from '@hookform/resolvers/zod'
import { useId, useState } from 'react'
import { useForm } from 'react-hook-form'
import { z } from 'zod'

import { capacityActionClass } from '@/components/capacity/capacity-labels'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader } from '@/components/ui/card'
import { Label } from '@/components/ui/label'
import { useTranslation } from '@/hooks/use-translation'
import { formatVnd } from '@/lib/capacity-format'
import { renewalNoteLimit, type OrganizationBillingAttempt, type OrganizationBillingDecision, type OrganizationBillingInvoice } from '@/lib/organization-renewal-api'

const noteForm = z.object({
  note: z.string().trim().refine((value) => [...value].length <= renewalNoteLimit, 'Use 1,000 characters or fewer.'),
})

export function RenewalDecisionForm({ invoice, attempt, pending, ready, onDecision }: {
  readonly invoice: OrganizationBillingInvoice
  readonly attempt: OrganizationBillingAttempt
  readonly pending: boolean
  readonly ready: boolean
  readonly onDecision: (decision: OrganizationBillingDecision) => void
}) {
  const { t, locale, owned, number } = useTranslation()
  const field = useId()
  const [checked, setChecked] = useState(false)
  const form = useForm({ resolver: zodResolver(noteForm), defaultValues: { note: '' } })
  const error = form.formState.errors.note?.message

  function submit(action: OrganizationBillingDecision['action'], note: string) {
    if (!ready || pending || (action === 'approve' && !checked)) return
    setChecked(false)
    onDecision({ action, ...(note ? { note } : {}) })
  }

  return <Card>
    <CardHeader>
      <h2 className="font-display text-lg font-semibold">{t('Review latest receipt')}</h2>
      <p className="text-sm font-medium">{t('Applies to receipt attempt {number}: {filename}', { number: number(attempt.number), filename: attempt.filename })}</p>
      <p className="text-sm text-muted-foreground">{t('Approval marks the invoice paid. The organization can read your review note.')}</p>
    </CardHeader>
    <CardContent>
      <form method="post" noValidate className="flex flex-col gap-4" onSubmit={form.handleSubmit(({ note }) => submit('approve', note))}>
        <label htmlFor={`${field}-check`} className="flex min-h-11 cursor-pointer items-start gap-3 py-2 text-sm leading-relaxed">
          <input id={`${field}-check`} name="verified" type="checkbox" checked={checked} disabled={pending}
            onChange={(event) => setChecked(event.currentTarget.checked)}
            className="mt-1 size-5 shrink-0 accent-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:opacity-50" />
          {t('I checked that the evidence shows a transfer of {amount} to this account with the reference {reference}.',
            { amount: formatVnd(invoice.amount_vnd, locale), reference: invoice.reference })}
        </label>
        <div className="flex flex-col gap-2">
          <Label htmlFor={`${field}-note`}>{t('Review note (optional)')}</Label>
          <textarea id={`${field}-note`} rows={4} disabled={pending}
            className="w-full min-w-0 resize-y rounded-xl border border-muted-foreground bg-card px-3.5 py-3 text-base text-foreground shadow-sm outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/35 disabled:opacity-50 sm:text-sm"
            aria-invalid={error !== undefined} aria-describedby={error === undefined ? `${field}-hint` : `${field}-hint ${field}-error`}
            {...form.register('note')} />
          <p id={`${field}-hint`} className="text-sm text-muted-foreground">{t('Up to 1,000 characters, saved with the decision.')}</p>
          {error !== undefined ? <p id={`${field}-error`} role="alert" className="text-sm text-destructive">{owned(error)}</p> : null}
        </div>
        <div className="flex flex-wrap gap-3">
          <Button type="submit" className={capacityActionClass} disabled={pending || !ready || !checked}>{t('Approve renewal payment')}</Button>
          <Button type="button" variant="destructive" className={capacityActionClass} disabled={pending || !ready}
            onClick={form.handleSubmit(({ note }) => submit('reject', note))}>{t('Reject receipt')}</Button>
        </div>
        <p role="status" className="text-sm text-muted-foreground">{pending ? t('Saving your decision...') : ''}</p>
      </form>
    </CardContent>
  </Card>
}
