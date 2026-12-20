import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useId, useLayoutEffect, useRef } from 'react'
import { toast } from 'sonner'

import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { companyBoardsOptions } from '@/hooks/company-options'
import { useSessionMutation as useMutation } from '@/hooks/use-session-mutation'
import { useTranslation } from '@/hooks/use-translation'
import { updateCompanyBoards } from '@/lib/companies-api'
import { ApiError } from '@/lib/http'

export function CompanyBoards({ companyId }: { readonly companyId: string }) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const options = companyBoardsOptions(companyId)
  const boards = useQuery(options)
  const titleId = useId()
  const hintId = useId()
  const switchId = useId()
  const restoreFocus = useRef(false)

  const update = useMutation({
    mutationFn: (enabled: boolean) => updateCompanyBoards(companyId, enabled),
    onSuccess: (data) => {
      queryClient.setQueryData(options.queryKey, data)
      toast.success(t(data.enabled ? 'Boards are now on for this company' : 'Boards are now off for this company'))
    },
  })

  // A disabled control can drop focus; hand it back to the switch that was just used.
  useLayoutEffect(() => {
    if (update.isPending || !restoreFocus.current) return
    restoreFocus.current = false
    if (document.activeElement && document.activeElement !== document.body) return
    document.getElementById(switchId)?.focus()
  }, [update.isPending, switchId])

  const enabled = update.isPending ? update.variables : boards.data?.enabled

  return (
    <Card>
      <CardHeader>
        <CardTitle id={titleId}>{t('Boards')}</CardTitle>
        <CardDescription>{t('Let this company use Kanban boards. Organization admins create them; platform admins never see board content.')}</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        <div role="status" className="text-sm text-muted-foreground empty:hidden">
          {boards.isPending ? t('Loading boards setting…') : null}
        </div>

        {boards.error ? (
          <div className="flex flex-col items-start gap-3">
            <ErrorToast
              error={boards.error}
              message={boards.error instanceof ApiError ? boards.error.message : t('Failed to load the boards setting')}
            />
            <Button type="button" variant="outline" disabled={boards.isFetching} onClick={() => { void boards.refetch() }}>
              {t('Retry')}
            </Button>
          </div>
        ) : null}

        {update.error ? (
          <ErrorToast
            error={update.error}
            message={update.error instanceof ApiError ? update.error.message : t('Could not update the boards setting')}
          />
        ) : null}

        {enabled !== undefined ? (
          <div className="flex items-center justify-between gap-4 rounded-xl border border-border bg-card px-3.5 py-3">
            <div className="min-w-0">
              <Label htmlFor={switchId} className="leading-snug">{t('Boards for this company')}</Label>
              <p id={hintId} className="mt-1 text-xs text-muted-foreground">
                {t('Turning boards off keeps every board and its data but stops access until you turn them on again. New companies start with boards off.')}
              </p>
              <p className="mt-1 text-xs font-medium">{t(enabled ? 'On' : 'Off')}</p>
            </div>
            <Switch
              id={switchId}
              checked={enabled}
              disabled={update.isPending}
              aria-describedby={hintId}
              onCheckedChange={(next) => { restoreFocus.current = true; update.mutate(next) }}
            />
          </div>
        ) : null}
      </CardContent>
    </Card>
  )
}
