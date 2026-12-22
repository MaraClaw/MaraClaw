import { expect, test, type Page } from '@playwright/test'

import { avatarUrl, expectAvatarImage, expectAvatarInitials } from './avatar-fixture'
import { dana, peoplePageRoute, prepareDirectory } from './directory-fixture'
import { registerPeoplePaginationTests } from './directory-pagination-cases'
import { directoryPath, orgDepartment, rosterRequest } from './org-departments-fixture'

registerPeoplePaginationTests()

for (const entry of [
  { name: 'People', path: '/app/directory', tab: 'People', query: '' },
  { name: 'Departments', path: directoryPath, tab: 'Departments', query: '' },
  { name: 'a stale synced link', path: '/app/directory?tab=synced&q=engineer', tab: 'People', query: 'engineer' },
]) {
  test(`opens ${entry.name} without retired provider requests`, async ({ page }) => {
    const { retiredRequests, requests } = await prepareDirectory(page)

    await page.goto(entry.path)

    if (entry.tab === 'Departments') {
      await expect(page.getByRole('heading', { name: orgDepartment.name, exact: true })).toBeVisible()
    } else {
      await expect(page.getByText('Dana Woods', { exact: true })).toBeVisible()
      await expectAvatarImage(page.locator('[data-slot="card"]').filter({ hasText: 'Dana Woods' }), avatarUrl(1))
      if (!entry.query) await expectAvatarInitials(page.locator('[data-slot="card"]').filter({ hasText: 'Rowan Chen' }), 'RC')
      await expect(page.getByRole('searchbox', { name: 'Search directory' })).toHaveValue(entry.query)
      if (entry.query) await expect(page.getByText('Rowan Chen', { exact: true })).toHaveCount(0)
    }
    expect(retiredRequests).toEqual([])
    expect(requests.length).toBe(entry.tab === 'Departments' ? 0 : 1)
    const sections = page.getByRole('navigation', { name: 'Directory sections' })
    await expect(sections.getByRole('button')).toHaveCount(2)
    await expect(sections.getByRole('button', { name: entry.tab, exact: true })).toHaveAttribute('aria-current', 'true')
    await expect(page.getByRole('region', { name: 'Provider-synced departments' })).toHaveCount(0)
    expect(new URL(page.url()).searchParams.get('q') ?? '').toBe(entry.query)
  })
}

for (const query of ['  DANA  ', 'dana@example', 'Dana Woods', 'engineer', 'org_admin']) {
  test(`People search matches ${JSON.stringify(query)} without provider requests`, async ({ page }) => {
    const { retiredRequests, requests } = await prepareDirectory(page)
    await page.goto('/app/directory')
    await expect(page.getByText('Rowan Chen', { exact: true })).toBeVisible()

    await page.getByRole('searchbox', { name: 'Search directory' }).fill(query)

    await expect(page.getByText('Dana Woods', { exact: true })).toBeVisible()
    await expect(page.getByText('Rowan Chen', { exact: true })).toHaveCount(0)
    expect(new URL(page.url()).searchParams.get('q')).toBe(query)
    expect(retiredRequests).toEqual([])
    // The list empties as soon as the search starts, which can be before its request goes out.
    await expect.poll(() => requests.at(-1)?.searchParams.get('search')).toBe(query.trim().toLowerCase())
  })
}

test('People search can recover from no matches', async ({ page }) => {
  const { retiredRequests } = await prepareDirectory(page)
  await page.goto('/app/directory?q=unmatched-person')
  await expect(page.getByText('No people match', { exact: false })).toBeVisible()

  await page.getByRole('searchbox', { name: 'Search directory' }).clear()

  await expect(page.getByText('Dana Woods', { exact: true })).toBeVisible()
  await expect(page.getByText('Rowan Chen', { exact: true })).toBeVisible()
  expect(new URL(page.url()).searchParams.has('q')).toBe(false)
  expect(retiredRequests).toEqual([])
})

test('People uses email when a display name is absent', async ({ page }) => {
  // Given
  await prepareDirectory(page)
  await page.route(peoplePageRoute, (route) => route.fulfill({ json: {
    items: [{ ...dana, display_name: '', email: 'email-only@example.test' }], next_cursor: null,
  } }))
  // When
  await page.goto('/app/directory')
  // Then
  await expect(page.locator('[data-slot="card-title"]', { hasText: 'email-only@example.test' })).toBeVisible()
})

test('People does not render or search retired account usernames', async ({ page }) => {
  // Given
  await prepareDirectory(page)
  await page.route(peoplePageRoute, (route) => route.fulfill({ json: {
    items: new URL(route.request().url()).searchParams.get('search') ? [] : [{ ...dana, username: 'retired-account-handle' }],
    next_cursor: null,
  } }))
  await page.goto('/app/directory')
  await expect(page.getByText('Dana Woods', { exact: true })).toBeVisible()
  await expect(page.getByText('retired-account-handle', { exact: false })).toHaveCount(0)
  // When
  await page.getByRole('searchbox', { name: 'Search directory' }).fill('retired-account-handle')
  // Then
  await expect(page.getByText('Dana Woods', { exact: true })).toHaveCount(0)
  await expect(page.getByText('No people match', { exact: false })).toBeVisible()
})

const searchBox = (page: Page) => page.getByRole('searchbox', { name: 'Search directory' })
const urlSearch = (page: Page) => page.evaluate(() => location.search)

// Starts at a fixed fake time, lets the first page load on its own, then freezes time so only `runFor` fires timers.
async function openFrozenDirectory(page: Page, path: string) {
  await page.clock.install({ time: new Date('2030-01-01T05:00:00Z') })
  await page.goto(path)
  await expect(page.getByText('Dana Woods', { exact: true })).toBeVisible()
  await page.clock.pauseAt(new Date('2030-01-01T05:00:30Z'))
}

test('typing a word waits for a pause, then asks for one People page and writes the URL once', async ({ page }) => {
  // Given
  const { requests, retiredRequests } = await prepareDirectory(page)
  await openFrozenDirectory(page, '/app/directory')
  // When the word is typed with a pause shorter than the delay in the middle
  await searchBox(page).pressSequentially('da')
  await page.clock.runFor(200)
  await searchBox(page).pressSequentially('na')
  // Then the box answers every key while the URL and the query wait
  await expect(searchBox(page)).toHaveValue('dana')
  await page.clock.runFor(299)
  expect(await urlSearch(page)).toBe('')
  expect(requests).toHaveLength(1)
  // When the delay since the last key elapses
  await page.clock.runFor(1)
  await page.clock.resume()
  // Then one page is asked for
  await expect.poll(() => urlSearch(page)).toBe('?q=dana')
  await expect(page.getByText('Rowan Chen', { exact: true })).toHaveCount(0)
  await expect(page.getByText('Dana Woods', { exact: true })).toBeVisible()
  expect(requests.map((url) => url.searchParams.get('search'))).toEqual(['', 'dana'])
  expect(retiredRequests).toEqual([])
})

test('clearing the box applies at once', async ({ page }) => {
  // Given
  const { requests } = await prepareDirectory(page)
  await openFrozenDirectory(page, '/app/directory?q=dana')
  await expect(page.getByText('Rowan Chen', { exact: true })).toHaveCount(0)
  // When no timer is allowed to fire
  await searchBox(page).clear()
  // Then the URL already dropped the search
  await expect.poll(() => urlSearch(page)).toBe('')
  await page.clock.resume()
  await expect(page.getByText('Rowan Chen', { exact: true })).toBeVisible()
  expect(requests.map((url) => url.searchParams.get('search'))).toEqual(['dana', ''])
})

test('the box follows a URL change it did not make', async ({ page }) => {
  // Given a search typed in the box and settled into the URL
  const { requests } = await prepareDirectory(page)
  await openFrozenDirectory(page, '/app/directory')
  await searchBox(page).pressSequentially('dana')
  await page.clock.runFor(300)
  await page.clock.resume()
  await expect.poll(() => urlSearch(page)).toBe('?q=dana')
  await expect(page.getByText('Rowan Chen', { exact: true })).toHaveCount(0)
  // When the member opens Directory again from the rail
  await page.getByRole('link', { name: 'Directory', exact: true }).click()
  // Then the box and the People list drop the search
  await expect(searchBox(page)).toHaveValue('')
  await expect(page.getByText('Rowan Chen', { exact: true })).toBeVisible()
  // When the member goes back
  await page.goBack()
  // Then the earlier search returns to the box and the list
  await expect(searchBox(page)).toHaveValue('dana')
  await expect(page.getByText('Rowan Chen', { exact: true })).toHaveCount(0)
  expect(new Set(requests.map((url) => url.searchParams.get('search')))).toEqual(new Set(['', 'dana']))
})

for (const width of [390, 1440]) {
  for (const colorScheme of ['light', 'dark'] as const) {
    test.describe(`${width}px ${colorScheme} directory`, () => {
      test.use({ viewport: { width, height: 900 }, colorScheme })

      test('local roster and rename work between retained tabs while preserving People search', async ({ page }, testInfo) => {
        const { state, retiredRequests } = await prepareDirectory(page)
        const errors: string[] = []
        page.on('pageerror', (error) => errors.push(error.message))
        await page.goto('/app/directory?q=engineer')
        await expect(page.getByText('Dana Woods', { exact: true })).toBeVisible()

        await page.getByRole('button', { name: 'Departments', exact: true }).click()
        await page.getByRole('button', { name: 'Show members for Engineering', exact: true }).click()
        await expect(page.getByRole('region', { name: 'Engineering members', exact: true }).getByRole('listitem')).toHaveCount(4)
        await page.getByRole('button', { name: 'Edit name for Engineering', exact: true }).click()
        await page.getByLabel('Department name', { exact: true }).fill('  Product engineering  ')
        await page.getByLabel('Department name', { exact: true }).press('Enter')

        await expect(page.getByRole('button', { name: 'Edit name for Product engineering', exact: true })).toBeFocused()
        await expect(page.getByRole('region', { name: 'Product engineering members', exact: true }).getByRole('listitem')).toHaveCount(4)
        expect(state.patches).toEqual([{ name: 'Product engineering' }])
        expect(state.rosterRequests).toEqual([rosterRequest(orgDepartment)])
        await page.screenshot({ path: testInfo.outputPath('local-renamed.png'), fullPage: true })
        await page.getByRole('button', { name: 'People', exact: true }).click()
        await expect(page.getByRole('searchbox', { name: 'Search directory' })).toHaveValue('engineer')
        await expect(page.getByText('Dana Woods', { exact: true })).toBeVisible()
        await expect(page.getByText('Rowan Chen', { exact: true })).toHaveCount(0)
        expect(new URL(page.url()).searchParams.get('tab')).toBeNull()
        expect(retiredRequests).toEqual([])
        expect(state.privilegedRequests).toBe(0)
        expect(errors).toEqual([])
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
        await page.screenshot({ path: testInfo.outputPath('people-filtered.png'), fullPage: true })
      })
    })
  }
}
