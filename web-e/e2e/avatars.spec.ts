import { expect, test } from '@playwright/test'

import { avatarUrl, expectAvatarImage, expectAvatarInitials, serveAvatarImages } from './avatar-fixture'
import { originalAgent, originalUser, prepareWorkspace } from './session-fencing-fixture'

test('an address that fails, another site and an empty address show initials, and only this site is asked', async ({ page }) => {
  // Given
  const missing = '/api/avatars/ffffffff-0000-4000-a000-000000000000'
  await prepareWorkspace(page)
  await serveAvatarImages(page)
  await page.route(`**${missing}`, (route) => route.fulfill({ status: 404, json: { detail: 'Avatar not found' } }))
  const agents = [
    ['Loaded agent', avatarUrl(1)], ['Missing picture', missing], ['Other site', 'https://photos.example.test/a.png'], ['Empty address', ''],
  ].map(([name, avatar_url], index) => ({ ...originalAgent, id: `00000000-0000-4000-8000-00000000000${index}`, name, avatar_url }))
  await page.route('**/api/agents/page?*', (route) => route.fulfill({ json: { items: agents, next_cursor: null, has_more: false } }))
  const images: string[] = []
  page.on('request', (request) => { if (request.resourceType() === 'image') images.push(request.url()) })
  // When
  await page.goto('/app/agents')
  // Then
  await expectAvatarImage(page.getByRole('link', { name: /Loaded agent/ }), avatarUrl(1))
  await expectAvatarInitials(page.getByRole('link', { name: /Missing picture/ }), 'MP')
  await expectAvatarInitials(page.getByRole('link', { name: /Other site/ }), 'OS')
  await expectAvatarInitials(page.getByRole('link', { name: /Empty address/ }), 'EA')
  const origin = new URL(page.url()).origin
  expect(images.filter((url) => !url.startsWith('data:') && !url.includes('/nav-icons/')).sort()).toEqual([`${origin}${avatarUrl(1)}`, `${origin}${missing}`])
})

test('the sidebar names the signed-in member beside their picture', async ({ page }) => {
  // Given
  await prepareWorkspace(page)
  await serveAvatarImages(page)
  await page.route('**/api/member/auth/me', (route) => route.fulfill({ json: { ...originalUser, avatar_url: avatarUrl(1) } }))
  // When
  await page.goto('/app/agents')
  // Then
  const sidebar = page.getByRole('complementary')
  await expect(sidebar.getByText(originalUser.display_name, { exact: true })).toBeVisible()
  await expect(sidebar.getByText('original@fencing.test', { exact: true })).toBeVisible()
  await expectAvatarImage(sidebar, avatarUrl(1))
})
