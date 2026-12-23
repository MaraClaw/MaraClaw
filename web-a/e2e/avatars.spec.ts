import type { Locator, Page } from '@playwright/test'

import { alice, boardView, columnId, roadmap, ticket } from './board-view-fixture.ts'
import { test, expect } from './fixtures.ts'
import { avatarAddress, builtinAddress, picture, syntheticAvatars } from './synthetic-avatars.ts'
import { operator } from './synthetic-api.ts'
import { personId, personName } from './synthetic-boards.ts'
import { syntheticRoster } from './synthetic-roster.ts'

const photo = { name: 'photo.png', mimeType: 'image/png', buffer: picture }
const images = (scope: Locator) => scope.locator('img[src*="/api/avatars/"]')
const initials = (scope: Locator, letters: string) => scope.locator('span[aria-hidden="true"]').filter({ hasText: new RegExp(`^${letters}$`) })
const chooser = (page: Page) => page.getByLabel('Choose image', { exact: true })
const cropper = (page: Page) => page.getByRole('dialog', { name: 'Position the image' })
const rosterCard = (page: Page, name: string) => page.getByRole('main').locator(`a[aria-label="Open ${name}"]`).locator('xpath=..')
/** The sidebar is on screen from the `md` breakpoint; a phone has no place that shows the signed-in admin outside Settings. */
const signedInScopes = (page: Page) => (page.viewportSize()?.width ?? 0) >= 768 ? [page.getByRole('main'), page.locator('aside')] : [page.getByRole('main')]

async function showsPicture(scope: Locator, address: string) {
  const image = scope.locator(`img[src$="${address}"]`)
  await image.scrollIntoViewIfNeeded()
  await expect(image).toBeVisible()
  await expect.poll(() => image.evaluate((node: HTMLImageElement) => node.naturalWidth)).toBeGreaterThan(0)
}

async function showsInitials(scope: Locator, letters: string) {
  await expect(initials(scope, letters)).toBeVisible()
  await expect(images(scope)).toHaveCount(0)
}

async function savePicture(page: Page) {
  await chooser(page).setInputFiles(photo)
  await cropper(page).getByRole('button', { name: 'Save image', exact: true }).click()
  await expect(cropper(page)).toHaveCount(0)
  await expect(chooser(page)).toBeFocused()
}

const fitsWidth = (page: Page) => page.evaluate(() => [document.documentElement, ...document.querySelectorAll('main')].every((node) => node.scrollWidth <= node.clientWidth))

for (const actor of ['org_admin', 'platform_admin'] as const) test.describe(`own picture as ${actor}`, () => {
  test.use({ actor })
  test('is set, replaced and removed on Settings, and the sidebar follows without a reload', async ({ page, api }) => {
    const avatars = api.avatars = syntheticAvatars()
    if (actor === 'platform_admin') {
      await page.route('**/api/admin/transfer-policy', (route) => route.fulfill({ json: { fee_amount_minor: 500, currency: 'USD', instructions: 'Pay at the counter.' } }))
    }
    await page.goto('/settings')
    await page.evaluate(() => { document.documentElement.dataset.qaDocument = 'first' })
    for (const scope of signedInScopes(page)) await showsInitials(scope, 'OP')
    await expect(page.getByRole('button', { name: 'Remove image', exact: true })).toHaveCount(0)

    await savePicture(page)
    for (const scope of signedInScopes(page)) await showsPicture(scope, avatarAddress(1001))
    await savePicture(page)
    for (const scope of signedInScopes(page)) await showsPicture(scope, avatarAddress(1002))
    expect(await fitsWidth(page)).toBe(true)
    await page.getByRole('button', { name: 'Remove image', exact: true }).click()
    for (const scope of signedInScopes(page)) await showsPicture(scope, builtinAddress('sun'))
    await expect(page.getByRole('button', { name: 'Remove image', exact: true })).toHaveCount(0)
    await expect(chooser(page)).toBeFocused()

    expect(avatars.writes).toEqual([
      { method: 'PUT', path: '/api/avatars/me', type: 'multipart/form-data' },
      { method: 'PUT', path: '/api/avatars/me', type: 'multipart/form-data' },
      { method: 'DELETE', path: '/api/avatars/me', type: undefined },
    ])
    expect(await page.evaluate(() => document.documentElement.dataset.qaDocument)).toBe('first')
  })
})

test.describe('organization admin', () => {
  test.use({ actor: 'org_admin' })

  test('a refused upload keeps the positioned image open, and saving again stores it', async ({ page, api }) => {
    const avatars = api.avatars = syntheticAvatars()
    avatars.refuse = { status: 413, detail: 'The image is too large.' }
    await page.goto('/settings')
    await chooser(page).setInputFiles(photo)
    await cropper(page).getByLabel('Zoom', { exact: true }).fill('2')
    const save = cropper(page).getByRole('button', { name: 'Save image', exact: true })
    await save.click()
    await expect(page.getByText('The image is too large.', { exact: true })).toBeVisible()
    await expect(save).toBeEnabled()
    await expect(cropper(page).getByLabel('Zoom', { exact: true })).toHaveValue('2')
    avatars.refuse = null
    await save.click()
    await expect(cropper(page)).toHaveCount(0)
    await showsPicture(page.getByRole('main'), avatarAddress(1002))
  })

  test('a file that is not an image is refused in place without a request', async ({ page, api }) => {
    const avatars = api.avatars = syntheticAvatars()
    await page.goto('/settings')
    await chooser(page).setInputFiles({ ...photo, buffer: Buffer.from('not an image') })
    const problem = page.getByRole('main').getByRole('alert').filter({ hasText: 'could not be read as an image' })
    await expect(problem).toBeVisible()
    await expect(chooser(page)).toHaveAccessibleDescription(/could not be read as an image/)
    await expect(cropper(page)).toHaveCount(0)
    await chooser(page).setInputFiles(photo)
    await expect(cropper(page)).toBeVisible()
    await cropper(page).getByRole('button', { name: 'Cancel', exact: true }).click()
    await expect(problem).toHaveCount(0)
    expect(avatars.writes).toEqual([])
  })

  test('sets the picture of a user on the user page and the roster shows it', async ({ page, api }) => {
    const avatars = api.avatars = syntheticAvatars()
    const roster = api.roster = syntheticRoster(1)
    const [first] = roster.users
    if (!first) throw new Error('Missing user')
    await page.goto('/users')
    await showsInitials(rosterCard(page, 'Member 0001'), 'M0')
    await page.getByRole('link', { name: 'Open Member 0001', exact: true }).click({ position: { x: 12, y: 12 } })
    await expect(page.getByRole('heading', { level: 1, name: 'Member 0001' })).toBeVisible()
    await savePicture(page)
    await showsPicture(page.getByRole('main'), avatarAddress(1001))
    await page.getByRole('button', { name: 'Back', exact: true }).click()
    await showsPicture(rosterCard(page, 'Member 0001'), avatarAddress(1001))
    await showsInitials(rosterCard(page, 'Member 0002'), 'M0')
    expect(avatars.writes).toEqual([{ method: 'PUT', path: `/api/avatars/users/${first.id}`, type: 'multipart/form-data' }])
  })

  test('chooses a built-in picture for a user and for themselves', async ({ page, api }) => {
    const avatars = api.avatars = syntheticAvatars()
    const roster = api.roster = syntheticRoster(1)
    const [first] = roster.users
    if (!first) throw new Error('Missing user')
    const picker = page.getByRole('button', { name: 'Choose built-in avatar', exact: true })
    const dialog = page.getByRole('dialog', { name: 'Choose built-in avatar' })
    await page.goto(`/users/${first.id}`)
    await picker.click()
    await expect(dialog.getByRole('radio')).toHaveCount(20)
    await dialog.getByTitle('Rocket').click()
    await dialog.getByRole('button', { name: 'Save image', exact: true }).click()
    await expect(dialog).toHaveCount(0)
    await expect(picker).toBeFocused()
    await showsPicture(page.getByRole('main'), builtinAddress('rocket'))

    await page.goto('/settings')
    await picker.press('Enter')
    await dialog.getByRole('radio', { name: 'Sun' }).press('ArrowRight')
    await page.keyboard.press('Enter')
    for (const scope of signedInScopes(page)) await showsPicture(scope, builtinAddress('moon'))
    expect(await fitsWidth(page)).toBe(true)
    expect(avatars.writes).toEqual([
      { method: 'PUT', path: `/api/avatars/users/${first.id}/builtin`, type: 'application/json' },
      { method: 'PUT', path: '/api/avatars/me/builtin', type: 'application/json' },
    ])
  })

  test('changing their own picture on their user page reaches the sidebar', async ({ page, api }) => {
    api.avatars = syntheticAvatars()
    const roster = api.roster = syntheticRoster(1, 1)
    roster.users = roster.users.map((user) => ({ ...user, id: operator.id, display_name: operator.displayName, role: 'org_admin' }))
    await page.goto(`/users/${operator.id}`)
    await savePicture(page)
    for (const scope of signedInScopes(page)) await showsPicture(scope, avatarAddress(1001))
  })

  test('a missing picture shows initials, and an address outside the engine is never requested', async ({ page, api }) => {
    const [missing, stored] = [avatarAddress(1), avatarAddress(2)]
    const avatars = api.avatars = syntheticAvatars([stored])
    const roster = api.roster = syntheticRoster(1, 4)
    const addresses = [missing, 'https://pictures.example.test/a.png', '', stored]
    roster.users.forEach((user, index) => { user.avatar_url = addresses[index] ?? null })
    await page.goto('/users')
    await showsPicture(rosterCard(page, 'Member 0004'), stored)
    for (const name of ['Member 0001', 'Member 0002', 'Member 0003']) {
      await showsInitials(rosterCard(page, name), 'M0')
      await expect(rosterCard(page, name).locator('img')).toHaveCount(0)
    }
    // The fixture fails the test on any request that leaves the engine's own routes.
    expect(new Set(avatars.reads)).toEqual(new Set([missing, stored]))
    expect(await fitsWidth(page)).toBe(true)
  })

  test('board people, tickets and comments carry their pictures', async ({ page, api }) => {
    const [person, author, agent] = [avatarAddress(1), avatarAddress(2), avatarAddress(3)]
    api.avatars = syntheticAvatars([person, author, agent])
    const plan = ticket(1, columnId(1), 'Write the plan', {
      author_avatar_url: author, assignee: { id: alice.id, display_name: alice.label, avatar_url: person },
    })
    const { boards, world } = boardView([plan])
    api.boards = boards
    boards.people = boards.people.map((item) => item.user_id === personId(1) || item.user_id === personId(3) ? { ...item, avatar_url: person } : item)
    const comment = { ticket_id: plan.id, author_user_id: operator.id, author_name: operator.displayName, mentions: [], edited: false }
    world.comments.push(
      { ...comment, id: 'f0000001-0000-4000-8000-000000000000', author_name: 'Dana Reyes', body: 'First pass is ready.' },
      { ...comment, id: 'f0000002-0000-4000-8000-000000000000', author_user_id: null, author_agent_id: 'f1000001-0000-4000-8000-000000000000', author_name: 'Alibi Bot', author_avatar_url: agent, body: 'Checked the numbers.' },
    )

    await page.goto('/boards')
    await page.getByRole('button', { name: 'Board admins of Roadmap', exact: true }).click()
    const admins = page.getByRole('dialog', { name: 'Board admins' })
    const option = (index: number) => admins.locator('label').filter({ hasText: personName(index) })
    await showsPicture(option(1), person)
    await showsInitials(option(2), 'P0')
    await showsPicture(option(3), person)
    await page.keyboard.press('Escape')

    await page.goto(`/boards/${roadmap.id}`)
    await showsPicture(page.locator('[data-ticket-card]'), person)
    await page.getByRole('button', { name: 'Write the plan', exact: true }).click()
    const ticketWindow = page.getByRole('dialog')
    await showsPicture(ticketWindow.getByRole('group', { name: 'Reporter' }), author)
    await showsPicture(ticketWindow.getByRole('article').filter({ hasText: 'Checked the numbers.' }), agent)
    await showsInitials(ticketWindow.getByRole('article').filter({ hasText: 'First pass is ready.' }), 'DR')
    await page.keyboard.press('Escape')

    await page.getByRole('button', { name: 'Board settings', exact: true }).click()
    const settings = page.getByRole('dialog', { name: 'Board settings' })
    await settings.getByRole('tab', { name: 'Members', exact: true }).click()
    await showsPicture(settings.getByRole('listitem').filter({ hasText: personName(1) }), person)
    await showsInitials(settings.getByRole('listitem').filter({ hasText: personName(2) }), 'P0')
    await settings.getByRole('tab', { name: 'Add people', exact: true }).click()
    await showsPicture(settings.getByRole('listitem').filter({ hasText: personName(3) }), person)
    await showsInitials(settings.getByRole('listitem').filter({ hasText: personName(4) }), 'P0')
    expect(await fitsWidth(page)).toBe(true)
  })
})

test.describe('temporary password', () => {
  test.use({ actor: 'forced' })
  test('Settings shows the picture without the controls to change it', async ({ page, api }) => {
    api.avatars = syntheticAvatars([avatarAddress(1)])
    api.user.avatar_url = avatarAddress(1)
    await page.goto('/settings')
    await showsPicture(page.getByRole('main'), avatarAddress(1))
    await expect(chooser(page)).toHaveCount(0)
    await expect(page.getByRole('button', { name: 'Remove image', exact: true })).toHaveCount(0)
    await expect(page.getByRole('button', { name: 'Choose built-in avatar', exact: true })).toHaveCount(0)
    expect(api.avatars.writes).toEqual([])
  })
})