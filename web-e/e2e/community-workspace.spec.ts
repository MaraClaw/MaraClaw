import { expect, test, type Page } from '@playwright/test'

import { pending, prepareAccess, source, workspaceRequests } from './admission-access-fixture'
import { registerOkrOutreachTests } from './okr-outreach-cases'
import { originalCompany, originalToken, prepareWorkspace } from './session-fencing-fixture'

const community = { name: 'Renamed community', slug: 'renamed-community', is_default_end_user_org: true }
const company = { name: 'KABERS', slug: 'kabers', is_default_end_user_org: false }
const featureApi = /\/api\/(?:okr|org|departments)(?:\/|\?|$)/
const destinations = [
  { path: '/app/okr', heading: 'OKR', content: 'Company objective', endpoint: '/api/okr/objectives/page' },
  { path: '/app/directory', heading: 'Directory', content: 'No people in this company yet.', endpoint: '/api/org/users/page' },
  { path: '/app/directory?tab=departments', heading: 'Directory', content: 'No org departments yet.', endpoint: '/api/departments/options/page' },
  { path: '/app/OKR', heading: 'OKR', content: 'Company objective', endpoint: '/api/okr/objectives/page' },
  { path: '/app/Directory', heading: 'Directory', content: 'No people in this company yet.', endpoint: '/api/org/users/page' },
] as const

async function prepareOrganization(page: Page, tenant: {
  readonly name: string
  readonly slug: string
  readonly is_default_end_user_org: boolean
}) {
  await prepareWorkspace(page)
  await page.route('**/api/tenants/me', (route) => {
    expect(route.request().method()).toBe('GET')
    expect(route.request().headers().authorization).toBe(`Bearer ${originalToken}`)
    return route.fulfill({ json: { ...originalCompany, ...tenant } })
  })
  const calls: string[] = []
  await page.route(featureApi, (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    calls.push(path)
    expect(request.method()).toBe('GET')
    expect(request.headers().authorization).toBe(`Bearer ${originalToken}`)
    switch (path) {
      case '/api/okr/settings': return route.fulfill({ json: {
        enabled: false, period_frequency: 'quarterly', daily_report_enabled: false,
        daily_report_time: '18:00', weekly_report_day: 5, weekly_report_enabled: false,
      } })
      case '/api/okr/periods': return route.fulfill({ json: [
        { start: '2026-10-01', end: '2026-12-31', label: 'Current quarter', is_current: true },
      ] })
      case '/api/okr/objectives/page': return route.fulfill({ json: { items: [
        {
          id: 'company-objective', title: 'Company objective', owner_type: 'company', status: 'active', key_results: [],
          period_start: '2026-10-01', period_end: '2026-12-31', created_at: '2026-10-01T00:00:00Z',
        },
      ], next_cursor: null } })
      case '/api/okr/member-daily-reports/page': return route.fulfill({ json: { items: [], next_cursor: null } })
      case '/api/okr/company-reports': return route.fulfill({ json: [] })
      case '/api/departments/options/page': return route.fulfill({ json: { items: [], next_cursor: null } })
      case '/api/org/users/page': return route.fulfill({ json: { items: [], next_cursor: null } })
      default: throw new Error(`Unexpected community workspace API request: ${path}`)
    }
  })
  return calls
}

for (const width of [390, 1440]) {
  for (const tenant of [
    { ...community, name: 'KABERS', slug: 'kabers' },
    community,
    company,
  ]) {
    test(`navigation follows default=${tenant.is_default_end_user_org} for ${tenant.slug} at ${width}px`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 900 })
      await prepareOrganization(page, tenant)

      await page.goto('/app/agents')

      await expect(page.getByRole('heading', { name: 'Agents', exact: true })).toBeVisible()
      const links = page.getByRole('navigation', { name: 'Workspace', exact: true }).getByRole('link')
      await expect(links).toHaveText(tenant.is_default_end_user_org
        ? ['Agents', 'Clawbook', 'Inbox', 'Settings']
        : ['Agents', 'Clawbook', 'OKR', 'Directory', 'Inbox', 'Settings'])
      if (tenant.is_default_end_user_org) {
        await expect(page.locator('a[href="/app/okr"], a[href="/app/directory"]')).toHaveCount(0)
      }
      await page.screenshot({ path: testInfo.outputPath('workspace-navigation.png'), fullPage: true })
    })
  }
}

for (const destination of destinations) {
  for (const tenant of [community, company]) {
    test(`direct ${destination.path} follows default=${tenant.is_default_end_user_org}`, async ({ page }) => {
      const calls = await prepareOrganization(page, tenant)

      await page.goto(destination.path)

      if (tenant.is_default_end_user_org) {
        await expect(page).toHaveURL('/app/agents')
        await expect(page.getByRole('heading', { name: 'Agents', exact: true })).toBeVisible()
        await expect(page.getByRole('heading', { name: destination.heading, exact: true })).toHaveCount(0)
        expect(calls).toEqual([])
      } else {
        await expect(page).toHaveURL(destination.path)
        await expect(page.getByRole('heading', { name: destination.heading, exact: true })).toBeVisible()
        await expect(page.getByText(destination.content, { exact: false })).toBeVisible()
        expect(calls).toContain(destination.endpoint)
      }
    })
  }
}

for (const width of [390, 1440]) {
  for (const destination of destinations.slice(0, 2)) {
    for (const tenant of [community, company]) {
      test(`delayed default=${tenant.is_default_end_user_org} keeps ${destination.path} hidden at ${width}px`, async ({ page }) => {
        await page.setViewportSize({ width, height: 900 })
        const calls = await prepareOrganization(page, tenant)
        const requested = Promise.withResolvers<void>()
        const release = Promise.withResolvers<void>()
        await page.route('**/api/tenants/me', async (route) => {
          requested.resolve()
          await release.promise
          await route.fallback()
        })
        const admissionChecked = page.waitForResponse((response) => new URL(response.url()).pathname === '/api/company-admissions/mine/page')

        try {
          await page.goto(destination.path)
          await requested.promise
          await admissionChecked

          await expect(page.getByRole('status', { name: 'Loading workspace' })).toBeVisible()
          await expect(page.getByRole('navigation', { name: 'Workspace', exact: true }).getByRole('link', { name: 'Agents', exact: true })).toBeVisible()
          await expect(page.locator('a[href="/app/okr"], a[href="/app/directory"]')).toHaveCount(0)
          await expect(page.getByRole('heading', { name: destination.heading, exact: true })).toHaveCount(0)
          expect(calls).toEqual([])

          release.resolve()
          if (tenant.is_default_end_user_org) {
            await expect(page).toHaveURL('/app/agents')
            await expect(page.getByRole('heading', { name: 'Agents', exact: true })).toBeVisible()
            expect(calls).toEqual([])
          } else {
            await expect(page).toHaveURL(destination.path)
            await expect(page.getByText(destination.content, { exact: false })).toBeVisible()
            await expect(page.getByRole('navigation', { name: 'Workspace', exact: true }).getByRole('link', { name: destination.heading, exact: true })).toBeVisible()
            expect(calls).toContain(destination.endpoint)
          }
        } finally {
          release.resolve()
        }
      })
    }
  }
}

for (const destination of destinations.slice(0, 2)) {
  test(`pending admission keeps priority over the community redirect for ${destination.path}`, async ({ page }) => {
    const { calls } = await prepareAccess(page, pending)
    await page.route('**/api/tenants/me', (route) => route.fulfill({ json: { ...source, is_default_end_user_org: true } }))
    await page.route('**/api/notifications/page?**', (route) => {
      expect(route.request().method()).toBe('GET')
      return route.fulfill({ json: { items: [], next_cursor: null } })
    })
    const visited: string[] = []
    page.on('framenavigated', (frame) => {
      if (frame === page.mainFrame()) visited.push(new URL(frame.url()).pathname)
    })

    await page.goto(destination.path)

    await expect(page).toHaveURL('/app/notifications')
    await expect(page.getByRole('heading', { name: 'Inbox', exact: true })).toBeVisible()
    expect(visited).not.toContain('/app/agents')
    expect(workspaceRequests(calls)).toEqual([])
  })
}

const today = new Date().toISOString().slice(0, 10)
const dailyCursor = 'daily/+?='

function dailyRow(name: string, status = 'missing', content = '', kind: 'user' | 'agent' = 'user') {
  const filed = status !== 'missing'
  return {
    id: `${kind}:${name}:${today}`, member_type: kind, member_id: name, display_name: name, avatar_url: null,
    group_label: kind === 'agent' ? 'Digital Employees' : 'Members', report_date: today, content, status,
    submitted_at: filed ? `${today}T08:00:00+00:00` : null, updated_at: filed ? `${today}T08:00:00+00:00` : null,
  }
}

/** `hold` parks the first second-page read, answered with what the day held when it arrived, until `release` settles. */
async function routeDailyReports(page: Page, failuresOnSecondPage = 0, hold?: { readonly requested: () => void; readonly release: Promise<void> }) {
  const requests: (string | null)[] = []
  const dates = new Set<string | null>()
  let failures = failuresOnSecondPage
  let held = hold
  let posted = false
  await page.route('**/api/okr/member-daily-reports**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (request.method() === 'POST') {
      expect(url.pathname).toBe('/api/okr/member-daily-reports')
      expect(request.postDataJSON()).toEqual({ report_date: today, content: 'Shipped the report page' })
      posted = true
      return route.fulfill({ json: dailyRow('Cy Young', 'submitted', 'Shipped the report page') })
    }
    expect(request.method()).toBe('GET')
    expect(url.pathname).toBe('/api/okr/member-daily-reports/page')
    expect(url.searchParams.get('limit')).toBe('50')
    const cursor = url.searchParams.get('cursor')
    requests.push(cursor)
    dates.add(url.searchParams.get('report_date'))
    if (cursor === null) {
      return route.fulfill({ json: { items: [dailyRow('Ada Bot', 'missing', '', 'agent'), dailyRow('Bo Chen', 'submitted', 'Reviewed the plan')], next_cursor: dailyCursor } })
    }
    expect(cursor).toBe(dailyCursor)
    if (failures-- > 0) return route.fulfill({ status: 503, json: { detail: 'unavailable' } })
    const cy = posted ? dailyRow('Cy Young', 'submitted', 'Shipped the report page') : dailyRow('Cy Young')
    const answer = { json: { items: [cy, dailyRow('Dee Park')], next_cursor: null } }
    const gate = held
    held = undefined
    gate?.requested()
    await gate?.release
    return route.fulfill(answer)
  })
  return { requests, dates }
}

const firstDailyPage = [/^Ada Bot missing$/, /^Bo Chen submitted\s*Reviewed the plan$/]
const secondDailyPage = [/^Cy Young missing$/, /^Dee Park missing$/]

test('daily reports move past the first page and a submission refreshes only the page it was made from', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await prepareOrganization(page, company)
  const daily = await routeDailyReports(page)
  await page.goto('/app/okr')
  const rows = page.getByRole('list', { name: 'Today’s reports' }).getByRole('listitem')
  const pages = page.getByRole('navigation', { name: 'Report pages' })

  await expect(rows).toHaveText(firstDailyPage)
  await pages.getByRole('button', { name: 'Next' }).click()
  await expect(rows).toHaveText(secondDailyPage)
  await expect(pages.getByRole('status')).toHaveText('Page 2')
  await expect(pages.getByText('End of reports')).toBeVisible()
  await page.getByPlaceholder('What did you finish today?').fill('Shipped the report page')
  await page.getByRole('button', { name: 'Submit my report' }).click()

  await expect(rows).toHaveText([/^Cy Young submitted\s*Shipped the report page$/, /^Dee Park missing$/])
  await expect(page.getByPlaceholder('What did you finish today?')).toHaveValue('')
  expect(daily.requests).toEqual([null, dailyCursor, dailyCursor])
  await page.screenshot({ path: testInfo.outputPath('okr-daily-reports-page-2.png'), fullPage: true })
  await pages.getByRole('button', { name: 'Previous' }).click()
  await expect(rows).toHaveText(firstDailyPage)
  expect(daily.requests).toEqual([null, dailyCursor, dailyCursor, null])
  expect([...daily.dates]).toEqual([today])
})

test('a failed daily page read is retried without replaying the earlier page', async ({ page }) => {
  await prepareOrganization(page, company)
  const daily = await routeDailyReports(page, 1)
  await page.goto('/app/okr')
  const rows = page.getByRole('list', { name: 'Today’s reports' }).getByRole('listitem')

  await expect(rows).toHaveText(firstDailyPage)
  await page.getByRole('navigation', { name: 'Report pages' }).getByRole('button', { name: 'Next' }).click()
  await expect(page.getByRole('button', { name: 'Retry reports' })).toBeVisible()
  await expect(rows).toHaveCount(0)
  await page.getByRole('button', { name: 'Retry reports' }).click()

  await expect(rows).toHaveText(secondDailyPage)
  expect(daily.requests).toEqual([null, dailyCursor, dailyCursor])
})

test('a submission replaces a second page read still pending from before it', async ({ page }) => {
  await prepareOrganization(page, company)
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  const daily = await routeDailyReports(page, 0, { requested: requested.resolve, release: release.promise })
  await page.goto('/app/okr')
  const rows = page.getByRole('list', { name: 'Today’s reports' }).getByRole('listitem')
  const pages = page.getByRole('navigation', { name: 'Report pages' })
  const draft = page.getByPlaceholder('What did you finish today?')

  await expect(rows).toHaveText(firstDailyPage)
  await pages.getByRole('button', { name: 'Next' }).click()
  await requested.promise
  try {
    await draft.fill('Shipped the report page')
    await page.getByRole('button', { name: 'Submit my report' }).click()
    await expect(draft).toHaveValue('')
  } finally {
    release.resolve()
  }

  await expect(rows).toHaveText([/^Cy Young submitted\s*Shipped the report page$/, /^Dee Park missing$/])
  await expect(pages.getByRole('status')).toHaveText('Page 2')
  expect(daily.requests).toEqual([null, dailyCursor, dailyCursor])
})

test('a submission finished after leaving the page still refreshes the day', async ({ page }) => {
  await prepareOrganization(page, company)
  const daily = await routeDailyReports(page)
  const posting = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  await page.route('**/api/okr/member-daily-reports', async (route) => {
    posting.resolve()
    await release.promise
    await route.fallback()
  })
  await page.goto('/app/okr')
  const rows = page.getByRole('list', { name: 'Today’s reports' }).getByRole('listitem')
  const workspace = page.getByRole('navigation', { name: 'Workspace', exact: true })

  await expect(rows).toHaveText(firstDailyPage)
  await page.getByPlaceholder('What did you finish today?').fill('Shipped the report page')
  await page.getByRole('button', { name: 'Submit my report' }).click()
  await posting.promise
  try {
    await workspace.getByRole('link', { name: 'Agents', exact: true }).click()
    await expect(page.getByRole('heading', { name: 'Agents', exact: true })).toBeVisible()
  } finally {
    release.resolve()
  }

  await workspace.getByRole('link', { name: 'OKR', exact: true }).click()
  await expect(rows).toHaveText(firstDailyPage)
  await expect.poll(() => daily.requests).toEqual([null, null])
})

test('changing the objectives period keeps the reports day and an unsent draft', async ({ page }) => {
  await prepareOrganization(page, company)
  await page.route('**/api/okr/periods', (route) => route.fulfill({ json: [
    { start: '2026-07-01', end: '2026-09-30', label: 'Previous quarter', is_current: false },
    { start: '2026-10-01', end: '2026-12-31', label: 'Current quarter', is_current: true },
  ] }))
  const daily = await routeDailyReports(page)
  await page.goto('/app/okr')
  const rows = page.getByRole('list', { name: 'Today’s reports' }).getByRole('listitem')
  const draft = page.getByPlaceholder('What did you finish today?')

  await expect(rows).toHaveText(firstDailyPage)
  await draft.fill('Half-written report')
  await page.getByLabel('Period').selectOption('2026-07-01')

  await expect(page.getByLabel('Period')).toHaveValue('2026-07-01')
  await expect(draft).toHaveValue('Half-written report')
  await expect(rows).toHaveText(firstDailyPage)
  expect(daily.requests).toEqual([null])
})

registerOkrOutreachTests()
