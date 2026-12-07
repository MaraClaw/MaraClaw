import assert from 'node:assert/strict'
import test from 'node:test'
import { ZodError } from 'zod'

import { adminSession } from '../src/lib/admin-session.ts'
import { TOKEN_KEY } from '../src/lib/auth-storage.ts'
import { ApiError } from '../src/lib/http.ts'
import { safeNotificationLink } from '../src/lib/notification-links.ts'
import { decideRenewalReceipt, downloadRenewalReceipt, fetchRenewalInvoice, fetchRenewalInvoices, uploadRenewalReceipt } from '../src/lib/organization-renewal-api.ts'
import { renewalErrorKey } from '../src/lib/organization-renewal-errors.ts'
import { MemoryStorage } from './helpers.ts'
import { firstAttemptId, foreignTenantId, invoiceId, renewalInvoice, tenantId } from './organization-renewal-fixtures.ts'

const payer = { kind: 'payer', invoiceId, tenantId } as const
const review = { kind: 'review', invoiceId, tenantId } as const
const payerPath = `/api/organization-billing/invoices/${invoiceId}`
const reviewPath = `/api/admin/organization-billing/invoices/${tenantId}/${invoiceId}`

test('payer paging sends only the exclusive invoice boundary; foreign detail fails closed', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async (url: RequestInfo | URL) => {
    if (String(url).includes('?')) return Response.json({ items: [renewalInvoice] })
    return Response.json({ invoice: { ...renewalInvoice, tenant_id: foreignTenantId }, attempts: [] })
  })
  await fetchRenewalInvoices(payer, invoiceId)
  assert.equal(fetch.mock.calls[0]?.arguments[0], `/api/organization-billing/invoices?limit=50&after=${invoiceId}`)
  await assert.rejects(fetchRenewalInvoice(payer), { status: 404 })
  await assert.rejects(fetchRenewalInvoice({ ...payer, invoiceId: '../evidence' }), ZodError)
  assert.equal(fetch.mock.callCount(), 2)
})

test('receipt wire protocol has scoped URLs, Bearer auth and a single multipart file', async (t) => {
  const storage = new MemoryStorage()
  storage.setItem(TOKEN_KEY, 'synthetic-renewal-token')
  Object.defineProperty(globalThis, 'window', { value: { localStorage: storage }, configurable: true })
  adminSession.reconcile()
  t.after(() => { Reflect.deleteProperty(globalThis, 'window'); adminSession.reconcile() })
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, init?: RequestInit) =>
    init?.method === 'GET' ? new Response(new Uint8Array([4, 5])) : Response.json({ invoice: renewalInvoice, attempts: [] }))

  const file = new File(['%PDF-synthetic'], 'synthetic.pdf', { type: 'application/pdf' })
  await uploadRenewalReceipt({ invoice: payer, attemptId: firstAttemptId }, file)
  const [uploadUrl, upload] = fetch.mock.calls[0]?.arguments ?? []
  assert.equal(uploadUrl, `${payerPath}/attempts/${firstAttemptId}/evidence`)
  assert.equal(new Headers(upload?.headers).get('Authorization'), 'Bearer synthetic-renewal-token')
  assert.equal(new Headers(upload?.headers).get('Content-Type'), null)
  assert.ok(upload?.body instanceof FormData)
  assert.deepEqual([...upload.body.keys()], ['file'])
  const uploaded = upload.body.get('file')
  assert.ok(uploaded instanceof File)
  assert.deepEqual(await uploaded.bytes(), await file.bytes())

  const bytes = await downloadRenewalReceipt({ invoice: review, attemptId: firstAttemptId }, new AbortController().signal)
  assert.deepEqual([...bytes], [4, 5])
  const [downloadUrl, download] = fetch.mock.calls[1]?.arguments ?? []
  assert.equal(downloadUrl, `${reviewPath}/attempts/${firstAttemptId}/evidence`)
  assert.equal(new Headers(download?.headers).get('Authorization'), 'Bearer synthetic-renewal-token')
  assert.equal(download?.cache, 'no-store')
  assert.equal(download?.redirect, 'error')

  await decideRenewalReceipt({ invoice: review, attemptId: firstAttemptId }, { action: 'reject', note: 'Synthetic note' })
  const [decisionUrl, decision] = fetch.mock.calls[2]?.arguments ?? []
  assert.equal(decisionUrl, `${reviewPath}/attempts/${firstAttemptId}/decision`)
  assert.deepEqual(JSON.parse(String(decision?.body)), { action: 'reject', note: 'Synthetic note' })
})

test('renewal notices accept the two detail URLs but no surplus scope or parameters', () => {
  const payerLink = `/organization-billing/invoices/${invoiceId}`
  const reviewLink = `/organization-billing/review/${tenantId}/${invoiceId}`
  assert.deepEqual([
    payerLink, reviewLink, `${payerLink}?tenant_id=${foreignTenantId}`, `${reviewLink}/attempts`,
    `/organization-billing/review/${invoiceId}`, `//external.example${payerLink}`, `${payerLink}/%2e%2e`,
  ].map(safeNotificationLink), [payerLink, reviewLink, null, null, null, null, null])
})

test('decision errors select client-owned conflict and authorization copy, never server messages', () => {
  const privateEcho = 'private settlement detail'
  assert.equal(renewalErrorKey(new ApiError(409, { code: 'conflict', message: privateEcho })),
    'The invoice or latest receipt changed. Check the refreshed details before trying again.')
  assert.equal(renewalErrorKey(new ApiError(403, { code: 'forbidden', message: privateEcho })),
    'This billing item is unavailable or you do not have access.')
  assert.equal(renewalErrorKey(new ApiError(403, { must_change_password: true, message: privateEcho })),
    'Change your password to open the rest of the console')
})
