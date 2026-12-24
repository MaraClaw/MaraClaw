import { useTranslation } from '@/hooks/use-translation'
import { useQueryClient } from '@tanstack/react-query'
import { useMutation, useQuery, useWorkspaceSession } from '@/hooks/session-workspace'
import { useState } from 'react'
import { useOutletContext } from 'react-router-dom'
import { toast } from 'sonner'

import { RequestErrorToast } from '@/components/request-error-toast'
import { AgentApprovals } from '@/components/agent-approvals'
import { AgentDepartmentAccess } from '@/components/agent-department-access'
import { AgentHandover } from '@/components/agent-handover'
import { Avatar } from '@/components/ui/avatar'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { Select } from '@/components/ui/select'
import { useAuth } from '@/hooks/use-auth'
import { AgentSharingModeSchema, PermissionAccessLevelSchema } from '@/lib/engine-contracts.generated'
import type { AgentSharingMode } from '@/lib/engine-contracts.generated'
import {
  getAgentPermissions,
  updateAgentPermissions,
  type AgentOut,
} from '@/lib/workspace-api'

type AccessDraft = {
  readonly agentId: string
  readonly scopeType: AgentSharingMode
  readonly departmentIds: readonly string[]
}

export function AgentPermissionsPage() {
  const { t: translate } = useTranslation()
  const session = useWorkspaceSession()
  const { agent } = useOutletContext<{ agent: AgentOut }>()
  const { user } = useAuth()
  const queryClient = useQueryClient()
  const isCreator = user?.id === agent.creator_id
  const [draft, setDraft] = useState<AccessDraft | null>(null)

  const perms = useQuery({ queryKey: ['permissions', agent.id], queryFn: () => getAgentPermissions(agent.id) })
  const canManage = agent.access_level === 'manage' && perms.data?.can_manage !== false
  const fetchedScope = perms.data?.scope_type ?? agent.access_mode ?? 'company'
  const savedScope = AgentSharingModeSchema.parse(fetchedScope === 'user' ? 'private' : fetchedScope)
  const currentDraft = draft?.agentId === agent.id ? draft : null
  const scope = currentDraft?.scopeType ?? savedScope
  const savedDepartmentIds = perms.data?.department_ids ?? []
  const departmentIds = currentDraft?.departmentIds ?? savedDepartmentIds
  const isDirty = scope !== savedScope || (scope === 'custom' && (
    departmentIds.length !== savedDepartmentIds.length
    || departmentIds.some((id) => !savedDepartmentIds.includes(id))
  ))

  const save = useMutation({
    mutationFn: ({ agentId, body }: { readonly agentId: string; readonly body: Parameters<typeof updateAgentPermissions>[1] }) =>
      updateAgentPermissions(agentId, body),
    async onSuccess(_response, { agentId }) {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['permissions', agentId] }),
        queryClient.invalidateQueries({ queryKey: ['agent', agentId] }),
        queryClient.invalidateQueries({ queryKey: ['agents'] }),
      ])
      if (!session.isCurrent()) return
      setDraft((current) => current?.agentId === agentId ? null : current)
      toast.success(translate("Access updated"))
    },
    onError() {
      toast.error(translate("Unable to update access"))
    },
  })

  return (
    <div className="mx-auto max-w-xl space-y-6 p-6">
      <div>
        <h2 className="font-display text-lg font-semibold">{translate("Who can use this agent")}</h2>
        <p className="text-sm text-muted-foreground">
          {translate("Current access:")}{' '}{perms.data?.effective_access_level ?? agent.access_level}.
        </p>
      </div>

      {perms.isPending ? <p role="status" className="text-sm text-muted-foreground">{translate("Loading current access…")}</p> : null}
      {perms.isError ? (
        <div className="space-y-2">
          <RequestErrorToast error={perms.error} message="Unable to load current access. Reload it before saving changes." />
          <Button size="sm" variant="outline" disabled={perms.isFetching} onClick={session.effect(() => void perms.refetch())}>
            {translate("Retry access")}</Button>
        </div>
      ) : null}

      {canManage ? (
        <div className="space-y-3">
          <div className="space-y-2">
            <Label htmlFor="agent-access-scope">{translate("Who can use this agent")}</Label>
            <Select
              id="agent-access-scope"
              value={scope}
              disabled={save.isPending || !perms.isSuccess}
              onChange={session.effect((event) => setDraft({ agentId: agent.id, scopeType: AgentSharingModeSchema.parse(event.target.value), departmentIds }))}
            >
              <option value="private">{translate("Private (creator only)")}</option>
              <option value="company">{translate("Whole company")}</option>
              <option value="custom">{translate("Custom list")}</option>
            </Select>
          </div>
          <AgentDepartmentAccess
            key={agent.id}
            agentId={agent.id}
            departmentIds={departmentIds}
            departmentAccess={perms.data?.department_access ?? []}
            isCustom={scope === 'custom'}
            disabled={save.isPending || !perms.isSuccess}
            onChange={session.effect((ids) => setDraft({ agentId: agent.id, scopeType: scope, departmentIds: ids }))}
          />
          <Button
            disabled={save.isPending || !perms.isSuccess || perms.isFetching || !isDirty}
            aria-describedby="agent-access-save-status"
            onClick={() => {
              if (!session.isCurrent()) return
              if (!perms.data || !perms.isSuccess || perms.isFetching) return
              save.mutate({
                agentId: agent.id,
                body: {
                  scope_type: scope,
                  access_level: PermissionAccessLevelSchema.parse(perms.data.access_level ?? 'use'),
                  scope_ids: perms.data.scope_ids ?? [],
                  user_access: (perms.data.user_access ?? []).map((row) => ({ id: row.id, access_level: row.access_level })),
                  department_ids: scope === 'custom' ? [...departmentIds] : [],
                },
              })
            }}
          >
            {translate("Save access")}</Button>
          <p id="agent-access-save-status" role="status" className="text-sm text-muted-foreground">
            {save.isPending
              ? translate("Saving access…")
              : perms.isFetching
                ? translate("Refreshing current access…")
                : isDirty
                  ? translate("You have unsaved changes.")
                  : ''}
          </p>
        </div>
      ) : (
        <p className="text-sm text-muted-foreground">{translate("Only managers can change who has access.")}</p>
      )}

      <ul className="space-y-2">
        {(perms.data?.user_access ?? []).map((row) => (
          <li key={row.id} className="flex items-center justify-between gap-3 rounded-xl border border-border px-3 py-2 text-sm">
            <span className="flex min-w-0 items-center gap-2">
              {row.name || row.email ? <Avatar name={row.name || row.email || ''} src={row.avatar_url} kind="person" /> : null}
              <span className="min-w-0 wrap-anywhere">{row.name || row.email || row.id}</span>
            </span>
            <Badge variant="soft">{row.access_level}</Badge>
          </li>
        ))}
      </ul>

      {isCreator ? <AgentHandover key={`handover-${agent.id}`} agentId={agent.id} /> : null}

      {isCreator ? <AgentApprovals key={agent.id} agentId={agent.id} /> : null}
    </div>
  )
}
