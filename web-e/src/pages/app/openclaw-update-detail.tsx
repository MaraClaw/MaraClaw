import { useState } from 'react'
import { useTranslation } from '@/hooks/use-translation'
import { Link, useParams } from 'react-router-dom'

import { RequestErrorToast } from '@/components/request-error-toast'
import { OpenClawUpdateCard } from '@/components/openclaw-update-card'
import { Badge } from '@/components/ui/badge'
import { BackLink } from '@/components/ui/back-button'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { updateDetailPageOptions } from '@/hooks/openclaw-update-options'
import { useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { userFacingRequestError } from '@/lib/http'
import { agentSettingsPath, isActiveUpdate } from '@/lib/openclaw-update-policy'
import type { OpenClawNotice } from '@/lib/openclaw-updates-api'

const pagerButton = 'aria-disabled:pointer-events-none aria-disabled:opacity-70'

export function OpenClawUpdateDetailPage() {
  const { noticeId = '' } = useParams()
  // A cursor only continues its own notice, so another notice starts from its first page.
  return <OpenClawUpdateDetail key={noticeId} noticeId={noticeId} />
}

function OpenClawUpdateDetail({ noticeId }: { readonly noticeId: string }) {
  const { t: translate, owned, formatDate } = useTranslation()
  const scope = useWorkspaceSession()
  // Cursors of the pages after the first; the last one is the page on screen, so stepping back never replays the walk.
  const [cursors, setCursors] = useState<readonly string[]>([])
  const query = useQuery(updateDetailPageOptions(scope, noticeId, cursors.at(-1) ?? null))
  // A later page can still be loading or have failed; the announcement the user opened stays up meanwhile.
  const [notice, setNotice] = useState<OpenClawNotice>()
  if (query.data !== undefined && query.data.notice !== notice) setNotice(query.data.notice)
  const nextCursor = query.data?.next_cursor ?? null
  const failure = query.isError ? <div className="space-y-3">
    <RequestErrorToast error={query.error} message={userFacingRequestError(query.error, translate("Unable to load this update notice. Check your connection and try again."))} />
    <Button variant="outline" disabled={query.isFetching} onClick={() => void query.refetch()}>{translate("Retry")}</Button>
  </div> : null

  return (
    <div className="mx-auto max-w-2xl space-y-6 p-6 [overflow-wrap:anywhere]">
      <BackLink to="/app/notifications" label={translate("Back to Inbox")} />
      {notice === undefined ? <>
        {query.isPending ? <p role="status" className="text-sm text-muted-foreground">{translate("Loading update notice…")}</p> : null}
        {failure}
      </> : <Card className="gap-6 px-6">
        <header className="space-y-3">
          <Badge variant="soft">{notice.mandatory ? translate("Mandatory") : translate("Optional")}</Badge>
          <h1 className="font-display text-2xl font-semibold">{notice.title}</h1>
          <time className="block text-xs text-muted-foreground" dateTime={notice.created_at}>{formatDate(notice.created_at, { dateStyle: 'medium', timeStyle: 'short' })}</time>
          <p className="whitespace-pre-wrap text-sm leading-relaxed">{notice.body}</p>
        </header>
        <section aria-label={translate("Agents for this update")} className="space-y-4">
          <h2 className="font-display text-lg font-semibold">{translate("Your agents")}</h2>
          <p className="text-sm text-muted-foreground">{translate("Open an agent’s Settings and choose Upgrade. Once started, wait for completion before continuing work.")}</p>
          {query.isPending ? <p role="status" className="text-sm text-muted-foreground">{translate("Loading agents…")}</p> : null}
          {failure}
          {query.data?.agents.length === 0 ? <p className="text-sm text-muted-foreground">{translate("No agents you can access are associated with this update.")}</p> : null}
          {query.data?.agents.map((agent) => <OpenClawUpdateCard key={agent.agent_id} heading={agent.name} update={agent.update}>
            <p className="text-sm text-muted-foreground">{translate("Agent status:")}{' '}{owned(agent.status)}</p>
            {!agent.update.can_upgrade && agent.update.run?.state !== 'succeeded' ? <p className="text-sm text-muted-foreground">{translate("If you only have use access, contact an agent manager to upgrade.")}</p> : null}
            <Button asChild className="h-auto min-h-11 whitespace-normal"><Link to={agentSettingsPath(agent.agent_id)}>{isActiveUpdate(agent.update.run) ? translate("View upgrade in Settings") : agent.update.run?.state === 'succeeded' && !agent.update.required ? translate("Open Settings") : translate("Upgrade in Settings")}</Link></Button>
          </OpenClawUpdateCard>)}
          {cursors.length > 0 || nextCursor !== null ? <div className="flex flex-wrap items-center gap-3">
            <Button
              type="button"
              variant="outline"
              className={pagerButton}
              aria-disabled={cursors.length === 0}
              onClick={scope.effect(() => { if (cursors.length > 0) setCursors(cursors.slice(0, -1)) })}
            >{translate("Previous page")}</Button>
            <span className="text-sm text-muted-foreground">{translate("Page")} {cursors.length + 1}</span>
            <Button
              type="button"
              variant="outline"
              className={pagerButton}
              aria-disabled={nextCursor === null}
              onClick={scope.effect(() => { if (nextCursor !== null) setCursors([...cursors, nextCursor]) })}
            >{translate("Next page")}</Button>
          </div> : null}
        </section>
      </Card>}
    </div>
  )
}