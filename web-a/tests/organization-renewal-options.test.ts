import assert from 'node:assert/strict'
import test from 'node:test'
import { QueryClient, QueryObserver } from '@tanstack/react-query'

import {
  invalidateRenewalCase, renewalDetailOptions, renewalHistoryOptions, renewalKeys, resetRenewalCase,
} from '../src/hooks/organization-renewal-options.ts'
import type { RenewalInvoice } from '../src/lib/organization-renewal-api.ts'
import { foreignTenantId, invoiceId, renewalAttemptAt, renewalDetailPage, tenantId } from './organization-renewal-fixtures.ts'

const payer: RenewalInvoice = { kind: 'payer', invoiceId, tenantId }
const review: RenewalInvoice = { kind: 'review', invoiceId, tenantId }
const otherInvoice: RenewalInvoice = { ...payer, invoiceId: '11111111-1111-4111-8111-999999999999' }
const attempts = Array.from({ length: 25 }, (_, index) => renewalAttemptAt(index + 1, index === 24 ? null : 'reject'))
const latestAttemptId = renewalAttemptAt(25, null).id
const pages = [renewalAttemptAt(16).id, renewalAttemptAt(6).id]

function history(invoice: RenewalInvoice, before: string, latest = latestAttemptId) {
  return renewalHistoryOptions({ invoice, latestAttemptId: latest, before })
}

function seed(client: QueryClient, invoice: RenewalInvoice) {
  client.setQueryData(renewalDetailOptions(invoice).queryKey, renewalDetailPage(attempts))
  for (const before of pages) client.setQueryData(history(invoice, before).queryKey, renewalDetailPage(attempts, { before }))
}

test('positions are isolated by view, organization, invoice, latest attempt and boundary', () => {
  const keys = [
    renewalKeys.detail(payer), renewalKeys.detail(review), renewalKeys.detail(otherInvoice),
    renewalKeys.detail({ ...payer, tenantId: foreignTenantId }),
    history(payer, pages[0] ?? '').queryKey, history(payer, pages[1] ?? '').queryKey, history(review, pages[0] ?? '').queryKey,
    history(otherInvoice, pages[0] ?? '').queryKey, history(payer, pages[0] ?? '', renewalAttemptAt(26, null).id).queryKey,
  ].map((key) => JSON.stringify(key))
  assert.equal(new Set(keys).size, keys.length)
  const prefix = JSON.stringify(renewalKeys.history(payer)).slice(0, -1)
  assert.deepEqual(keys.map((key) => key.startsWith(prefix)), [false, false, false, false, true, true, false, false, true])
})

test('a mutation invalidates the open case and its pages without reading any older page', async (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  const fetch = t.mock.method(globalThis, 'fetch', async () => { throw new Error('No read is expected') })
  seed(client, payer)
  seed(client, otherInvoice)
  const open = new QueryObserver(client, { ...history(payer, pages[0] ?? ''), staleTime: Infinity })
  t.after(open.subscribe(() => undefined))
  await invalidateRenewalCase(client, payer)
  const invalidated = (invoice: RenewalInvoice) => [renewalDetailOptions(invoice).queryKey, ...pages.map((before) => history(invoice, before).queryKey)]
    .map((key) => client.getQueryState(key)?.isInvalidated)
  assert.deepEqual(invalidated(payer), [true, true, true])
  assert.deepEqual(invalidated(otherInvoice), [false, false, false])
  assert.equal(fetch.mock.callCount(), 0)
})

test('an access refusal drops the open case and its pages but no other invoice', async (t) => {
  const client = new QueryClient()
  t.after(() => client.clear())
  t.mock.method(globalThis, 'fetch', async () => { throw new Error('Access refused') })
  seed(client, payer)
  seed(client, otherInvoice)
  await resetRenewalCase(client, payer)
  const cached = (invoice: RenewalInvoice) => [renewalDetailOptions(invoice).queryKey, ...pages.map((before) => history(invoice, before).queryKey)]
    .map((key) => client.getQueryData(key) !== undefined)
  assert.deepEqual(cached(payer), [false, false, false])
  assert.deepEqual(cached(otherInvoice), [true, true, true])
})