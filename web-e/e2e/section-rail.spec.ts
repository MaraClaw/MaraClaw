import { expect, test, type Locator } from '@playwright/test'

import { prepareChat } from './chat-identity-fixture'
import { prepareDirectory } from './directory-fixture'
import { originalAgent } from './session-fencing-fixture'

const agentPath = (section: string) => `/app/agents/${originalAgent.id}/${section}`

/** Labels of the items the rail shows whole, in order. */
const shownItems = (rail: Locator) => rail.evaluate((nav) => {
  const bounds = nav.getBoundingClientRect()
  return [...nav.querySelectorAll('a, button')].filter((item) => {
    const box = item.getBoundingClientRect()
    return box.left >= bounds.left - 1 && box.right <= bounds.right + 1
      && box.top >= bounds.top - 1 && box.bottom <= bounds.bottom + 1
  }).map((item) => item.textContent)
})

test.describe('on a phone', () => {
  test.use({ viewport: { width: 390, height: 844 } })

  for (const { section, shown } of [
    { section: 'chat', shown: ['Chat', 'Files', 'Skills', 'Tools'] },
    { section: 'settings', shown: ['People', 'Access', 'Pages', 'Settings'] },
  ]) {
    test(`agent sections show several items at once, with ${section} in view`, async ({ page }) => {
      await prepareChat(page)
      await page.route('**/api/agent-deletion-requests?*', (route) => route.fulfill({ json: { items: [], next_cursor: null } }))

      await page.goto(agentPath(section))

      const rail = page.getByRole('navigation', { name: 'Agent sections', exact: true })
      await expect(rail.locator('[aria-current="page"]')).toHaveCount(1)
      await expect.poll(() => shownItems(rail)).toEqual(shown)
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    })
  }

  test('directory shows both sections', async ({ page }) => {
    await prepareDirectory(page)

    await page.goto('/app/directory')

    const rail = page.getByRole('navigation', { name: 'Directory sections', exact: true })
    await expect(rail.getByRole('button', { name: 'People', exact: true })).toHaveAttribute('aria-current', 'true')
    await expect.poll(() => shownItems(rail)).toEqual(['People', 'Departments'])
  })
})

test('a short desktop window opens with the current agent section in view', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 600 })
  await prepareChat(page)
  await page.route('**/api/agent-deletion-requests?*', (route) => route.fulfill({ json: { items: [], next_cursor: null } }))

  await page.goto(agentPath('settings'))

  const rail = page.getByRole('navigation', { name: 'Agent sections', exact: true })
  await expect(rail.locator('[aria-current="page"]')).toHaveText('Settings')
  await expect.poll(() => shownItems(rail)).toContain('Settings')
})