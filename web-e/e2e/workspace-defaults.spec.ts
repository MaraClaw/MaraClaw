import { expect, test } from '@playwright/test'

import { prepareWorkspace } from './session-fencing-fixture'

for (const selection of ['default', 'explicit'] as const) {
  test(`OKR ${selection} period matches the requested objectives`, async ({ page }) => {
    await prepareWorkspace(page)
    const previous = { start: '2026-07-01', end: '2026-09-30', label: 'Previous quarter', is_current: false }
    const current = { start: '2026-10-01', end: '2026-12-31', label: 'Current quarter', is_current: true }
    await page.route('**/api/okr/**', async (route) => {
      const url = new URL(route.request().url())
      switch (url.pathname) {
        case '/api/okr/periods':
          await route.fulfill({ json: [previous, current] })
          break
        case '/api/okr/settings':
          await route.fulfill({ json: { enabled: false, period_frequency: 'quarterly', daily_report_enabled: false,
            daily_report_time: '18:00', weekly_report_enabled: false, weekly_report_day: 5 } })
          break
        case '/api/okr/objectives/page': {
          const period = url.searchParams.get('period_start') === previous.start ? previous : current
          expect(url.searchParams.get('period_end')).toBe(period.end)
          await route.fulfill({ json: { items: [{ id: period.start, title: `${period.label} objective`, owner_type: 'company',
            period_start: period.start, period_end: period.end, created_at: '2026-10-01T00:00:00Z', status: 'active', key_results: [] }], next_cursor: null } })
          break
        }
        case '/api/okr/member-daily-reports/page':
          await route.fulfill({ json: { items: [], next_cursor: null } })
          break
        default:
          await route.fulfill({ json: [] })
      }
    })

    await page.goto('/app/okr')
    await expect(page.getByLabel('Period')).toHaveValue(current.start)
    if (selection === 'explicit') await page.getByLabel('Period').selectOption(previous.start)

    const expected = selection === 'explicit' ? previous : current
    await expect(page.getByLabel('Period')).toHaveValue(expected.start)
    await expect(page.getByText(`${expected.label} objective`, { exact: true })).toBeVisible()
  })
}
