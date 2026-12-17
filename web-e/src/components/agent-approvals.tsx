import { useCallback, useEffect, useRef, useState } from 'react'
import { toast } from 'sonner'

import { AgentApprovalPage, type ApprovalHold } from '@/components/agent-approval-page'
import { Select } from '@/components/ui/select'
import { useMutation, useWorkspaceSession } from '@/hooks/session-workspace'
import { useTranslation } from '@/hooks/use-translation'
import { resolveAgentApproval, type ApprovalOutcome } from '@/lib/agent-approvals-api'
import { approvalOutcomeCopy } from '@/lib/approval-outcome'
import { ApiError, userFacingRequestError } from '@/lib/http'
import { showRequestError } from '@/lib/request-error-toast'

const FILTERS = ['pending', 'approved', 'rejected', 'all'] as const

/** The engine answered and said no, so nothing was stored. Any other failure may have followed a stored decision. */
function refusedByEngine(error: unknown) {
  return error instanceof ApiError && error.status >= 400 && error.status < 500 && error.status !== 408
}

/** An agent's approval history, one filtered page at a time; mount it once per agent. */
export function AgentApprovals({ agentId }: { readonly agentId: string }) {
  const { t: translate } = useTranslation()
  const scope = useWorkspaceSession()
  const [filter, setFilter] = useState<(typeof FILTERS)[number]>('pending')
  const [holds, setHolds] = useState<ReadonlyMap<string, ApprovalHold>>(() => new Map())
  const settled = useRef(0)
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const decide = useMutation({
    mutationFn: ({ id, action }: { readonly id: string; readonly action: 'approve' | 'reject' }) => resolveAgentApproval(agentId, id, action),
  })

  // A read the page confirmed no longer needs its decision remembered.
  const confirmed = useCallback((readAfter: number) => setHolds((held) => {
    const open = [...held].filter(([, hold]) => hold.settled === null || hold.settled > readAfter)
    return open.length === held.size ? held : new Map(open)
  }), [])

  function announce(outcome: ApprovalOutcome | null) {
    const copy = approvalOutcomeCopy(outcome)
    if (outcome === 'succeeded') toast.success(translate(copy.label))
    else toast.warning(`${translate(copy.label)}. ${translate(copy.detail)}`)
  }

  async function resolve(id: string, action: 'approve' | 'reject') {
    setHolds((held) => new Map(held).set(id, { settled: null }))
    try {
      const stored = await decide.mutateAsync({ id, action })
      if (mounted.current && action === 'approve') announce(stored.execution_outcome)
    } catch (error) {
      if (mounted.current && scope.isCurrent()) {
        if (refusedByEngine(error)) {
          showRequestError(userFacingRequestError(error, translate(action === 'approve' ? "Unable to approve this request." : "Unable to reject this request.")), error)
        } else toast.warning(translate("This decision could not be confirmed yet. Checking what was saved."))
      }
    }
    if (!scope.isCurrent()) return
    // An answer can be lost after the engine stored the decision, so the request stays locked until a read that began now shows it.
    if (mounted.current) {
      const decisions = ++settled.current
      setHolds((held) => new Map(held).set(id, { settled: decisions }))
    }
    // Settings or a new Permissions view may already be open. Cancel even a first read with no data:
    // otherwise a refetch could join a request that began before the decision settled.
    const pages = { queryKey: ['approvals', agentId], type: 'active' } as const
    const metrics = { queryKey: ['metrics', agentId], exact: true }
    await Promise.all([scope.client.cancelQueries(pages), scope.client.cancelQueries(metrics)])
    if (!scope.isCurrent()) return
    void scope.client.refetchQueries(pages)
    void scope.client.invalidateQueries(metrics)
  }

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">{translate("Approvals")}</h3>
        <Select fit aria-label={translate("Approval status")} value={filter}
          onChange={scope.effect((event) => setFilter(FILTERS.find((value) => value === event.target.value) ?? filter))}>
          <option value="pending">{translate("Pending")}</option>
          <option value="approved">{translate("Approved")}</option>
          <option value="rejected">{translate("Rejected")}</option>
          <option value="all">{translate("All statuses")}</option>
        </Select>
      </div>
      <AgentApprovalPage key={filter} agentId={agentId} filter={filter} holds={holds} readStamp={() => settled.current} onRead={confirmed}
        onDecide={(id, action) => { if (scope.isCurrent()) void resolve(id, action) }} />
    </div>
  )
}
