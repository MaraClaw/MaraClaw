import { z } from 'zod'

import { ApiError, apiRequest } from './http.ts'
import type { PlainMessageKey } from './translations.ts'

export const tenantEmailSchema = z.object({
  enabled: z.boolean(),
  from_address: z.string(),
  from_name: z.string(),
  smtp_host: z.string(),
  smtp_port: z.number().int().min(1).max(65535),
  smtp_username: z.string(),
  smtp_ssl: z.boolean(),
  smtp_timeout_seconds: z.number().int().min(1).max(30),
  has_password: z.boolean(),
  effective_source: z.enum(['tenant', 'none']),
}).readonly()

export type TenantEmail = z.infer<typeof tenantEmailSchema>
export type TenantEmailInput = Omit<TenantEmail, 'has_password' | 'effective_source'> & { readonly password?: string }

export async function fetchTenantEmail(tenantId: string, signal?: AbortSignal): Promise<TenantEmail> {
  return apiRequest(`/api/enterprise/tenant-email?tenant_id=${encodeURIComponent(tenantId)}`, { schema: tenantEmailSchema, signal })
}

export async function updateTenantEmail(tenantId: string, input: TenantEmailInput): Promise<TenantEmail> {
  const { password, ...fields } = input
  try {
    return await apiRequest(`/api/enterprise/tenant-email?tenant_id=${encodeURIComponent(tenantId)}`, {
      schema: tenantEmailSchema,
      method: 'PUT', body: password ? { ...fields, password } : fields,
    })
  } catch (error) {
    // SMTP validation/provider errors may echo submitted credentials. Never retain that detail.
    if (error instanceof ApiError) throw new ApiError(error.status, null, `SMTP settings could not be saved (${error.status}). Check the fields and try again.`)
    throw error
  }
}

const testCapacityRefusal = 'SMTP test capacity is full. Try again later.'
const testBusyKey = 'The SMTP test service is busy, so no test email was sent. Your settings and draft are unchanged. Wait a moment, then choose Send test email again.' satisfies PlainMessageKey

/** The engine refused the test before it started: nothing was sent and the saved settings were not used. Only the client's own copy is shown. */
export class TenantEmailTestBusyError extends ApiError {
  readonly key = testBusyKey

  constructor() { super(503, null, testBusyKey) }
}

const testUnconfirmedKey = 'Delivery couldn’t be confirmed. Check your inbox before sending another test.' satisfies PlainMessageKey

/** The engine began the handoff and got no verdict (a 502 with no Retry-After): the message may still arrive. Only the client's own copy is shown and nothing resends. */
export class TenantEmailTestUnconfirmedError extends ApiError {
  readonly key = testUnconfirmedKey

  constructor() { super(502, null, testUnconfirmedKey) }
}

export async function sendTenantEmailTest(tenantId: string): Promise<string> {
  try {
    const result = await apiRequest(`/api/enterprise/tenant-email/test?tenant_id=${encodeURIComponent(tenantId)}`, { schema: z.object({ message: z.string() }), method: 'POST' })
    return result.message
  } catch (error) {
    if (error instanceof ApiError && error.status === 503 && error.detail === testCapacityRefusal) throw new TenantEmailTestBusyError()
    if (error instanceof ApiError && error.status === 502) throw new TenantEmailTestUnconfirmedError()
    if (error instanceof ApiError) throw new ApiError(error.status, null, `Test email could not be sent (${error.status}). Check the saved SMTP settings and try again.`)
    throw error
  }
}

export async function resetTenantEmail(tenantId: string): Promise<void> {
  await apiRequest<void>(`/api/enterprise/tenant-email?tenant_id=${encodeURIComponent(tenantId)}`, { method: 'DELETE' })
}
