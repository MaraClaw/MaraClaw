import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { useAuth } from '@/hooks/use-auth'
import { useTranslation } from '@/hooks/use-translation'
import type { ResourcePressureFilters } from '@/lib/resource-pressure-api'
import { useResourcePressureExport } from '@/pages/upgrade-signals-export'

export function UpgradeSignalsCsvButton({ filters, accessibleName }: {
  readonly filters: ResourcePressureFilters
  readonly accessibleName?: string
}) {
  const { t } = useTranslation()
  const { owner } = useAuth()
  const { state, start } = useResourcePressureExport(filters, owner)
  const pending = state.status === 'pending'
  const message = pending
    ? t('Preparing CSV…')
    : state.status === 'started' ? t('CSV download started. Check your browser downloads.') : ''
  const error = state.status === 'failed' ? state.detail ?? t('Could not export the CSV. Try again.') : null

  return (
    <div className="flex min-w-0 flex-col items-start gap-2">
      {/* Stays focusable while the ticket is issued, so keyboard focus is not lost. */}
      <Button
        type="button"
        variant="outline"
        className="h-auto min-h-11 max-w-full whitespace-normal aria-disabled:pointer-events-none aria-disabled:opacity-50"
        aria-label={accessibleName}
        aria-disabled={pending}
        onClick={() => { if (!pending) start() }}
      >
        {t('Download CSV')}
      </Button>
      <p role="status" className="text-sm text-muted-foreground">{message}</p>
      {error ? <p role="alert" className="text-sm text-destructive">{error}</p> : null}
      {error ? <ErrorToast message={error} /> : null}
    </div>
  )
}
