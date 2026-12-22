import { useTranslation } from '@/hooks/use-translation'
import { useQueryClient } from '@tanstack/react-query'
import { Play, Square } from 'lucide-react'
import { useMutation, useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { useState } from 'react'
import { useOutletContext } from 'react-router-dom'
import { toast } from 'sonner'

import { AgentOpenClawUpgrade } from '@/components/agent-openclaw-upgrade'
import { AgentDeletionRequest } from '@/components/agent-deletion-request'
import { AgentRuntimeLossNotice } from '@/components/agent-runtime-loss-notice'
import { AgentSetupStatus } from '@/components/agent-setup-status'
import { AgentLifecycleStatus } from '@/components/agent-lifecycle-status'
import { AvatarEditor } from '@/components/avatar-editor'
import { BuiltinAvatarPicker } from '@/components/builtin-avatar-picker'
import { Avatar } from '@/components/ui/avatar'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { IconTooltip } from '@/components/ui/tooltip'
import { useAuth } from '@/hooks/use-auth'
import { useAgentSetup } from '@/hooks/use-agent-setup'
import { useAgentLifecycle } from '@/hooks/use-agent-lifecycle'
import { useAgentExpiry } from '@/hooks/use-agent-expiry'
import { agentLifecycleKey } from '@/hooks/agent-lifecycle-options'
import { agentUpdateKey } from '@/hooks/openclaw-update-options'
import { useOpenClawUpdate } from '@/hooks/use-openclaw-update'
import { chooseAgentAvatar, removeAgentAvatar, uploadAgentAvatar } from '@/lib/avatars-api'
import { agentAvatarNames } from '@/lib/builtin-avatar-names'
import { AgentAvatarValues, type AgentAvatar } from '@/lib/engine-contracts.generated'
import { userFacingRequestError } from '@/lib/http'
import { getAgentMetrics, startAgent, stopAgent, updateAgent, type AgentOut } from '@/lib/workspace-api'
import type { AgentLifecycle } from '@/lib/agent-lifecycle-api'
import { canRequestAgentDeletion, lifecycleStartBlock } from '@/lib/agent-lifecycle-policy'
import { stopAnsweredBusy } from '@/lib/agent-runtime-loss'
import { AgentGogcli } from './agent-gogcli'

/** Every other list that draws an agent; the agent itself is under its own key. */
const avatarQueryKeys = [['agents'], ['sessions'], ['boards'], ['clawbook'], ['okr'], ['openclaw-update-detail']] as const

export function AgentSettingsPage() {
  const { t: translate, owned, formatNumber } = useTranslation()
  const scope = useWorkspaceSession()
  const { agent } = useOutletContext<{ agent: AgentOut }>()
  const { user } = useAuth()
  const queryClient = useQueryClient()
  const openclaw = useOpenClawUpdate(agent.id)
  const upgrading = openclaw.gate === 'upgrading'
  const isCreator = user?.id === agent.creator_id
  const isOrgAdmin = user?.role === 'org_admin'
  const canEdit = isCreator || isOrgAdmin
  const canManage = agent.access_level === 'manage' || isCreator
  const setup = useAgentSetup(agent.id, canManage)
  const lifecycle = useAgentLifecycle(agent.id, canManage)
  const expired = useAgentExpiry(agent)
  const startBlock = lifecycleStartBlock({ expired, upgrading, confirmed: lifecycle.confirmed, lifecycle: lifecycle.data })
  const startLabel = translate(startBlock === 'starting' ? "Starting..." : "Start")
  const startPending = lifecycle.data?.start?.state === 'pending'
  const [activeHours, setActiveHours] = useState(agent.heartbeat_active_hours ?? '09:00-18:00')

  const metrics = useQuery({
    queryKey: ['metrics', agent.id],
    queryFn: () => getAgentMetrics(agent.id),
  })
  const start = useMutation({
    mutationFn: () => startAgent(agent.id),
    onSuccess() {
      void queryClient.invalidateQueries({ queryKey: ['agent', agent.id] })
      void queryClient.invalidateQueries({ queryKey: agentUpdateKey(agent.id) })
      // Held until the lifecycle shows the accepted start, so Start never reopens between the answer and that read.
      return queryClient.invalidateQueries({ queryKey: agentLifecycleKey(agent.id), exact: true })
    },
    onError() {
      toast.error(translate("Unable to start this agent"))
    },
  })
  const stop = useMutation({
    mutationFn: () => stopAgent(agent.id),
    onSuccess() {
      void queryClient.invalidateQueries({ queryKey: ['agent', agent.id] })
      void queryClient.invalidateQueries({ queryKey: agentLifecycleKey(agent.id), exact: true })
    },
    async onError(error) {
      if (stopAnsweredBusy(error)) {
        await queryClient.invalidateQueries({ queryKey: agentLifecycleKey(agent.id), exact: true })
        const start = queryClient.getQueryData<AgentLifecycle>(agentLifecycleKey(agent.id))?.start
        if (start?.state === 'cancelled') {
          toast(translate("Stopping this agent..."))
          return
        }
      }
      toast.error(translate("Unable to stop this agent"))
    },
  })
  const save = useMutation({
    mutationFn: () =>
      updateAgent(agent.id, { heartbeat_active_hours: activeHours }),
    onSuccess() {
      toast.success(translate("Agent updated"))
      void queryClient.invalidateQueries({ queryKey: ['agent', agent.id] })
    },
    onError() {
      toast.error(translate("Only the creator or an admin can update this agent"))
    },
  })
  const avatar = useMutation({
    mutationFn: (image: Blob | AgentAvatar | null) => {
      if (image === null) return removeAgentAvatar(agent.id)
      return typeof image === 'string' ? chooseAgentAvatar(agent.id, image) : uploadAgentAvatar(agent.id, image)
    },
    onSuccess(_, image) {
      toast.success(translate(image === null ? "Image removed" : "Image saved"))
      for (const queryKey of avatarQueryKeys) void queryClient.invalidateQueries({ queryKey })
      // Held until this page shows the change, so the editor never offers to remove an image that is gone.
      return queryClient.invalidateQueries({ queryKey: ['agent', agent.id] })
    },
    onError(error, image) {
      toast.error(userFacingRequestError(error, translate(image === null ? "Unable to remove the image. Try again." : "Unable to save the image. Try again.")))
    },
  })
  const storeAvatar = (image: Blob | AgentAvatar | null) => avatar.mutateAsync(image).then(() => true, () => false)

  return (
    <div className="mx-auto max-w-xl space-y-4 p-6">
      <div>
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex min-w-0 items-center gap-3">
            <Avatar name={agent.name} src={agent.avatar_url} kind="agent" size="md" />
            <h1 className="min-w-0 font-display text-xl font-semibold wrap-anywhere">{agent.name}</h1>
          </div>
          <Badge variant="soft" aria-label={translate("Recorded runtime status")}>{owned(agent.status)}</Badge>
          {expired ? <Badge>{translate("Expired")}</Badge> : null}
          {agent.access_level ? <Badge variant="soft">{owned(agent.access_level)}</Badge> : null}
        </div>
        {metrics.data ? (
          <p className="mt-2 text-xs text-muted-foreground">
            {translate("Tokens today")}{' '}{formatNumber(metrics.data.tokens?.used_today ?? 0)}
            {metrics.data.tokens?.limit_day ? ` / ${formatNumber(metrics.data.tokens.limit_day)}` : ''}
            {' · '}
            {translate("Tasks")}{' '}{formatNumber(metrics.data.tasks?.done ?? 0)}/{formatNumber(metrics.data.tasks?.total ?? 0)}
            {metrics.data.approvals?.pending ? translate(' · {count} approvals', { count: formatNumber(metrics.data.approvals.pending) }) : ''}
          </p>
        ) : null}
        {agent.role_description ? (
          <p className="mt-1 max-w-2xl text-sm text-muted-foreground">{agent.role_description}</p>
        ) : null}
      </div>
      <AgentRuntimeLossNotice agent={agent} />
      <AgentOpenClawUpgrade agentId={agent.id} status={agent.status} query={openclaw} />
      {canManage ? <AgentLifecycleStatus query={lifecycle} expired={expired} upgrading={upgrading} /> : null}
      {canManage ? <AgentSetupStatus query={setup} retryAllowed={lifecycle.confirmed && Boolean(lifecycle.data?.availability.can_retry_setup) && !expired && !upgrading} /> : null}
      <div className="flex flex-wrap items-start gap-2">
        {canManage ? (
          <>
            {!agent.runtime_loss ? (
              <IconTooltip label={startLabel}>
                <Button size="icon" variant="outline" className="size-11" aria-label={startLabel}
                  disabled={agent.status === 'running' || start.isPending || !setup.ready || startBlock !== null}
                  onClick={() => start.mutate()}>
                  <Play aria-hidden="true" /></Button>
              </IconTooltip>
            ) : null}
            <IconTooltip label={translate("Stop")}>
              <Button size="icon" variant="outline" className="size-11" aria-label={translate("Stop")}
                disabled={(agent.status === 'stopped' && !startPending) || stop.isPending || upgrading} onClick={() => stop.mutate()}>
                <Square aria-hidden="true" /></Button>
            </IconTooltip>
          </>
        ) : null}
        {canRequestAgentDeletion(agent, user) ? (
          <AgentDeletionRequest key={agent.id} agentId={agent.id} agentName={agent.name} upgrading={upgrading} />
        ) : null}
      </div>

      {canEdit ? (
        <AvatarEditor name={agent.name} src={agent.avatar_url} kind="agent" onSave={storeAvatar} onRemove={() => storeAvatar(null)}>
          <BuiltinAvatarPicker kind="agent" avatars={AgentAvatarValues} nameOf={(name) => translate(agentAvatarNames[name])} src={agent.avatar_url} onChoose={storeAvatar} />
        </AvatarEditor>
      ) : null}
      <div className="space-y-2">
        <Label htmlFor="hb-hours">{translate("Active hours")}</Label>
        <Input
          id="hb-hours"
          value={activeHours}
            onChange={scope.effect((event) => setActiveHours(event.target.value))}
          disabled={!isCreator}
        />
      </div>
      {canEdit ? (
        <Button onClick={() => save.mutate()} disabled={save.isPending || upgrading}>
          {translate("Save")}</Button>
      ) : (
        <p className="text-sm text-muted-foreground">{translate("You can chat with this agent but not change its settings.")}</p>
      )}
      {agent.access_level === 'manage' && openclaw.gate === 'open' ? <AgentGogcli key={agent.id} agent={agent} /> : null}
    </div>
  )
}
