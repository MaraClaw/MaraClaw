import { expect, test, type Page, type Request } from '@playwright/test'

import { avatarUrl, expectAvatarImage, expectAvatarInitials, serveAvatarImages } from './avatar-fixture'
import { gap, okrAgentId, prepareOutreach, previewPath, previewSize } from './okr-outreach-fixture'
import { originalToken, replacementToken, writeFromOtherTab } from './session-fencing-fixture'

const nudge = (page: Page) => page.getByRole('button', { name: 'Nudge missing OKRs', exact: true })
const sync = (page: Page) => page.getByRole('button', { name: 'Sync relationships', exact: true })
const tracked = (count: number) => `${count} tracked members without an OKR this period.`
/** The names listed under the buttons: the preview, never the audience. */
const listed = (page: Page) => page.locator('section').filter({ has: nudge(page) }).getByRole('listitem')
const roster = (size: number) => Array.from({ length: size }, (_, index) => gap(`Member ${String(index + 1).padStart(2, '0')}`, index % 2 ? 'user' : 'agent'))
const unexpectedNudge = () => ({ status: 500, json: { detail: 'No nudge was expected' } })
const synced = { json: { status: 'synced', okr_agent_id: okrAgentId } }

for (const width of [390, 1440]) {
  test(`a roster larger than the preview is one bounded read that counts everyone and lists twenty, at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 })
    const state = await prepareOutreach(page, unexpectedNudge)
    await serveAvatarImages(page)
    state.gaps = [gap('Member 01', 'agent', avatarUrl(9)), ...roster(57).slice(1)]

    await page.goto('/app/okr')

    await expect(page.getByText(tracked(57))).toBeVisible()
    await expect(listed(page)).toHaveCount(previewSize)
    await expect(listed(page).first()).toContainText('Member 01')
    await expectAvatarImage(listed(page).first(), avatarUrl(9))
    await expectAvatarInitials(listed(page).last(), 'M2')
    await expect(listed(page).last()).toContainText('Member 20')
    await expect(page.getByText('Member 21')).toHaveCount(0)
    await state.beacon()
    expect(state.calls).toEqual([`GET ${previewPath}`, 'beacon'])
    expect(state.violations).toEqual([])
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    await page.locator('section').filter({ has: nudge(page) }).scrollIntoViewIfNeeded()
    await page.screenshot({ path: testInfo.outputPath(`gap-preview-${width}.png`) })
  })
}

for (const [name, options] of [
  ['a member who is not an org admin', { role: 'member' }],
  ['an org admin whose company has OKR disabled', { role: 'org_admin', enabled: false }],
] as const) {
  test(`${name} never reads the preview or the roster`, async ({ page }) => {
    const state = await prepareOutreach(page, unexpectedNudge, options)

    await page.goto('/app/okr')

    await expect(page.getByRole('heading', { name: 'Company reports' })).toBeVisible()
    await expect(page.getByText('enabled' in options ? 'Disabled' : 'Enabled', { exact: true })).toBeVisible()
    await expect(nudge(page)).toHaveCount(0)
    await state.beacon()
    expect(state.calls).toEqual(['beacon'])
    expect(state.violations).toEqual([])
  })
}

test('a nudge with a roster larger than the preview names no one and reports the whole audience', async ({ page }) => {
  const state = await prepareOutreach(page, (current) => ({
    json: { status: 'accepted', message: 'Triggered', okr_agent_id: okrAgentId, members_count: current.gaps.length },
  }))
  state.gaps = roster(57)
  await page.goto('/app/okr')
  await expect(page.getByText(tracked(57))).toBeVisible()

  await nudge(page).click()

  await expect(page.getByText('Outreach accepted. Members to contact: 57.')).toBeVisible()
  expect(state.nudged).toEqual([null])
  await expect.poll(() => state.reads).toBe(2)
  await expect(page.getByText(tracked(57))).toBeVisible()
  await expect(listed(page)).toHaveCount(previewSize)
  expect(state.violations).toEqual([])
})

test('syncing relationships refreshes the preview, and a failed sync leaves it as it was', async ({ page }) => {
  const state = await prepareOutreach(page, unexpectedNudge, {
    sync: (current) => {
      if (current.syncs > 1) return { status: 500, json: { detail: 'Sync broke' } }
      // Di Park was added to the OKR agent's relationships.
      current.gaps = [...current.gaps, gap('Di Park', 'user')]
      return synced
    },
  })
  await page.goto('/app/okr')
  await expect(page.getByText(tracked(3))).toBeVisible()

  await sync(page).click()

  await expect(page.getByText('Relationships synced')).toBeVisible()
  await expect(page.getByText(tracked(4))).toBeVisible()
  await expect(listed(page).filter({ hasText: 'Di Park' })).toBeVisible()
  expect(state.calls).toEqual([`GET ${previewPath}`, 'POST /api/okr/sync-relationships', `GET ${previewPath}`])

  await sync(page).click()

  await expect(page.locator('[data-sonner-toast]').filter({ hasText: 'Sync failed' })).toBeVisible()
  await state.beacon()
  expect(state.calls.slice(3)).toEqual(['POST /api/okr/sync-relationships', 'beacon'])
  await expect(page.getByText(tracked(4))).toBeVisible()
  expect(state.violations).toEqual([])
})

for (const [name, answer, message] of [
  ['fails', { status: 500, json: { detail: 'boom' } }, 'Unable to load members without OKRs. Try again.'],
  ['lists more names than the preview allows', {
    json: { total: 40, members_without_okr: roster(previewSize + 1), last_outreach_error: null },
  }, 'Unable to load members without OKRs. Try again.'],
] as const) {
  test(`a preview that ${name} is reported and never drawn as a count`, async ({ page }) => {
    const state = await prepareOutreach(page, unexpectedNudge)
    state.preview = answer

    await page.goto('/app/okr')

    await expect(page.locator('[data-sonner-toast]').filter({ hasText: message })).toBeVisible()
    await expect(page.getByText(/tracked members without an OKR/)).toHaveCount(0)
    await expect(listed(page)).toHaveCount(0)
  })
}

test('a preview read held across a session replacement never paints the retired session\'s names', async ({ page }) => {
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  const state = await prepareOutreach(page, unexpectedNudge)
  state.hold = async (read) => {
    if (read !== 1) return
    requested.resolve()
    await release.promise
  }
  const retiredRead = (request: Request) => new URL(request.url()).pathname === previewPath && request.headers().authorization === `Bearer ${originalToken}`
  const settled = new Promise<void>((resolve) => {
    const done = (request: Request) => { if (retiredRead(request)) resolve() }
    page.on('requestfinished', done)
    page.on('requestfailed', done)
  })
  await page.goto('/app/okr')
  try {
    await requested.promise
    // The replacement session belongs to a company with one person missing an OKR.
    state.gaps = [gap('Dee Wu', 'user')]
    await writeFromOtherTab(page, replacementToken)
    await expect(page.getByText(tracked(1))).toBeVisible()
    await expect(listed(page).filter({ hasText: 'Dee Wu' })).toBeVisible()
    release.resolve()
    await settled

    await expect(page.getByText(tracked(1))).toBeVisible()
    await expect(page.getByRole('listitem').filter({ hasText: 'Ada Bot' })).toHaveCount(0)
    expect(state.reads).toBe(2)
  } finally { release.resolve() }
})
