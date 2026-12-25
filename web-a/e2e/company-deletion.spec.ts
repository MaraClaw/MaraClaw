import { test, expect } from './fixtures.ts'
import { runtimePage } from '../tests/company-operations-fixtures.ts'
import { company } from './synthetic-roster.ts'

test('a deleted company is not asked for again while its page closes', async ({ page, api }) => {
  api.runtime = runtimePage
  const asked: string[] = []
  let deleted = false
  // The browser shows an answer to any of these as "Company not found" beside "Company deleted".
  await page.route(`**/api/admin/companies/${company.id}/**`, async (route) => {
    const { pathname } = new URL(route.request().url())
    if (!deleted) { await (pathname.endsWith('/boards') ? route.fulfill({ json: { enabled: false } }) : route.fallback()); return }
    asked.push(pathname)
    await route.fulfill({ status: 404, json: { detail: 'Company not found' } })
  })
  await page.route(`**/api/tenants/${company.id}/deletion-preview`, (route) => route.fulfill({ json: { users_count: 7, agents_count: 3, schedules_count: 11 } }))
  await page.route(`**/api/tenants/${company.id}`, async (route) => {
    if (route.request().method() !== 'DELETE') { await route.fallback(); return }
    deleted = true
    await route.fulfill({ json: { status: 'deleted', fallback_tenant_id: null } })
  })
  await page.goto(`/companies/${company.id}`)
  await page.getByRole('button', { name: 'Preview deletion', exact: true }).click()
  await page.getByLabel(`Enter ${company.name} to confirm`).fill(company.name)
  const reloaded = page.waitForResponse((response) => deleted && new URL(response.url()).pathname === '/api/admin/companies/page')
  await page.getByRole('button', { name: 'Delete company permanently', exact: true }).click()

  await expect(page.getByText('Company deleted', { exact: true })).toBeVisible()
  await expect(page).toHaveURL(/\/companies$/)
  await reloaded
  expect(asked).toEqual([])
  await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0)
})
