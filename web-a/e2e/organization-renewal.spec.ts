import { join } from 'node:path'
import type { Page } from '@playwright/test'

import {
  deadline, firstAttemptId, foreignTenantId, invoiceId, renewalAttempt, renewalAttemptAt, renewalDetailPage, renewalInvoice,
  secondAttemptId, tenantId,
} from '../tests/organization-renewal-fixtures.ts'
import { expect, test } from './fixtures.ts'

const historyPath = '/organization-billing/invoices'
const detailPath = `${historyPath}/${invoiceId}`
const reviewPath = `/organization-billing/review/${tenantId}/${invoiceId}`
const apiReview = '/api/admin/organization-billing/invoices'
const reviewInvoice = `${apiReview}/${tenantId}/${invoiceId}`
const token = 'synthetic-selected-admin-token'
const payerEndpoint = `/api${detailPath}`
const receipt = Buffer.from('%PDF-1.7\nsynthetic receipt')

// StrictMode starts a development read twice; what matters is which windows were asked for, in order.
function distinct<T>(reads: readonly T[]) {
  return reads.filter((read, index) => index === 0 || read !== reads[index - 1])
}

function detailBody(invoice: unknown, attempts: readonly unknown[]) {
  return { invoice, attempts, latest_attempt: attempts.at(-1) ?? null, next_before_attempt_id: null }
}

async function snapshot(page: Page, project: string, name: string) {
  const directory = process.env.RENEWAL_QA_EVIDENCE
  if (!directory) return
  const layout = await page.locator('main').evaluate((main) => ({
    viewport: document.documentElement.clientWidth,
    document: document.documentElement.scrollWidth,
    main: main.clientWidth,
    content: main.scrollWidth,
    dark: document.documentElement.classList.contains('dark'),
  }))
  expect(layout.document).toBeLessThanOrEqual(layout.viewport)
  expect(layout.content).toBeLessThanOrEqual(layout.main)
  expect(layout.dark).toBe(project.endsWith('-dark'))
  console.log(name, project, JSON.stringify(layout))
  return page.screenshot({ path: join(directory, `${name}-${project}.png`), animations: 'disabled' })
}

test.describe('own organization renewal billing', () => {
  test.use({ actor: 'org_admin' })

  test('a deputy can enter from a notice and retry an overdue, blocked receipt with identical UUID and bytes', async ({ page, api }, info) => {
    expect(api.user.is_genesis).toBe(false)
    const uploads: { path: string; body: Buffer }[] = []
    let submitted: string | null = null
    let paid = false
    let failDetail = false
    await page.route('**/api/notifications/page?**', (route) => route.fulfill({ json: { next_cursor: null, items: [{
      id: invoiceId, title: 'Synthetic renewal due', body: 'Synthetic renewal notice', type: 'system',
      link: detailPath, archived_at: null, created_at: renewalInvoice.available_at, is_read: false, ref_id: null, sender_name: null,
    }] } }))
    await page.route('**/api/organization-billing/**', async (route) => {
      const request = route.request()
      const url = new URL(request.url())
      expect(request.headers().authorization).toBe(`Bearer ${token}`)
      const invoice = { ...renewalInvoice, latest_attempt_id: submitted, paid_at: paid ? deadline : null, blocked: !paid, overdue: !paid }
      if (url.pathname === `/api${historyPath}`) {
        expect([...url.searchParams]).toEqual([['limit', '50']])
        return route.fulfill({ json: { items: [invoice] } })
      }
      if (url.pathname === payerEndpoint) {
        expect([...url.searchParams]).toEqual([['limit', '10']])
        if (failDetail) return route.fulfill({ status: 503, json: { detail: { code: 'unavailable', message: 'private fixture detail' } } })
        return route.fulfill({ json: detailBody(invoice, submitted === null ? [] : [{ ...renewalAttempt, id: submitted, ...(paid ? { action: 'approve', reviewed_at: deadline } : {}) }]) })
      }
      expect(url.search).toBe('')
      expect(url.pathname).toMatch(new RegExp(`^${payerEndpoint}/attempts/[a-f0-9-]{36}/evidence$`))
      if (request.method() === 'GET') {
        expect(url.pathname).toBe(`${payerEndpoint}/attempts/${submitted}/evidence`)
        return route.fulfill({ contentType: 'application/pdf', body: receipt })
      }
      expect(request.method()).toBe('POST')
      const multipart = request.postDataBuffer()
      if (!multipart) throw new Error('Expected multipart upload bytes')
      const form = await new Response(new Uint8Array(multipart), { headers: { 'Content-Type': request.headers()['content-type'] ?? '' } }).formData()
      expect([...form.keys()]).toEqual(['file'])
      const file = form.get('file')
      if (!(file instanceof File)) throw new Error('Expected one uploaded file')
      uploads.push({ path: url.pathname, body: Buffer.from(await file.arrayBuffer()) })
      if (uploads.length === 1) return route.abort('connectionreset')
      submitted = url.pathname.split('/').at(-2) ?? null
      await route.fulfill({ json: detailBody({ ...invoice, latest_attempt_id: submitted }, [{ ...renewalAttempt, id: submitted }]) })
    })

    await page.goto('/notifications')
    await page.getByRole('link', { name: 'Open notification: Synthetic renewal due' }).click()
    await expect(page).toHaveURL(detailPath)
    await expect(page.getByText('Work blocked by billing', { exact: true })).toBeVisible()
    await expect(page.getByText('Payment overdue', { exact: true })).toBeVisible()
    await expect(page.getByText('975,000 VND', { exact: true })).toBeVisible()
    await expect(page.locator(`time[datetime="${deadline}"]`)).toHaveText(/02:13:45|2:13:45/)
    await expect(page.locator(`time[datetime="${deadline}"]`)).toHaveText(/GMT/)
    await snapshot(page, info.project.name, 'payer-overdue')
    const file = page.getByLabel('Transfer receipt', { exact: true })
    const send = page.getByRole('button', { name: 'Send receipt for review' })
    await file.setInputFiles({ name: 'large.pdf', mimeType: 'application/pdf', buffer: Buffer.alloc(10 * 1024 * 1024 + 1) })
    await send.press('Enter')
    await expect(file).toBeFocused()
    await expect(file).toHaveAttribute('aria-invalid', 'true')
    await expect(page.getByRole('alert')).toContainText('10 MiB')
    expect(uploads).toHaveLength(0)
    await snapshot(page, info.project.name, 'payer-validation-focus')
    await file.setInputFiles({ name: 'synthetic.pdf', mimeType: 'application/pdf', buffer: receipt })
    await send.click()
    await expect(page.getByRole('alert')).toContainText(/Check your connection/)
    failDetail = true
    await page.getByRole('button', { name: 'Refresh invoice', exact: true }).click()
    await expect(page.getByRole('alert')).toContainText('Billing is temporarily unavailable')
    await expect(send).toHaveCount(0)
    failDetail = false
    await page.getByRole('button', { name: 'Retry', exact: true }).click()
    await expect(page.getByText('synthetic.pdf', { exact: true })).toBeVisible()
    await send.click()
    await expect(page.getByText('Sent for review', { exact: true }).last()).toBeVisible()
    expect(uploads).toHaveLength(2)
    expect(uploads[0]?.path).toBe(uploads[1]?.path)
    expect(uploads.map(({ body }) => body)).toEqual([receipt, receipt])
    const download = page.waitForEvent('download')
    await page.getByRole('button', { name: 'Download receipt synthetic.pdf' }).click()
    const downloaded = await download
    expect(downloaded.suggestedFilename()).toBe('synthetic.pdf')
    expect(downloaded.url()).toMatch(/^blob:/)
    await snapshot(page, info.project.name, 'payer-submitted')

    paid = true
    await page.getByRole('button', { name: 'Refresh invoice', exact: true }).click()
    await expect(page.getByText('Invoice paid', { exact: true })).toBeVisible()
    await expect(send).toHaveCount(0)
    await snapshot(page, info.project.name, 'payer-paid')
    await page.getByRole('link', { name: 'Back to invoices' }).click()
    await expect(page.getByRole('link', { name: /Open invoice RENEWAL-SYNTHETIC/ })).toHaveAttribute('href', detailPath)
    await expect(page.getByText('Invoice paid', { exact: true })).toBeVisible()
    await snapshot(page, info.project.name, 'payer-history')
  })

  test('history follows the last invoice UUID, handles an empty terminal page and resets on refresh', async ({ page }) => {
    const rows = Array.from({ length: 50 }, (_, index) => ({
      ...renewalInvoice,
      id: `11111111-1111-4111-8111-${String(index + 1).padStart(12, '0')}`,
      reference: `SYNTHETIC-PAGE-${index + 1}`,
    }))
    const cursors: (string | null)[] = []
    await page.route(`**/api${historyPath}?**`, (route) => {
      const params = new URL(route.request().url()).searchParams
      const cursor = params.get('after')
      cursors.push(cursor)
      expect(params.get('limit')).toBe('50')
      if (cursor !== null) expect(cursor).toBe(rows.at(-1)?.id)
      return route.fulfill({ json: { items: cursor === null ? rows : [] } })
    })
    await page.goto(historyPath)
    await expect(page.getByRole('link', { name: 'Open invoice SYNTHETIC-PAGE-1', exact: true })).toBeVisible()
    expect(new Set(cursors)).toEqual(new Set([null]))
    cursors.length = 0
    await page.getByRole('button', { name: 'Next' }).click()
    await expect(page.getByText('No invoices on this page. Return to the previous page.')).toBeVisible()
    expect(cursors).toEqual([rows.at(-1)?.id])
    cursors.length = 0
    await expect(page.getByRole('button', { name: 'Previous' })).toBeEnabled()
    await page.getByRole('button', { name: 'Refresh invoices' }).click()
    await expect(page.getByText('Page 1', { exact: true })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Next' })).toBeEnabled()
    expect(cursors).toEqual([null])
  })

  test('Vietnamese detail presents the same stored cutoff and quote', async ({ page }, info) => {
    await page.addInitScript(() => localStorage.setItem('maraclaw-admin-language', 'vi'))
    await page.route(`**${payerEndpoint}?*`, (route) => route.fulfill({ json: detailBody(renewalInvoice, []) }))
    await page.goto(detailPath)
    await expect(page.getByRole('heading', { name: 'Hóa đơn gia hạn tổ chức' })).toBeVisible()
    await expect(page.getByText('975.000 VND', { exact: true })).toBeVisible()
    await expect(page.locator(`time[datetime="${deadline}"]`)).toHaveAttribute('title', deadline)
    await expect(page.getByText('Chọn biên lai', { exact: true })).toBeVisible()
    await expect(page.getByText('Chưa chọn biên lai', { exact: true })).toBeVisible()
    await snapshot(page, info.project.name, 'payer-vietnamese')
  })

  test('a delayed upload acknowledgement cannot redisplay a refused detail', async ({ page }) => {
    const started = Promise.withResolvers<void>()
    const release = Promise.withResolvers<void>()
    const confirmedRefusal = Promise.withResolvers<void>()
    let refused = false
    let reads = 0
    await page.route(`**${payerEndpoint}?*`, async (route) => {
      if (!refused) return route.fulfill({ json: detailBody(renewalInvoice, []) })
      await route.fulfill({ status: 404, json: { detail: { code: 'not_found', message: 'private refusal' } } })
      if (++reads === 2) confirmedRefusal.resolve()
    })
    await page.route(`**${payerEndpoint}/attempts/**`, async (route) => {
      started.resolve()
      await release.promise
      return route.fulfill({ json: detailBody(renewalInvoice, []) })
    })
    await page.goto(detailPath)
    await page.getByLabel('Transfer receipt', { exact: true }).setInputFiles({
      name: 'synthetic.pdf', mimeType: 'application/pdf', buffer: receipt,
    })
    await page.getByRole('button', { name: 'Send receipt for review' }).click()
    await started.promise
    try {
      refused = true
      await page.getByRole('button', { name: 'Refresh invoice', exact: true }).click()
      await expect(page.getByRole('alert')).toContainText('do not have access')
      await expect(page.getByText('Synthetic Bank')).toHaveCount(0)
    } finally {
      release.resolve()
    }
    await confirmedRefusal.promise
    await expect(page.getByRole('alert')).toContainText('do not have access')
    await expect(page.getByText('Synthetic Bank')).toHaveCount(0)
    await expect(page.getByLabel('Transfer receipt', { exact: true })).toHaveCount(0)
  })

  test('foreign details and a refused refetch expose no receipt controls or saved quote', async ({ page, api }, info) => {
    Object.assign(api.user, { tenant_id: foreignTenantId })
    let refused = false
    await page.route(`**${payerEndpoint}?*`, (route) => refused ? route.fulfill({
      status: 404, json: { detail: { code: 'not_found', message: 'private fixture detail' } },
    }) : route.fulfill({ json: detailBody({ ...renewalInvoice, tenant_id: foreignTenantId }, []) }))
    await page.goto(detailPath)
    await expect(page.getByText('975,000 VND', { exact: true })).toBeVisible()
    refused = true
    await page.getByRole('button', { name: 'Refresh invoice', exact: true }).click()
    await expect(page.getByRole('alert')).toContainText('do not have access')
    await expect(page.getByText('975,000 VND', { exact: true })).toHaveCount(0)
    await expect(page.getByLabel('Transfer receipt', { exact: true })).toHaveCount(0)
    await expect(page.getByText('private fixture detail')).toHaveCount(0)
    await page.reload()
    await expect(page.getByRole('alert')).toContainText('do not have access')
    await expect(page.getByText('Synthetic Bank')).toHaveCount(0)
    await snapshot(page, info.project.name, 'payer-foreign-refused')
  })

  test('history reads one older window at a time, retries a failed one and drops a window read for a replaced latest receipt', async ({ page }, info) => {
    const history = Array.from({ length: 25 }, (_, index) => renewalAttemptAt(index + 1))
    const reads: (string | null)[] = []
    const downloads: string[] = []
    const held = Promise.withResolvers<void>()
    const heldRead = Promise.withResolvers<void>()
    const delivered = Promise.withResolvers<void>()
    let failWindow = false
    let holdWindow = false
    await page.route(`**${payerEndpoint}?*`, async (route) => {
      const params = new URL(route.request().url()).searchParams
      const before = params.get('before_attempt_id')
      expect(params.get('limit')).toBe('10')
      reads.push(before)
      if (before !== null && failWindow) {
        return route.fulfill({ status: 503, json: { detail: { code: 'unavailable', message: 'private fixture detail' } } })
      }
      const body = renewalDetailPage(history, { before })
      if (before === null || !holdWindow) return route.fulfill({ json: body })
      heldRead.resolve()
      await held.promise
      try { await route.fulfill({ json: body }) } finally { delivered.resolve() }
    })
    await page.route(`**${payerEndpoint}/attempts/**`, (route) => {
      downloads.push(new URL(route.request().url()).pathname)
      return route.fulfill({ contentType: 'application/pdf', body: receipt })
    })

    const attempt = (number: number) => page.getByRole('heading', { name: `Receipt attempt ${number}`, exact: true })
    const older = page.getByRole('button', { name: 'Older receipts' })
    const newer = page.getByRole('button', { name: 'Newer receipts' })
    await page.goto(detailPath)
    await expect(attempt(25)).toBeVisible()
    await expect(page.getByText('Latest attempt', { exact: true })).toHaveCount(1)
    await expect(attempt(16)).toBeVisible()
    await expect(attempt(15)).toHaveCount(0)
    await expect(page.getByRole('button', { name: 'Send receipt for review' })).toBeVisible()
    await snapshot(page, info.project.name, 'payer-latest-window')

    await older.click()
    await expect(attempt(15)).toBeVisible()
    await expect(attempt(6)).toBeVisible()
    await expect(attempt(16)).toHaveCount(0)
    await expect(attempt(25)).toBeVisible()
    await expect(page.getByText('Page 2', { exact: true })).toBeFocused()
    await page.getByRole('navigation', { name: 'Receipt pages' }).scrollIntoViewIfNeeded()
    await snapshot(page, info.project.name, 'payer-older-window')

    failWindow = true
    await older.click()
    await expect(page.getByRole('alert')).toContainText('temporarily unavailable')
    await expect(page.getByText('private fixture detail')).toHaveCount(0)
    await expect(attempt(25)).toBeVisible()
    await snapshot(page, info.project.name, 'payer-older-window-failed')
    failWindow = false
    await page.getByRole('button', { name: 'Retry', exact: true }).click()
    await expect(attempt(5)).toBeVisible()
    await expect(attempt(1)).toBeVisible()
    await expect(older).toHaveCount(0)
    await expect(page.getByText('Page 3', { exact: true })).toBeFocused()

    const download = page.waitForEvent('download')
    await page.getByRole('button', { name: 'Download receipt receipt-3.pdf' }).click()
    expect((await download).suggestedFilename()).toBe('receipt-3.pdf')
    expect(downloads).toEqual([`${payerEndpoint}/attempts/${history[2]?.id}/evidence`])
    await expect(page.getByRole('button', { name: 'Send receipt for review' })).toBeVisible()

    await newer.click()
    await expect(attempt(15)).toBeVisible()
    await expect(page.getByText('Page 2', { exact: true })).toBeFocused()
    await newer.click()
    await expect(attempt(16)).toBeVisible()
    await expect(page.getByText('Page 1', { exact: true })).toBeFocused()
    await expect(newer).toHaveCount(0)

    holdWindow = true
    await older.click()
    await heldRead.promise
    history.push(renewalAttemptAt(26))
    await page.getByRole('button', { name: 'Refresh invoice', exact: true }).click()
    await expect(attempt(26)).toBeVisible()
    held.resolve()
    await delivered.promise
    await page.evaluate(() => new Promise<void>((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))))
    await expect(attempt(26)).toBeVisible()
    await expect(page.getByText('Latest attempt', { exact: true })).toHaveCount(1)
    await expect(attempt(15)).toHaveCount(0)
    await expect(newer).toHaveCount(0)
    const boundary = (number: number) => history[number - 1]?.id
    expect(distinct(reads)).toEqual([null, boundary(16), boundary(6), boundary(16), null])
    await snapshot(page, info.project.name, 'payer-late-window-dropped')
  })})

test.describe('genesis renewal reviewers', () => {
  test.use({ actor: 'genesis_platform_admin' })

  test('the renewal queue opens held cases and stale approval requires checking the new latest attempt', async ({ page }, info) => {
    let attemptId = firstAttemptId
    let action: 'approve' | 'reject' | null = null
    const decisions: { path: string; body: unknown }[] = []
    const invoice = () => ({ ...renewalInvoice, latest_attempt_id: attemptId, held: action === null, overdue: false, blocked: false, paid_at: action === 'approve' ? deadline : null })
    const details = () => detailBody(invoice(), attemptId === firstAttemptId ? [renewalAttempt] : [
      { ...renewalAttempt, action: 'reject' },
      { ...renewalAttempt, id: attemptId, number: 2, action, filename: 'latest.pdf', ...(action === null ? {} : { reviewed_at: deadline, note: 'Checked deposit' }) },
    ])
    await page.route('**/api/admin/organization-billing/**', async (route) => {
      const request = route.request()
      const url = new URL(request.url())
      expect(request.headers().authorization).toBe(`Bearer ${token}`)
      if (url.pathname === apiReview) {
        expect([...url.searchParams]).toEqual([['limit', '50']])
        return route.fulfill({ json: { items: action === null ? [invoice()] : [] } })
      }
      if (url.pathname === reviewInvoice) {
        expect([...url.searchParams]).toEqual([['limit', '10']])
        return route.fulfill({ json: details() })
      }
      expect(url.search).toBe('')
      if (request.method() === 'GET') {
        expect(url.pathname).toBe(`${reviewInvoice}/attempts/${firstAttemptId}/evidence`)
        return route.fulfill({ contentType: 'application/pdf', body: receipt })
      }
      expect(request.method()).toBe('POST')
      decisions.push({ path: url.pathname, body: request.postDataJSON() })
      if (attemptId === firstAttemptId) {
        attemptId = secondAttemptId
        return route.fulfill({ status: 409, json: { detail: { code: 'conflict', message: 'private fixture detail' } } })
      }
      action = request.postDataJSON().action === 'approve' ? 'approve' : 'reject'
      await route.fulfill({ json: details() })
    })

    await page.goto('/payments?tab=renewals')
    await expect(page.getByRole('tab', { name: 'Organization renewals', selected: true })).toBeVisible()
    await expect(page.getByText('Suspension on hold', { exact: true })).toBeVisible()
    await snapshot(page, info.project.name, 'review-queue')
    await page.getByRole('link', { name: 'Review invoice RENEWAL-SYNTHETIC' }).click()
    await expect(page).toHaveURL(reviewPath)
    await expect(page.getByRole('link', { name: 'Payments', exact: true })).toHaveAttribute('aria-current', 'page')
    const approve = page.getByRole('button', { name: 'Approve renewal payment' })
    const confirm = page.getByRole('checkbox', { name: /^I checked that/ })
    await expect(approve).toBeDisabled()
    const download = page.waitForEvent('download')
    await page.getByRole('button', { name: 'Download receipt synthetic.pdf' }).click()
    expect((await download).suggestedFilename()).toBe('synthetic.pdf')
    await snapshot(page, info.project.name, 'review-held')
    await confirm.press('Space')
    await expect(confirm).toBeFocused()
    await expect(confirm).toBeChecked()
    await snapshot(page, info.project.name, 'review-confirmation-focus')
    await approve.click()
    await expect(page.getByRole('alert')).toContainText('latest receipt changed')
    await expect(page.getByText('latest.pdf', { exact: false }).first()).toBeVisible()
    await expect(confirm).not.toBeChecked()
    await expect(approve).toBeDisabled()
    await expect(page.getByText('private fixture detail')).toHaveCount(0)
    await snapshot(page, info.project.name, 'review-conflict')
    await confirm.check()
    await page.getByLabel('Review note (optional)').fill('Checked deposit')
    await approve.click()
    await expect(page.getByText('Invoice paid', { exact: true })).toBeVisible()
    await expect(approve).toHaveCount(0)
    expect(decisions).toEqual([
      { path: `${reviewInvoice}/attempts/${firstAttemptId}/decision`, body: { action: 'approve' } },
      { path: `${reviewInvoice}/attempts/${secondAttemptId}/decision`, body: { action: 'approve', note: 'Checked deposit' } },
    ])
    await page.getByRole('link', { name: 'Back to renewal reviews' }).click()
    await expect(page.getByText(/No invoices are awaiting review/)).toBeVisible()
  })

  test('an evidence authorization refusal revalidates the open case and hides decision controls', async ({ page }) => {
    let refused = false
    await page.route(`**${reviewInvoice}**`, (route) => {
      if (new URL(route.request().url()).pathname.endsWith('/evidence')) {
        refused = true
        return route.fulfill({ status: 403, json: { detail: { code: 'forbidden', message: 'private refusal' } } })
      }
      return refused
        ? route.fulfill({ status: 403, json: { detail: { code: 'forbidden', message: 'private refusal' } } })
        : route.fulfill({ json: detailBody({ ...renewalInvoice, latest_attempt_id: firstAttemptId }, [renewalAttempt]) })
    })
    await page.goto(reviewPath)
    await page.getByRole('button', { name: 'Download receipt synthetic.pdf' }).click()
    await expect(page.getByRole('alert')).toContainText('do not have access')
    await expect(page.getByRole('button', { name: 'Reject receipt' })).toHaveCount(0)
    await expect(page.getByText('Synthetic Bank')).toHaveCount(0)
    await expect(page.getByText('private refusal')).toHaveCount(0)
  })

  test('reject saves the latest receipt decision without marking the invoice paid', async ({ page }, info) => {
    let rejected = false
    await page.route(`**${reviewInvoice}**`, async (route) => {
      if (route.request().method() === 'POST') {
        expect(new URL(route.request().url()).pathname).toBe(`${reviewInvoice}/attempts/${firstAttemptId}/decision`)
        expect(route.request().postDataJSON()).toEqual({ action: 'reject', note: 'Reference does not match' })
        rejected = true
      }
      await route.fulfill({ json: detailBody({ ...renewalInvoice, latest_attempt_id: firstAttemptId }, [
        { ...renewalAttempt, ...(rejected ? { action: 'reject', note: 'Reference does not match', reviewed_at: deadline } : {}) },
      ]) })
    })
    await page.goto(reviewPath)
    await page.getByLabel('Review note (optional)').fill('Reference does not match')
    await page.getByRole('button', { name: 'Reject receipt' }).click()
    await expect(page.getByText('Invoice unpaid', { exact: true })).toBeVisible()
    await expect(page.getByText('Reference does not match', { exact: false })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Reject receipt' })).toHaveCount(0)
    await snapshot(page, info.project.name, 'review-rejected')
  })

  test('reading an older receipt never retargets approval; a stale decision returns to the new latest receipt', async ({ page }, info) => {
    const history = Array.from({ length: 12 }, (_, index) => renewalAttemptAt(index + 1, index === 11 ? null : 'reject'))
    const reads: (string | null)[] = []
    const downloads: string[] = []
    const decisions: string[] = []
    let paid = false
    const detail = (before: string | null) => renewalDetailPage(history, {
      before, invoice: paid ? { ...renewalInvoice, latest_attempt_id: history.at(-1)?.id ?? null, paid_at: deadline } : undefined,
    })
    await page.route(`**${reviewInvoice}**`, async (route) => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.pathname === reviewInvoice) {
        reads.push(url.searchParams.get('before_attempt_id'))
        return route.fulfill({ json: detail(url.searchParams.get('before_attempt_id')) })
      }
      if (request.method() === 'GET') {
        downloads.push(url.pathname)
        return route.fulfill({ contentType: 'application/pdf', body: receipt })
      }
      decisions.push(url.pathname)
      const latest = history.at(-1)
      if (latest === undefined || url.pathname !== `${reviewInvoice}/attempts/${latest.id}/decision`) {
        return route.fulfill({ status: 409, json: { detail: { code: 'conflict', message: 'private fixture detail' } } })
      }
      history.splice(-1, 1, { ...latest, action: 'approve', reviewed_at: deadline })
      paid = true
      await route.fulfill({ json: detail(null) })
    })

    const attempt = (number: number) => page.getByRole('heading', { name: `Receipt attempt ${number}`, exact: true })
    const approve = page.getByRole('button', { name: 'Approve renewal payment' })
    const confirm = page.getByRole('checkbox', { name: /^I checked that/ })
    await page.goto(reviewPath)
    await expect(attempt(12)).toBeVisible()
    await expect(page.getByText('Applies to receipt attempt 12: receipt-12.pdf')).toBeVisible()
    await page.getByRole('button', { name: 'Older receipts' }).click()
    await expect(attempt(2)).toBeVisible()
    await expect(attempt(12)).toBeVisible()
    const download = page.waitForEvent('download')
    await page.getByRole('button', { name: 'Download receipt receipt-2.pdf' }).click()
    expect((await download).suggestedFilename()).toBe('receipt-2.pdf')
    await expect(page.getByText('Applies to receipt attempt 12: receipt-12.pdf')).toBeVisible()
    await confirm.check()
    await expect(approve).toBeEnabled()
    await snapshot(page, info.project.name, 'review-older-window')

    history.splice(-1, 1, renewalAttemptAt(12), renewalAttemptAt(13, null))
    await approve.click()
    await expect(page.getByRole('alert')).toContainText('latest receipt changed')
    await expect(attempt(13)).toBeVisible()
    await expect(attempt(2)).toHaveCount(0)
    await expect(page.getByText('Applies to receipt attempt 13: receipt-13.pdf')).toBeVisible()
    await expect(confirm).not.toBeChecked()
    await expect(approve).toBeDisabled()
    await snapshot(page, info.project.name, 'review-stale-decision')

    await confirm.check()
    await approve.click()
    await expect(page.getByText('Invoice paid', { exact: true })).toBeVisible()
    await expect(approve).toHaveCount(0)
    const attemptPath = (number: number) => `${reviewInvoice}/attempts/${renewalAttemptAt(number).id}`
    expect(decisions).toEqual([`${attemptPath(12)}/decision`, `${attemptPath(13)}/decision`])
    expect(downloads).toEqual([`${attemptPath(2)}/evidence`])
    expect(distinct(reads)).toEqual([null, renewalAttemptAt(3).id, null])
  })})

for (const actor of ['platform_admin', 'forced'] as const) test.describe(actor, () => {
  test.use({ actor })
  test('renewal detail guards run before any billing HTTP request', async ({ page, api }) => {
    if (actor === 'platform_admin') {
      await page.route('**/api/admin/search-analytics/summary?**', (route) => route.fulfill({ json: { scope: 'system' } }))
      await page.route('**/api/admin/search-analytics/orgs?**', (route) => route.fulfill({ json: [] }))
    }
    for (const path of [detailPath, reviewPath]) {
      await page.goto(path)
      await expect(page).toHaveURL(actor === 'forced' ? '/settings' : '/')
    }
    expect(api.requests.filter(({ path }) => path.includes('/organization-billing/'))).toEqual([])
  })
})
