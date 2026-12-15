import { expect, test, type Page, type TestInfo } from '@playwright/test'

import { okrAgentId, prepareOutreach } from './okr-outreach-fixture'
import { replacementToken, writeFromOtherTab } from './session-fencing-fixture'

const accepted = (count: number) => ({ json: { status: 'accepted', message: 'Triggered', okr_agent_id: okrAgentId, members_count: count } })
const noAction = { json: { status: 'no_action', message: 'Nothing to do', okr_agent_id: okrAgentId } }
const nudge = (page: Page) => page.getByRole('button', { name: 'Nudge missing OKRs', exact: true })
const tracked = (count: number) => `${count} tracked members without an OKR this period.`

/** How a paragraph sits in its own box: how far its text spills sideways, and the most characters on one rendered line. */
function fit(element: Element) {
  const lines = new Map<number, number>()
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT)
  const range = document.createRange()
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    for (let index = 0; index < (node.textContent ?? '').length; index++) {
      range.setStart(node, index)
      range.setEnd(node, index + 1)
      const box = range.getBoundingClientRect()
      if (box.width > 0) lines.set(Math.round(box.top), (lines.get(Math.round(box.top)) ?? 0) + 1)
    }
  }
  return { overflow: element.scrollWidth - element.clientWidth, longestLine: Math.max(...lines.values()) }
}
/** The nudge section scrolled into the viewport, so the feedback under the buttons is on the capture. */
async function captureNudge(page: Page, testInfo: TestInfo, name: string, width: number) {
  await page.locator('section').filter({ has: nudge(page) }).scrollIntoViewIfNeeded()
  await page.screenshot({ path: testInfo.outputPath(`${name}-${width}.png`) })
}

export function registerOkrOutreachTests() {
  for (const width of [390, 1440]) {
    test(`an accepted nudge reports the engine's count and refreshes a list that changed, at ${width}px`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 900 })
      const state = await prepareOutreach(page, (current) => {
        // Bo Chen set an objective after the admin opened the list.
        current.gaps = current.gaps.filter((member) => member.display_name !== 'Bo Chen')
        return accepted(current.gaps.length)
      })
      await page.goto('/app/okr')
      await expect(page.getByText(tracked(3))).toBeVisible()

      await nudge(page).click()

      await expect(page.getByText('Outreach accepted. Members to contact: 2.')).toBeVisible()
      await expect(page.getByText(tracked(2))).toBeVisible()
      await expect(page.getByRole('listitem').filter({ hasText: 'Bo Chen' })).toHaveCount(0)
      await expect(page.getByRole('listitem').filter({ hasText: 'Cy Young' })).toBeVisible()
      await expect(nudge(page)).not.toHaveAttribute('aria-disabled', 'true')
      expect(state.posts).toBe(1)
      await captureNudge(page, testInfo, 'nudge-accepted', width)
    })

    test(`a nudge with nobody new to contact reports no work without claiming everyone has an OKR, at ${width}px`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 900 })
      await prepareOutreach(page, () => noAction)
      await page.goto('/app/okr')
      await expect(page.getByText(tracked(3))).toBeVisible()

      await nudge(page).click()

      await expect(page.getByText('Nobody to contact. No new reminders were queued.')).toBeVisible()
      await expect(page.getByText(/already has an OKR/)).toHaveCount(0)
      await expect(page.getByText(/Outreach accepted/)).toHaveCount(0)
      // no_action says nothing new was sent; the members still without an OKR stay listed.
      await expect(page.getByText(tracked(3))).toBeVisible()
      for (const name of ['Ada Bot', 'Bo Chen', 'Cy Young']) await expect(page.getByRole('listitem').filter({ hasText: name })).toBeVisible()
      await expect(nudge(page)).not.toHaveAttribute('aria-disabled', 'true')
      await captureNudge(page, testInfo, 'nudge-no-action', width)
    })

    test(`a failed nudge says so and can be tried again, at ${width}px`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 900 })
      const state = await prepareOutreach(page, (current) => current.posts === 1 ? { status: 500, json: { detail: 'boom' } } : accepted(3))
      await page.goto('/app/okr')
      await expect(page.getByText(tracked(3))).toBeVisible()

      await nudge(page).click()

      const failure = page.getByRole('alert').filter({ hasText: 'Outreach failed' })
      await expect(failure).toBeVisible()
      await expect(page.getByText(/Outreach accepted/)).toHaveCount(0)
      await expect(nudge(page)).not.toHaveAttribute('aria-disabled', 'true')
      await captureNudge(page, testInfo, 'nudge-failed', width)
      await nudge(page).click()
      await expect(page.getByText('Outreach accepted. Members to contact: 3.')).toBeVisible()
      await expect(failure).toHaveCount(0)
      expect(state.posts).toBe(2)
    })

    test(`a failure the engine recorded is shown with the member list, at ${width}px`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 900 })
      const state = await prepareOutreach(page, () => accepted(3))
      state.failure = { message: 'The OKR agent could not reach Ada Bot.', timestamp: '2026-12-14T08:30:00+00:00', is_read: false }
      await page.goto('/app/okr')

      await expect(page.getByText(/The last outreach did not finish/)).toContainText('The OKR agent could not reach Ada Bot.')
      await expect(page.getByText(tracked(3))).toBeVisible()
      await captureNudge(page, testInfo, 'nudge-recorded-failure', width)
    })

    test(`long failure text wraps inside its paragraph with under 80 characters a line, at ${width}px`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 900 })
      const unbroken = 'ada_bot_'.repeat(20)
      const state = await prepareOutreach(page, () => ({ status: 409, json: { detail: `Outreach blocked: ${unbroken}` } }))
      state.failure = { message: `The OKR agent could not reach ${unbroken}`, timestamp: '2026-12-14T08:30:00+00:00', is_read: false }
      await page.goto('/app/okr')
      await expect(page.getByText(tracked(3))).toBeVisible()

      await nudge(page).click()

      for (const paragraph of [page.getByRole('alert').filter({ hasText: 'Outreach blocked' }), page.getByText(/The last outreach did not finish/)]) {
        await expect(paragraph).toBeVisible()
        const { overflow, longestLine } = await paragraph.evaluate(fit)
        expect.soft(overflow, 'text spills past the paragraph').toBeLessThanOrEqual(0)
        expect.soft(longestLine, 'a line holds 80 characters or more').toBeLessThan(80)
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
      await captureNudge(page, testInfo, 'nudge-long-failure', width)
    })
  }

  test('a second click while the first request is pending sends nothing and the button works again afterwards', async ({ page }) => {
    const requested = Promise.withResolvers<void>()
    const release = Promise.withResolvers<void>()
    const state = await prepareOutreach(page, async () => {
      requested.resolve()
      await release.promise
      return accepted(3)
    })
    await page.goto('/app/okr')
    await expect(page.getByText(tracked(3))).toBeVisible()
    try {
      await nudge(page).dblclick()
      await requested.promise
      await expect(nudge(page)).toHaveAttribute('aria-disabled', 'true')
      await nudge(page).click({ force: true })
      await page.keyboard.press('Enter')
      release.resolve()

      await expect(page.getByText('Outreach accepted. Members to contact: 3.')).toBeVisible()
      expect(state.posts).toBe(1)
      await expect(nudge(page)).not.toHaveAttribute('aria-disabled', 'true')
      await nudge(page).click()
      await expect.poll(() => state.posts).toBe(2)
    } finally { release.resolve() }
  })

  test('feedback for a nudge sent in a retired session never reaches the next session', async ({ page }) => {
    const requested = Promise.withResolvers<void>()
    const release = Promise.withResolvers<void>()
    const state = await prepareOutreach(page, async () => {
      requested.resolve()
      await release.promise
      return accepted(3)
    })
    await page.goto('/app/okr')
    await expect(page.getByText(tracked(3))).toBeVisible()
    try {
      await nudge(page).click()
      await requested.promise
      await writeFromOtherTab(page, replacementToken)
      // The replacement session's workspace reads the member list itself: the first read was the retired session's.
      await expect.poll(() => state.reads).toBe(2)
      const finished = page.waitForEvent('requestfinished', { predicate: (request) => request.method() === 'POST' && new URL(request.url()).pathname === '/api/okr/trigger-member-outreach' })
      release.resolve()
      await finished

      await expect(page.getByText(/Outreach accepted/)).toHaveCount(0)
      await expect(page.locator('[data-sonner-toast]')).toHaveCount(0)
      await expect(nudge(page)).not.toHaveAttribute('aria-disabled', 'true')
      await nudge(page).click()
      await expect(page.getByText('Outreach accepted. Members to contact: 3.')).toBeVisible()
      expect(state.posts).toBe(2)
    } finally { release.resolve() }
  })
}
