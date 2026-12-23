import { expect, test, type Locator, type Page } from '@playwright/test'

import { columnId, type BoardCall } from './boards-fixture'
import {
  board, boardUrl, card, column, commentGuid, holdLaterPages, holdTicketMove, isVersionRead, nextPoll, pick, prepareBoardView, ticket, ticketGuid, tickets, writes,
} from './board-view-fixture'
import { originalUser } from './session-fencing-fixture'

const brief = ticket(1, columnId(1), 'Write the brief')
const ship = ticket(3, columnId(2), 'Ship it')
const conflictMessage = 'Someone else changed this ticket. The latest version is shown.'

const sent = (calls: readonly BoardCall[]) => writes(calls).map((call) => [call.method, call.body])
const detailReads = (calls: readonly BoardCall[]) => calls.filter((call) => call.method === 'GET' && call.path.endsWith(`/tickets/${brief.id}`)).length
const isColumnsRead = (call: BoardCall) => call.method === 'GET' && call.path.endsWith('/columns')
const holdsFocus = (dialog: Locator) => dialog.evaluate((element) => element.contains(document.activeElement))

function parts(page: Page) {
  const dialog = page.getByRole('dialog')
  return {
    dialog,
    status: dialog.getByRole('combobox', { name: 'Status', exact: true }),
    type: dialog.getByRole('combobox', { name: 'Type', exact: true }),
    priority: dialog.getByRole('combobox', { name: 'Priority', exact: true }),
    heading: (name: string) => dialog.getByRole('heading', { name, exact: true }),
    open: (scope: string, name: string) => card(column(page, scope), name).getByRole('button', { name, exact: true }),
  }
}

test('a ticket opens in a window that names it by its key and shows its status and details', async ({ page }) => {
  await prepareBoardView(page, [{ ...brief, type: 'story', priority: 'low' }, ship])
  await page.goto(`${boardUrl}?ticket=${brief.id}`)
  const { dialog, status, type, priority, heading } = parts(page)

  await expect(heading('Write the brief')).toBeVisible()
  await expect(dialog.getByText('Roadmap', { exact: true })).toBeVisible()
  await expect(dialog.getByText('ROAD-1', { exact: true })).toBeVisible()
  await expect(status).toHaveValue(columnId(1))
  await expect(status.locator('option')).toHaveText(['To do', 'Doing', 'Done'])
  await expect(type).toHaveValue('story')
  await expect(type.locator('option')).toHaveText(['Task', 'Bug', 'Story'])
  await expect(priority).toHaveValue('low')
  await expect(priority.locator('option')).toHaveText(['Highest', 'High', 'Medium', 'Low', 'Lowest'])
  await expect(dialog.getByRole('group', { name: 'Reporter' })).toContainText(originalUser.display_name)
  await expect(dialog.getByText('Created', { exact: true })).toBeVisible()
  await expect(dialog.getByText('Updated', { exact: true })).toBeVisible()

  // Escape closes an open select list first, and the window only after it.
  await priority.click()
  await expect(page.getByRole('listbox')).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('listbox')).toHaveCount(0)
  await expect(dialog).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
})

test('changing the status and then the priority saves each against the version before it, keeps focus in the window, and closing lands on the card in its new column', async ({ page }) => {
  const { calls } = await prepareBoardView(page, [brief, ship])
  const move = await holdTicketMove(page)
  await page.goto(`${boardUrl}?ticket=${brief.id}`)
  const { dialog, status, type, priority, heading, open } = parts(page)
  await expect(heading('Write the brief')).toBeVisible()
  await expect(status).toHaveValue(columnId(1))

  try {
    await pick(status, 'Doing')
    await move.arrived
    // While the move is pending every control of the details is blocked, and none of that drops focus.
    await expect(status).toBeFocused()
    await expect(status).toBeDisabled()
    await expect(type).toBeDisabled()
    await expect(priority).toBeDisabled()
    await expect(dialog.getByRole('button', { name: 'Change assignee' })).toBeDisabled()
  } finally {
    move.release()
  }
  await expect(status).toBeEnabled()
  await expect(status).toHaveValue(columnId(2))
  await expect(status).toBeFocused()

  // The second change is picked from the keyboard, against the version the move answered.
  await priority.focus()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('option', { name: 'Medium', exact: true })).toBeFocused()
  await page.keyboard.press('ArrowUp')
  await expect(page.getByRole('option', { name: 'High', exact: true })).toBeFocused()
  await page.keyboard.press('Enter')
  await expect.poll(() => sent(calls)).toEqual([
    ['POST', { to_column_id: columnId(2), after_id: ticketGuid(3), expected_version: 1 }],
    ['PATCH', { expected_version: 2, priority: 'high' }],
  ])
  await expect(priority).toBeEnabled()
  await expect(priority).toHaveValue('high')
  expect(await holdsFocus(dialog)).toBe(true)
  await expect(page.getByText(conflictMessage)).toHaveCount(0)

  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await expect(open('Doing', 'Write the brief')).toBeFocused()
  await expect(column(page, 'Doing').locator('[data-ticket-card]')).toHaveText([/Ship it/, /Write the brief/])
})

test('a type chosen in the window is saved and shows on the card', async ({ page }) => {
  const { calls } = await prepareBoardView(page, [brief, ship])
  await page.goto(`${boardUrl}?ticket=${brief.id}`)
  const { dialog, type, heading } = parts(page)
  await expect(heading('Write the brief')).toBeVisible()

  await pick(type, 'Bug')
  await expect.poll(() => sent(calls)).toEqual([['PATCH', { expected_version: 1, type: 'bug' }]])
  await expect(type).toHaveValue('bug')
  expect(await holdsFocus(dialog)).toBe(true)

  await page.keyboard.press('Escape')
  await expect(card(column(page, 'To do'), 'Write the brief').locator('[data-ticket-type="bug"]')).toBeVisible()
})

test('a status change that lost to someone else says so and shows the server\'s column', async ({ page }) => {
  const { calls, world } = await prepareBoardView(page, [brief, ship])
  await page.goto(`${boardUrl}?ticket=${brief.id}`)
  const { dialog, status, heading, open } = parts(page)
  await expect(heading('Write the brief')).toBeVisible()
  await expect(status).toHaveValue(columnId(1))
  world.bump(brief.id, { column_id: columnId(3) })

  await pick(status, 'Doing')

  await expect(page.getByText(conflictMessage)).toBeVisible()
  await expect(status).toHaveValue(columnId(3))
  await expect(status).toBeEnabled()
  expect(sent(calls)).toEqual([['POST', { to_column_id: columnId(2), after_id: ticketGuid(3), expected_version: 1 }]])
  expect(await holdsFocus(dialog)).toBe(true)
  await page.keyboard.press('Escape')
  await expect(open('Done', 'Write the brief')).toBeFocused()
})

test('a status change whose target column cannot be read says so and unblocks the window', async ({ page }) => {
  const { calls } = await prepareBoardView(page, [brief, ship], {
    refuse: (call) => (call.method === 'GET' && call.path.endsWith(`/columns/${columnId(2)}/tickets`) ? { status: 500, detail: 'down' } : undefined),
  })
  await page.goto(`${boardUrl}?ticket=${brief.id}`)
  const { dialog, status, heading } = parts(page)
  await expect(heading('Write the brief')).toBeVisible()
  await expect(status).toHaveValue(columnId(1))

  await pick(status, 'Doing')

  await expect(page.locator('[data-sonner-toast]').filter({ hasText: 'Could not load the tickets. Try again.' })).toBeVisible()
  await expect(status).toBeEnabled()
  await expect(status).toHaveValue(columnId(1))
  expect(sent(calls)).toEqual([])
  expect(await holdsFocus(dialog)).toBe(true)
})

test('a move of another ticket that lands during a status change does not leave the window blocked', async ({ page }) => {
  const { calls } = await prepareBoardView(page, [brief, ticket(2, columnId(1), 'Plan the launch'), ship, ...tickets(60, columnId(3), 100)])
  const rest = await holdLaterPages(page)
  const move = await holdTicketMove(page)
  await page.goto(boardUrl)
  const { dialog, status, heading, open } = parts(page)

  try {
    // The first ticket's move waits for the rest of its long target column, and the second one's is on its way by then.
    await column(page, 'To do').getByRole('button', { name: 'Move "Write the brief" to…' }).click()
    await page.getByRole('menuitem', { name: 'Move to Done' }).click()
    await rest.arrived
    await open('To do', 'Plan the launch').click()
    await expect(heading('Plan the launch')).toBeVisible()
    await pick(status, 'Doing')
    await move.arrived
    const first = page.waitForRequest((request) => request.url().endsWith(`/tickets/${brief.id}/move`))
    rest.release()
    await first
  } finally {
    rest.release()
    move.release()
  }

  await expect(status).toBeEnabled()
  await expect(status).toHaveValue(columnId(2))
  await expect.poll(() => sent(calls)).toHaveLength(2)
  expect(await holdsFocus(dialog)).toBe(true)
})
test('a newer version found by the poll updates the open ticket, but not the one an edit in progress is saved against', async ({ page }) => {
  await page.clock.install()
  const { calls, state, world } = await prepareBoardView(page, [brief, ship])
  await page.goto(`${boardUrl}?ticket=${brief.id}`)
  const { dialog, status, priority, heading } = parts(page)
  await expect(heading('Write the brief')).toBeVisible()
  await expect.poll(() => calls.filter(isVersionRead).length).toBeGreaterThanOrEqual(1)

  // Someone adds a column and moves the ticket into it, so the window has to learn of both.
  state.columns.push({ id: columnId(4), name: 'Review' })
  world.bump(brief.id, { title: 'Write the brief again', column_id: columnId(4), priority: 'high' })
  await nextPoll(page, calls)
  await expect(heading('Write the brief again')).toBeVisible()
  await expect(status).toHaveValue(columnId(4))
  await expect(priority).toHaveValue('high')

  await dialog.getByRole('button', { name: 'Edit ticket' }).click()
  const title = dialog.getByRole('textbox', { name: 'Title' })
  await title.fill('My own title')
  const reads = detailReads(calls)
  world.comments = [{ id: commentGuid(1), ticket_id: brief.id, author_user_id: originalUser.id, author_name: originalUser.display_name, body: 'Noted elsewhere', mentions: [], edited: false }]
  world.bump(brief.id, { title: 'Renamed by Bao' })
  await nextPoll(page, calls)
  // The comment arrives with the same refresh, so once it shows the newer ticket has been read too.
  await expect(dialog.getByText('Noted elsewhere')).toBeVisible()
  expect(detailReads(calls)).toBeGreaterThan(reads)
  await expect(title).toHaveValue('My own title')
  await expect(heading('Write the brief again')).toBeVisible()

  await dialog.getByRole('button', { name: 'Save changes' }).click()
  await expect(page.getByText(conflictMessage)).toBeVisible()
  expect(sent(calls)).toEqual([['PATCH', { expected_version: 2, title: 'My own title' }]])
  await expect(heading('Renamed by Bao')).toBeVisible()
})

test('a background read of the columns that fails keeps the board and the ticket being typed', async ({ page }) => {
  await page.clock.install()
  let failing = false
  const { calls, world } = await prepareBoardView(page, [brief, ship], { refuse: (call) => (failing && isColumnsRead(call) ? { status: 500, detail: 'down' } : undefined) })
  await page.goto(boardUrl)
  await expect(page.locator('[data-ticket-card]')).toHaveCount(2)
  await expect.poll(() => calls.filter(isVersionRead).length).toBeGreaterThanOrEqual(1)
  await column(page, 'To do').getByRole('button', { name: 'Add a ticket to To do' }).click()
  const draft = page.getByRole('dialog', { name: 'Add a ticket to To do' }).getByRole('textbox', { name: 'Title', exact: true })
  await draft.fill('Half a thought')

  failing = true
  world.bump(ship.id, { column_id: columnId(4) })
  const reads = calls.filter(isColumnsRead).length
  await nextPoll(page, calls)
  await expect.poll(() => calls.filter(isColumnsRead).length).toBeGreaterThan(reads)
  // The ticket left for a column this page does not know: the rest of the refresh has arrived.
  await expect(page.locator('[data-ticket-card]')).toHaveCount(1)

  await expect(draft).toHaveValue('Half a thought')
  await expect(draft).toBeFocused()
})

test('a ticket in a column the window has not learned of shows no other column as its status', async ({ page }) => {
  await page.clock.install()
  let failing = false
  const { calls, world } = await prepareBoardView(page, [brief, ship], { refuse: (call) => (failing && isColumnsRead(call) ? { status: 500, detail: 'down' } : undefined) })
  await page.goto(`${boardUrl}?ticket=${brief.id}`)
  const { status, heading } = parts(page)
  await expect(heading('Write the brief')).toBeVisible()
  await expect.poll(() => calls.filter(isVersionRead).length).toBeGreaterThanOrEqual(1)

  failing = true
  world.bump(brief.id, { title: 'Write the brief again', column_id: columnId(4) })
  await nextPoll(page, calls)
  await expect(heading('Write the brief again')).toBeVisible()
  await expect(status).toHaveValue(columnId(4))

  // The columns are one place further down the list now: typing on the closed list still finds the one that is named.
  await status.press('d')
  await expect.poll(() => sent(calls)).toEqual([['POST', { to_column_id: columnId(2), after_id: ship.id, expected_version: 2 }]])
  await expect(status).toHaveValue(columnId(2))

  // Every column it does know can be picked, the first one too.
  await pick(status, 'To do')
  await expect.poll(() => sent(calls).at(-1)).toEqual(['POST', { to_column_id: columnId(1), after_id: null, expected_version: 3 }])
  await expect(status).toHaveValue(columnId(1))
})
test('a background read that fails keeps the open ticket and the edit, and a ticket deleted elsewhere says it is gone', async ({ page }) => {
  await page.clock.install()
  let answer: number | undefined
  const { calls, world } = await prepareBoardView(page, [brief, ship], {
    refuse: (call) => (answer !== undefined && call.method === 'GET' && call.path.endsWith(`/tickets/${brief.id}`)
      ? { status: answer, detail: answer === 404 ? 'Ticket not found' : 'down' } : undefined),
  })
  await page.goto(`${boardUrl}?ticket=${brief.id}`)
  const { dialog, heading } = parts(page)
  await expect(heading('Write the brief')).toBeVisible()
  await expect.poll(() => calls.filter(isVersionRead).length).toBeGreaterThanOrEqual(1)
  await dialog.getByRole('button', { name: 'Edit ticket' }).click()
  const title = dialog.getByRole('textbox', { name: 'Title' })
  await title.fill('My own title')

  answer = 500
  world.comments = [{ id: commentGuid(1), ticket_id: brief.id, author_user_id: originalUser.id, author_name: originalUser.display_name, body: 'Noted elsewhere', mentions: [], edited: false }]
  world.bump(brief.id, { priority: 'high' })
  const failed = page.waitForResponse((response) => response.status() === 500 && new URL(response.url()).pathname.endsWith(`/tickets/${brief.id}`))
  await nextPoll(page, calls)
  await failed
  await expect(dialog.getByText('Noted elsewhere')).toBeVisible()
  await expect(title).toHaveValue('My own title')
  await expect(dialog.getByText('Could not load this ticket. Try again.')).toHaveCount(0)

  // Deleted elsewhere: the board and the ticket's own read both stop having it.
  answer = undefined
  world.tickets = world.tickets.filter((item) => item.id !== brief.id)
  world.version += 1
  await nextPoll(page, calls)
  await expect(dialog.getByText('This ticket was not found. It may have been deleted.')).toBeVisible()
  await expect(title).toHaveCount(0)
  await expect(card(column(page, 'To do'), 'Write the brief')).toHaveCount(0)

  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await expect(page.locator('[data-board-body]')).toBeFocused()
})

test('the window fills a phone screen and keeps title, status and details, then comments, in that order', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await prepareBoardView(page, [brief, ship])
  await page.goto(`${boardUrl}?ticket=${brief.id}`)
  const { dialog, status, heading } = parts(page)
  await expect(heading('Write the brief')).toBeVisible()

  expect(await dialog.boundingBox()).toEqual({ x: 0, y: 0, width: 390, height: 844 })
  const top = async (locator: Locator) => (await locator.boundingBox())?.y ?? Number.NaN
  expect(await top(heading('Write the brief'))).toBeLessThan(await top(status))
  expect(await top(status)).toBeLessThan(await top(dialog.getByRole('heading', { name: 'Comments' })))
  await dialog.getByRole('button', { name: 'Close', exact: true }).click()
  await expect(dialog).toHaveCount(0)
  await expect(board(page)).toBeVisible()
})
