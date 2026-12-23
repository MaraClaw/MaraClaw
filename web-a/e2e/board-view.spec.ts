import type { Locator, Page } from '@playwright/test'

import { alina, boardView, columnId, holdMentionSearch, isVersionRead, nextPoll, roadmap, ticket, ticketGuid, ticketPageReads, tickets } from './board-view-fixture.ts'
import { test, expect } from './fixtures.ts'
import type { BoardCall } from './synthetic-boards.ts'

const boardUrl = `/boards/${roadmap.id}`
const board = (page: Page) => page.getByRole('region', { name: 'Board columns' })
const column = (page: Page, name: string) => board(page).getByRole('listitem').filter({ has: page.getByRole('heading', { name, exact: true, level: 2 }) })
const card = (scope: Locator, title: string) => scope.locator('[data-ticket-card]').filter({ hasText: title })
const moveButton = (scope: Locator, title: string) => scope.getByRole('button', { name: `Move "${title}" to…` })
const moves = (calls: readonly BoardCall[]) => calls.filter((call) => call.method === 'POST' && call.path.endsWith('/move')).map((call) => call.body)
const writes = (calls: readonly BoardCall[]) => calls.filter((call) => call.method !== 'GET')
const announced = (page: Page, text: string) => page.getByRole('status').filter({ hasText: text })

const brief = ticket(1, columnId(1), 'Write the brief')
const review = ticket(2, columnId(1), 'Review the brief')
const ship = ticket(3, columnId(2), 'Ship it')

test.use({ actor: 'org_admin' })

test('the Open link of a board in the list opens its columns', async ({ page, api }) => {
  const view = boardView([brief, ship])
  api.boards = view.boards
  await page.goto('/boards')
  await page.getByRole('link', { name: `Open ${roadmap.name}`, exact: true }).click()
  await expect(page).toHaveURL(boardUrl)
  await expect(page.getByRole('heading', { name: roadmap.name, level: 1, exact: true })).toBeVisible()
  await expect(card(column(page, 'To do'), 'Write the brief')).toBeVisible()
  await expect(card(column(page, 'Doing'), 'Ship it')).toBeVisible()
  await expect(column(page, 'Done').getByText('No tickets in this column yet.')).toBeVisible()
  await expect(page.getByRole('link', { name: 'Boards', exact: true })).toHaveAttribute('aria-current', 'page')
})

test('S14.1 a card moves to another column from the keyboard, the result is announced and focus stays on the card', async ({ page, api }) => {
  const { boards, calls } = boardView([brief, review, ship])
  api.boards = boards
  await page.goto(boardUrl)
  const todo = column(page, 'To do')
  const doing = column(page, 'Doing')
  await expect(card(doing, 'Ship it')).toBeVisible()

  await card(todo, 'Write the brief').getByRole('button', { name: 'Write the brief', exact: true }).focus()
  await page.keyboard.press('Tab')
  await expect(moveButton(todo, 'Write the brief')).toBeFocused()
  await page.keyboard.press('Enter')
  const menu = page.getByRole('menu', { name: 'Move "Write the brief"' })
  await expect(menu.getByRole('menuitem')).toHaveText(['Move to Doing', 'Move to Done', 'Move down', 'Move to bottom'])
  await expect(menu.getByRole('menuitem', { name: 'Move to Doing' })).toBeFocused()
  await page.keyboard.press('Enter')

  await expect.poll(() => moves(calls)).toEqual([{ to_column_id: columnId(2), after_id: ticketGuid(3), expected_version: 1 }])
  await expect(announced(page, 'Moved "Write the brief" to Doing, position 2 of 2')).toBeAttached()
  await expect(card(doing, 'Write the brief')).toBeVisible()
  await expect(card(todo, 'Write the brief')).toHaveCount(0)
  await expect(moveButton(doing, 'Write the brief')).toBeFocused()

  // Inside a column the menu moves the card up, down, to the top or to the bottom; the version comes from the last answer.
  await page.keyboard.press('Enter')
  await expect(page.getByRole('menu').getByRole('menuitem')).toHaveText(['Move to To do', 'Move to Done', 'Move up', 'Move to top'])
  await page.getByRole('menuitem', { name: 'Move to top' }).click()
  await expect.poll(() => moves(calls).at(-1)).toEqual({ to_column_id: columnId(2), after_id: null, expected_version: 2 })
  await expect(announced(page, 'Moved "Write the brief" to Doing, position 1 of 2')).toBeAttached()
  await expect(moveButton(doing, 'Write the brief')).toBeFocused()
  await expect(doing.locator('[data-ticket-card]')).toHaveText([/Write the brief/, /Ship it/])
})

test('S14.1 a card dragged to another column shows a drop line while hovering, drops with its neighbour and version, and stays after a reload', async ({ page, api }) => {
  const { boards, calls } = boardView([brief, review, ship])
  api.boards = boards
  await page.goto(boardUrl)
  const todo = column(page, 'To do')
  const doing = column(page, 'Doing')
  await expect(card(doing, 'Ship it')).toBeVisible()

  const grip = await card(todo, 'Write the brief').locator('[data-ticket-grip]').boundingBox()
  const list = await doing.locator('[data-ticket-list]').boundingBox()
  if (grip === null || list === null) throw new Error('the card and the column are on screen')
  await expect(doing.locator('[data-drop-line]')).toHaveCount(0)
  await page.mouse.move(grip.x + grip.width / 2, grip.y + grip.height / 2)
  await page.mouse.down()
  await page.mouse.move(list.x + 60, list.y + 200, { steps: 8 })
  await expect(doing.locator('[data-drop-line]')).toBeVisible()
  expect(moves(calls)).toEqual([])
  await page.mouse.up()

  await expect.poll(() => moves(calls)).toEqual([{ to_column_id: columnId(2), after_id: ticketGuid(3), expected_version: 1 }])
  await expect(doing.locator('[data-drop-line]')).toHaveCount(0)
  await expect(doing.locator('[data-ticket-card]')).toHaveText([/Ship it/, /Write the brief/])

  await page.reload()
  await expect(card(column(page, 'Doing'), 'Write the brief')).toBeVisible()
  await expect(column(page, 'Doing').locator('[data-ticket-card]')).toHaveText([/Ship it/, /Write the brief/])
  await expect(card(column(page, 'To do'), 'Write the brief')).toHaveCount(0)
})

test('S14.1 a column of 1,000 tickets keeps at most 40 cards on the page at the top, in the middle and at the end', async ({ page, api }) => {
  const { boards, calls } = boardView(tickets(1000, columnId(1)))
  api.boards = boards
  // React StrictMode (on in the dev server this suite runs against) mounts a column twice and abandons the first read of its first page: only reads the page did not abandon are counted.
  const abandoned: string[] = []
  page.on('requestfailed', (request) => {
    if (request.failure()?.errorText === 'net::ERR_ABORTED' && request.url().includes(`/columns/${columnId(1)}/tickets`)) abandoned.push(request.url())
  })
  const reads = () => ticketPageReads(calls).length - abandoned.length
  await page.goto(boardUrl)
  const list = column(page, 'To do').locator('[data-ticket-list]')
  const mounted = () => page.locator('[data-ticket-card]').count()
  const scrollTo = (fraction: number) => list.evaluate((element, at) => { element.scrollTop = (element.scrollHeight - element.clientHeight) * at }, fraction)

  await expect(card(list, 'Task 0001')).toBeVisible()
  expect(await mounted()).toBeLessThanOrEqual(40)

  // Scrolling to the end pages in all 1,000 tickets, 50 at a time.
  for (let seen = reads(); seen < 20; seen = reads()) {
    await scrollTo(1)
    await expect.poll(reads).toBeGreaterThan(seen)
  }
  // The last page may still be rendering when the loop ends: scroll again with every check.
  await expect.poll(async () => { await scrollTo(1); return card(list, 'Task 1000').count() }).toBe(1)
  expect(reads()).toBe(20)
  expect(ticketPageReads(calls).map((call) => call.query.get('cursor')).filter((cursor) => cursor !== null)).toEqual(Array.from({ length: 19 }, (_, index) => `o/${(index + 1) * 50}`))
  expect(await mounted()).toBeLessThanOrEqual(40)

  await scrollTo(0.5)
  await expect.poll(async () => (await mounted()) > 0 && (await card(list, 'Task 0001').count()) === 0).toBe(true)
  expect(await mounted()).toBeLessThanOrEqual(40)
  expect(await mounted()).toBeGreaterThan(3)

  await scrollTo(0)
  await expect(card(list, 'Task 0001')).toBeVisible()
  expect(await mounted()).toBeLessThanOrEqual(40)
})

test('S14.1 an idle board sends nothing but the version read', async ({ page, api }) => {
  await page.clock.install()
  const { boards, calls } = boardView([brief, review, ship])
  api.boards = boards
  await page.goto(boardUrl)
  await expect(card(column(page, 'To do'), 'Write the brief')).toBeVisible()
  await expect.poll(() => calls.filter(isVersionRead).length).toBeGreaterThanOrEqual(1)

  const settled = calls.length
  for (let step = 0; step < 3; step += 1) await nextPoll(page, calls)
  expect(calls.slice(settled).every(isVersionRead)).toBe(true)
})

test('a change another person makes shows up on the next poll without a reload', async ({ page, api }) => {
  await page.clock.install()
  const { boards, calls, world } = boardView([brief, review, ship])
  api.boards = boards
  await page.goto(boardUrl)
  await expect(card(column(page, 'To do'), 'Write the brief')).toBeVisible()
  await expect.poll(() => calls.filter(isVersionRead).length).toBeGreaterThanOrEqual(1)

  world.bump(ticketGuid(1), { title: 'Write the brief again' })
  await nextPoll(page, calls)
  await expect(card(column(page, 'To do'), 'Write the brief again')).toBeVisible()
  expect(ticketPageReads(calls).length).toBeGreaterThanOrEqual(2)
})

test('a column someone else deletes leaves focus in the settings field being typed in', async ({ page, api }) => {
  await page.clock.install()
  const { boards, calls, world } = boardView([brief, ship])
  api.boards = boards
  await page.goto(boardUrl)
  await expect(card(column(page, 'To do'), 'Write the brief')).toBeVisible()
  await expect.poll(() => calls.filter(isVersionRead).length).toBeGreaterThanOrEqual(1)
  await page.getByRole('button', { name: 'Board settings', exact: true }).click()
  const settings = page.getByRole('dialog', { name: 'Board settings' })
  await settings.getByRole('tab', { name: 'Columns', exact: true }).click()
  await expect(settings.locator('[data-column-row]')).toHaveCount(3)
  const name = settings.getByLabel('New column name', { exact: true })
  await name.fill('Rev')

  world.columns = world.columns.filter((item) => item.id !== columnId(3))
  world.bump(brief.id, {})
  await nextPoll(page, calls)
  await expect(settings.locator('[data-column-row]')).toHaveCount(2)

  await expect(name).toBeFocused()
  await expect(name).toHaveValue('Rev')
})

test('S14.1 typing @ in a comment opens a combobox, Enter picks the highlighted person and the post names them by id', async ({ page, api }) => {
  const { boards, calls, world } = boardView([brief])
  api.boards = boards
  await page.goto(`${boardUrl}?ticket=${ticketGuid(1)}`)
  const sheet = page.getByRole('dialog')
  await expect(sheet.getByRole('heading', { name: 'Write the brief' })).toBeVisible()

  const box = sheet.getByRole('combobox', { name: 'Add a comment' })
  await box.click()
  await box.pressSequentially('Hi @ali')
  const options = sheet.getByRole('option')
  await expect(options).toHaveText([/Alice Cooper/, /Alina Park/, /Alibi Bot/])
  await expect(box).toHaveAttribute('aria-expanded', 'true')
  await expect(sheet.getByRole('status').filter({ hasText: '3 people and agents found' })).toBeAttached()

  await page.keyboard.press('ArrowDown')
  const highlighted = await options.nth(1).getAttribute('id')
  await expect(options.nth(1)).toHaveAttribute('aria-selected', 'true')
  await expect(box).toHaveAttribute('aria-activedescendant', highlighted ?? '')
  await page.keyboard.press('Enter')
  await expect(box).toHaveValue('Hi @Alina Park ')
  await expect(box).toHaveAttribute('aria-expanded', 'false')

  await sheet.getByRole('button', { name: 'Post comment' }).click()
  await expect.poll(() => writes(calls).map((call) => call.body)).toEqual([
    { id: expect.any(String), body: 'Hi @Alina Park', mentions: [{ kind: 'user', id: alina.id }] },
  ])
  await expect(sheet.locator('[data-mention]')).toHaveText('@Alina Park')
  expect(world.comments).toHaveLength(1)
})

test('S14.1 Enter and Tab pick nothing while the mention list still answers an older text, and pick the match once the search settles', async ({ page, api }) => {
  const { boards, calls } = boardView([brief])
  api.boards = boards
  await page.goto(`${boardUrl}?ticket=${ticketGuid(1)}`)
  const sheet = page.getByRole('dialog')
  await expect(sheet.getByRole('heading', { name: 'Write the brief' })).toBeVisible()

  const box = sheet.getByRole('combobox', { name: 'Add a comment' })
  const options = sheet.getByRole('option')
  const status = (text: string) => sheet.getByRole('status').filter({ hasText: text })
  await box.click()
  await box.pressSequentially('Hi @')
  await expect(options).toHaveText([/Alice Cooper/, /Alina Park/, /Alibi Bot/, /Bob Stone/])

  const hold = await holdMentionSearch(page, 'Alin')
  const sent = page.waitForRequest((request) => request.url().includes('/mention-candidates') && new URL(request.url()).searchParams.get('q') === 'Alin', { timeout: 10_000 })
  await box.pressSequentially('Alin')
  await sent
  await page.keyboard.press('Enter')
  await page.keyboard.press('Tab')
  await expect(box).toHaveValue('Hi @Alin')
  await expect(box).toBeFocused()
  await expect(status('Searching…')).toBeAttached()
  await expect(options).toHaveCount(4)
  expect(writes(calls)).toEqual([])

  hold.release()
  await expect(options).toHaveText([/Alina Park/])
  await expect(status('1 person or agent found')).toBeAttached()
  await page.keyboard.press('Enter')
  await expect(box).toHaveValue('Hi @Alina Park ')
  await expect(box).toHaveAttribute('aria-expanded', 'false')
  expect(writes(calls)).toEqual([])
})

test('S14.1 Escape closes the mention list and keeps the text, and a second Escape closes the ticket', async ({ page, api }) => {
  const { boards } = boardView([brief])
  api.boards = boards
  await page.goto(`${boardUrl}?ticket=${ticketGuid(1)}`)
  const sheet = page.getByRole('dialog')
  const box = sheet.getByRole('combobox', { name: 'Add a comment' })
  await box.click()
  await box.pressSequentially('@ali')
  await expect(sheet.getByRole('option')).toHaveCount(3)

  await page.keyboard.press('Escape')
  await expect(sheet.getByRole('option')).toHaveCount(0)
  await expect(box).toHaveValue('@ali')
  await expect(sheet).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(sheet).toHaveCount(0)
})

test('S14.1 a link to a ticket opens its sheet with the person highlighted, and closing it returns focus to the card', async ({ page, api }) => {
  const mentioned = ticket(1, columnId(1), 'Write the brief', { description: 'Ask @Alina Park to review.\nSecond line @nobody', mentions: [alina] })
  const { boards } = boardView([mentioned, ship])
  api.boards = boards
  await page.goto(`${boardUrl}?ticket=${ticketGuid(1)}`)
  const sheet = page.getByRole('dialog')
  await expect(sheet.getByRole('heading', { name: 'Write the brief' })).toBeVisible()
  await expect(sheet.locator('[data-mention]')).toHaveText('@Alina Park')
  await expect(sheet.getByText('Second line @nobody')).toBeVisible()
  await expect(sheet.getByText('Ask')).toHaveCSS('white-space', 'pre-wrap')

  await page.keyboard.press('Escape')
  await expect(sheet).toHaveCount(0)
  await expect(page).toHaveURL(boardUrl)
  await expect(card(column(page, 'To do'), 'Write the brief').getByRole('button', { name: 'Write the brief', exact: true })).toBeFocused()

  // Opening a card puts the ticket in the address; the back button closes the sheet.
  await card(column(page, 'Doing'), 'Ship it').getByRole('button', { name: 'Ship it', exact: true }).click()
  await expect(page).toHaveURL(`${boardUrl}?ticket=${ticketGuid(3)}`)
  await expect(page.getByRole('dialog').getByRole('heading', { name: 'Ship it' })).toBeVisible()
  await page.goBack()
  await expect(page.getByRole('dialog')).toHaveCount(0)
})

test('the ticket sheet saves a title with the version it was opened at, assigns a person and deletes the ticket after a confirmation', async ({ page, api }) => {
  const { boards, calls, world } = boardView([brief, ship])
  api.boards = boards
  await page.goto(`${boardUrl}?ticket=${ticketGuid(1)}`)
  const sheet = page.getByRole('dialog')
  await expect(sheet.getByRole('heading', { name: 'Write the brief' })).toBeVisible()

  await sheet.getByRole('button', { name: 'Edit ticket' }).click()
  await sheet.getByRole('textbox', { name: 'Title' }).fill('Write the plan')
  await sheet.getByRole('button', { name: 'Save changes' }).click()
  await expect(sheet.getByRole('heading', { name: 'Write the plan' })).toBeVisible()
  await expect(sheet.getByRole('button', { name: 'Edit ticket' })).toBeVisible()

  await sheet.getByRole('button', { name: 'Change assignee' }).click()
  await sheet.getByRole('textbox', { name: 'Search people' }).fill('ali')
  await sheet.getByRole('button', { name: 'Alice Cooper' }).click()
  await expect(sheet.getByText('Alice Cooper')).toBeVisible()
  expect(writes(calls).map((call) => call.body)).toEqual([
    { expected_version: 1, title: 'Write the plan' },
    { expected_version: 2, assignee_id: world.tickets[0]?.assignee?.id },
  ])

  await sheet.getByRole('button', { name: 'Delete ticket' }).click()
  const confirmation = sheet.getByRole('group', { name: 'Delete this ticket?' })
  await expect(confirmation).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(sheet).toBeVisible()
  await expect(confirmation).toHaveCount(0)
  await sheet.getByRole('button', { name: 'Delete ticket' }).click()
  await sheet.getByRole('group', { name: 'Delete this ticket?' }).getByRole('button', { name: 'Delete ticket' }).click()

  await expect(sheet).toHaveCount(0)
  await expect(page).toHaveURL(boardUrl)
  expect(writes(calls).at(-1)).toMatchObject({ method: 'DELETE', path: expect.stringContaining(`/tickets/${ticketGuid(1)}`) })
  await expect(card(column(page, 'To do'), 'Write the plan')).toHaveCount(0)
  await expect(board(page)).toBeFocused()
})

test('a ticket added to a column joins its bottom at once and goes to the server under its own id', async ({ page, api }) => {
  const { boards, calls } = boardView([brief, review])
  api.boards = boards
  await page.goto(boardUrl)
  const todo = column(page, 'To do')
  await expect(card(todo, 'Review the brief')).toBeVisible()

  await todo.getByRole('button', { name: 'Add a ticket to To do' }).click()
  await page.getByRole('textbox', { name: 'Ticket title' }).fill('Plan the launch')
  await page.keyboard.press('Enter')

  await expect.poll(() => writes(calls).map((call) => call.body)).toEqual([{ id: expect.any(String), column_id: columnId(1), title: 'Plan the launch' }])
  await expect(todo.locator('[data-ticket-card]')).toHaveText([/Write the brief/, /Review the brief/, /Plan the launch/])
  await expect(page.getByRole('textbox', { name: 'Ticket title' })).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(todo.getByRole('button', { name: 'Add a ticket to To do' })).toBeFocused()
})

test('S14.1 a move that lost to someone else puts the card back, shows the server\'s copy and says so', async ({ page, api }) => {
  const { boards, calls, world } = boardView([brief, ship])
  api.boards = boards
  await page.goto(boardUrl)
  const todo = column(page, 'To do')
  await expect(card(todo, 'Write the brief')).toBeVisible()
  world.bump(ticketGuid(1), { title: 'Renamed by Bao' })

  await moveButton(todo, 'Write the brief').click()
  await page.getByRole('menuitem', { name: 'Move to Doing' }).click()

  await expect.poll(() => moves(calls)).toEqual([{ to_column_id: columnId(2), after_id: ticketGuid(3), expected_version: 1 }])
  await expect(page.getByText('Someone else changed this ticket. The latest version is shown.')).toBeVisible()
  await expect(card(todo, 'Renamed by Bao')).toBeVisible()
  await expect(column(page, 'Doing').locator('[data-ticket-card]')).toHaveText([/Ship it/])
})

test('board settings add a column that shows on the board once the sheet closes', async ({ page, api }) => {
  const { boards, calls } = boardView([brief])
  api.boards = boards
  await page.goto(boardUrl)
  await expect(card(column(page, 'To do'), 'Write the brief')).toBeVisible()

  await page.getByRole('button', { name: 'Board settings', exact: true }).click()
  const sheet = page.getByRole('dialog', { name: 'Board settings' })
  await sheet.getByRole('tab', { name: 'Columns', exact: true }).click()
  await sheet.getByLabel('New column name', { exact: true }).fill('Review')
  await sheet.getByRole('button', { name: 'Add column', exact: true }).click()
  await expect.poll(() => writes(calls).map((call) => call.body)).toEqual([{ name: 'Review' }])
  await expect(sheet.getByText('Column added.')).toBeAttached()

  await sheet.getByRole('button', { name: 'Close', exact: true }).click()
  await expect(sheet).toHaveCount(0)
  await expect(column(page, 'Review')).toBeVisible()
})

for (const [motion, animation] of [['no-preference', 'pulse'], ['reduce', 'none']] as const) {
  test.describe(`motion preference ${motion}`, () => {
    test.use({ reducedMotion: motion })

    test(`the loading skeleton ${motion === 'reduce' ? 'does not animate' : 'pulses'}`, async ({ page, api }) => {
      const { boards } = boardView([brief])
      api.boards = boards
      let release: () => void = () => undefined
      const held = new Promise<void>((resolve) => { release = resolve })
      await page.route((url) => /\/columns\/[^/]+\/tickets$/.test(url.pathname), async (route) => {
        await held
        await route.fallback()
      })
      await page.goto(boardUrl)
      const skeleton = board(page).locator('[role="status"] > div[aria-hidden]').first()
      await expect(skeleton).toBeVisible()
      await expect(skeleton).toHaveCSS('animation-name', animation)

      release()
      await expect(card(column(page, 'To do'), 'Write the brief')).toBeVisible()
    })
  })
}
