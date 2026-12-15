import { apiRequest } from './http.ts'
import { z } from 'zod'
import { CompanyReportOutSchema, KeyResultOutSchema, MemberDailyReportOutSchema, MemberDailyReportPageOutSchema, ObjectiveOutSchema, ObjectivePageOutSchema, OKRSettingsOutSchema, PeriodOutSchema } from './engine-contracts.generated.ts'
import type { CompanyReportRegenerate, KeyResultCreate, MemberDailyReportOut, ObjectiveCreate, ObjectiveUpdate, OKRSettingsUpdate } from './engine-contracts.generated.ts'
export type { CompanyReportOut as CompanyReport, KeyResultOut as OkrKeyResult, MemberDailyReportOut as DailyReport, OKRSettingsOut as OkrSettings, PeriodOut as OkrPeriod } from './engine-contracts.generated.ts'
const objectiveSchema = ObjectiveOutSchema.extend({ key_results: z.array(KeyResultOutSchema).default([]) })
export type OkrObjective = z.infer<typeof objectiveSchema>

const memberWithoutOkrSchema = z.object({
  id: z.string(),
  type: z.string(),
  display_name: z.string(),
  source_label: z.string().nullish(),
})
export type MemberWithoutOkr = z.infer<typeof memberWithoutOkrSchema>

/** The latest recorded failure of a nudge, kept by the engine until the failure is resolved. */
const outreachFailureSchema = z.object({ message: z.string(), timestamp: z.string(), is_read: z.boolean() })
const membersWithoutOkrSchema = z.object({
  okr_agent_id: z.string().nullish(),
  company_okr_exists: z.boolean().optional(),
  members_without_okr: z.array(memberWithoutOkrSchema),
  total: z.number().int().nonnegative(),
  last_outreach_error: outreachFailureSchema.nullish(),
})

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

export async function membersWithoutOkr() {
  return apiRequest('/api/okr/members-without-okr', { schema: membersWithoutOkrSchema })
}

export async function triggerOkrOutreach() {
  return apiRequest('/api/okr/trigger-member-outreach', { schema: outreachSchema, method: 'POST' })
}
