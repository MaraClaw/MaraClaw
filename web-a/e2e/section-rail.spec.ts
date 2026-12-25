import type { Locator } from '@playwright/test'
import { test, expect } from './fixtures.ts'
import { company } from './synthetic-roster.ts'

/** Labels of the items the rail shows whole, in order. */
const shownItems = (rail: Locator) => rail.evaluate((nav) => {
  const bounds = nav.getBoundingClientRect()
  return [...nav.querySelectorAll('button')].filter((item) => {
    const box = item.getBoundingClientRect()
    return box.left >= bounds.left - 1 && box.right <= bounds.right + 1
      && box.top >= bounds.top - 1 && box.bottom <= bounds.bottom + 1
  }).map((item) => item.textContent)
})

test('Search engine shows both sections', async ({ page }) => {
  await page.goto('/search-engine')
  const rail = page.getByRole('tablist', { name: 'Search engine sections', exact: true })
  await expect(rail.getByRole('tab', { name: 'Keys', exact: true })).toHaveAttribute('aria-selected', 'true')
  await expect.poll(() => shownItems(rail)).toEqual(['Keys', 'Analytics'])
})

test('Analytics opened again right after it was left starts without the company', async ({ page }) => {
  // The scope comes from the address alone, so the figures can stay missing.
  await page.route(/\/api\/(admin\/search-analytics\/(dashboard|export-status)|admin\/companies\/options|tenants\/)/,
    (route) => route.fulfill({ status: 404, json: { detail: 'Not found' } }))
  await page.goto(`/search-engine?tab=analytics&company=${company.id}&range=30`)
  const scope = page.getByLabel('Analytics scope')
  await expect(scope).toHaveValue(company.id)
  // Both presses land before the page renders again, when only the address knows the company is gone.
  await page.evaluate(() => {
    for (const id of ['keys', 'analytics']) document.getElementById(`search-engine-tab-${id}`)?.click()
  })
  await expect(page).toHaveURL(/\/search-engine\?tab=analytics$/)
  await expect(scope).toHaveValue('')
})

test.describe('genesis platform admin', () => {
  test.use({ actor: 'genesis_platform_admin' })
  test('a direct link to the last Payments section opens with it in view', async ({ page, isMobile }) => {
    await page.goto('/payments?tab=settings')
    const rail = page.getByRole('tablist', { name: 'Payment sections', exact: true })
    await expect(rail.getByRole('tab', { name: 'Payment settings', exact: true })).toHaveAttribute('aria-selected', 'true')
    const sections = ['Organization transfers', 'Extra accounts and agents', 'Organization admissions', 'Organization renewals', 'Payment settings']
    await expect.poll(() => shownItems(rail)).toEqual(isMobile ? sections.slice(1) : sections)
  })
})