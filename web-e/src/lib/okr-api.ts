import { apiRequest } from './http.ts'
import { z } from 'zod'
import { CompanyReportOutSchema, KeyResultOutSchema, MemberDailyReportOutSchema, MemberDailyReportPageOutSchema, ObjectiveOutSchema, ObjectivePageOutSchema, OKRSettingsOutSchema, OkrGapPreviewOutSchema, PeriodOutSchema } from './engine-contracts.generated.ts'
import type { CompanyReportRegenerate, KeyResultCreate, MemberDailyReportOut, ObjectiveCreate, ObjectiveUpdate, OKRSettingsUpdate } from './engine-contracts.generated.ts'
export type { CompanyReportOut as CompanyReport, KeyResultOut as OkrKeyResult, MemberDailyReportOut as DailyReport, OKRSettingsOut as OkrSettings, PeriodOut as OkrPeriod } from './engine-contracts.generated.ts'
const objectiveSchema = ObjectiveOutSchema.extend({ key_results: z.array(KeyResultOutSchema).default([]) })
export type OkrObjective = z.infer<typeof objectiveSchema>

/**
 * The generated answer already bounds the names at 20 and requires the recorded nudge failure or null. The audience is
 * `total`, never the length of this page, so a negative total, a total below the names listed or a repeated member is
 * off-contract and rejected whole; what is handed on keeps only the preview's own fields.
 */
const okrGapPreviewSchema = OkrGapPreviewOutSchema.extend({
  total: OkrGapPreviewOutSchema.shape.total.nonnegative(),
}).superRefine((preview, context) => {
  if (preview.members_without_okr.length > preview.total) {
    context.addIssue({ code: 'custom', message: 'Preview lists more members than its total', path: ['total'] })
  }
  const seen = new Set<string>()
  preview.members_without_okr.forEach((member, index) => {
    const identity = `${member.type}:${member.id}`
    if (seen.has(identity)) context.addIssue({ code: 'custom', message: 'Member appears twice in the preview', path: ['members_without_okr', index] })
    seen.add(identity)
  })
}).transform(({ total, members_without_okr, last_outreach_error }) => ({
  total,
  members_without_okr: members_without_okr.map(({ id, type, display_name, avatar_url }) => ({ id, type, display_name, avatar_url })),
  last_outreach_error: last_outreach_error && {
    message: last_outreach_error.message, timestamp: last_outreach_error.timestamp, is_read: last_outreach_error.is_read,
  },
}))
export type OkrGapPreview = z.infer<typeof okrGapPreviewSchema>

/** `accepted` carries the number the engine will contact; `no_action` means nobody was left to contact. */
const outreachFields = { message: z.string(), okr_agent_id: z.string() }
const outreachSchema = z.discriminatedUnion('status', [
  z.object({ status: z.literal('no_action'), ...outreachFields }),
  z.object({ status: z.literal('accepted'), ...outreachFields, members_count: z.number().int().nonnegative() }),
])
export type OutreachResponse = z.infer<typeof outreachSchema>

export async function getOkrSettings() {
  return apiRequest('/api/okr/settings', { schema: OKRSettingsOutSchema })
}

export async function updateOkrSettings(body: OKRSettingsUpdate) {
  return apiRequest('/api/okr/settings', { schema: OKRSettingsOutSchema, method: 'PUT', body })
}

export async function syncOkrRelationships(): Promise<{ status: string; okr_agent_id?: string }> {
  return apiRequest('/api/okr/sync-relationships', { method: 'POST' })
}

export async function listOkrPeriods() {
  return apiRequest('/api/okr/periods', { schema: z.array(PeriodOutSchema) })
}

export async function listObjectives(periodStart?: string, periodEnd?: string): Promise<OkrObjective[]> {
  const query = new URLSearchParams()
  if (periodStart) query.set('period_start', periodStart)
  if (periodEnd) query.set('period_end', periodEnd)
  const suffix = query.toString() ? `?${query}` : ''
  return apiRequest(`/api/okr/objectives${suffix}`, { schema: z.array(objectiveSchema) })
}

export async function listObjectivePage(options: {
  readonly periodStart: string
  readonly periodEnd: string
  readonly cursor: string | null
  readonly signal?: AbortSignal
}) {
  const query = new URLSearchParams({ period_start: options.periodStart, period_end: options.periodEnd, limit: '50' })
  if (options.cursor !== null) query.set('cursor', options.cursor)
  return apiRequest(`/api/okr/objectives/page?${query}`, {
    schema: ObjectivePageOutSchema, ...(options.signal === undefined ? {} : { signal: options.signal }),
  })
}

export async function createObjective(body: ObjectiveCreate): Promise<OkrObjective> {
  return apiRequest('/api/okr/objectives', { schema: objectiveSchema, method: 'POST', body })
}

export async function updateObjective(id: string, body: ObjectiveUpdate): Promise<OkrObjective> {
  return apiRequest(`/api/okr/objectives/${id}`, { schema: objectiveSchema, method: 'PATCH', body })
}

export async function createKeyResult(
  objectiveId: string,
  body: KeyResultCreate,
) {
  return apiRequest(`/api/okr/objectives/${objectiveId}/key-results`, { schema: KeyResultOutSchema, method: 'POST', body })
}

export async function updateKrProgress(krId: string, value: number, note?: string) {
  return apiRequest(`/api/okr/key-results/${krId}/progress`, { schema: KeyResultOutSchema, method: 'POST', body: { value, note } })
}

const dailyStatuses: ReadonlySet<string> = new Set(['missing', 'submitted', 'revised', 'late'])

function dailyRowProblem(item: MemberDailyReportOut, reportDate: string, seen: ReadonlySet<string>): string | null {
  if (item.report_date !== reportDate) return 'Report belongs to another day'
  if (item.member_type !== 'agent' && item.member_type !== 'user') return 'Unknown member type'
  if (!item.member_id.trim()) return 'Missing member identity'
  if (item.id !== `${item.member_type}:${item.member_id}:${reportDate}`) return 'Report identity does not match its member and day'
  if (seen.has(item.id)) return 'Member appears twice on one page'
  if (!dailyStatuses.has(item.status)) return 'Unknown report status'
  const filed = item.status !== 'missing'
  if (!filed && (item.content !== '' || (item.submitted_at ?? null) !== null || (item.updated_at ?? null) !== null)) {
    return 'A missing report carries content or times'
  }
  return null
}

/** A page is for one day: a row of another day, a repeated member or a malformed row rejects the whole page. */
function dailyPageSchema(reportDate: string) {
  return MemberDailyReportPageOutSchema.superRefine((page, context) => {
    if (page.next_cursor !== null && (!page.next_cursor.trim() || page.items.length === 0)) {
      context.addIssue({ code: 'custom', message: 'Invalid report continuation', path: ['next_cursor'] })
    }
    const seen = new Set<string>()
    page.items.forEach((item, index) => {
      const problem = dailyRowProblem(item, reportDate, seen)
      if (problem !== null) context.addIssue({ code: 'custom', message: problem, path: ['items', index] })
      seen.add(item.id)
    })
  })
}

export async function listDailyReportPage(options: {
  readonly reportDate: string
  readonly cursor: string | null
  readonly signal?: AbortSignal
}) {
  const query = new URLSearchParams({ report_date: options.reportDate, limit: '50' })
  if (options.cursor !== null) query.set('cursor', options.cursor)
  return apiRequest(`/api/okr/member-daily-reports/page?${query}`, {
    schema: dailyPageSchema(options.reportDate), ...(options.signal === undefined ? {} : { signal: options.signal }),
  })
}

export async function submitDailyReport(body: { report_date: string; content: string }) {
  return apiRequest('/api/okr/member-daily-reports', { schema: MemberDailyReportOutSchema, method: 'POST', body })
}

export async function listCompanyReports() {
  return apiRequest('/api/okr/company-reports', { schema: z.array(CompanyReportOutSchema) })
}

export async function regenerateCompanyReport(body: CompanyReportRegenerate) {
  return apiRequest('/api/okr/company-reports/regenerate', { schema: CompanyReportOutSchema, method: 'POST', body })
}

export async function okrGapPreview() {
  return apiRequest('/api/okr/members-without-okr/preview', { schema: okrGapPreviewSchema })
}

export async function triggerOkrOutreach() {
  return apiRequest('/api/okr/trigger-member-outreach', { schema: outreachSchema, method: 'POST' })
}
