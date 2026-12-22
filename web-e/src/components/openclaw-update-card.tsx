import { useTranslation } from '@/hooks/use-translation'
import type { ReactNode } from 'react'

import { Avatar } from '@/components/ui/avatar'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardHeader } from '@/components/ui/card'
import { assertNever } from '@/lib/openclaw-update-policy'
import type { AgentUpdate, OpenClawRun } from '@/lib/openclaw-updates-api'

function runStatus(run: OpenClawRun): string {
  switch (run.state) {
    case 'pending': return 'Upgrade queued. Wait for it to finish before continuing work.'
    case 'cutover': return 'Upgrade in progress. Wait for it to finish before continuing work.'
    case 'succeeded': return 'Upgrade completed.'
    case 'failed': return 'Upgrade failed. Choose Retry Upgrade in agent Settings. If it fails again, contact your agent manager.'
    default: return assertNever(run.state)
  }
}

export function OpenClawUpdateCard({ update, agent, submitting = false, children }: {
  readonly update: AgentUpdate
  /** Heads the card with this agent; without one the heading names the upgrade. */
  readonly agent?: { readonly name: string; readonly avatar_url?: string | null }
  readonly submitting?: boolean
  readonly children: ReactNode
}) {
  const { t: translate, owned } = useTranslation()
  return (
    <Card className="gap-4 bg-accent/40 [overflow-wrap:anywhere]">
      <CardHeader>
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex min-w-0 items-center gap-2">
            {agent ? <Avatar name={agent.name} src={agent.avatar_url} kind="agent" className="dark:bg-accent" /> : null}
            <h2 className="min-w-0 font-display text-base font-semibold">{agent?.name ?? translate('OpenClaw upgrade')}</h2>
          </div>
          {update.notice ? <Badge variant="soft">{update.notice.mandatory ? translate("Mandatory") : translate("Optional")}</Badge> : null}
        </div>
        {update.notice ? <p className="text-sm font-medium">{update.notice.title}</p> : null}
      </CardHeader>
      <CardContent className="space-y-4">
        <div role="status" aria-live="polite" aria-atomic="true" className="space-y-2 text-sm leading-relaxed">
          <p>{submitting ? translate("Requesting upgrade. Please wait…") : update.run ? owned(runStatus(update.run)) : update.notice ? translate("An OpenClaw upgrade is available.") : translate("OpenClaw is up to date.")}</p>
          {update.required ? <p>{translate("You must complete this upgrade before continuing work with this agent.")}</p> : null}
          {update.run?.failure_code ? <p>{translate("Failure reference:")}{' '}<code className="font-mono">{update.run.failure_code}</code></p> : null}
        </div>
        {children}
      </CardContent>
    </Card>
  )
}
