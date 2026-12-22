import { expect, test, type Locator, type Page, type Request } from '@playwright/test'

import { avatarImage, avatarUrl, builtinAvatarUrl, expectAvatarImage, expectAvatarInitials, serveAvatarImages } from './avatar-fixture'
import { navigateChat } from './chat-identity-fixture'
import { originalAgent, originalToken, originalUser, prepareWorkspace, replacementToken, replacementUser, writeFromOtherTab } from './session-fencing-fixture'

const photo = { name: 'photo.png', mimeType: 'image/png', buffer: avatarImage }
const agentSettings = `/app/agents/${originalAgent.id}/settings`

type Write = { readonly method: string; readonly path: string }
type Answer = { readonly status: number; readonly json: unknown }

/**
 * The avatar routes of the engine: each upload gets a new address, and the owner's reads answer with the stored one. An
 * owner without an uploaded image has a built-in one.
 */
async function prepareAvatars(page: Page, { user = originalUser, agent = originalAgent } = {}) {
  await prepareWorkspace(page)
  await serveAvatarImages(page)
  const state = {
    user: builtinAvatarUrl('sun'),
    agent: builtinAvatarUrl('crab'),
    writes: [] as Write[],
    /** Answers a write itself, after which nothing is stored. */
    refuse: (_request: Request): Promise<Answer> | Answer | undefined => undefined,
  }
  let uploads = 0
  await page.route('**/api/member/auth/me', (route) => route.request().headers().authorization === `Bearer ${originalToken}`
    ? route.fulfill({ json: { ...user, avatar_url: state.user } }) : route.fallback())
  await page.route('**/api/agents/page?*', (route) => route.fulfill({
    json: { items: [{ ...agent, avatar_url: state.agent }], next_cursor: null, has_more: false },
  }))
  await page.route(`**/api/agents/${agent.id}`, (route) => route.fulfill({ json: { ...agent, avatar_url: state.agent } }))
  await page.route(`**/api/agents/${agent.id}/metrics`, (route) => route.fulfill({ json: {} }))
  await page.route('**/api/agent-deletion-requests?*', (route) => route.fulfill({ json: { items: [], next_cursor: null } }))
  await page.route(/\/api\/avatars\/(?:me|agents\/[^/]+)\/builtin$/, async (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    state.writes.push({ method: request.method(), path })
    const refusal = await state.refuse(request)
    if (refusal) return route.fulfill(refusal)
    const body: unknown = request.postDataJSON()
    if (typeof body !== 'object' || body === null || !('name' in body) || typeof body.name !== 'string') throw new Error('No built-in avatar was named')
    const chosen = builtinAvatarUrl(body.name)
    if (path === '/api/avatars/me/builtin') state.user = chosen
    else state.agent = chosen
    await route.fulfill({ json: { avatar_url: chosen } })
  })
  await page.route(/\/api\/avatars\/(?:me|agents\/[^/]+)$/, async (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    expect(request.headers().authorization).toBe(`Bearer ${originalToken}`)
    state.writes.push({ method: request.method(), path })
    const refusal = await state.refuse(request)
    if (refusal) return route.fulfill(refusal)
    if (request.method() === 'PUT') {
      expect(request.headers()['content-type']).toMatch(/^multipart\/form-data; boundary=/)
      const body = request.postDataBuffer()?.toString('latin1') ?? ''
      expect(body).toMatch(/name="file"; filename="[^"]+"\r\nContent-Type: image\/webp\r\n\r\nRIFF/)
    } else expect(request.method()).toBe('DELETE')
    const uploaded = request.method() === 'PUT' ? avatarUrl(++uploads) : null
    if (path === '/api/avatars/me') state.user = uploaded ?? builtinAvatarUrl('sun')
    else state.agent = uploaded ?? builtinAvatarUrl('crab')
    await route.fulfill({ json: { avatar_url: path === '/api/avatars/me' ? state.user : state.agent } })
  })
  return state
}

const chooseImage = (page: Page) => page.getByLabel('Choose image', { exact: true })
const positioning = (page: Page) => page.getByRole('dialog', { name: 'Position the image' })
const profile = (page: Page) => page.getByRole('main').locator('[data-slot="card"]').filter({ has: page.getByLabel('Display name') })
const agentHeader = (page: Page) => page.getByRole('heading', { name: originalAgent.name, exact: true }).locator('..')

async function moveWithKeyboard(slider: Locator, key: 'ArrowRight' | 'ArrowLeft', value: string) {
  await slider.focus()
  await slider.press(key)
  await expect(slider).toHaveValue(value)
}

test('a member positions, replaces and removes their picture, and the sidebar follows without a reload', async ({ page }) => {
  // Given
  const state = await prepareAvatars(page)
  await page.goto('/app/settings')
  const sidebar = page.getByRole('complementary')
  await expectAvatarImage(sidebar, builtinAvatarUrl('sun'))
  await expect(page.getByRole('button', { name: 'Remove image' })).toHaveCount(0)
  // When they choose a wide image and move it with the keyboard
  await chooseImage(page).setInputFiles(photo)
  const dialog = positioning(page)
  await expect(dialog.getByRole('img', { name: 'Preview' })).toBeVisible()
  await expect(dialog.getByRole('slider', { name: 'Vertical position' })).toBeDisabled()
  await moveWithKeyboard(dialog.getByRole('slider', { name: 'Horizontal position' }), 'ArrowRight', '51')
  await moveWithKeyboard(dialog.getByRole('slider', { name: 'Zoom' }), 'ArrowRight', '1.05')
  await dialog.getByRole('button', { name: 'Save image' }).press('Enter')
  // Then
  await expect(dialog).toHaveCount(0)
  await expect(page.getByText('Image saved', { exact: true })).toBeVisible()
  await expectAvatarImage(profile(page), avatarUrl(1))
  await expectAvatarImage(sidebar, avatarUrl(1))
  await expect(chooseImage(page)).toBeFocused()
  // When they choose another one
  await chooseImage(page).setInputFiles(photo)
  await dialog.getByRole('button', { name: 'Save image' }).click()
  // Then it takes the first one's place
  await expectAvatarImage(profile(page), avatarUrl(2))
  await expectAvatarImage(sidebar, avatarUrl(2))
  await expect(page.locator(`img[src="${avatarUrl(1)}"]`)).toHaveCount(0)
  // When
  await page.getByRole('button', { name: 'Remove image' }).click()
  // Then
  await expect(page.getByText('Image removed', { exact: true })).toBeVisible()
  await expectAvatarImage(profile(page), builtinAvatarUrl('sun'))
  await expectAvatarImage(sidebar, builtinAvatarUrl('sun'))
  await expect(page.getByRole('button', { name: 'Remove image' })).toHaveCount(0)
  await expect(page.locator(`img[src="${avatarUrl(2)}"]`)).toHaveCount(0)
  await expect(chooseImage(page)).toBeFocused()
  expect(state.writes).toEqual([
    { method: 'PUT', path: '/api/avatars/me' }, { method: 'PUT', path: '/api/avatars/me' }, { method: 'DELETE', path: '/api/avatars/me' },
  ])
})

test('a refused upload says why and keeps the positioned image for another try', async ({ page }) => {
  // Given
  const state = await prepareAvatars(page)
  state.refuse = () => ({ status: 400, json: { detail: 'The image is damaged.' } })
  await page.goto('/app/settings')
  await chooseImage(page).setInputFiles(photo)
  const dialog = positioning(page)
  await moveWithKeyboard(dialog.getByRole('slider', { name: 'Horizontal position' }), 'ArrowLeft', '49')
  // When
  await dialog.getByRole('button', { name: 'Save image' }).click()
  // Then
  await expect(page.getByText('The image is damaged.', { exact: true })).toBeVisible()
  await expect(dialog.getByRole('slider', { name: 'Horizontal position' })).toHaveValue('49')
  await expect(page.getByText('Image saved', { exact: true })).toHaveCount(0)
  // When it is tried again
  state.refuse = () => undefined
  await dialog.getByRole('button', { name: 'Save image' }).click()
  // Then
  await expect(dialog).toHaveCount(0)
  await expectAvatarImage(profile(page), avatarUrl(1))
})

test('a failed removal keeps the picture', async ({ page }) => {
  // Given
  const state = await prepareAvatars(page)
  state.user = avatarUrl(7)
  state.refuse = () => ({ status: 503, json: { detail: 'Unavailable' } })
  await page.goto('/app/settings')
  // When
  await page.getByRole('button', { name: 'Remove image' }).click()
  // Then
  await expect(page.getByText('Unable to remove the image. Try again.', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Remove image' })).toBeEnabled()
  await expectAvatarImage(profile(page), avatarUrl(7))
})

test('a file that is not an image is refused before anything is sent', async ({ page }) => {
  // Given
  const state = await prepareAvatars(page)
  await page.goto('/app/settings')
  // When
  await chooseImage(page).setInputFiles({ name: 'notes.png', mimeType: 'image/png', buffer: Buffer.from('not an image') })
  // Then
  await expect(profile(page).getByRole('alert')).toBeVisible()
  await expect(chooseImage(page)).toHaveAttribute('aria-invalid', 'true')
  await expect(positioning(page)).toHaveCount(0)
  expect(state.writes).toEqual([])
})

test('a member who must change their password first is offered no picture', async ({ page }) => {
  // Given
  await prepareAvatars(page, { user: { ...originalUser, must_change_password: true } })
  // When
  await page.goto('/app/settings')
  // Then
  await expect(page.getByLabel('Display name')).toBeVisible()
  await expect(chooseImage(page)).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Choose built-in avatar' })).toHaveCount(0)
})

test('an upload that ends after the session was replaced changes nothing in the new one', async ({ page }) => {
  // Given
  const state = await prepareAvatars(page)
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<Answer>()
  state.refuse = () => { requested.resolve(); return release.promise }
  await page.goto('/app/settings')
  await chooseImage(page).setInputFiles(photo)
  await positioning(page).getByRole('button', { name: 'Save image' }).click()
  await requested.promise
  // When
  await writeFromOtherTab(page, replacementToken)
  await expect(page.getByRole('complementary').getByText(replacementUser.display_name, { exact: true })).toBeVisible()
  release.resolve({ status: 200, json: { avatar_url: avatarUrl(1) } })
  // Then
  await expect(positioning(page)).toHaveCount(0)
  await expectAvatarInitials(profile(page), 'RM')
  await expect(page.getByText('Image saved', { exact: true })).toHaveCount(0)
  await expect(page.locator(`img[src="${avatarUrl(1)}"]`)).toHaveCount(0)
})

test('an agent’s creator sets and removes its picture, and its header and the agent list follow without a reload', async ({ page }) => {
  // Given
  const state = await prepareAvatars(page)
  await page.goto('/app/agents')
  const listed = page.getByRole('link', { name: new RegExp(originalAgent.name) })
  await expectAvatarImage(listed, builtinAvatarUrl('crab'))
  await navigateChat(page, agentSettings)
  await expectAvatarImage(agentHeader(page), builtinAvatarUrl('crab'))
  await expect(page.getByRole('button', { name: 'Remove image' })).toHaveCount(0)
  // When
  await chooseImage(page).setInputFiles(photo)
  await positioning(page).getByRole('button', { name: 'Save image' }).click()
  // Then
  await expect(page.getByText('Image saved', { exact: true })).toBeVisible()
  await expectAvatarImage(agentHeader(page), avatarUrl(1))
  await page.getByRole('link', { name: 'Agents', exact: true }).first().click()
  await expectAvatarImage(listed, avatarUrl(1))
  // When
  await navigateChat(page, agentSettings)
  await page.getByRole('button', { name: 'Remove image' }).click()
  // Then
  await expect(page.getByText('Image removed', { exact: true })).toBeVisible()
  await expectAvatarImage(agentHeader(page), builtinAvatarUrl('crab'))
  await expect(page.getByRole('button', { name: 'Remove image' })).toHaveCount(0)
  const path = `/api/avatars/agents/${originalAgent.id}`
  expect(state.writes).toEqual([{ method: 'PUT', path }, { method: 'DELETE', path }])
})

for (const [who, start, shown, names, path] of [
  ['a member', '/app/settings', profile, { current: 'Sun', next: 'Moon' }, '/api/avatars/me/builtin'],
  ['an agent’s creator', agentSettings, agentHeader, { current: 'Crab', next: 'Owl' }, `/api/avatars/agents/${originalAgent.id}/builtin`],
] as const) {
  test(`${who} chooses a built-in avatar with the keyboard, and a refused choice stays to be tried again`, async ({ page }) => {
    // Given
    const state = await prepareAvatars(page)
    state.refuse = () => ({ status: 503, json: { detail: 'Unavailable' } })
    await page.goto(start)
    const picker = page.getByRole('button', { name: 'Choose built-in avatar' })
    const dialog = page.getByRole('dialog', { name: 'Choose built-in avatar' })
    // When they open the list
    await picker.press('Enter')
    // Then it offers all of them, starting at the current one
    await expect(dialog.getByRole('radio')).toHaveCount(20)
    await expect(dialog.getByRole('radio', { name: names.current })).toBeChecked()
    await expect(dialog.getByRole('radio', { name: names.current })).toBeFocused()
    // When the next one is refused
    await page.keyboard.press('ArrowRight')
    await page.keyboard.press('Enter')
    // Then
    await expect(page.getByText('Unable to save the image. Try again.', { exact: true })).toBeVisible()
    await expect(dialog.getByRole('radio', { name: names.next })).toBeChecked()
    // When it is tried again
    state.refuse = () => undefined
    await dialog.getByRole('button', { name: 'Save image' }).click()
    // Then
    await expect(dialog).toHaveCount(0)
    await expect(picker).toBeFocused()
    await expectAvatarImage(shown(page), builtinAvatarUrl(names.next.toLowerCase()))
    expect(state.writes).toEqual([{ method: 'PUT', path }, { method: 'PUT', path }])
  })
}
for (const [name, user, editable] of [
  ['a member with manage access who did not create the agent', originalUser, false],
  ['an organization admin who did not create the agent', { ...originalUser, role: 'org_admin' as const }, true],
] as const) {
  test(`${name} ${editable ? 'can' : 'cannot'} change its picture`, async ({ page }) => {
    // Given
    await prepareAvatars(page, { user, agent: { ...originalAgent, creator_id: replacementUser.id } })
    // When
    await page.goto(agentSettings)
    // Then the picture can be changed exactly where the settings can be saved
    await expect(agentHeader(page)).toBeVisible()
    await expect(page.getByRole('button', { name: 'Save', exact: true })).toHaveCount(editable ? 1 : 0)
    await expect(chooseImage(page)).toHaveCount(editable ? 1 : 0)
    await expect(page.getByRole('button', { name: 'Choose built-in avatar' })).toHaveCount(editable ? 1 : 0)
  })
}
