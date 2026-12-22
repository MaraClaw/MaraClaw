import { expect, test, type Locator, type Page } from '@playwright/test'

import {
  directoryPath, longRoster, orgDepartment, prepareOrgDepartments, rosterRequest, siblingDepartment,
} from './org-departments-fixture'

const continuationOf = (department: { id: string }) => (url: URL) =>
  url.pathname === `/api/departments/${department.id}/members/page` && url.searchParams.has('cursor')
const orgContinuation = continuationOf(orgDepartment)
const memberName = (number: number) => `Member ${String(number).padStart(3, '0')}`
const show = (page: Page, department: { name: string }) => page.getByRole('button', { name: `Show members for ${department.name}`, exact: true })
const rosterOf = (page: Page, department: { name: string }) => page.getByRole('region', { name: `${department.name} members`, exact: true })
const next = (roster: Locator) => roster.getByRole('button', { name: 'Next page', exact: true })
const previous = (roster: Locator) => roster.getByRole('button', { name: 'Previous page', exact: true })

/** Holds a department's first continuation read until released, then lets it through; later reads go straight to the fixture. */
async function holdContinuation(page: Page, department: { id: string }) {
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  let reads = 0
  await page.route(continuationOf(department), async (route) => {
    reads++
    if (reads > 1) return route.fallback()
    requested.resolve()
    await release.promise
    await route.fallback()
  })
  return { requested: requested.promise, release: release.resolve, reads: () => reads }
}

async function expectRun(roster: Locator, first: number, last: number) {
  const names = roster.getByRole('listitem')
  await expect(names).toHaveCount(last - first + 1)
  await expect(names.first().getByText(memberName(first), { exact: true })).toBeVisible()
  await expect(names.last().getByText(memberName(last), { exact: true })).toBeVisible()
}

export function registerOrgDepartmentRosterPagingTests() {
  test('two open departments page independently, keep their own place and read only their own pages', async ({ page }) => {
    // Given
    const state = await prepareOrgDepartments(page)
    state.rosters[orgDepartment.id] = longRoster(120)
    state.rosters[siblingDepartment.id] = longRoster(70)
    await page.goto(directoryPath)
    const engineering = rosterOf(page, orgDepartment)
    const sibling = rosterOf(page, siblingDepartment)
    await show(page, orgDepartment).click()
    await expectRun(engineering, 1, 50)
    await show(page, siblingDepartment).click()
    await expectRun(sibling, 1, 50)
    expect(state.rosterRequests).toEqual([rosterRequest(orgDepartment), rosterRequest(siblingDepartment)])
    await expect(previous(engineering)).toBeDisabled()
    await expect(engineering.getByText('Page 1', { exact: true })).toBeVisible()
    // When
    await next(engineering).press('Enter')
    await expectRun(engineering, 51, 100)
    await next(sibling).click()
    await expectRun(sibling, 51, 70)
    await next(engineering).click()
    await expectRun(engineering, 101, 120)
    // Then
    await expect(next(engineering)).toBeDisabled()
    await expect(next(sibling)).toBeDisabled()
    await expect(engineering.getByText('Page 3', { exact: true })).toBeVisible()
    await expect(sibling.getByText('Page 2', { exact: true })).toBeVisible()
    expect(state.rosterRequests.slice(2)).toEqual([
      rosterRequest(orgDepartment, 50), rosterRequest(siblingDepartment, 50), rosterRequest(orgDepartment, 100),
    ])
    await previous(engineering).click()
    await expectRun(engineering, 51, 100)
    await expectRun(sibling, 51, 70)
    await expect(engineering.getByText('Page 2', { exact: true })).toBeVisible()
  })

  test('a delayed page keeps its own card loading while the other card pages on', async ({ page }) => {
    // Given
    const state = await prepareOrgDepartments(page)
    state.rosters[orgDepartment.id] = longRoster(120)
    state.rosters[siblingDepartment.id] = longRoster(70)
    const held = Promise.withResolvers<void>()
    const release = Promise.withResolvers<void>()
    await page.route(orgContinuation, async (route) => {
      held.resolve()
      await release.promise
      await route.fallback()
    })
    await page.goto(directoryPath)
    const engineering = rosterOf(page, orgDepartment)
    const sibling = rosterOf(page, siblingDepartment)
    await show(page, orgDepartment).click()
    await show(page, siblingDepartment).click()
    await expectRun(engineering, 1, 50)
    await expectRun(sibling, 1, 50)
    try {
      // When
      await next(engineering).click()
      await held.promise
      await next(sibling).click()
      // Then
      await expect(engineering.getByRole('status')).toHaveText('Loading members...')
      await expectRun(sibling, 51, 70)
      await expect(engineering.getByRole('listitem')).toHaveCount(0)
      await expect(previous(engineering)).toBeEnabled()
    } finally {
      release.resolve()
    }
    await expectRun(engineering, 51, 100)
    await expectRun(sibling, 51, 70)
    expect(state.rosterRequests.slice(2)).toEqual([rosterRequest(siblingDepartment, 50), rosterRequest(orgDepartment, 50)])
  })

  test('a failed page retries on the requested page and never disables an authorized rename', async ({ page }) => {
    // Given
    const state = await prepareOrgDepartments(page, 'org_admin')
    state.rosters[orgDepartment.id] = longRoster(120)
    const attempts: string[] = []
    let failing = true
    await page.route(orgContinuation, async (route) => {
      attempts.push(new URL(route.request().url()).search)
      if (failing) await route.fulfill({ status: 503, json: { detail: 'Unavailable' } })
      else await route.fallback()
    })
    await page.goto(directoryPath)
    await show(page, orgDepartment).click()
    const roster = rosterOf(page, orgDepartment)
    await expectRun(roster, 1, 50)
    // When
    await next(roster).click()
    // Then
    await expect(page.locator('[data-sonner-toast]').filter({ hasText: 'Unable to load department members' })).toBeVisible()
    expect(attempts).toHaveLength(2)
    await expect(roster.getByRole('listitem')).toHaveCount(0)
    await expect(roster.getByText('Page 2', { exact: true })).toBeVisible()
    await expect(roster.getByRole('status')).toHaveCount(0)
    await expect(next(roster)).toBeDisabled()
    await expect(previous(roster)).toBeEnabled()
    const edit = page.getByRole('button', { name: 'Edit name for Engineering', exact: true })
    await expect(edit).toBeEnabled()
    await edit.click()
    await page.getByLabel('Department name').fill('Product engineering')
    await page.getByLabel('Department name').press('Enter')
    await expect(page.getByRole('button', { name: 'Edit name for Product engineering', exact: true })).toBeFocused()
    expect(state.patches).toEqual([{ name: 'Product engineering' }])
    failing = false
    const renamed = rosterOf(page, { name: 'Product engineering' })
    await renamed.getByRole('button', { name: 'Retry', exact: true }).click()
    await expectRun(renamed, 51, 100)
    await expect(renamed.getByText('Page 2', { exact: true })).toBeVisible()
    expect(new Set(attempts).size).toBe(1)
    expect(attempts).toHaveLength(3)
    expect(state.rosterRequests.slice(1)).toEqual([rosterRequest(orgDepartment, 50)])
  })

  test('leaving a pending page cancels its request and ignores the late response', async ({ page }) => {
    // Given
    const state = await prepareOrgDepartments(page)
    state.rosters[orgDepartment.id] = longRoster(120)
    const requested = Promise.withResolvers<void>()
    const release = Promise.withResolvers<void>()
    const handled = Promise.withResolvers<void>()
    await page.route(orgContinuation, async (route) => {
      requested.resolve()
      await release.promise
      await route.fulfill({ json: { items: [{ membership_id: '00000000-0000-4000-8000-0000000000ff', display_name: 'Late member' }], next_cursor: null } })
      handled.resolve()
    })
    await page.goto(directoryPath)
    const roster = rosterOf(page, orgDepartment)
    await show(page, orgDepartment).click()
    await expectRun(roster, 1, 50)
    await next(roster).click()
    await requested.promise
    const cancelled = page.waitForEvent('requestfailed', { predicate: (request) => orgContinuation(new URL(request.url())) })
    try {
      // When
      await previous(roster).click()
      // Then
      await cancelled
      await expectRun(roster, 1, 50)
    } finally {
      release.resolve()
    }
    await handled.promise
    await expectRun(roster, 1, 50)
    await expect(roster.getByText('Page 1', { exact: true })).toBeVisible()
    await expect(page.getByText('Late member')).toHaveCount(0)
  })

  test('collapsing issues no request and renaming never refetches the roster page on screen', async ({ page }) => {
    // Given
    const state = await prepareOrgDepartments(page, 'org_admin')
    state.rosters[orgDepartment.id] = longRoster(120)
    await page.goto(directoryPath)
    await show(page, orgDepartment).click()
    const roster = rosterOf(page, orgDepartment)
    await next(roster).click()
    await expectRun(roster, 51, 100)
    const seen = [...state.rosterRequests]
    expect(seen).toEqual([rosterRequest(orgDepartment), rosterRequest(orgDepartment, 50)])
    // When
    await page.getByRole('button', { name: 'Edit name for Engineering', exact: true }).click()
    await page.getByLabel('Department name').fill('Product engineering')
    await page.getByLabel('Department name').press('Enter')
    await expect(page.getByRole('button', { name: 'Edit name for Product engineering', exact: true })).toBeFocused()
    await page.getByRole('button', { name: 'Hide members for Product engineering', exact: true }).click()
    // Then
    await expect(rosterOf(page, { name: 'Product engineering' })).toBeHidden()
    expect(state.rosterRequests).toEqual(seen)
    await page.getByRole('button', { name: 'Show members for Product engineering', exact: true }).click()
    const reopened = rosterOf(page, { name: 'Product engineering' })
    await expectRun(reopened, 51, 100)
    await expect(reopened.getByText('Page 2', { exact: true })).toBeVisible()
    expect(state.patches).toEqual([{ name: 'Product engineering' }])
    expect(state.rosterRequests.every((request) => !request.includes('/members?') && !request.endsWith('/members'))).toBe(true)
  })

  test('collapsing a card cancels its pending page for good and keeps its place for the next opening', async ({ page }) => {
    // Given
    const state = await prepareOrgDepartments(page)
    state.rosters[orgDepartment.id] = longRoster(120)
    state.rosters[siblingDepartment.id] = longRoster(70)
    const engineeringRead = await holdContinuation(page, orgDepartment)
    const siblingRead = await holdContinuation(page, siblingDepartment)
    const cancelled: string[] = []
    page.on('requestfailed', (request) => {
      const url = new URL(request.url())
      if (url.pathname.endsWith('/members/page')) cancelled.push(url.pathname + url.search)
    })
    await page.clock.install()
    await page.goto(directoryPath)
    const engineering = rosterOf(page, orgDepartment)
    const sibling = rosterOf(page, siblingDepartment)
    await show(page, orgDepartment).click()
    await show(page, siblingDepartment).click()
    await expectRun(engineering, 1, 50)
    await expectRun(sibling, 1, 50)
    await next(engineering).click()
    await next(sibling).click()
    await engineeringRead.requested
    await siblingRead.requested
    try {
      // When
      await page.getByRole('button', { name: 'Hide members for Engineering', exact: true }).click()
      // Then
      await expect.poll(() => cancelled).toEqual([rosterRequest(orgDepartment, 50)])
      await page.clock.fastForward(5_000)
    } finally {
      engineeringRead.release()
      siblingRead.release()
    }
    await expectRun(sibling, 51, 70)
    await show(page, orgDepartment).click()
    await expectRun(engineering, 51, 100)
    await expect(engineering.getByText('Page 2', { exact: true })).toBeVisible()
    expect(engineeringRead.reads()).toBe(2)
    expect(siblingRead.reads()).toBe(1)
  })
}
