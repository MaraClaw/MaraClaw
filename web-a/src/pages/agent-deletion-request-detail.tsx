import { useRef, useState } from 'react'
import { useParams } from 'react-router-dom'

import { Avatar } from '@/components/ui/avatar'
import { Badge } from '@/components/ui/badge'
import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { BackLink } from '@/components/ui/back-button'
import { Card, CardContent, CardHeader } from '@/components/ui/card'
import { useAgentDeletionApproval, useAgentDeletionDetail } from '@/hooks/use-agent-deletions'
import { agentDeletionIdSchema, canApproveAgentDeletion, type AgentDeletionDetail } from '@/lib/agent-deletion-api'
import { agentLifecycleError } from '@/lib/agent-lifecycle-errors'
import { useTranslation } from '@/hooks/use-translation'
import { deletionStatusLabels } from './agent-deletion-requests'
import { agentStatusLabel } from '@/lib/users-api'

const cancellationLabels = {
  withdrawn: 'Withdrawn by requester', owner_changed: 'Agent ownership changed',
  tenant_changed: 'Organization changed', agent_gone: 'Agent no longer exists',
} as const

function PersonField({ person }: { readonly person: AgentDeletionDetail['requester'] }) {
  return <span className="flex items-center gap-2">
    <Avatar name={person.display_name} src={person.avatar_url} kind="person" />
    <span className="min-w-0">{person.display_name ?? person.id}</span>
  </span>
}

function DeletionReview({ request, ready }: { readonly request: AgentDeletionDetail; readonly ready: boolean }) {
  const { t, owned, date, number } = useTranslation()
  const approval = useAgentDeletionApproval(request.id)
  const submitting = useRef(false)
  const [confirmed, setConfirmed] = useState(false)
  const canApprove = canApproveAgentDeletion(request, ready) && !approval.isPending
  const fields = [
    ['Agent ID', request.agent_id],
    ['Requester', <PersonField person={request.requester} />],
    ['Requester ID', request.requester.id],
    ['Requested', date(request.created_at)],
    ['Resolved', request.resolved_at ? date(request.resolved_at) : t('Not resolved')],
    ['Cancellation reason', t(request.cancel_reason ? cancellationLabels[request.cancel_reason] : 'None')],
  ] as const

  return <>
    <Card>
      <CardHeader className="flex-row flex-wrap items-center justify-between gap-3">
        <h2 className="flex min-w-0 items-center gap-2.5 font-display text-lg font-semibold">
          <Avatar name={request.agent_name} src={request.agent_avatar_url} kind="agent" />
          <span className="min-w-0">{request.agent_name}</span>
        </h2>
        <Badge variant="secondary">{t(deletionStatusLabels[request.status])}</Badge>
      </CardHeader>
      <CardContent className="flex flex-col gap-5">
        <div><h3 className="text-sm font-medium">{t('Deletion reason')}</h3><p className="mt-1 whitespace-pre-wrap text-sm leading-relaxed">{request.reason}</p></div>
        <dl className="grid gap-4 sm:grid-cols-2">{fields.map(([label, value]) => <div key={label} className="min-w-0">
          <dt className="text-xs text-muted-foreground">{t(label)}</dt><dd className="mt-1 text-sm">{value}</dd>
        </div>)}</dl>
      </CardContent>
    </Card>
    <Card><CardHeader><h2 className="font-display text-lg font-semibold">{t('Agent metadata')}</h2></CardHeader><CardContent>
      {request.agent ? <dl className="grid gap-4 text-sm sm:grid-cols-2">
        {([
          ['Name', request.agent.name], ['Role description', request.agent.role_description ?? t('Not provided')],
          ['Creator', <PersonField person={request.agent.creator} />], ['Creator ID', request.agent.creator.id],
          ['Access mode', request.agent.access_mode], ['Status', owned(agentStatusLabel(request.agent.status, false))],
          ['Private agent', t(request.agent.is_private ? 'Yes' : 'No')],
          ['Last active', request.agent.last_active_at ? date(request.agent.last_active_at) : t('No activity recorded')],
        ] as const).map(([label, value]) => <div key={label} className="min-w-0"><dt className="text-xs text-muted-foreground">{t(label)}</dt><dd className="mt-1 whitespace-pre-wrap">{value}</dd></div>)}
      </dl> : <p className="text-sm text-muted-foreground">{t('This agent no longer exists.')}</p>}
    </CardContent></Card>
    <Card><CardHeader><h2 className="font-display text-lg font-semibold">{t('Approval progress')}</h2></CardHeader><CardContent className="flex flex-col gap-4">
      <p className="text-sm">{t('Deletion requires {required} counted org-admin approvals, or approval from the genesis org admin.', { required: number(request.progress.required_approvals) })}</p>
      <p className="text-sm font-medium">{t('{count} / {required} counted approvals · Genesis {status}', { count: number(request.progress.counted_approvals), required: number(request.progress.required_approvals), status: t(request.progress.genesis_approved ? 'approved' : 'not approved') })}</p>
      {request.approvals.length === 0 ? <p className="text-sm text-muted-foreground">{t('No approvals yet.')}</p> : <ul className="divide-y divide-border" aria-label={t('Deletion approvals')}>
        {request.approvals.map((reviewer) => <li key={reviewer.reviewer_id} className="flex items-start gap-3 py-3 text-sm">
          <Avatar name={reviewer.display_name} src={reviewer.avatar_url} kind="person" size="md" />
          <div className="flex min-w-0 flex-col gap-1">
            <p className="font-medium">{reviewer.display_name ?? reviewer.reviewer_id}{reviewer.is_genesis ? ` · ${t('Genesis org admin')}` : ''}</p>
            <p>{t(reviewer.counted ? 'Counted approval' : 'Not counted toward the approval requirement')}</p>
            <time className="text-xs text-muted-foreground" dateTime={reviewer.approved_at}>{date(reviewer.approved_at)}</time>
          </div>
        </li>)}
      </ul>}
    </CardContent></Card>
    <p role="status" className="text-sm">{owned(approval.isSuccess ? 'Your approval was recorded.' : request.viewer.has_approved ? 'You have already approved this request.' : '')}</p>
    {approval.isError ? <ErrorToast error={approval.error} message={owned(agentLifecycleError(approval.error)) ?? ''} /> : null}
    {request.status === 'pending' ? <Card><CardHeader><h2 className="font-display text-lg font-semibold">{t('Approve deletion')}</h2></CardHeader><CardContent className="flex flex-col items-start gap-4">
      <p className="text-sm leading-relaxed">{t('Approval may immediately delete this agent when the requirement is met. Deletion cannot be undone. Private chats and files are not shown in this review.')}</p>
      <p className="text-sm text-muted-foreground">{t(request.viewer.has_viewed ? 'Your detail review has been recorded.' : 'Reload the details to record your review before approving.')}</p>
      {!request.viewer.can_approve ? <p className="text-sm text-muted-foreground">{t('You are not eligible to approve this request.')}</p> : null}
      <label className="flex min-h-11 items-center gap-3 text-sm"><input type="checkbox" className="size-5 accent-primary" checked={confirmed} disabled={!canApprove} onChange={(event) => setConfirmed(event.target.checked)} />{t('I understand that approval can permanently delete {name}.', { name: request.agent_name })}</label>
      <Button type="button" variant="destructive" disabled={!canApprove || !confirmed} onClick={() => {
        if (!canApprove || !confirmed || submitting.current) return
        submitting.current = true
        approval.mutate(undefined, { onSettled: () => { submitting.current = false; setConfirmed(false) } })
      }}>{t(approval.isPending ? 'Approving...' : 'Approve deletion')}</Button>
    </CardContent></Card> : null}
  </>
}

export function AgentDeletionRequestDetailPage() {
  const { t } = useTranslation()
  const { id } = useParams()
  const parsed = agentDeletionIdSchema.safeParse(id)
  const detail = useAgentDeletionDetail(parsed.success ? parsed.data : null)
  return <div className="admission-content mx-auto flex w-full max-w-3xl flex-col gap-6 [overflow-wrap:anywhere]">
    <header className="flex flex-col items-start gap-3">
      <BackLink to="/agent-deletion-requests" label={t('Back to deletion requests')} />
      <h1 className="font-display text-2xl font-semibold tracking-tight">{t('Agent deletion request')}</h1>
    </header>
    {!parsed.success ? <p role="alert" className="text-sm text-destructive">{t('This request link is invalid. Return to deletion requests.')}</p> : <>
      {detail.isPending ? <Card><CardContent role="status">{t('Loading deletion request...')}</CardContent></Card> : null}
      {detail.isError ? <Card><CardContent className="flex flex-col items-start gap-3">
        <ErrorToast error={detail.error} message={t('Unable to load this request. Check your access and connection, then try again.')} />
        <Button variant="outline" disabled={detail.isFetching} onClick={() => { void detail.refetch() }}>{t('Reload details')}</Button>
      </CardContent></Card> : null}
      {detail.data ? <DeletionReview key={detail.data.id} request={detail.data} ready={detail.isSuccess && detail.isFetchedAfterMount && !detail.isFetching} /> : null}
    </>}
  </div>
}
