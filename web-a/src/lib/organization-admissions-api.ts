import { z } from 'zod'

import { OrganizationAdmissionDecisionRequestSchema, OrganizationAdmissionItemSchema, OrganizationAdmissionPageSchema } from './engine-contracts.generated.ts'
import { apiBinaryRequest, apiRequest } from './http.ts'

export const ORGANIZATION_ADMISSIONS_PAGE_SIZE = 50
export const ORGANIZATION_ADMISSION_NOTE_LIMIT = 1000
export const organizationAdmissionIdSchema = z.uuid().brand<'OrganizationAdmissionId'>()
export const organizationAdmissionStatusSchema = z.enum(['pending', 'approved', 'rejected'])
export const organizationAdmissionSchema = OrganizationAdmissionItemSchema.strip().extend({
  id: organizationAdmissionIdSchema, plan: OrganizationAdmissionItemSchema.shape.plan.readonly(),
  recipient: OrganizationAdmissionItemSchema.shape.recipient.readonly(),
  evidence: OrganizationAdmissionItemSchema.shape.evidence.readonly(),
}).readonly()
const organizationAdmissionPageSchema = OrganizationAdmissionPageSchema.strip().extend({
  items: z.array(organizationAdmissionSchema).readonly(),
}).refine((page) => page.has_more === (page.next_cursor !== null), 'A page names its next position exactly when more requests follow').readonly()
const organizationAdmissionCursorSchema = z.string().min(1)
export const organizationAdmissionNoteSchema = z.string().max(ORGANIZATION_ADMISSION_NOTE_LIMIT, 'Use 1,000 characters or fewer.')
export const organizationAdmissionDecisionSchema = OrganizationAdmissionDecisionRequestSchema.extend({
  note: organizationAdmissionNoteSchema.optional(),
}).readonly()

export type OrganizationAdmissionId = z.infer<typeof organizationAdmissionIdSchema>
export type OrganizationAdmission = z.infer<typeof organizationAdmissionSchema>
export type OrganizationAdmissionStatus = z.infer<typeof organizationAdmissionStatusSchema>
export type OrganizationAdmissionPage = z.infer<typeof organizationAdmissionPageSchema>
export type OrganizationAdmissionDecision = z.infer<typeof organizationAdmissionDecisionSchema>

/** The newest requests of a status, or the page after `cursor`: the server's `next_cursor`, sent unchanged. */
export async function fetchOrganizationAdmissions(status: OrganizationAdmissionStatus, cursor: string | null = null, signal?: AbortSignal) {
  const query = new URLSearchParams({
    status: organizationAdmissionStatusSchema.parse(status), limit: String(ORGANIZATION_ADMISSIONS_PAGE_SIZE),
  })
  if (cursor !== null) query.set('cursor', organizationAdmissionCursorSchema.parse(cursor))
  return apiRequest(`/api/admin/organization-admissions?${query}`, { schema: organizationAdmissionPageSchema, signal })
}

/** Bearer-authenticated evidence bytes (genesis platform admin only); the engine sends them with the stored content type. */
export async function fetchOrganizationAdmissionEvidence(id: OrganizationAdmissionId, signal?: AbortSignal) {
  organizationAdmissionIdSchema.parse(id)
  return apiBinaryRequest(`/api/admin/organization-admissions/${id}/evidence`, { signal })
}

export async function decideOrganizationAdmission(id: OrganizationAdmissionId, decision: OrganizationAdmissionDecision) {
  organizationAdmissionIdSchema.parse(id)
  return apiRequest(`/api/admin/organization-admissions/${id}/decision`, {
    method: 'POST', body: organizationAdmissionDecisionSchema.parse(decision), schema: organizationAdmissionSchema,
  })
}

export async function retryOrganizationAdmissionEmail(id: OrganizationAdmissionId) {
  organizationAdmissionIdSchema.parse(id)
  return apiRequest(`/api/admin/organization-admissions/${id}/retry-email`, {
    method: 'POST', schema: organizationAdmissionSchema,
  })
}
