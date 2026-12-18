import type { Page } from '@playwright/test'
import { test, expect } from './fixtures.ts'
import { syntheticDepartment, syntheticRoster } from './synthetic-roster.ts'

test.use({ actor: 'org_admin' })

const name = (index: number) => `Member ${String(index + 1).padStart(4, '0')}`
// A row's card: the parent of its link, which is where its department editor lives.
const card = (page: Page, index: number) => page.locator(`main a[aria-label="Open ${name(index)}"]`).locator('xpath=..')
const directory = (page: Page) => page.getByRole('list', { name: 'Departments', exact: true })
const search = (page: Page) => page.getByLabel('Search departments')
const pager = (page: Page) => page.getByRole('navigation', { name: 'Department pages' })
const numbered = (prefix: string, count: number) => Array.from({ length: count }, (_, index) => `${prefix} ${String(index + 1).padStart(2, '0')}`)

test('a directory larger than a page is read in bounded pages, searched and renamed without a full load', async ({ page, api }) => {
  const roster = api.roster = syntheticRoster(1)
  roster.departments = numbered('Team', 45).map((value, index) => syntheticDepartment(index + 1, value))
  await page.goto('/users')
  await expect(directory(page).getByRole('listitem')).toHaveCount(20)
  await expect(pager(page).getByText('Page 1')).toBeVisible()
  await pager(page).getByRole('button', { name: 'Next' }).click()
  await expect(pager(page).getByText('Page 2')).toBeVisible()
  await expect(directory(page)).toContainText('Team 21')
  await expect(directory(page)).not.toContainText('Team 01')

  // A search starts again from its first page, whatever page the directory was on.
  await search(page).fill('Team 4')
  await expect(directory(page).getByRole('listitem')).toHaveCount(6)
  await expect(pager(page)).toHaveCount(0)

  // A rename moves the department to where the server now orders it.
  await search(page).fill('')
  await page.getByRole('button', { name: 'Edit department for Team 01' }).click()
  const form = page.getByRole('form', { name: 'Edit Team 01' })
  await form.getByLabel('Department name').fill('Zulu renamed')
  await form.getByRole('button', { name: 'Save department' }).click()
  await expect(directory(page)).not.toContainText('Zulu renamed')
  await search(page).fill('Zulu')
  await expect(directory(page).getByRole('listitem')).toHaveCount(1)
  await expect(directory(page)).toContainText('Zulu renamed')

  // Every directory read is one bounded page; the unpaged list is never requested (an unexpected call fails the run).
  expect(roster.directoryRequests.length).toBeGreaterThan(0)
  expect(roster.directoryRequests.every((request) => request.limit === '20')).toBe(true)
  expect(roster.directoryRequests.some((request) => request.cursor !== null)).toBe(true)
})

test('choices made under different searches are all saved, removals stay explicit and the result survives a reload', async ({ page, api }) => {
  const roster = api.roster = syntheticRoster(1)
  const [finance, legal, sales, support] = ['Finance', 'Legal', 'Sales', 'Support'].map((value, index) => syntheticDepartment(100 + index, value))
  if (!finance || !legal || !sales || !support) throw new Error('Missing departments')
  // Eighteen fillers sort first, so Finance and Legal close page one and Sales and Support open page two.
  roster.departments = [...numbered('A-Filler', 18).map((value, index) => syntheticDepartment(index + 1, value)), finance, legal, sales, support]
  const [user] = roster.users
  if (!user) throw new Error('Missing user')
  roster.assignments.set(user.id, [finance.id])
  await page.goto('/users')
  const editor = card(page, 0)
  const status = editor.getByRole('status')
  await expect(editor.getByRole('checkbox', { name: 'Finance' })).toBeChecked()
  await expect(status).toHaveText('1 selected')

  await search(page).fill('Support')
  await expect(editor.getByRole('checkbox')).toHaveCount(1)
  await expect(editor.getByText('1 selected outside the departments shown')).toBeVisible()
  await editor.getByRole('checkbox', { name: 'Support' }).click()
  await expect(status).toHaveText('2 selected')
  expect(roster.assignments.get(user.id)).toEqual([finance.id, support.id])

  await search(page).fill('Sales')
  await expect(editor.getByRole('checkbox')).toHaveCount(1)
  await editor.getByRole('checkbox', { name: 'Sales' }).click()
  await expect(status).toHaveText('3 selected')
  expect(roster.assignments.get(user.id)).toEqual([finance.id, support.id, sales.id])

  // Unchecking removes that department only; the saved choices the search hides stay.
  await search(page).fill('Support')
  await expect(editor.getByRole('checkbox', { name: 'Support' })).toBeChecked()
  await editor.getByRole('checkbox', { name: 'Support' }).click()
  await expect(status).toHaveText('2 selected')
  expect(roster.assignments.get(user.id)).toEqual([finance.id, sales.id])

  await page.reload()
  await expect(editor.getByRole('checkbox', { name: 'Finance' })).toBeChecked()
  await expect(editor.getByRole('checkbox', { name: 'Legal' })).not.toBeChecked()
  await expect(status).toHaveText('2 selected')
  await expect(editor.getByText('1 selected outside the departments shown')).toBeVisible()
  expect(roster.directoryRequests.every((request) => request.limit === '20')).toBe(true)
})

test('an off-page destination merges only after its own preview is confirmed', async ({ page, api }) => {
  const roster = api.roster = syntheticRoster(1)
  // Team 01 is on page one; Zulu 01 sorts after twenty-five other departments, on page two.
  roster.departments = [...numbered('Team', 25), 'Zulu 01'].map((value, index) => syntheticDepartment(index + 1, value))
  const team = roster.departments[0]
  const zulu = roster.departments.at(-1)
  if (!team || !zulu) throw new Error('Missing departments')
  const [first, second] = roster.users
  if (!first || !second) throw new Error('Missing users')
  roster.assignments.set(first.id, [team.id])
  roster.assignments.set(second.id, [team.id, zulu.id])
  await page.goto('/users')
  await page.getByRole('button', { name: 'Merge Team 01' }).click()
  const merge = page.getByRole('group', { name: 'Merge “Team 01”' })
  await merge.getByLabel('Find destination department').fill('Zulu')
  const destination = merge.getByRole('combobox', { name: 'Destination department', exact: true })
  await expect(destination.locator('option', { hasText: 'Zulu 01' })).toBeAttached()
  await destination.selectOption({ label: 'Zulu 01' })
  await expect(merge.getByText('“Team 01” into “Zulu 01”')).toBeVisible()
  const apply = merge.getByRole('button', { name: 'Merge departments' })
  await expect(apply).toBeDisabled()
  await merge.getByRole('checkbox', { name: /I understand/ }).check()
  await apply.click()
  await expect(page.getByText('Merged “Team 01” into “Zulu 01”')).toBeVisible()
  expect(roster.merges).toEqual([{ sourceId: team.id, destinationId: zulu.id, confirmationToken: `v1:${'a'.repeat(64)}` }])
  expect(roster.assignments.get(first.id)).toEqual([zulu.id])
  await expect(directory(page)).not.toContainText('Team 01')
  // The member's assignments are read again: the destination is off the page shown, so only the count shows it.
  await expect(card(page, 0).getByRole('status')).toHaveText('1 selected')
  await expect(card(page, 0).getByText('1 selected outside the departments shown')).toBeVisible()
})

const smallDirectory = () => {
  const roster = syntheticRoster(1)
  roster.departments = ['Team 01', 'Team 02', 'Team 03', 'Yankee 01', 'Zulu 01'].map((value, index) => syntheticDepartment(index + 1, value))
  return roster
}
async function openMerge(page: Page) {
  await page.goto('/users')
  await page.getByRole('button', { name: 'Merge Team 01' }).click()
  const merge = page.getByRole('group', { name: 'Merge “Team 01”' })
  return { merge, lookup: merge.getByLabel('Find destination department'), destination: merge.getByRole('combobox', { name: 'Destination department', exact: true }) }
}

test('while a destination search is slow only the chosen destination is offered and its confirmation stays', async ({ page, api }) => {
  api.roster = smallDirectory()
  const held = Promise.withResolvers<void>()
  api.roster.searchHolds.set('Team 02', held.promise)
  try {
    const { merge, lookup, destination } = await openMerge(page)
    await expect(destination.locator('option')).toHaveText(['Select a department', 'Team 02', 'Team 03', 'Yankee 01', 'Zulu 01'])
    await destination.selectOption({ label: 'Zulu 01' })
    await merge.getByRole('checkbox', { name: /I understand/ }).check()
    await lookup.fill('Team 02')
    // The results of the earlier search are not offered for one that has not answered; the chosen destination and its confirmation stay.
    await expect(merge.getByText('Loading departments…')).toBeVisible()
    await expect(destination.locator('option')).toHaveText(['Select a department', 'Zulu 01'])
    await expect(merge.getByRole('checkbox', { name: /I understand/ })).toBeChecked()
    held.resolve()
    await expect(destination.locator('option')).toHaveText(['Select a department', 'Zulu 01', 'Team 02'])
    await expect(merge.getByRole('button', { name: 'Merge departments' })).toBeEnabled()
  } finally {
    held.resolve()
  }
})

test('a failed destination search offers Retry and the retried result opens its own preview', async ({ page, api }) => {
  const roster = api.roster = smallDirectory()
  roster.failingSearches.add('Team 03')
  const { merge, lookup, destination } = await openMerge(page)
  await expect(lookup).toHaveAttribute('maxlength', '100')
  await expect(search(page)).toHaveAttribute('maxlength', '100')
  await lookup.fill('Team 03')
  const retry = merge.getByRole('button', { name: 'Retry', exact: true })
  await expect(retry).toBeVisible()
  await expect(destination.locator('option')).toHaveText(['Select a department'])
  roster.failingSearches.delete('Team 03')
  await retry.click()
  await expect(destination.locator('option')).toHaveText(['Select a department', 'Team 03'])
  await destination.selectOption({ label: 'Team 03' })
  await expect(merge.getByText('“Team 01” into “Team 03”')).toBeVisible()
  await expect(merge.getByRole('button', { name: 'Merge departments' })).toBeDisabled()
})

test.describe('as a platform admin', () => {
  test.use({ actor: 'platform_admin' })

  test('a late directory response of the previous company never reaches the company now shown', async ({ page, api }) => {
    const roster = api.roster = syntheticRoster(1)
    const [first, second] = roster.companies
    if (!first || !second) throw new Error('Missing companies')
    roster.secondDepartments = [syntheticDepartment(301, 'Second only', second.id)]
    const held = Promise.withResolvers<void>()
    roster.directoryHolds.set(first.id, held.promise)
    try {
      const requested = page.waitForRequest((request) => request.url().includes('/api/departments/page') && request.url().includes(first.id))
      await page.goto('/users')
      await requested
      await page.getByRole('combobox', { name: 'Company' }).selectOption(second.id)
      await expect(directory(page)).toContainText('Second only')
      held.resolve()
      // The first company's read is answered after the switch (the page may already have cancelled it).
      await expect.poll(() => roster.directoryServed).toContain(first.id)
      await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))))
      await expect(directory(page).getByRole('listitem')).toHaveCount(1)
      await expect(page.getByText('Operations')).toHaveCount(0)
    } finally {
      held.resolve()
    }
  })
})
