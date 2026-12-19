import type { Locator, Page, TestInfo } from '@playwright/test'

import { runtimePage } from '../tests/company-operations-fixtures.ts'
import { test, expect } from './fixtures.ts'
import { company } from './synthetic-roster.ts'
import { boardId, personEmail, personId, personName, syntheticBoards } from './synthetic-boards.ts'

const turnedOff = 'Boards are turned off for your organization. Ask a platform administrator to turn them on.'
const limitMessage = (limit: number) => `Your organization has reached its limit of ${limit} boards. Delete a board to add another.`
const nameField = (page: Page) => page.getByLabel('Board name', { exact: true })
const createButton = (page: Page) => page.getByRole('button', { name: 'Create board', exact: true })
const person = (index: number) => new RegExp(`${personName(index)}\\s*${personEmail(index).replace('.', '\\.')}`)
const bodies = (api: { readonly requests: readonly { readonly method: string; readonly path: string; readonly body: unknown }[] }, method: string) =>
  api.requests.filter((request) => request.method === method && request.path.startsWith('/api/boards')).map((request) => request.body)

// Tab is the only key used: no element is focused programmatically on the way.
async function tabTo(page: Page, target: Locator) {
  for (let step = 0; step < 80; step++) {
    if (await target.evaluate((node) => node === document.activeElement)) return
    await page.keyboard.press('Tab')
  }
  throw new Error('The control cannot be reached with Tab')
}

// Set BOARDS_SHOTS to a directory to keep a capture of each layout case for a visual review.
async function capture(page: Page, testInfo: TestInfo, name: string) {
  const directory = process.env.BOARDS_SHOTS
  if (directory) await page.screenshot({ path: `${directory}/${testInfo.project.name}-${name}.png` })
}
const fitsWidth = (target: Locator) => target.evaluate((node) => node.scrollWidth <= node.clientWidth)

test.describe('organization admin', () => {
  test.use({ actor: 'org_admin' })

  test('at the limit the create control is disabled and the quota message says why', async ({ page, api }) => {
    api.boards = syntheticBoards({ limit: 2, names: ['Roadmap', 'Launch'] })
    await page.goto('/boards')
    await expect(page.getByRole('heading', { name: 'Boards', level: 1, exact: true })).toBeVisible()
    await expect(page.getByText('2 of 2 boards', { exact: true })).toBeVisible()
    await expect(createButton(page)).toBeDisabled()
    await expect(nameField(page)).toBeDisabled()
    await expect(page.getByText(limitMessage(2), { exact: true })).toBeVisible()
    await expect(page.getByRole('link', { name: 'Boards', exact: true })).toHaveAttribute('aria-current', 'page')
    expect(bodies(api, 'POST')).toEqual([])
    await capture(page, test.info(), 'at-limit')
  })

  test('with room left a board is created, counted and announced', async ({ page, api }) => {
    api.boards = syntheticBoards({ limit: 3, names: ['Roadmap'] })
    await page.goto('/boards')
    await expect(page.getByText('1 of 3 boards', { exact: true })).toBeVisible()
    await nameField(page).fill('  Sprint  ')
    await createButton(page).click()
    await expect(page.getByRole('status').filter({ hasText: '“Sprint” created.' })).toBeFocused()
    await expect(page.getByRole('list').getByText('Sprint', { exact: true })).toBeVisible()
    await expect(page.getByText('2 of 3 boards', { exact: true })).toBeVisible()
    await expect(nameField(page)).toHaveValue('')
    expect(bodies(api, 'POST')).toEqual([{ name: 'Sprint' }])
  })

  test('an empty name and a taken name stay on the field with their message', async ({ page, api }) => {
    api.boards = syntheticBoards({ names: ['Roadmap'] })
    await page.goto('/boards')
    await createButton(page).click()
    await expect(page.getByRole('alert').filter({ hasText: 'Enter a board name.' })).toBeVisible()
    await expect(nameField(page)).toHaveAttribute('aria-invalid', 'true')
    expect(bodies(api, 'POST')).toEqual([])
    await nameField(page).fill('Roadmap')
    await createButton(page).click()
    await expect(page.getByRole('alert').filter({ hasText: 'A board with this name already exists. Choose another name.' })).toBeVisible()
    await expect(nameField(page)).toBeFocused()
    expect(bodies(api, 'POST')).toEqual([{ name: 'Roadmap' }])
  })

  test('a limit refusal that raced the page renders the quota message with the engine limit', async ({ page, api }) => {
    api.boards = syntheticBoards({ limit: 3, names: ['Roadmap'] })
    api.boards.refuse = 'limit'
    await page.goto('/boards')
    await nameField(page).fill('Sprint')
    await createButton(page).click()
    await expect(page.getByText(limitMessage(3), { exact: true })).toBeVisible()
    await expect(page.getByRole('list').getByText('Sprint', { exact: true })).toHaveCount(0)
  })

  test('boards turned off: the page says so and offers nothing to change', async ({ page, api }) => {
    api.boards = syntheticBoards({ enabled: false, names: ['Roadmap'] })
    await page.goto('/boards')
    await expect(page.getByText(turnedOff, { exact: true })).toBeVisible()
    await expect(nameField(page)).toHaveCount(0)
    for (const name of ['Create board', 'Rename Roadmap', 'Delete Roadmap', 'Board admins of Roadmap']) {
      await expect(page.getByRole('button', { name, exact: true })).toHaveCount(0)
    }
    await expect(page.getByRole('link', { name: 'Boards', exact: true })).toHaveAttribute('aria-current', 'page')
    expect(new Set(api.requests.filter((request) => request.path.startsWith('/api/boards')).map((request) => request.path))).toEqual(new Set(['/api/boards']))
    await capture(page, test.info(), 'turned-off')
  })

  test('a boards_disabled refusal on create falls back to the turned-off state', async ({ page, api }) => {
    api.boards = syntheticBoards({ names: [] })
    api.boards.refuse = 'disabled'
    await page.goto('/boards')
    await nameField(page).fill('Sprint')
    await createButton(page).click()
    await expect(page.getByText(turnedOff, { exact: true })).toBeVisible()
    await expect(nameField(page)).toHaveCount(0)
  })

  test('renaming sends the new name and returns focus to the opener', async ({ page, api }) => {
    api.boards = syntheticBoards({ names: ['Roadmap'] })
    await page.goto('/boards')
    await page.getByRole('button', { name: 'Rename Roadmap', exact: true }).click()
    const dialog = page.getByRole('dialog', { name: 'Rename board' })
    await dialog.getByLabel('Board name', { exact: true }).fill('Plan')
    await dialog.getByRole('button', { name: 'Save name', exact: true }).click()
    await expect(dialog).toBeHidden()
    await expect(page.getByRole('list').getByText('Plan', { exact: true })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Rename Plan', exact: true })).toBeFocused()
    expect(bodies(api, 'PATCH')).toEqual([{ name: 'Plan' }])
  })

  test('deleting asks first, can be cancelled, and then removes only that board', async ({ page, api }) => {
    api.boards = syntheticBoards({ names: ['Roadmap', 'Launch'] })
    await page.goto('/boards')
    const opener = page.getByRole('button', { name: 'Delete Roadmap', exact: true })
    await opener.click()
    const dialog = page.getByRole('dialog', { name: 'Delete board?' })
    await expect(dialog.getByText('“Roadmap” and everything on it will be deleted for all its members. This cannot be undone.')).toBeVisible()
    await dialog.getByRole('button', { name: 'Cancel', exact: true }).click()
    await expect(dialog).toBeHidden()
    await expect(opener).toBeFocused()
    expect(api.requests.filter((request) => request.method === 'DELETE')).toEqual([])
    await opener.click()
    await dialog.getByRole('button', { name: 'Delete board', exact: true }).click()
    await expect(page.getByRole('list').getByText('Roadmap', { exact: true })).toHaveCount(0)
    await expect(page.getByRole('list').getByText('Launch', { exact: true })).toBeVisible()
    await expect(page.getByText('1 of 3 boards', { exact: true })).toBeVisible()
    await expect(page.getByRole('heading', { name: 'Your boards' })).toBeFocused()
    expect(api.requests.filter((request) => request.method === 'DELETE').map((request) => request.path)).toEqual([`/api/boards/${boardId(1)}`])
  })

  test.describe('board admins', () => {
    const opener = (page: Page) => page.getByRole('button', { name: 'Board admins of Roadmap', exact: true })
    const dialogOf = (page: Page) => page.getByRole('dialog', { name: 'Board admins' })

    test('shows the current admins, saves the exact set and returns focus to the opener', async ({ page, api }) => {
      api.boards = syntheticBoards({ names: ['Roadmap'], admins: 2 })
      await page.goto('/boards')
      await opener(page).click()
      const dialog = dialogOf(page)
      await expect(dialog.getByText('Admins (2)', { exact: true })).toBeVisible()
      await expect(dialog.getByRole('checkbox', { name: person(1) })).toBeChecked()
      await expect(dialog.getByRole('checkbox', { name: person(2) })).toBeChecked()
      await expect(dialog.getByRole('checkbox', { name: person(3) })).not.toBeChecked()
      await expect(dialog.getByRole('button', { name: 'Save admins', exact: true })).toBeDisabled()
      await dialog.getByRole('checkbox', { name: person(3) }).check()
      await dialog.getByRole('checkbox', { name: person(1) }).uncheck()
      await expect(dialog.getByText('Admins (2)', { exact: true })).toBeVisible()
      await dialog.getByRole('button', { name: 'Save admins', exact: true }).click()
      await expect(dialog).toBeHidden()
      await expect(page.getByText('Board admins saved.')).toBeVisible()
      await expect(opener(page)).toBeFocused()
      const [saved] = bodies(api, 'PUT')
      expect((saved as { user_ids: string[] }).user_ids.toSorted()).toEqual([personId(2), personId(3)])
    })

    test('searches the organization with a debounce and loads more people', async ({ page, api }) => {
      api.boards = syntheticBoards({ names: ['Roadmap'], admins: 2, candidatesPageSize: 5 })
      await page.goto('/boards')
      await opener(page).click()
      const dialog = dialogOf(page)
      await expect(dialog.getByRole('checkbox')).toHaveCount(5)
      await dialog.getByRole('button', { name: 'Load more people', exact: true }).click()
      await expect(dialog.getByRole('checkbox')).toHaveCount(10)
      await dialog.getByLabel('Search people', { exact: true }).fill('person 25')
      await expect.poll(() => api.boards?.candidateQueries.at(-1)).toBe('person 25')
      await expect(dialog.getByRole('checkbox', { name: person(25) })).toBeVisible()
      await expect(dialog.getByRole('checkbox', { name: person(5) })).toHaveCount(0)
      await expect(dialog.getByRole('checkbox', { name: person(20) })).toHaveCount(0)
      await dialog.getByLabel('Search people', { exact: true }).fill('nobody')
      await expect(dialog.getByText('No matching people. Try another name or email.')).toBeVisible()
    })

    test('a refused person keeps the dialog open with the engine reason', async ({ page, api }) => {
      api.boards = syntheticBoards({ names: ['Roadmap'] })
      api.boards.invalidUser = personId(3)
      await page.goto('/boards')
      await opener(page).click()
      const dialog = dialogOf(page)
      await dialog.getByRole('checkbox', { name: person(3) }).check()
      await dialog.getByRole('button', { name: 'Save admins', exact: true }).click()
      await expect(dialog.getByRole('alert').filter({ hasText: 'Someone you selected cannot be a board admin. They may be inactive or no longer in your organization.' })).toBeVisible()
      await expect(dialog).toBeVisible()
      await expect(dialog.getByRole('checkbox', { name: person(3) })).toBeChecked()
    })

    test('works from the keyboard alone, including Escape', async ({ page, api }) => {
      api.boards = syntheticBoards({ names: ['Roadmap'], people: 12 })
      await page.goto('/boards')
      await tabTo(page, opener(page))
      await page.keyboard.press('Enter')
      const dialog = dialogOf(page)
      await expect(dialog).toBeVisible()
      const target = dialog.getByRole('checkbox', { name: person(3) })
      await tabTo(page, target)
      await page.keyboard.press('Space')
      await expect(target).toBeChecked()
      await tabTo(page, dialog.getByRole('button', { name: 'Save admins', exact: true }))
      await page.keyboard.press('Enter')
      await expect(dialog).toBeHidden()
      await expect(opener(page)).toBeFocused()
      const [saved] = bodies(api, 'PUT')
      expect((saved as { user_ids: string[] }).user_ids.toSorted()).toEqual([personId(1), personId(2), personId(3)])
      await page.keyboard.press('Enter')
      await expect(dialog).toBeVisible()
      await page.keyboard.press('Escape')
      await expect(dialog).toBeHidden()
      await expect(opener(page)).toBeFocused()
    })

    test('twenty admins over several member pages are all listed and keep Save off until a change', async ({ page, api }, testInfo) => {
      api.boards = syntheticBoards({ names: ['Roadmap'], admins: 20, membersPageSize: 8 })
      await page.goto('/boards')
      await opener(page).click()
      const dialog = dialogOf(page)
      await expect(dialog.getByText('Admins (20)', { exact: true })).toBeVisible()
      await expect(dialog.getByRole('button', { name: 'Save admins', exact: true })).toBeDisabled()
      await expect(dialog.getByRole('checkbox', { name: person(20) })).toBeChecked()
      expect(await fitsWidth(dialog)).toBe(true)
      await capture(page, testInfo, 'twenty-admins')
    })
  })

  test('long names, no boards and a full list fit the screen', async ({ page, api }, testInfo) => {
    const long = `Quarterly planning and delivery tracking for the whole organization ${'x'.repeat(30)}`
    api.boards = syntheticBoards({ limit: 5, names: [long, 'Roadmap'] })
    await page.goto('/boards')
    await expect(page.getByText(long, { exact: true })).toBeVisible()
    expect(await fitsWidth(page.locator('main'))).toBe(true)
    await capture(page, testInfo, 'list')
    await page.getByRole('button', { name: `Rename ${long}`, exact: true }).click()
    const dialog = page.getByRole('dialog', { name: 'Rename board' })
    expect(await fitsWidth(dialog)).toBe(true)
    await capture(page, testInfo, 'rename')
    await dialog.getByRole('button', { name: 'Cancel', exact: true }).click()
    await page.getByRole('button', { name: `Delete ${long}`, exact: true }).click()
    await page.getByRole('dialog', { name: 'Delete board?' }).getByRole('button', { name: 'Delete board', exact: true }).click()
    await page.getByRole('button', { name: 'Delete Roadmap', exact: true }).click()
    await page.getByRole('dialog', { name: 'Delete board?' }).getByRole('button', { name: 'Delete board', exact: true }).click()
    await expect(page.getByText('No boards yet. Name a board above to create the first one.')).toBeVisible()
    expect(await fitsWidth(page.locator('main'))).toBe(true)
    await capture(page, testInfo, 'empty')
  })
})

test.describe('platform admin', () => {
  test('is sent away from /boards and sees no Boards entry', async ({ page, api }) => {
    await page.goto('/boards')
    await expect(page).toHaveURL('/')
    await expect(page.getByRole('link', { name: 'Boards', exact: true })).toHaveCount(0)
    expect(api.requests.filter((request) => request.path.startsWith('/api/boards'))).toEqual([])
  })

  test('turns boards on and off for a company, keeping focus on the switch', async ({ page, api }) => {
    api.boards = syntheticBoards()
    api.runtime = { ...runtimePage, company_id: company.id }
    await page.goto(`/companies/${company.id}`)
    const toggle = page.getByRole('switch', { name: 'Boards for this company', exact: true })
    await expect(toggle).not.toBeChecked()
    await expect(toggle).toHaveAccessibleDescription(/keeps every board and its data/)
    await toggle.scrollIntoViewIfNeeded()
    await capture(page, test.info(), 'company-card')
    await toggle.click()
    await expect(toggle).toBeChecked()
    await expect(page.getByText('Boards are now on for this company')).toBeVisible()
    await expect(toggle).toBeFocused()
    await toggle.click()
    await expect(toggle).not.toBeChecked()
    await expect(page.getByText('Boards are now off for this company')).toBeVisible()
    await expect(toggle).toBeFocused()
    expect(api.requests.filter((request) => request.method === 'PUT').map((request) => [request.path, request.body])).toEqual([
      [`/api/admin/companies/${company.id}/boards`, { enabled: true }],
      [`/api/admin/companies/${company.id}/boards`, { enabled: false }],
    ])
  })
})
