import type { Page } from '@playwright/test'
import { rosterOverscan } from '../src/pages/users-roster-window.ts'
import { test, expect } from './fixtures.ts'
import { syntheticRoster, type SyntheticRoster } from './synthetic-roster.ts'

test.use({ actor: 'org_admin' })

const name = (index: number) => `Member ${String(index + 1).padStart(4, '0')}`
const link = (page: Page, index: number) => page.getByRole('link', { name: `Open ${name(index)}`, exact: true })
// Not a role locator: a modal dialog hides the page behind it from the accessibility tree.
const card = (page: Page, index: number) => page.locator(`main a[aria-label="Open ${name(index)}"]`).locator('xpath=..')
// The card centre is covered by its department editor; open the user from the card's top-left corner.
const openUser = (page: Page, index: number) => link(page, index).click({ position: { x: 12, y: 12 } })
const pageOf = (ids: readonly string[], roster: SyntheticRoster) => Math.floor(roster.users.findIndex((user) => user.id === ids[0]) / roster.pageSize)
/** Roster pages a window may observe: the on-screen rows plus `rosterOverscan` rows on each side. */
function windowPages({ windowRows }: { readonly windowRows: readonly number[] }, roster: SyntheticRoster) {
  const first = Math.max(0, Math.min(...windowRows) - rosterOverscan)
  const last = Math.max(...windowRows) + rosterOverscan
  return Array.from({ length: last - first + 1 }, (_, offset) => Math.floor((first + offset) / roster.pageSize))
}
// Development StrictMode remounts a new roster once, which cancels and repeats its first request: compare distinct cursors.
const walked = (cursors: readonly (string | null)[]) => [...new Set(cursors)]

/**
 * Mounted roster cards in DOM order with their tops relative to the `main` scroller. A row counts as on screen when it
 * or the 16px gap after it intersects the viewport (the window's range includes a row whose trailing gap is visible).
 */
function rosterState(page: Page) {
  return page.evaluate(() => {
    const gap = 16
    const main = document.querySelector('main')
    if (!main) throw new Error('Missing main scroller')
    const view = main.getBoundingClientRect()
    const rows = [...main.querySelectorAll<HTMLAnchorElement>('a[href^="/users/"]')].map((anchor) => {
      const rect = (anchor.parentElement ?? anchor).getBoundingClientRect()
      return { index: Number(anchor.getAttribute('aria-label')?.slice(-4)) - 1, top: rect.top - view.top, bottom: rect.bottom - view.top }
    })
    const visible = rows.filter((row) => row.bottom + gap > 0 && row.top - gap < view.height)
    // With no row on screen (the list starts below the fold) the window is anchored at the nearest row.
    const distance = (row: { readonly top: number; readonly bottom: number }) => Math.max(0, -row.bottom, row.top - view.height)
    const nearest = rows.reduce<(typeof rows)[number] | undefined>((best, row) => best && distance(best) <= distance(row) ? best : row, undefined)
    const windowRows = visible.length ? visible : nearest ? [nearest] : []
    return { mounted: rows.length, visible: visible.length, windowRows: windowRows.map((row) => row.index), rows, first: rows.find((row) => row.top >= 0), scrollTop: main.scrollTop }
  })
}

/** Wait until the scroller and the mounted rows stay unchanged for three animation frames. */
async function settle(page: Page) {
  await page.evaluate(async () => {
    const main = document.querySelector('main')
    if (!main) throw new Error('Missing main scroller')
    const frame = () => new Promise<void>((resolve) => requestAnimationFrame(() => resolve()))
    let last = ''
    for (let stable = 0, frames = 0; stable < 3; frames++) {
      if (frames > 300) throw new Error('Roster did not settle')
      await frame()
      const rows = [...main.querySelectorAll('a[href^="/users/"]')]
      const now = `${main.scrollTop}|${main.scrollHeight}|${rows.length}|${rows[0]?.getAttribute('aria-label')}|${rows[0]?.parentElement?.getBoundingClientRect().top}`
      stable = now === last ? stable + 1 : 0
      last = now
    }
  })
}

async function scrollRoster(page: Page, fraction: number) {
  await page.evaluate((value) => {
    const main = document.querySelector('main')
    if (!main) throw new Error('Missing main scroller')
    main.scrollTop = value * (main.scrollHeight - main.clientHeight)
  }, fraction)
  await settle(page)
  return rosterState(page)
}

/** Put the first row whose top is on screen `offset` px below the scroller top; returns that row. */
async function alignFirstRow(page: Page, offset: number) {
  const { first } = await rosterState(page)
  if (!first) throw new Error('No roster row on screen')
  await page.evaluate((delta) => { document.querySelector('main')?.scrollBy(0, delta) }, first.top - offset)
  await settle(page)
  const aligned = (await rosterState(page)).rows.find((row) => row.index === first.index)
  if (!aligned) throw new Error('Aligned row unmounted')
  return aligned
}

async function loadRoster(page: Page, roster: SyntheticRoster, pages: number) {
  await page.goto('/users')
  await expect(link(page, 0)).toBeVisible()
  const more = page.getByRole('button', { name: 'Load more users' })
  // Wait until each page is applied (every row reports the loaded count): pressing Load more while the previous page
  // is still in flight joins that request instead of asking for the next page.
  for (let loaded = 1; loaded < pages; loaded++) {
    await more.press('Enter')
    await expect(page.locator('main li[aria-setsize]').first()).toHaveAttribute('aria-setsize', String((loaded + 1) * roster.pageSize))
  }
  await settle(page)
}

async function topOf(page: Page, index: number) {
  return (await rosterState(page)).rows.find((row) => row.index === index)?.top
}

function blur(page: Page) {
  return page.evaluate(() => { if (document.activeElement instanceof HTMLElement) document.activeElement.blur() })
}

/** Pixels of the card inside the `main` scroller's viewport (negative when it lies wholly outside). */
function overlap(page: Page, index: number) {
  return card(page, index).evaluate((element) => {
    const view = element.closest('main')?.getBoundingClientRect()
    if (!view) throw new Error('Missing main scroller')
    const box = element.getBoundingClientRect()
    return Math.min(box.bottom, view.bottom) - Math.max(box.top, view.top)
  })
}

async function mainHeight(page: Page) {
  return page.evaluate(() => {
    const main = document.querySelector('main')
    if (!main) throw new Error('Missing main scroller')
    return main.clientHeight
  })
}

test('twenty loaded pages keep mounted rows and live assignment queries inside the window', async ({ page, api }) => {
  test.setTimeout(120_000)
  const roster = api.roster = syntheticRoster()
  await loadRoster(page, roster, 20)
  await expect(page.getByText('All matching users loaded.')).toBeVisible()
  const middle = await scrollRoster(page, 0.5)
  expect(middle.visible).toBeGreaterThan(0)
  expect.soft(middle.mounted, 'mounted rows').toBeLessThanOrEqual(middle.visible + 2 * rosterOverscan)

  // A department delete invalidates the tenant's assignment pages: the pages observed when it lands refetch, and the
  // pages observed afterwards (deleting moves focus to the create form at the top) refetch as they come into view.
  const deletion = Promise.withResolvers<void>()
  roster.gates.set('delete', deletion.promise)
  try {
    await scrollRoster(page, 0)
    await page.getByRole('button', { name: 'Delete Finance', exact: true }).click()
    await page.getByRole('button', { name: 'Delete department', exact: true }).click()
    const before = await scrollRoster(page, 0.5)
    const requested = roster.assignmentRequests.length
    const paged = roster.pageRequests.length
    deletion.resolve()
    await expect(page.getByText('Deleted department “Finance”')).toBeVisible()
    await expect.poll(() => roster.pageRequests.slice(paged).includes('page-19')).toBe(true)
    await expect(page.getByText('Loading users…')).toHaveCount(0)
    await settle(page)
    const after = await rosterState(page)
    // Every page on screen after the delete was invalidated while observed or refetched as it came into view.
    const onScreen = [...new Set(after.windowRows.map((row) => Math.floor(row / roster.pageSize)))]
    expect(onScreen.length).toBeGreaterThan(0)
    await expect.poll(() => onScreen.filter((index) => !roster.assignmentRequests.slice(requested).some((ids) => pageOf(ids, roster) === index)), 'on-screen pages refetched by the delete').toEqual([])
    const observed = new Set([...windowPages(before, roster), ...windowPages(after, roster)])
    const refreshed = roster.assignmentRequests.slice(requested).map((ids) => pageOf(ids, roster))
    expect.soft(refreshed.length, 'assignment pages refetched by the delete').toBeLessThanOrEqual(observed.size)
    expect.soft(refreshed.every((index) => observed.has(index)), 'only observed pages refetch').toBe(true)
    await expect(card(page, after.rows[0]?.index ?? 0).getByRole('checkbox')).toHaveCount(2)
  } finally {
    deletion.resolve()
  }
  // A focused row far above the window stays mounted beside the window's rows.
  await scrollRoster(page, 0)
  await link(page, 1).focus()
  const rows = await scrollRoster(page, 0.5)
  expect(Math.min(...rows.windowRows)).toBeGreaterThan(100)
  // Screen-reader order: real rows are list items in list order, never hidden from assistive technology, and laid
  // out in list order (each row below the one before it in the list, whatever the DOM order).
  const list = page.getByRole('list', { name: 'Company users' })
  await expect(list).toBeVisible()
  const items = await list.evaluate((element) => [...element.children].map((child) => ({
    posinset: Number(child.getAttribute('aria-posinset')), setsize: Number(child.getAttribute('aria-setsize')),
    hidden: child.closest('[aria-hidden="true"]') !== null, tag: child.tagName, top: child.getBoundingClientRect().top,
  })))
  expect(items.every((item) => item.tag === 'LI' && !item.hidden && item.setsize === 1000)).toBe(true)
  expect(items.map((item) => item.posinset)).toContain(2)
  expect(items.map((item) => item.posinset)).toEqual(items.map((item) => item.posinset).toSorted((a, b) => a - b))
  const laidOut = items.toSorted((a, b) => a.posinset - b.posinset)
  expect(laidOut.filter((item, position) => position > 0 && item.top <= (laidOut[position - 1]?.top ?? -Infinity))).toEqual([])
})

test('rows keep their place when every department editor grows', async ({ page, api }) => {
  test.setTimeout(60_000)
  const roster = api.roster = syntheticRoster(4)
  await loadRoster(page, roster, 4)
  const creation = Promise.withResolvers<void>()
  roster.gates.set('create', creation.promise)
  try {
    await scrollRoster(page, 0)
    await page.getByLabel('Department name').fill('Support')
    await page.getByRole('button', { name: 'Create department' }).click()
    await blur(page)
    await scrollRoster(page, 0.6)
    const anchor = await alignFirstRow(page, 8)
    const height = await card(page, anchor.index).evaluate((element) => element.getBoundingClientRect().height)
    creation.resolve()
    await expect(card(page, anchor.index).getByRole('checkbox', { name: 'Support' })).toBeVisible()
    await settle(page)
    expect(await card(page, anchor.index).evaluate((element) => element.getBoundingClientRect().height)).toBeGreaterThan(height)
    expect(Math.abs((await topOf(page, anchor.index) ?? Infinity) - anchor.top)).toBeLessThanOrEqual(1)
  } finally {
    creation.resolve()
  }
})

test('rows holding focus, a pending department save or an open transfer stay mounted far off screen', async ({ page, api }) => {
  test.setTimeout(90_000)
  const roster = api.roster = syntheticRoster(6)
  await loadRoster(page, roster, 6)
  await scrollRoster(page, 0)

  // Focus: the focused control survives scrolling away, and Tab continues into the next row.
  const clear = card(page, 1).getByRole('button', { name: `Clear all departments for ${name(1)}` })
  await clear.focus()
  await card(page, 1).evaluate((element) => { element.dataset.qaPin = 'focus' })
  const away = await scrollRoster(page, 0.9)
  expect(away.rows.find((row) => row.top >= 0)?.index ?? 0).toBeGreaterThan(200)
  expect(await page.evaluate(() => document.querySelector('[data-qa-pin="focus"]')?.isConnected)).toBe(true)
  await expect(clear).toBeFocused()
  expect.soft(away.mounted, 'mounted rows with a focused row pinned').toBeLessThanOrEqual(away.visible + 2 * rosterOverscan + 3)
  await page.keyboard.press('Tab')
  await expect(link(page, 2)).toBeFocused()
  await settle(page)

  // A pending department save keeps its editor mounted while far away, then releases it.
  const save = Promise.withResolvers<void>()
  roster.gates.set('replace', save.promise)
  try {
    await scrollRoster(page, 0)
    const editor = card(page, 4)
    await editor.getByRole('checkbox', { name: 'Finance' }).click()
    await expect(editor.getByRole('status')).toHaveText('Saving departments…')
    await editor.evaluate((element) => { element.dataset.qaPin = 'editor' })
    await blur(page)
    const far = await scrollRoster(page, 0.9)
    expect(await page.evaluate(() => document.querySelector('[data-qa-pin="editor"]')?.isConnected)).toBe(true)
    expect.soft(far.mounted, 'mounted rows with a saving editor pinned').toBeLessThanOrEqual(far.visible + 2 * rosterOverscan + 1)
    await scrollRoster(page, 0)
    expect(await editor.evaluate((element) => element.dataset.qaPin)).toBe('editor')
    await expect(editor.getByRole('status')).toHaveText('Saving departments…')
    save.resolve()
    await expect(editor.getByRole('status')).toHaveText('2 selected')
    await blur(page)
    await scrollRoster(page, 0.9)
    expect.soft(await page.evaluate(() => document.querySelector('[data-qa-pin="editor"]')?.isConnected ?? false), 'a settled editor leaves the window').toBe(false)
  } finally {
    save.resolve()
  }

  // An open transfer dialog keeps its row mounted; closing it returns focus to its trigger.
  await scrollRoster(page, 0)
  const trigger = card(page, 2).getByRole('button', { name: `Transfer agents from ${name(2)}` })
  await trigger.click()
  await expect(page.getByRole('dialog', { name: 'Transfer agents' })).toBeVisible()
  await card(page, 2).evaluate((element) => { element.dataset.qaPin = 'transfer' })
  await scrollRoster(page, 0.9)
  expect(await page.evaluate(() => document.querySelector('[data-qa-pin="transfer"]')?.isConnected)).toBe(true)
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(trigger).toBeFocused()

  // Every mounted row shows its own page's assignments after the window moved around.
  await blur(page)
  await scrollRoster(page, 0.5)
  const mismatched = await page.evaluate((assignments) => [...document.querySelectorAll<HTMLAnchorElement>('main a[href^="/users/"]')].filter((anchor) => {
    const index = Number(anchor.getAttribute('aria-label')?.slice(-4)) - 1
    const checked = [...(anchor.parentElement?.querySelectorAll<HTMLInputElement>('input[type="checkbox"]:checked') ?? [])].map((input) => input.value)
    return JSON.stringify(checked) !== JSON.stringify(assignments[index])
  }).length, roster.users.map((user) => roster.assignments.get(user.id) ?? []))
  expect(mismatched).toBe(0)
})

test('returning from a user lands on that user at the same place, walking only the pages it needs', async ({ page, api }, testInfo) => {
  test.setTimeout(90_000)
  const roster = api.roster = syntheticRoster()
  await loadRoster(page, roster, 16)
  await scrollRoster(page, 0.8)
  const anchor = await alignFirstRow(page, 120)
  const offset = await card(page, anchor.index).evaluate((element) => element.getBoundingClientRect().top)
  const before = roster.pageRequests.length
  await openUser(page, anchor.index)
  await expect(page.getByRole('heading', { level: 1, name: name(anchor.index) })).toBeVisible()
  await page.getByRole('button', { name: 'Back' }).click()
  await expect(card(page, anchor.index)).toBeVisible()
  await expect.poll(async () => Math.abs(await card(page, anchor.index).evaluate((element) => element.getBoundingClientRect().top) - offset)).toBeLessThanOrEqual(1)
  const needed = Math.floor(anchor.index / roster.pageSize)
  expect(walked(roster.pageRequests.slice(before))).toEqual([null, ...Array.from({ length: needed }, (_, index) => `page-${index + 1}`)])
  await page.screenshot({ path: testInfo.outputPath('restore.png') })
})

test('returning after the user is gone walks at most the loaded pages and lands on the top', async ({ page, api }) => {
  test.setTimeout(60_000)
  const roster = api.roster = syntheticRoster(8)
  await loadRoster(page, roster, 5)
  await scrollRoster(page, 0.7)
  const anchor = await alignFirstRow(page, 120)
  const before = roster.pageRequests.length
  await openUser(page, anchor.index)
  await expect(page.getByRole('heading', { level: 1, name: name(anchor.index) })).toBeVisible()
  roster.users = roster.users.filter((_, index) => index !== anchor.index)
  await page.getByRole('button', { name: 'Back' }).click()
  // Five recorded pages are walked again (the removed user shifts every later row up by one), then the walk stops.
  await expect(page.locator('main li[aria-setsize]').first()).toHaveAttribute('aria-setsize', String(5 * roster.pageSize))
  await settle(page)
  expect(walked(roster.pageRequests.slice(before))).toEqual([null, 'page-1', 'page-2', 'page-3', 'page-4'])
  expect((await rosterState(page)).scrollTop).toBe(0)
})

test('a page that fails while returning waits for Retry users, then the walk lands on the user', async ({ page, api }) => {
  test.setTimeout(90_000)
  const roster = api.roster = syntheticRoster(8)
  await loadRoster(page, roster, 6)
  await scrollRoster(page, 0.8)
  const anchor = await alignFirstRow(page, 120)
  expect(Math.floor(anchor.index / roster.pageSize)).toBeGreaterThan(2)
  const offset = await card(page, anchor.index).evaluate((element) => element.getBoundingClientRect().top)
  await openUser(page, anchor.index)
  await expect(page.getByRole('heading', { level: 1, name: name(anchor.index) })).toBeVisible()
  roster.failingPages.add('page-2')
  const before = roster.pageRequests.length
  const failed = () => roster.pageRequests.slice(before).filter((cursor) => cursor === 'page-2').length
  await page.getByRole('button', { name: 'Back' }).click()
  const retry = page.getByRole('button', { name: 'Retry users' })
  await expect(retry).toBeEnabled()
  await settle(page)
  // The failed page is not requested again on its own: the walk waits for the operator.
  expect(failed(), 'automatic requests for the failed page').toBe(1)
  roster.failingPages.clear()
  await retry.click({ timeout: 10_000 })
  await expect.poll(async () => Math.abs(await card(page, anchor.index).evaluate((element) => element.getBoundingClientRect().top) - offset)).toBeLessThanOrEqual(1)
  expect(failed(), 'requests for the failed page: the failure and the manual retry').toBe(2)
})

test('returning in a shorter viewport lands the user inside it', async ({ page, api }) => {
  test.setTimeout(90_000)
  const roster = api.roster = syntheticRoster(8)
  await loadRoster(page, roster, 6)
  await scrollRoster(page, 0.6)
  // Leave from a card low in the viewport, then come back with the viewport cut to 55% of its height.
  const anchor = await alignFirstRow(page, Math.round(await mainHeight(page) * 0.8))
  const viewport = page.viewportSize()
  if (!viewport) throw new Error('Missing viewport')
  await openUser(page, anchor.index)
  await expect(page.getByRole('heading', { level: 1, name: name(anchor.index) })).toBeVisible()
  await page.setViewportSize({ width: viewport.width, height: Math.round(viewport.height * 0.55) })
  await page.getByRole('button', { name: 'Back' }).click()
  await expect(card(page, anchor.index)).toBeVisible()
  await expect.poll(() => overlap(page, anchor.index), 'card pixels inside the shorter viewport').toBeGreaterThan(0)
  await settle(page)
  expect(await overlap(page, anchor.index)).toBeGreaterThan(0)
})

test('a distant page whose assignments failed keeps its Retry usable until a retry loads it', async ({ page, api }) => {
  test.setTimeout(90_000)
  const roster = api.roster = syntheticRoster(8)
  // Page 7's assignments fail (its first load and the client's one retry) until repaired.
  for (const user of roster.users.slice(6 * roster.pageSize, 7 * roster.pageSize)) roster.failingAssignments.add(user.id)
  await loadRoster(page, roster, 8)
  const there = await scrollRoster(page, 6.5 / 8)
  expect(there.windowRows.every((row) => Math.floor(row / roster.pageSize) === 6)).toBe(true)
  const retry = page.getByRole('button', { name: 'Retry', exact: true })
  await expect(retry).toBeAttached()
  await expect(card(page, there.windowRows[0] ?? 0).getByRole('status')).toHaveText('Departments unavailable')
  // The Retry sits above the roster: scrolling up to it moves the window far away from the failed page.
  await retry.scrollIntoViewIfNeeded({ timeout: 10_000 })
  await settle(page)
  expect((await rosterState(page)).windowRows.every((row) => Math.floor(row / roster.pageSize) < 6)).toBe(true)
  await expect(retry, 'Retry once scrolled into view').toBeVisible()
  roster.failingAssignments.clear()
  const requested = roster.assignmentRequests.length
  await retry.click({ timeout: 10_000 })
  await expect(retry).toHaveCount(0)
  const retried = () => roster.assignmentRequests.slice(requested).filter((ids) => pageOf(ids, roster) === 6).length
  expect(retried()).toBe(1)
  const back = await scrollRoster(page, 6.5 / 8)
  await expect(card(page, back.windowRows[0] ?? 0).getByRole('status')).toHaveText('1 selected')
  // One retry loaded the page; coming back to it uses that load.
  expect(retried(), 'requests for the failed page since the retry').toBe(1)
})

test.describe('as a platform admin', () => {
  test.use({ actor: 'platform_admin' })
  const adminName = (index: number) => `Platform Admin ${String(index + 1).padStart(2, '0')}`
  const adminCard = (page: Page, index: number) => page.locator(`main a[aria-label="Open ${adminName(index)}"]`).locator('xpath=..')
  const adminTop = (page: Page, index: number) => adminCard(page, index).evaluate((element) => element.getBoundingClientRect().top)

  test('a restored platform admin keeps its place when the company rows arrive after it', async ({ page, api }) => {
    test.setTimeout(60_000)
    const roster = api.roster = syntheticRoster(2)
    roster.platformAdmins = Array.from({ length: 12 }, (_, index) => ({
      id: `77777777-7777-4777-8777-${String(index + 1).padStart(12, '0')}`, email: `admin${index + 1}@example.test`,
      display_name: adminName(index), role: 'platform_admin', is_active: true, is_genesis: false, created_at: '2026-11-01T00:00:00Z',
    }))
    await page.goto('/users')
    await expect(link(page, 0)).toBeVisible()
    await adminCard(page, 9).evaluate((element) => {
      const main = element.closest('main')
      if (!main) throw new Error('Missing main scroller')
      main.scrollTop += element.getBoundingClientRect().top - main.getBoundingClientRect().top - 120
    })
    await settle(page)
    const offset = await adminTop(page, 9)
    const rows = Promise.withResolvers<void>()
    roster.gates.set('page', rows.promise)
    try {
      await page.getByRole('link', { name: `Open ${adminName(9)}`, exact: true }).click({ position: { x: 12, y: 12 } })
      await expect(page.getByRole('heading', { level: 1, name: adminName(9) })).toBeVisible()
      await page.getByRole('button', { name: 'Back' }).click()
      // The cached platform admins are placed first; the company roster is still held.
      await expect.poll(async () => Math.abs(await adminTop(page, 9) - offset)).toBeLessThanOrEqual(1)
      await expect(link(page, 0)).toHaveCount(0)
      roster.gates.delete('page')
      rows.resolve()
      await expect(link(page, 0)).toBeAttached()
      await settle(page)
      expect(Math.abs(await adminTop(page, 9) - offset), 'platform admin moved by the company rows').toBeLessThanOrEqual(1)
    } finally {
      rows.resolve()
    }
  })

  test('picking another company while returning retires the restore for good', async ({ page, api }) => {
    test.setTimeout(90_000)
    const roster = api.roster = syntheticRoster(6)
    const [first, second] = roster.companies
    if (!first || !second) throw new Error('Missing companies')
    await loadRoster(page, roster, 5)
    await scrollRoster(page, 0.9)
    const anchor = await alignFirstRow(page, 120)
    expect(Math.floor(anchor.index / roster.pageSize)).toBeGreaterThan(1)
    await openUser(page, anchor.index)
    await expect(page.getByRole('heading', { level: 1, name: name(anchor.index) })).toBeVisible()
    const held = Promise.withResolvers<void>()
    const lookup = Promise.withResolvers<void>()
    roster.gates.set('page', held.promise)
    roster.lookups.set(second.id, lookup.promise)
    try {
      const before = roster.pageRequests.length
      await page.getByRole('button', { name: 'Back' }).click()
      // The walk back to the row is held at its first page.
      await expect.poll(() => roster.pageRequests.length).toBeGreaterThan(before)
      const picker = page.getByRole('combobox', { name: 'Company' })
      // The second company's lookup is held, so for a while there is no company at all; then the first is picked again.
      await picker.selectOption(second.id)
      const switched = roster.pageRequests.length
      await picker.selectOption(first.id)
      roster.gates.delete('page')
      held.resolve()
      await expect(link(page, 0)).toBeVisible()
      await settle(page)
      expect(walked(roster.pageRequests.slice(switched)), 'pages requested after picking the first company again').toEqual([null])
      await expect(card(page, anchor.index)).toHaveCount(0)
    } finally {
      held.resolve()
      lookup.resolve()
    }
  })
})
