import assert from 'node:assert/strict'
import test, { type TestContext } from 'node:test'
import { ZodError } from 'zod'

import { adminSession } from '../src/lib/admin-session.ts'
import { TOKEN_KEY } from '../src/lib/auth-storage.ts'
import { ApiError } from '../src/lib/http.ts'
import { safeNotificationLink } from '../src/lib/notification-links.ts'
import {
  canUploadRenewalReceipt, decideRenewalReceipt, downloadRenewalReceipt, fetchRenewalHistory, fetchRenewalInvoice, fetchRenewalInvoices,
  uploadRenewalReceipt,
} from '../src/lib/organization-renewal-api.ts'
import { renewalErrorKey } from '../src/lib/organization-renewal-errors.ts'
import { MemoryStorage } from './helpers.ts'
import {
  deadline, firstAttemptId, foreignTenantId, invoiceId, renewalAttemptAt, renewalDetailPage, renewalInvoice, tenantId,
} from './organization-renewal-fixtures.ts'

const payer = { kind: 'payer', invoiceId, tenantId } as const
const review = { kind: 'review', invoiceId, tenantId } as const
const payerPath = `/api/organization-billing/invoices/${invoiceId}`
const reviewPath = `/api/admin/organization-billing/invoices/${tenantId}/${invoiceId}`
const attempts = Array.from({ length: 25 }, (_, index) => renewalAttemptAt(index + 1, index === 24 ? null : 'reject'))
const boundary = renewalAttemptAt(16).id

function signedIn(t: TestContext) {
  const storage = new MemoryStorage()
  storage.setItem(TOKEN_KEY, 'synthetic-renewal-token')
  Object.defineProperty(globalThis, 'window', { value: { localStorage: storage }, configurable: true })
  adminSession.reconcile()
  t.after(() => { Reflect.deleteProperty(globalThis, 'window'); adminSession.reconcile() })
}

test('payer paging sends only the exclusive invoice boundary; foreign detail fails closed', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async (url: RequestInfo | URL) => {
    if (String(url).includes('/invoices?')) return Response.json({ items: [renewalInvoice] })
    return Response.json(renewalDetailPage([], { invoice: { ...renewalInvoice, tenant_id: foreignTenantId } }))
  })
  await fetchRenewalInvoices(payer, invoiceId)
  assert.equal(fetch.mock.calls[0]?.arguments[0], `/api/organization-billing/invoices?limit=50&after=${invoiceId}`)
  await assert.rejects(fetchRenewalInvoice(payer), { status: 404 })
  await assert.rejects(fetchRenewalInvoice({ ...payer, invoiceId: '../evidence' }), ZodError)
  assert.equal(fetch.mock.callCount(), 2)
})

test('receipt wire protocol has scoped URLs, Bearer auth and a single multipart file', async (t) => {
  signedIn(t)
  const fetch = t.mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, init?: RequestInit) =>
    init?.method === 'GET' ? new Response(new Uint8Array([4, 5])) : Response.json(renewalDetailPage([])))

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

const latestId = renewalAttemptAt(25, null).id
const olderWindow = { invoice: payer, latestAttemptId: latestId, before: boundary }

function answering(t: TestContext, body: () => unknown) {
  return t.mock.method(globalThis, 'fetch', async () => Response.json(body()))
}

test('detail reads ask for one bounded window and an older window adds only the exclusive boundary', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async (url: RequestInfo | URL) =>
    Response.json(renewalDetailPage(attempts, { before: new URL(String(url), 'http://localhost').searchParams.get('before_attempt_id') })))
  await fetchRenewalInvoice(payer)
  await fetchRenewalInvoice(review)
  await fetchRenewalHistory(olderWindow)
  await fetchRenewalHistory({ ...olderWindow, invoice: review })
  assert.deepEqual(fetch.mock.calls.map(({ arguments: [url] }) => url), [
    `${payerPath}?limit=10`, `${reviewPath}?limit=10`,
    `${payerPath}?limit=10&before_attempt_id=${boundary}`, `${reviewPath}?limit=10&before_attempt_id=${boundary}`,
  ])
  await assert.rejects(fetchRenewalHistory({ ...olderWindow, before: '../evidence' }), ZodError)
  assert.equal(fetch.mock.callCount(), 4)
})

test('the latest attempt is the invoice latest on every window, whatever the window shows', async (t) => {
  const answers = [renewalDetailPage(attempts), renewalDetailPage(attempts, { before: boundary })]
  answering(t, () => answers.shift())
  const head = await fetchRenewalInvoice(payer)
  const older = await fetchRenewalHistory(olderWindow)
  assert.deepEqual([head.latest_attempt?.id, older.latest_attempt?.id], [latestId, latestId])
})

test('a first window that disagrees with its invoice about the latest attempt fails closed', async (t) => {
  const head = renewalDetailPage(attempts)
  const cases = {
    'another attempt as the latest': { ...head, latest_attempt: renewalAttemptAt(24) },
    'no latest attempt for a latest id': { ...head, latest_attempt: null },
    'a latest attempt for an invoice without one': { ...head, invoice: { ...head.invoice, latest_attempt_id: null } },
    'a window that does not end with the latest attempt': { ...head, attempts: head.attempts.slice(0, -1) },
    'a window beyond the requested size': { ...head, attempts: attempts.slice(-11), next_before_attempt_id: renewalAttemptAt(15).id },
  }
  let body: unknown
  answering(t, () => body)
  for (const [name, bad] of Object.entries(cases)) {
    body = bad
    await assert.rejects(fetchRenewalInvoice(payer), { status: 404 }, name)
  }
})

test('an older window must belong to the invoice, keep its boundary out and continue from its own oldest attempt', async (t) => {
  const older = renewalDetailPage(attempts, { before: boundary })
  const cases = {
    'a foreign organization': { ...older, invoice: { ...older.invoice, tenant_id: foreignTenantId } },
    'a continuation outside the window': { ...older, next_before_attempt_id: renewalAttemptAt(20).id },
    'a continuation without a window': { ...older, attempts: [] },
    'the boundary inside the window': { ...older, attempts: [...older.attempts.slice(1), renewalAttemptAt(16)], next_before_attempt_id: older.attempts[1]?.id ?? null },
    'the latest attempt inside the window': { ...older, attempts: [...older.attempts.slice(1), renewalAttemptAt(25, null)], next_before_attempt_id: older.attempts[1]?.id ?? null },
    'attempts out of order': { ...older, attempts: older.attempts.slice().reverse(), next_before_attempt_id: older.attempts.at(-1)?.id ?? null },
  }
  let body: unknown
  answering(t, () => body)
  for (const [name, bad] of Object.entries(cases)) {
    body = bad
    await assert.rejects(fetchRenewalHistory(olderWindow), { status: 404 }, name)
  }
})

test('an older window read after a newer attempt arrived is a conflict, not a stale position', async (t) => {
  const newer = [...attempts, renewalAttemptAt(26, null)]
  answering(t, () => renewalDetailPage(newer, { before: boundary }))
  await assert.rejects(fetchRenewalHistory(olderWindow), { status: 409 })
})

test('a detail without its latest attempt or with a malformed continuation fails decoding', async (t) => {
  const head = renewalDetailPage(attempts)
  const without = (field: string) => Object.fromEntries(Object.entries(head).filter(([key]) => key !== field))
  const cases = {
    'no latest_attempt': without('latest_attempt'),
    'no next_before_attempt_id': without('next_before_attempt_id'),
    'a continuation that is not a UUID': { ...head, next_before_attempt_id: '../evidence' },
    'a malformed latest attempt': { ...head, latest_attempt: { ...head.latest_attempt, number: 'last' } },
  }
  let body: unknown
  answering(t, () => body)
  for (const [name, bad] of Object.entries(cases)) {
    body = bad
    await assert.rejects(fetchRenewalInvoice(payer), ZodError, name)
  }
})

test('upload eligibility follows the latest attempt, never the window on display', () => {
  const decided = attempts.map((_, index) => renewalAttemptAt(index + 1))
  const paid = { ...renewalInvoice, latest_attempt_id: decided[24]?.id ?? null, paid_at: deadline }
  assert.equal(canUploadRenewalReceipt(renewalDetailPage(attempts, { before: boundary })), false)
  assert.equal(canUploadRenewalReceipt(renewalDetailPage(decided, { before: boundary })), true)
  assert.equal(canUploadRenewalReceipt(renewalDetailPage(decided)), true)
  assert.equal(canUploadRenewalReceipt(renewalDetailPage([])), true)
  assert.equal(canUploadRenewalReceipt(renewalDetailPage(decided, { invoice: paid })), false)
})

test('upload and decision answers are first windows of the same invoice', async (t) => {
  signedIn(t)
  let body: unknown = renewalDetailPage(attempts)
  answering(t, () => body)
  const file = new File(['%PDF-synthetic'], 'synthetic.pdf', { type: 'application/pdf' })
  const uploaded = await uploadRenewalReceipt({ invoice: payer, attemptId: firstAttemptId }, file)
  assert.equal(uploaded.latest_attempt?.id, latestId)
  const decided = await decideRenewalReceipt({ invoice: review, attemptId: latestId }, { action: 'approve' })
  assert.equal(decided.latest_attempt?.id, latestId)
  body = renewalDetailPage(attempts, { before: boundary })
  await assert.rejects(decideRenewalReceipt({ invoice: review, attemptId: latestId }, { action: 'approve' }), { status: 404 })
  body = renewalDetailPage(attempts, { invoice: { ...renewalDetailPage(attempts).invoice, tenant_id: foreignTenantId } })
  await assert.rejects(uploadRenewalReceipt({ invoice: payer, attemptId: firstAttemptId }, file), { status: 404 })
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
