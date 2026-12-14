import { useTranslation } from '@/hooks/use-translation'
import { useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { Link } from 'react-router-dom'
import { toast } from 'sonner'

import { RequestErrorToast } from '@/components/request-error-toast'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Select } from '@/components/ui/select'
import { useAuth } from '@/hooks/use-auth'
import { useMutation, useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { OkrReports } from '@/components/okr-reports'
import { OkrDailyReports } from './okr-daily-reports'
import { OkrObjectives } from './okr-objectives'
import { userFacingRequestError } from '@/lib/http'
import { getOkrSettings, listOkrPeriods, updateOkrSettings } from '@/lib/okr-api'

export function OkrPage() {
  const { t: translate, owned } = useTranslation()
  const scope = useWorkspaceSession()
  const { user } = useAuth()
  const queryClient = useQueryClient()
  const isAdmin = user?.role === 'org_admin'
  const settings = useQuery({ queryKey: ['okr', 'settings'], queryFn: getOkrSettings })
  const periods = useQuery({ queryKey: ['okr', 'periods'], queryFn: listOkrPeriods })
  const current = periods.data?.find((period) => period.is_current) ?? periods.data?.[0]
  const [periodStart, setPeriodStart] = useState('')
  const selected = periods.data?.find((period) => period.start === periodStart) ?? current

  function fail(error: unknown, fallback: string) {
    if (!scope.isCurrent()) return
    toast.error(userFacingRequestError(error, owned(fallback)))
  }

  const saveSettings = useMutation({
    mutationFn: (enabled: boolean) => updateOkrSettings({ enabled }),
    onSuccess() {
      toast.success(translate("OKR settings saved"))
      void queryClient.invalidateQueries({ queryKey: ['okr'] })
    },
    onError(error) {
      fail(error, 'Only org admins can change OKR settings')
    },
  })

  return (
    <div className="space-y-6 p-6">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="font-display text-2xl font-semibold">OKR</h1>
          <p className="text-sm text-muted-foreground">
            {translate("Track company and personal objectives. Members update progress through the OKR agent; org admins can edit here.")}</p>
        </div>
        {settings.data?.okr_agent_id ? (
          <Button asChild variant="outline" size="sm">
            <Link to={`/app/agents/${settings.data.okr_agent_id}/chat`}>{translate("Open OKR agent")}</Link>
          </Button>
        ) : null}
      </div>

      <section className="rounded-2xl border border-border p-4">
        {settings.isSuccess ? (
          <div className="flex flex-wrap items-center gap-3">
            <Badge variant="soft">{settings.data.enabled ? translate("Enabled") : translate("Disabled")}</Badge>
            <span className="text-sm text-muted-foreground">
              {owned(settings.data.period_frequency)}
              {settings.data.daily_report_enabled ? translate(" · daily report {time}", { time: settings.data.daily_report_time }) : ''}
            </span>
            {isAdmin ? (
              <Button size="sm" variant="outline" onClick={() => saveSettings.mutate(!settings.data.enabled)}>
                {settings.data.enabled ? translate("Disable") : translate("Enable")}
              </Button>
            ) : null}
          </div>
        ) : settings.isError ? (
          <div className="space-y-2">
            <RequestErrorToast error={settings.error} message={userFacingRequestError(settings.error, translate("Unable to load OKR settings."))} />
            <Button size="sm" variant="outline" disabled={settings.isFetching} onClick={() => void settings.refetch()}>{translate("Retry OKR settings")}</Button>
          </div>
        ) : (
          <p role="status" className="text-sm text-muted-foreground">{translate("Loading OKR settings…")}</p>
        )}
      </section>

      {periods.isError ? (
        <div className="space-y-2">
          <RequestErrorToast error={periods.error} message={userFacingRequestError(periods.error, translate("Unable to load periods."))} />
          <Button size="sm" variant="outline" disabled={periods.isFetching} onClick={() => void periods.refetch()}>{translate("Retry periods")}</Button>
        </div>
      ) : null}

      {periods.data ? (
        <label htmlFor="okr-period" className="block text-sm">
          <span className="text-muted-foreground">{translate("Period")}</span>
          <Select
            id="okr-period"
            fit
            className="mt-1"
            value={selected?.start ?? ''}
            onChange={scope.effect((event) => setPeriodStart(event.target.value))}
          >
            {periods.data.map((period) => (
              <option key={period.start} value={period.start}>
                {period.label}
                {period.is_current ? translate(" (current)") : ''}
              </option>
            ))}
          </Select>
        </label>
      ) : null}

      {selected ? <OkrObjectives key={`${selected.start}:${selected.end}`} period={selected} isAdmin={isAdmin} /> : null}

      <OkrDailyReports />

      <OkrReports isAdmin={isAdmin} enabled={Boolean(settings.data?.enabled)} />
    </div>
  )
}
