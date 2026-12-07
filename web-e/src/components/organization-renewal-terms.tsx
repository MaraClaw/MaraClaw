import { useTranslation } from '@/hooks/use-translation'
import type { OrganizationQuote } from '@/lib/organization-admissions-api'

export function OrganizationRenewalTerms({ plan, billing, id }: Pick<OrganizationQuote, 'plan' | 'billing'> & { readonly id?: string }) {
  const { t: translate, formatNumber } = useTranslation()
  return (
    <div id={id} className="space-y-2 text-[17px] leading-relaxed text-muted-foreground sm:text-base">
      <p>
        {billing === 'annual'
          ? translate('Renewal at the current {plan} rate is {amount} USD for each full year.', { plan: plan.name, amount: formatNumber(plan.annual_price_usd) })
          : translate('Renewal at the current {plan} rate is {amount} USD for each full month.', { plan: plan.name, amount: formatNumber(plan.monthly_price_usd) })}
      </p>
      <p>{translate("Renewals follow your approval anniversary in Vietnam local time. Pay by bank transfer. We do not debit your account automatically.")}</p>
      <p>{translate("You have seven days to pay once your paid term has ended and both the invoice and in-app notice are available. If the bill stays unpaid and the billing pause policy is in effect, agent work may pause; you can still pay.")}</p>
      <p>{translate("Submitting your first valid receipt before the deadline prevents a billing pause while it is under review. If it is rejected, you have one seven-day correction window from the rejection notice. Further uploads do not extend the deadline.")}</p>
    </div>
  )
}
