import { z } from 'zod'

import { authSession, type SessionOwner } from './auth-session.ts'
import {
  AgentApprovalPageResponseSchema,
  AgentApprovalResolvedResponseSchema,
  AgentApprovalResponseSchema,
  type ApprovalExecutionOutcome,
  type ApprovalStatus,
} from './engine-contracts.generated.ts'
import { apiRequest } from './http.ts'

export const APPROVAL_PAGE_SIZE = 25

// Keep only what Permissions shows: neither request details nor reviewer identity belong in the query cache.
const approvalSchema = AgentApprovalResponseSchema.pick({
  id: true,
  action_type: true,
  status: true,
  created_at: true,
  resolved_at: true,
  execution_outcome: true,
}).extend({ id: AgentApprovalResponseSchema.shape.id.min(1) }).strip().readonly()

const approvalPageSchema = AgentApprovalPageResponseSchema.extend({
  items: z.array(approvalSchema).max(100).readonly(),
}).strip().readonly()

const resolvedApprovalSchema = AgentApprovalResolvedResponseSchema.extend({
  id: AgentApprovalResolvedResponseSchema.shape.id.min(1),
}).strip().readonly()

export type ApprovalOutcome = ApprovalExecutionOutcome
export type ApprovalItem = z.infer<typeof approvalSchema>
export type ApprovalPage = z.infer<typeof approvalPageSchema>
export type ResolvedApproval = z.infer<typeof resolvedApprovalSchema>
export type ApprovalStatusFilter = ApprovalStatus

type ApprovalPageRequest = {
  readonly limit?: number
  readonly cursor?: string | null
  /** Omitted for every status. */
  readonly statusFilter?: ApprovalStatusFilter
  readonly owner?: SessionOwner
  readonly signal?: AbortSignal
}

export function listAgentApprovalPage(agentId: string, request: ApprovalPageRequest = {}) {
  const limit = z.number().int().min(1).max(100).parse(request.limit ?? APPROVAL_PAGE_SIZE)
  const params = new URLSearchParams({ limit: String(limit) })
  if (request.cursor != null) params.set('cursor', request.cursor)
  if (request.statusFilter !== undefined) params.set('status_filter', request.statusFilter)
  return apiRequest(`/api/agents/${encodeURIComponent(agentId)}/approvals/page?${params}`, {
    schema: approvalPageSchema,
    owner: request.owner ?? authSession.capture(),
    cache: 'no-store',
    ...(request.signal === undefined ? {} : { signal: request.signal }),
  })
}

export function resolveAgentApproval(agentId: string, approvalId: string, action: 'approve' | 'reject') {
  return apiRequest(`/api/agents/${encodeURIComponent(agentId)}/approvals/${encodeURIComponent(approvalId)}/resolve`, {
    schema: resolvedApprovalSchema, method: 'POST', body: { action },
  })
}
