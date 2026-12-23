import { expect, test, type Locator, type Page } from '@playwright/test'

import { avatarUrl, expectAvatarImage, expectAvatarInitials, serveAvatarImages } from './avatar-fixture'
import { columnId, type BoardCall } from './boards-fixture'
import {
  alibi, alina, board, boardUrl, bob, card, column, commentGuid, holdMentionSearch, isVersionRead, nextPoll, prepareBoardView, ticket, ticketGuid, ticketPageReads, tickets, writes,
} from './board-view-fixture'
import { originalUser } from './session-fencing-fixture'

const moveButton = (scope: Locator, title: string) => scope.getByRole('button', { name: `Move "${title}" to…` })
const moves = (calls: readonly BoardCall[]) => calls.filter((call) => call.method === 'POST' && call.path.endsWith('/move')).map((call) => call.body)
const announced = (page: Page, text: string) => page.getByRole('status').filter({ hasText: text })
const mentionOptions = (scope: Locator) => scope.getByRole('listbox', { name: 'People and agents' }).getByRole('option')

const brief = ticket(1, columnId(1), 'Write the brief')
const review = ticket(2, columnId(1), 'Review the brief')
const ship = ticket(3, columnId(2), 'Ship it')

test('S12.1 a card moves to another column from the keyboard, the result is announced and focus stays on the card', async ({ page }) => {
  const { calls } = await prepareBoardView(page, [brief, review, ship])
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

test('S12.2 a card dragged to another column shows a drop line while hovering, drops with its neighbour and version, and stays after a reload', async ({ page }) => {
  const { calls } = await prepareBoardView(page, [brief, review, ship])
  await page.goto(boardUrl)
  const todo = column(page, 'To do')
  const doing = column(page, 'Doing')
  await expect(card(doing, 'Ship it')).toBeVisible()

  const handle = await card(todo, 'Write the brief').getByText('Write the brief', { exact: true }).boundingBox()
  const list = await doing.locator('[data-ticket-list]').boundingBox()
  if (handle === null || list === null) throw new Error('the card and the column are on screen')
  await expect(doing.locator('[data-drop-line]')).toHaveCount(0)
  await page.mouse.move(handle.x + handle.width / 2, handle.y + handle.height / 2)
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

test('a card shows its key, type and priority, names them with the assignee for a screen reader, and is one surface to open or drag', async ({ page }) => {
  const { calls } = await prepareBoardView(page, [
    ticket(12, columnId(1), 'Fix the crash', { type: 'bug', priority: 'highest', assignee: { id: bob.id, display_name: bob.label, avatar_url: null } }),
    ticket(13, columnId(1), 'Plan the launch', { type: 'story', priority: 'low' }),
    ship,
  ])
  await page.goto(boardUrl)
  const todo = column(page, 'To do')
  const bug = card(todo, 'Fix the crash')
  const story = card(todo, 'Plan the launch')
  const open = (scope: Locator, name: string) => scope.getByRole('button', { name, exact: true })

  await expect(bug.getByText('ROAD-12', { exact: true })).toBeVisible()
  await expect(bug.locator('[data-ticket-type="bug"]')).toBeVisible()
  await expect(bug.locator('[data-ticket-priority="highest"]')).toBeVisible()
  await expect(open(bug, 'Fix the crash')).toHaveAccessibleDescription(/^ROAD-12 Type: Bug\. Priority: Highest\. Assigned to Bob Stone$/)
  await expect(open(story, 'Plan the launch')).toHaveAccessibleDescription(/^ROAD-13 Type: Story\. Priority: Low\.$/)
  await expect(todo.locator('[data-ticket-grip]')).toHaveCount(0)

  // Assigned or not, every footer is the same height.
  const tall = await bug.boundingBox()
  const short = await story.boundingBox()
  if (tall === null || short === null) throw new Error('both cards are on screen')
  expect(short.height).toBe(tall.height)

  // A press on the footer opens the ticket as the title does.
  await story.click({ position: { x: 24, y: short.height - 10 } })
  await expect(page.getByRole('dialog').getByRole('heading', { name: 'Plan the launch' })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)

  // And the card can be dragged by it.
  const list = await column(page, 'Doing').locator('[data-ticket-list]').boundingBox()
  const footer = await story.boundingBox()
  if (list === null || footer === null) throw new Error('the card and the column are on screen')
  await page.mouse.move(footer.x + 24, footer.y + footer.height - 10)
  await page.mouse.down()
  await page.mouse.move(list.x + 60, list.y + 200, { steps: 8 })
  await expect(column(page, 'Doing').locator('[data-drop-line]')).toBeVisible()
  await page.mouse.up()
  await expect.poll(() => moves(calls)).toEqual([{ to_column_id: columnId(2), after_id: ticketGuid(3), expected_version: 1 }])
})

test('S12.3 a column of 1,000 tickets keeps at most 40 cards on the page at the top, in the middle and at the end', async ({ page }) => {
  const { calls } = await prepareBoardView(page, tickets(1000, columnId(1)))
  await page.goto(boardUrl)
  const list = column(page, 'To do').locator('[data-ticket-list]')
  const mounted = () => page.locator('[data-ticket-card]').count()
  const scrollTo = (fraction: number) => list.evaluate((element, at) => { element.scrollTop = (element.scrollHeight - element.clientHeight) * at }, fraction)

  await expect(card(list, 'Task 0001')).toBeVisible()
  expect(await mounted()).toBeLessThanOrEqual(40)

  // Scrolling to the end pages in all 1,000 tickets, 50 at a time.
  for (let reads = ticketPageReads(calls).length; reads < 20; reads = ticketPageReads(calls).length) {
    await scrollTo(1)
    await expect.poll(() => ticketPageReads(calls).length).toBeGreaterThan(reads)
  }
  // The last page may still be rendering when the loop ends: scroll again with every check.
  await expect.poll(async () => { await scrollTo(1); return card(list, 'Task 1000').count() }).toBe(1)
  expect(ticketPageReads(calls)).toHaveLength(20)
  expect(await mounted()).toBeLessThanOrEqual(40)

  await scrollTo(0.5)
  await expect.poll(async () => (await mounted()) > 0 && (await card(list, 'Task 0001').count()) === 0).toBe(true)
  expect(await mounted()).toBeLessThanOrEqual(40)
  expect(await mounted()).toBeGreaterThan(3)

  await scrollTo(0)
  await expect(card(list, 'Task 0001')).toBeVisible()
  expect(await mounted()).toBeLessThanOrEqual(40)
})

test('S12.3 an idle board sends nothing but the version read', async ({ page }) => {
  await page.clock.install()
  const { calls } = await prepareBoardView(page, [brief, review, ship])
  await page.goto(boardUrl)
  await expect(card(column(page, 'To do'), 'Write the brief')).toBeVisible()
  await expect.poll(() => calls.filter(isVersionRead).length).toBeGreaterThanOrEqual(1)

  const settled = calls.length
  for (let step = 0; step < 3; step += 1) await nextPoll(page, calls)
  expect(calls.slice(settled).every(isVersionRead)).toBe(true)
})

test('a change another person makes shows up on the next poll without a reload', async ({ page }) => {
  await page.clock.install()
  const { calls, world } = await prepareBoardView(page, [brief, review, ship])
  await page.goto(boardUrl)
  await expect(card(column(page, 'To do'), 'Write the brief')).toBeVisible()
  await expect.poll(() => calls.filter(isVersionRead).length).toBeGreaterThanOrEqual(1)

  world.bump(ticketGuid(1), { title: 'Write the brief again' })
  await nextPoll(page, calls)
  await expect(card(column(page, 'To do'), 'Write the brief again')).toBeVisible()
  expect(ticketPageReads(calls).length).toBeGreaterThanOrEqual(2)
})

test('a column someone else deletes leaves focus in the settings field being typed in', async ({ page }) => {
  await page.clock.install()
  const { calls, state, world } = await prepareBoardView(page, [brief, ship])
  await page.goto(boardUrl)
  await expect(card(column(page, 'To do'), 'Write the brief')).toBeVisible()
  await expect.poll(() => calls.filter(isVersionRead).length).toBeGreaterThanOrEqual(1)
  await page.getByRole('button', { name: 'Board settings', exact: true }).click()
  const settings = page.getByRole('dialog', { name: 'Board settings' })
  await settings.getByRole('tab', { name: 'Columns', exact: true }).click()
  await expect(settings.locator('[data-column-row]')).toHaveCount(3)
  const name = settings.getByLabel('New column name', { exact: true })
  await name.fill('Rev')

  state.columns = state.columns.filter((item) => item.id !== columnId(3))
  world.bump(brief.id, {})
  await nextPoll(page, calls)
  await expect(settings.locator('[data-column-row]')).toHaveCount(2)

  await expect(name).toBeFocused()
  await expect(name).toHaveValue('Rev')
})

test('S12.4 typing @ in a comment opens a combobox, Enter picks the highlighted person and the post names them by id', async ({ page }) => {
  const { calls, world } = await prepareBoardView(page, [brief])
  await page.goto(`${boardUrl}?ticket=${ticketGuid(1)}`)
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('heading', { name: 'Write the brief' })).toBeVisible()

  const box = dialog.getByRole('combobox', { name: 'Add a comment' })
  await box.click()
  await box.pressSequentially('Hi @ali')
  const options = mentionOptions(dialog)
  await expect(options).toHaveText([/Alice Cooper/, /Alina Park/, /Alibi Bot/])
  await expect(box).toHaveAttribute('aria-expanded', 'true')
  await expect(dialog.getByRole('status').filter({ hasText: '3 people and agents found' })).toBeAttached()

  await page.keyboard.press('ArrowDown')
  const highlighted = await options.nth(1).getAttribute('id')
  await expect(options.nth(1)).toHaveAttribute('aria-selected', 'true')
  await expect(box).toHaveAttribute('aria-activedescendant', highlighted ?? '')
  await page.keyboard.press('Enter')
  await expect(box).toHaveValue('Hi @Alina Park ')
  await expect(box).toHaveAttribute('aria-expanded', 'false')

  await dialog.getByRole('button', { name: 'Post comment' }).click()
  await expect.poll(() => writes(calls).map((call) => call.body)).toEqual([
    { id: expect.any(String), body: 'Hi @Alina Park', mentions: [{ kind: 'user', id: alina.id }] },
  ])
  await expect(dialog.locator('[data-mention]')).toHaveText('@Alina Park')
  expect(world.comments).toHaveLength(1)
})

test('S12.4 Enter and Tab pick nothing while the mention list still answers an older text, and pick the match once the search settles', async ({ page }) => {
  const { calls } = await prepareBoardView(page, [brief])
  await page.goto(`${boardUrl}?ticket=${ticketGuid(1)}`)
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('heading', { name: 'Write the brief' })).toBeVisible()

  const box = dialog.getByRole('combobox', { name: 'Add a comment' })
  const options = mentionOptions(dialog)
  const status = (text: string) => dialog.getByRole('status').filter({ hasText: text })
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

test('S12.4 Escape closes the mention list and keeps the text, and a second Escape closes the ticket', async ({ page }) => {
  await prepareBoardView(page, [brief])
  await page.goto(`${boardUrl}?ticket=${ticketGuid(1)}`)
  const dialog = page.getByRole('dialog')
  const box = dialog.getByRole('combobox', { name: 'Add a comment' })
  await box.click()
  await box.pressSequentially('@ali')
  await expect(mentionOptions(dialog)).toHaveCount(3)

  await page.keyboard.press('Escape')
  await expect(mentionOptions(dialog)).toHaveCount(0)
  await expect(box).toHaveValue('@ali')
  await expect(dialog).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
})

test('S12.4 a link to a ticket opens its window with the person highlighted, and closing it returns focus to the card', async ({ page }) => {
  const mentioned = ticket(1, columnId(1), 'Write the brief', { description: 'Ask @Alina Park to review.\nSecond line @nobody', mentions: [alina] })
  await prepareBoardView(page, [mentioned, ship])
  await page.goto(`${boardUrl}?ticket=${ticketGuid(1)}`)
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('heading', { name: 'Write the brief' })).toBeVisible()
  await expect(dialog.locator('[data-mention]')).toHaveText('@Alina Park')
  await expect(dialog.getByText('Second line @nobody')).toBeVisible()
  await expect(dialog.getByRole('region', { name: 'Description' }).getByText('Ask')).toHaveCSS('white-space', 'pre-wrap')

  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await expect(page).toHaveURL(boardUrl)
  await expect(card(column(page, 'To do'), 'Write the brief').getByRole('button', { name: 'Write the brief', exact: true })).toBeFocused()

  // Opening a card puts the ticket in the address; the back button closes the window.
  await card(column(page, 'Doing'), 'Ship it').getByRole('button', { name: 'Ship it', exact: true }).click()
  await expect(page).toHaveURL(`${boardUrl}?ticket=${ticketGuid(3)}`)
  await expect(page.getByRole('dialog').getByRole('heading', { name: 'Ship it' })).toBeVisible()
  await page.goBack()
  await expect(page.getByRole('dialog')).toHaveCount(0)
})

test('the ticket window saves a title with the version it was opened at, assigns a person and deletes the ticket after a confirmation', async ({ page }) => {
  const { calls, world } = await prepareBoardView(page, [brief, ship])
  await page.goto(`${boardUrl}?ticket=${ticketGuid(1)}`)
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('heading', { name: 'Write the brief' })).toBeVisible()

  await dialog.getByRole('button', { name: 'Edit ticket' }).click()
  await dialog.getByRole('textbox', { name: 'Title' }).fill('Write the plan')
  await dialog.getByRole('button', { name: 'Save changes' }).click()
  await expect(dialog.getByRole('heading', { name: 'Write the plan' })).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Edit ticket' })).toBeVisible()

  await dialog.getByRole('button', { name: 'Change assignee' }).click()
  await dialog.getByRole('textbox', { name: 'Search people' }).fill('ali')
  await dialog.getByRole('button', { name: 'Alice Cooper' }).click()
  await expect(dialog.getByText('Alice Cooper')).toBeVisible()
  expect(writes(calls).map((call) => call.body)).toEqual([
    { expected_version: 1, title: 'Write the plan' },
    { expected_version: 2, assignee_id: world.tickets[0]?.assignee?.id },
  ])

  await dialog.getByRole('button', { name: 'Delete ticket' }).click()
  const confirmation = dialog.getByRole('group', { name: 'Delete this ticket?' })
  await expect(confirmation).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(dialog).toBeVisible()
  await expect(confirmation).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Delete ticket' }).click()
  await dialog.getByRole('group', { name: 'Delete this ticket?' }).getByRole('button', { name: 'Delete ticket' }).click()

  await expect(dialog).toHaveCount(0)
  await expect(page).toHaveURL(boardUrl)
  expect(writes(calls).at(-1)).toMatchObject({ method: 'DELETE', path: expect.stringContaining(`/tickets/${ticketGuid(1)}`) })
  await expect(card(column(page, 'To do'), 'Write the plan')).toHaveCount(0)
  await expect(board(page)).toBeFocused()
})

test('a move that lost to someone else puts the card back, shows the server\'s copy and says so', async ({ page }) => {
  const { calls, world } = await prepareBoardView(page, [brief, ship])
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

test('the ticket window draws the reporter of the ticket and of each comment beside their names', async ({ page }) => {
  const { world } = await prepareBoardView(page, [{ ...brief, author_avatar_url: avatarUrl(4) }])
  await serveAvatarImages(page)
  world.comments = [
    { id: commentGuid(1), ticket_id: brief.id, author_user_id: originalUser.id, author_name: originalUser.display_name, body: 'From a person', mentions: [], edited: false },
    { id: commentGuid(2), ticket_id: brief.id, author_user_id: null, author_agent_id: alibi.id, author_name: alibi.label, author_avatar_url: avatarUrl(5), body: 'From an agent', mentions: [], edited: false },
  ]
  await page.goto(`${boardUrl}?ticket=${brief.id}`)

  const dialog = page.getByRole('dialog')
  const comments = dialog.getByRole('listitem')
  const reporter = dialog.getByRole('group', { name: 'Reporter' })
  await expect(reporter).toContainText(brief.author_name)
  await expectAvatarImage(reporter, avatarUrl(4))
  await expectAvatarInitials(comments.filter({ hasText: 'From a person' }), 'OM')
  await expectAvatarImage(comments.filter({ hasText: 'From an agent' }), avatarUrl(5))
})

for (const [motion, animation] of [['no-preference', 'pulse'], ['reduce', 'none']] as const) {
  test.describe(`motion preference ${motion}`, () => {
    test.use({ reducedMotion: motion })

    test(`the loading skeleton ${motion === 'reduce' ? 'does not animate' : 'pulses'}`, async ({ page }) => {
      await prepareBoardView(page, [brief])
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