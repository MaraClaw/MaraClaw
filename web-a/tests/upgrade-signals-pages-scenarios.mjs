// Company summary paging scenarios, run by upgrade-signals.browser.mjs against its synthetic harness.
import assert from 'node:assert/strict'
import { expect, originalSearch } from './upgrade-signals-harness.browser.mjs'
import { summaryRow } from './resource-pressure-fixtures.ts'

// 45 companies span three pages of 20; every fourth suggests an upgrade (12 in total).
const bulkRows = Array.from({ length: 45 }, (_, index) => ({
  ...summaryRow,
  tenant_id: `00000000-0000-4000-8000-${String(index).padStart(12, '0')}`,
  tenant_name: `Company ${String(index + 1).padStart(2, '0')}`,
  suggested_tier: index % 4 === 0 ? 'max' : null,
}))
const summaryReads = (state) => state.requests.filter((request) => request.path.endsWith('/summary/page'))
const pagerOf = (page) => page.getByRole('navigation', { name: 'Company pages' })
const button = (page, name) => pagerOf(page).getByRole('button', { name, exact: true })
const filtersUrl = (harness, query) => `${harness.base}upgrade-signals${query}`

export async function runPageScenarios(harness) {
  await harness.scenario({ name: 'company pages: keyboard paging, totals, detail and history return', rows: bulkRows }, async (page, state) => {
    await expect(page.getByText('Companies: 45. With a suggested upgrade: 12.', { exact: true })).toBeVisible()
    await expect(page.getByRole('link', { name: /^Open / })).toHaveCount(20)
    await expect(pagerOf(page).getByText('Page 1', { exact: true })).toBeVisible()
    await expect(button(page, 'Back')).toHaveAttribute('aria-disabled', 'true')
    await expect(button(page, 'Next')).toHaveAttribute('aria-disabled', 'false')
    await harness.capture(page, 'company-pages-first')
    await button(page, 'Next').focus()
    await page.keyboard.press('Enter')
    await expect(page).toHaveURL(filtersUrl(harness, `${originalSearch}&cursor=c20`))
    await expect(page.getByRole('link', { name: 'Open Company 21', exact: true })).toBeVisible()
    await expect(page.getByRole('link', { name: 'Open Company 01', exact: true })).toHaveCount(0)
    await expect(button(page, 'Next')).toBeFocused()
    await page.keyboard.press('Enter')
    await expect(page).toHaveURL(filtersUrl(harness, `${originalSearch}&cursor=c40`))
    await expect(page.getByRole('link', { name: /^Open / })).toHaveCount(5)
    await expect(pagerOf(page).getByText('Page 3', { exact: true })).toBeVisible()
    await expect(button(page, 'Next')).toHaveAttribute('aria-disabled', 'true')
    await expect(page.getByText('Companies: 45. With a suggested upgrade: 12.', { exact: true })).toBeVisible()
    await harness.capture(page, 'company-pages-last')
    await page.reload()
    await expect(pagerOf(page).getByText('Page 3', { exact: true })).toBeVisible()
    await expect(page.getByRole('link', { name: /^Open / })).toHaveCount(5)
    await expect(button(page, 'Back')).toHaveAttribute('aria-disabled', 'false')
    // The shell mounts twice while the session settles, so the first read may repeat: only the distinct cursors, in order, count.
    assert.deepEqual([...new Set(summaryReads(state).map((request) => request.params.cursor))], [undefined, 'c20', 'c40'])
    assert.equal(state.requests.some((request) => request.path.endsWith('/episodes')), false, 'the summary never preloads episodes')

    await page.getByRole('link', { name: 'Open Company 41', exact: true }).click()
    await expect(page).toHaveURL(`${harness.base}upgrade-signals/${bulkRows[40].tenant_id}${originalSearch}&cursor=c40`)
    await expect(page.getByRole('heading', { name: 'Upgrade signals for Company 41', exact: true })).toBeVisible()
    await page.getByRole('link', { name: 'Back to summary', exact: true }).click()
    await expect(page).toHaveURL(filtersUrl(harness, `${originalSearch}&cursor=c40`))
    await expect(page.getByRole('link', { name: /^Open / })).toHaveCount(5)
    await expect(pagerOf(page).getByText('Page 3', { exact: true })).toBeVisible()

    await button(page, 'Back').click()
    await expect(page).toHaveURL(filtersUrl(harness, `${originalSearch}&cursor=c20`))
    await expect(page.getByRole('link', { name: 'Open Company 21', exact: true })).toBeVisible()
    await expect(pagerOf(page).getByText('Page 2', { exact: true })).toBeVisible()
    await page.goBack()
    await expect(page).toHaveURL(filtersUrl(harness, `${originalSearch}&cursor=c40`))
    await expect(page.getByRole('link', { name: 'Open Company 41', exact: true })).toBeVisible()
    await expect(page.getByRole('link', { name: 'Open Company 21', exact: true })).toHaveCount(0)
  })

  await harness.scenario({ name: 'company pages: applying filters from a later page returns to page one', rows: bulkRows }, async (page) => {
    await button(page, 'Next').click()
    await expect(page.getByRole('link', { name: 'Open Company 21', exact: true })).toBeVisible()
    await expect(pagerOf(page).getByText('Page 2', { exact: true })).toBeVisible()
    await page.getByLabel('Tier when recorded').selectOption('max')
    await page.getByRole('button', { name: 'Apply filters', exact: true }).click()
    await expect(page).toHaveURL(filtersUrl(harness, '?since=2026-11-01&until=2026-11-15&tier=max&resource=memory'))
    await expect(page.getByRole('link', { name: 'Open Company 01', exact: true })).toBeVisible()
    await expect(pagerOf(page).getByText('Page 1', { exact: true })).toBeVisible()
    await expect(page.getByRole('link', { name: 'Open Company 21', exact: true })).toHaveCount(0)
  })

  await harness.scenario({ name: 'company pages: a late page never replaces the page the operator moved to', pageSize: 1 }, async (page, state) => {
    await expect(page.getByRole('link', { name: 'Open Acme Corp', exact: true })).toBeVisible()
    const release = state.hold('page')
    await button(page, 'Next').click()
    await expect(page.getByText('Loading upgrade signals…', { exact: true })).toBeVisible()
    await expect(page.getByRole('link', { name: /^Open / })).toHaveCount(0)
    await button(page, 'Back').click()
    await expect(page).toHaveURL(filtersUrl(harness, originalSearch))
    await expect(page.getByRole('link', { name: 'Open Acme Corp', exact: true })).toBeVisible()
    release()
    await expect.poll(() => state.answered.page.includes('c1')).toBe(true)
    await expect(page.getByRole('link', { name: 'Open Acme Corp', exact: true })).toBeVisible()
    await expect(page.getByRole('link', { name: 'Open Globex', exact: true })).toHaveCount(0)
    await expect(pagerOf(page).getByText('Page 1', { exact: true })).toBeVisible()
    await button(page, 'Next').click()
    await expect(page.getByRole('link', { name: 'Open Globex', exact: true })).toBeVisible()
    await expect(page.getByRole('link', { name: 'Open Acme Corp', exact: true })).toHaveCount(0)
  })

  await harness.scenario({ name: 'company pages: the URL stays one cursor long however many pages are walked', rows: bulkRows, pageSize: 1 }, async (page) => {
    const locations = []
    for (let pageNumber = 1; pageNumber <= 6; pageNumber++) {
      await expect(page.getByRole('link', { name: `Open Company ${String(pageNumber).padStart(2, '0')}`, exact: true })).toBeVisible()
      await expect(pagerOf(page).getByText(`Page ${pageNumber}`, { exact: true })).toBeVisible()
      locations.push(new URL(page.url()))
      if (pageNumber < 6) await button(page, 'Next').click()
    }
    for (const location of locations) assert.ok(location.searchParams.getAll('cursor').length <= 1)
    assert.deepEqual(locations.slice(1).map((location) => location.search.length), Array(5).fill(locations[1].search.length))
    assert.equal(locations[5].search, `${originalSearch}&cursor=c5`)
    for (let pageNumber = 5; pageNumber >= 1; pageNumber--) {
      await button(page, 'Back').click()
      await expect(pagerOf(page).getByText(`Page ${pageNumber}`, { exact: true })).toBeVisible()
      await expect(page).toHaveURL(`${harness.base}upgrade-signals${locations[pageNumber - 1].search}`)
    }
    await expect(page.getByText('Companies: 45. With a suggested upgrade: 12.', { exact: true })).toBeVisible()
  })

  await harness.scenario({ name: 'company pages: a direct cursor URL has no page number and Back goes to the first page', rows: bulkRows, path: `upgrade-signals${originalSearch}&cursor=c20` }, async (page) => {
    await expect(page.getByRole('link', { name: 'Open Company 21', exact: true })).toBeVisible()
    await expect(pagerOf(page).getByText(/^Page \d+$/)).toHaveCount(0)
    await expect(button(page, 'Back')).toHaveAttribute('aria-disabled', 'false')
    await button(page, 'Next').click()
    await expect(page).toHaveURL(filtersUrl(harness, `${originalSearch}&cursor=c40`))
    await expect(page.getByRole('link', { name: 'Open Company 41', exact: true })).toBeVisible()
    await expect(pagerOf(page).getByText(/^Page \d+$/)).toHaveCount(0)
    await button(page, 'Back').click()
    await expect(page).toHaveURL(filtersUrl(harness, `${originalSearch}&cursor=c20`))
    await expect(page.getByRole('link', { name: 'Open Company 21', exact: true })).toBeVisible()
    await button(page, 'Back').click()
    await expect(page).toHaveURL(filtersUrl(harness, originalSearch))
    await expect(page.getByRole('link', { name: 'Open Company 01', exact: true })).toBeVisible()
    await expect(pagerOf(page).getByText('Page 1', { exact: true })).toBeVisible()
  })

  for (const [mobile, scheme] of [[false, 'light'], [true, 'dark']]) {
    const name = `${mobile ? 'mobile' : 'desktop'}-${scheme}`
    await harness.scenario({ name: `${name} company pages: a failed later page recovers in place and keeps the way back`, mobile, scheme, pageSize: 1, summaryStatus: 503, path: `upgrade-signals${originalSearch}&cursor=c1` }, async (page, state) => {
      await expect(page.getByRole('alert').filter({ hasText: 'Synthetic summary unavailable' })).toBeVisible()
      await expect(pagerOf(page).getByText(/^Page \d+$/)).toHaveCount(0)
      await expect(button(page, 'Back')).toHaveAttribute('aria-disabled', 'false')
      await expect(button(page, 'Next')).toHaveAttribute('aria-disabled', 'true')
      await pagerOf(page).scrollIntoViewIfNeeded()
      await harness.capture(page, `${name}-company-pages-failed`)
      state.summaryStatus = 200
      await page.getByRole('button', { name: 'Try again', exact: true }).click()
      await expect(page.getByRole('link', { name: 'Open Globex', exact: true })).toBeVisible()
      await expect(pagerOf(page).getByText(/^Page \d+$/)).toHaveCount(0)
      await pagerOf(page).scrollIntoViewIfNeeded()
      await harness.capture(page, `${name}-company-pages-recovered`)
    })
  }
}
