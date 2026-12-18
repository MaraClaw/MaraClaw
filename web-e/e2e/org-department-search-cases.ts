import { expect, test, type Page } from '@playwright/test'

import {
  directoryPath, manyDepartments, optionsPage, optionsRequest, orgDepartment, prepareOrgDepartments, rosterRequest, siblingDepartment,
} from './org-departments-fixture'
import { replacementToken, writeFromOtherTab } from './session-fencing-fixture'

const optionsPath = '/api/departments/options/page'
/** 47 departments, so the list is three pages of 20, 20 and 7. */
const everyDepartment = () => [orgDepartment, siblingDepartment, ...manyDepartments(45)]

const local = (page: Page) => page.getByRole('region', { name: 'Org departments', exact: true })
const cards = (page: Page) => local(page).getByRole('heading', { level: 3 })
const loadMore = (page: Page) => local(page).getByRole('button', { name: 'Load more departments', exact: true })
const searchBox = (page: Page) => local(page).getByRole('searchbox', { name: 'Search org departments', exact: true })

export function registerOrgDepartmentSearchTests() {
  test('departments load a page at a time and Load more appends the next page without any unpaged read', async ({ page }) => {
    // Given
    const state = await prepareOrgDepartments(page)
    state.departments = everyDepartment()
    // When
    await page.goto(directoryPath)
    // Then
    await expect(cards(page)).toHaveCount(20)
    await loadMore(page).click()
    await expect(cards(page)).toHaveCount(40)
    await loadMore(page).click()
    await expect(cards(page)).toHaveCount(47)
    await expect(loadMore(page)).toHaveCount(0)
    expect(state.optionPages).toEqual([optionsRequest(), optionsRequest('', 20), optionsRequest('', 40)])
    expect(state.refusedOptionPages).toEqual([])
    expect([state.unpagedRequests, state.privilegedRequests]).toEqual([0, 0])
  })

  test('searching reads the first page of that search, reaches a department beyond page one and clearing restores the list', async ({ page }) => {
    // Given
    const state = await prepareOrgDepartments(page)
    state.departments = everyDepartment()
    await page.goto(directoryPath)
    await expect(cards(page)).toHaveCount(20)
    // When
    await searchBox(page).fill('  team 044 ')
    // Then
    await expect(cards(page)).toHaveText(['Team 044'])
    await expect(loadMore(page)).toHaveCount(0)
    await searchBox(page).fill('')
    await expect(cards(page)).toHaveCount(20)
    expect(state.optionPages.slice(0, 2)).toEqual([optionsRequest(), optionsRequest('team 044')])
    expect(state.refusedOptionPages).toEqual([])
  })

  test('a search with no match says so and keeps the search box', async ({ page }) => {
    // Given
    const state = await prepareOrgDepartments(page)
    state.departments = everyDepartment()
    await page.goto(directoryPath)
    // When
    await searchBox(page).fill('zzz')
    // Then
    await expect(local(page)).toContainText('No org departments match “zzz”.')
    await expect(cards(page)).toHaveCount(0)
    await expect(searchBox(page)).toBeFocused()
    await searchBox(page).fill('')
    await expect(cards(page)).toHaveCount(20)
  })

  test('an open roster stays open and unread while Load more and a search that keeps its card change the list', async ({ page }) => {
    // Given
    const state = await prepareOrgDepartments(page)
    state.departments = everyDepartment()
    await page.goto(directoryPath)
    await page.getByRole('button', { name: 'Show members for Engineering', exact: true }).click()
    const roster = page.getByRole('region', { name: 'Engineering members', exact: true })
    await expect(roster.getByRole('listitem')).toHaveCount(4)
    // When
    await loadMore(page).click()
    await expect(cards(page)).toHaveCount(40)
    await searchBox(page).fill('engin')
    // Then
    await expect(cards(page)).toHaveText(['Engineering'])
    await expect(roster.getByRole('listitem')).toHaveCount(4)
    expect(state.rosterRequests).toEqual([rosterRequest(orgDepartment)])
  })

  for (const [role, edits] of [['member', 0], ['org_admin', 40]] as const) {
    test(`${role} has ${edits} rename controls on two loaded pages`, async ({ page }) => {
      // Given
      const state = await prepareOrgDepartments(page, role)
      state.departments = everyDepartment()
      await page.goto(directoryPath)
      // When
      await loadMore(page).click()
      // Then
      await expect(cards(page)).toHaveCount(40)
      await expect(local(page).getByRole('button', { name: /^Edit name/ })).toHaveCount(edits)
    })
  }

  test('org admin renames a department from the second page and every loaded page is read again', async ({ page }) => {
    // Given
    const state = await prepareOrgDepartments(page, 'org_admin')
    state.departments = everyDepartment()
    await page.goto(directoryPath)
    await loadMore(page).click()
    await expect(cards(page)).toHaveCount(40)
    await page.getByRole('button', { name: 'Edit name for Team 025', exact: true }).click()
    await page.getByLabel('Department name').fill('Platform 025')
    // When
    await page.getByLabel('Department name').press('Enter')
    // Then
    await expect(page.getByRole('button', { name: 'Edit name for Platform 025', exact: true })).toBeFocused()
    await expect(cards(page)).toHaveCount(40)
    await expect.poll(() => state.optionPages.length).toBe(4)
    expect(state.optionPages).toEqual([optionsRequest(), optionsRequest('', 20), optionsRequest(), optionsRequest('', 20)])
    expect(state.patches).toEqual([{ name: 'Platform 025' }])
    await expect(page.getByRole('heading', { name: 'Platform 025', exact: true })).toBeVisible()
  })

  test('a response held for an earlier search never replaces the list of the search that followed', async ({ page }) => {
    // Given
    const state = await prepareOrgDepartments(page)
    state.departments = everyDepartment()
    const requested = Promise.withResolvers<void>()
    const release = Promise.withResolvers<void>()
    const handled = Promise.withResolvers<void>()
    await page.route(`**${optionsPath}**`, async (route) => {
      const url = new URL(route.request().url())
      if (url.searchParams.get('search') !== 'team 01') return route.fallback()
      requested.resolve()
      await release.promise
      await route.fulfill({ json: optionsPage(state.departments, url) ?? {} })
      handled.resolve()
    })
    await page.goto(directoryPath)
    await searchBox(page).fill('team 01')
    await requested.promise
    try {
      // When
      await searchBox(page).fill('team 02')
      await expect(cards(page)).toHaveCount(10)
      release.resolve()
      await handled.promise
      // Then
      await expect(cards(page)).toHaveCount(10)
      await expect(cards(page).first()).toHaveText('Team 020')
      await expect(page.getByRole('heading', { name: 'Team 010', exact: true })).toHaveCount(0)
    } finally {
      release.resolve()
    }
  })

  test('a page held for a retired session never renders and the replacement reads its own departments', async ({ page }) => {
    // Given
    await prepareOrgDepartments(page)
    const requested = Promise.withResolvers<void>()
    const release = Promise.withResolvers<void>()
    const handled = Promise.withResolvers<void>()
    await page.route(`**${optionsPath}**`, async (route) => {
      if (route.request().headers().authorization === `Bearer ${replacementToken}`) {
        return route.fulfill({ json: { items: [{ id: 'cross-tab', name: 'Cross-tab department' }], next_cursor: null } })
      }
      requested.resolve()
      await release.promise
      await route.fulfill({ json: { items: [{ id: 'obsolete', name: 'Obsolete department' }], next_cursor: null } })
      handled.resolve()
    })
    await page.goto(directoryPath)
    await requested.promise
    const cancelled = page.waitForEvent('requestfailed', { predicate: (request) => new URL(request.url()).pathname === optionsPath })
    try {
      // When
      await writeFromOtherTab(page, replacementToken)
      await cancelled
      release.resolve()
      await handled.promise
      // Then
      await expect(cards(page)).toHaveText(['Cross-tab department'])
      await expect(page.getByText('Obsolete department')).toHaveCount(0)
    } finally {
      release.resolve()
    }
  })
}
