import { useQueryClient } from '@tanstack/react-query'

import { ApiError } from '@/lib/http'
import {
  canUploadRenewalReceipt, decideRenewalReceipt, latestRenewalAttempt, uploadRenewalReceipt,
  type OrganizationBillingDecision, type OrganizationBillingInvoiceDetail, type RenewalInvoice,
} from '@/lib/organization-renewal-api'
import { renewalAccessRefused } from '@/lib/organization-renewal-errors'
import { canPayOrganizationRenewals, canReviewOrganizationRenewals } from '@/lib/types/auth-guards'
import { notificationKeys } from './notification-options'
import { renewalKeys } from './organization-renewal-options'
import { useAuth } from './use-auth'
import { useSessionMutation } from './use-session-mutation'

type RenewalChange =
  | { readonly kind: 'upload'; readonly attemptId: string; readonly file: File }
  | { readonly kind: 'decision'; readonly attemptId: string; readonly decision: OrganizationBillingDecision }

export function useRenewalMutation(invoice: RenewalInvoice) {
  const { user, mustChangePassword } = useAuth()
  const client = useQueryClient()
  const detailKey = renewalKeys.detail(invoice)
  const listKey = renewalKeys.list(invoice.kind === 'payer' ? { kind: 'payer', tenantId: invoice.tenantId } : { kind: 'review' })
  return useSessionMutation({
    retry: false,
    scope: { id: `organization-renewal/${invoice.kind}/${invoice.tenantId}/${invoice.invoiceId}` },
    mutationFn: (change: RenewalChange) => {
      const allowed = change.kind === 'upload'
        ? invoice.kind === 'payer' && canPayOrganizationRenewals(user) && user?.tenant_id === invoice.tenantId
        : invoice.kind === 'review' && canReviewOrganizationRenewals(user)
      if (mustChangePassword || !allowed) throw new ApiError(403, null)
      const current = client.getQueryState<OrganizationBillingInvoiceDetail>(detailKey)
      if (current?.status !== 'success' || current.fetchStatus !== 'idle') throw new ApiError(409, null)
      const detail = current.data
      if (!detail) throw new ApiError(409, null)
      const receipt = { invoice, attemptId: change.attemptId }
      switch (change.kind) {
        case 'upload':
          if (!canUploadRenewalReceipt(detail)) throw new ApiError(409, null)
          return uploadRenewalReceipt(receipt, change.file)
        case 'decision':
          if (detail.invoice.paid_at !== null || detail.invoice.latest_attempt_id !== change.attemptId ||
              latestRenewalAttempt(detail)?.action !== null) throw new ApiError(409, null)
          return decideRenewalReceipt(receipt, change.decision)
      }
    },
    onSuccess: async () => {
      // A delayed mutation body can predate a newer detail or an access refusal. Only a fresh read restores the case.
      await Promise.all([
        client.invalidateQueries({ queryKey: detailKey }),
        client.invalidateQueries({ queryKey: listKey }),
        client.invalidateQueries({ queryKey: notificationKeys.all }),
      ])
    },
    onError: (error) => {
      if (renewalAccessRefused(error)) {
        void client.resetQueries({ queryKey: detailKey })
        void client.resetQueries({ queryKey: listKey })
        return
      }
      if (error instanceof ApiError && error.status === 409) {
        void client.invalidateQueries({ queryKey: detailKey })
        void client.invalidateQueries({ queryKey: listKey })
      }
    },
  })
}
