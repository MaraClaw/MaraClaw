// CSV ticket download scenarios, run by upgrade-signals.browser.mjs against its synthetic harness.
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { expect } from './upgrade-signals-harness.browser.mjs'
import { csvBody } from './resource-pressure-fixtures.ts'

const csvButton = (page) => page.getByRole('button', { name: 'Download CSV', exact: true })
const tickets = (state) => state.requests.filter((request) => request.path.endsWith('/export-ticket'))
const ticketOf = (download) => new URL(download.url()).searchParams.get('ticket')

/** Clicks the named button and reads the browser's native download of the CSV. */
export async function downloadCsv(page, name) {
  const ready = page.waitForEvent('download')
  await page.getByRole('button', { name, exact: true }).click()
  const download = await ready
  assert.equal(download.suggestedFilename(), 'resource-pressure-episodes.csv')
  assert.equal(await readFile(await download.path(), 'utf8'), csvBody)
  return download
}

/** One bodiless authenticated POST for the filters, then one unauthenticated native GET carrying only the ticket. */
export function assertTicketDownload(state, download, params, ticket = 'ticket-1') {
  assert.deepEqual(tickets(state).map((request) => [request.method, request.params, request.authorized]), [['POST', params, true]])
  assert.deepEqual(state.requests.filter((request) => request.path.endsWith('/download')).map((request) => [request.params, request.authorized]), [[{ ticket }, false]])
  assert.equal(ticketOf(download), ticket)
  assert.equal(state.requests.some((request) => request.path.endsWith('/export.csv')), false, 'the CSV never goes through the JSON client')
}

export async function runExportScenarios(harness) {
  const watchDownloads = (page) => {
    const seen = []
    page.on('download', (download) => seen.push(ticketOf(download)))
    return seen
  }

  await harness.scenario({ name: 'csv: a ticket held across a filter change never downloads for the new view' }, async (page, state) => {
    const downloads = watchDownloads(page)
    await expect(page.getByRole('link', { name: 'Open Acme Corp', exact: true })).toBeVisible()
    const release = state.hold('ticket')
    await csvButton(page).click()
    await expect(page.getByText('Preparing CSV…', { exact: true })).toBeVisible()
    await page.getByLabel('Tier when recorded').selectOption('max')
    await page.getByRole('button', { name: 'Apply filters', exact: true }).click()
    await expect(page).toHaveURL(`${harness.base}upgrade-signals?since=2026-11-01&until=2026-11-15&tier=max&resource=memory`)
    await expect(page.getByText('Preparing CSV…', { exact: true })).toHaveCount(0)
    assert.equal(ticketOf(await downloadCsv(page, 'Download CSV')), 'ticket-2')
    release()
    await expect.poll(() => state.answered.ticket).toBe(2)
    assert.equal(ticketOf(await downloadCsv(page, 'Download CSV')), 'ticket-3')
    assert.deepEqual(downloads, ['ticket-2', 'ticket-3'])
    assert.deepEqual(tickets(state).map((request) => request.params.tier), ['pro', 'max', 'max'])
  })

  await harness.scenario({ name: 'csv: a ticket held across a replaced session never downloads for the new session' }, async (page, state) => {
    const downloads = watchDownloads(page)
    await expect(page.getByRole('link', { name: 'Open Acme Corp', exact: true })).toBeVisible()
    const release = state.hold('ticket')
    await csvButton(page).click()
    await expect(page.getByText('Preparing CSV…', { exact: true })).toBeVisible()
    await page.evaluate(() => {
      localStorage.setItem('maraclaw-admin-token', 'replacement-synthetic-token')
      window.dispatchEvent(new StorageEvent('storage', { key: 'maraclaw-admin-token', newValue: 'replacement-synthetic-token', storageArea: localStorage }))
    })
    await expect(page.getByText('Preparing CSV…', { exact: true })).toHaveCount(0)
    await expect(csvButton(page)).toBeVisible()
    release()
    await expect.poll(() => state.answered.ticket).toBe(1)
    assert.equal(ticketOf(await downloadCsv(page, 'Download CSV')), 'ticket-2')
    assert.deepEqual(downloads, ['ticket-2'])
  })

  await harness.scenario({ name: 'csv: a second activation while the ticket is pending sends nothing' }, async (page, state) => {
    const downloads = watchDownloads(page)
    await expect(page.getByRole('link', { name: 'Open Acme Corp', exact: true })).toBeVisible()
    const release = state.hold('ticket')
    const ready = page.waitForEvent('download')
    await csvButton(page).focus()
    await page.keyboard.press('Enter')
    await expect(csvButton(page)).toHaveAttribute('aria-disabled', 'true')
    await expect(csvButton(page)).toBeFocused()
    await page.keyboard.press('Enter')
    await expect.poll(() => tickets(state).length).toBe(1)
    release()
    assert.equal(ticketOf(await ready), 'ticket-1')
    await expect(page.getByText('CSV download started. Check your browser downloads.', { exact: true })).toBeVisible()
    await expect(csvButton(page)).toHaveAttribute('aria-disabled', 'false')
    assert.equal(tickets(state).length, 1)
    assert.deepEqual(downloads, ['ticket-1'])
  })

  for (const [mobile, scheme] of [[false, 'light'], [true, 'dark']]) {
    const name = `${mobile ? 'mobile' : 'desktop'}-${scheme}`
    await harness.scenario({ name: `${name} csv: a failed ticket is reported, never replayed, and the next click starts over`, mobile, scheme }, async (page, state) => {
      const downloads = watchDownloads(page)
      await expect(page.getByRole('link', { name: 'Open Acme Corp', exact: true })).toBeVisible()
      state.ticketStatus = 503
      await csvButton(page).click()
      await expect(page.getByRole('alert').filter({ hasText: 'Synthetic export unavailable' })).toBeVisible()
      assert.equal(tickets(state).length, 1)
      assert.equal(state.requests.some((request) => request.path.endsWith('/download')), false)
      await csvButton(page).scrollIntoViewIfNeeded()
      await harness.capture(page, `${name}-csv-failed`)
      state.ticketStatus = 200
      assert.equal(ticketOf(await downloadCsv(page, 'Download CSV')), 'ticket-2')
      await expect(page.getByRole('alert').filter({ hasText: 'Synthetic export unavailable' })).toHaveCount(0)
      await expect(page.getByText('CSV download started. Check your browser downloads.', { exact: true })).toBeVisible()
      await harness.capture(page, `${name}-csv-started`)
      assert.deepEqual(downloads, ['ticket-2'])
    })
  }
}
