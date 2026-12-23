import { expect, test, type Page } from '@playwright/test'

import { columnId, type Refusal } from './boards-fixture'
import {
  alice, bob, boardBeacon, boardUrl, card, column, holdTicketCreate, isTicketCreate, pick, prepareBoardView, ticket, ticketCreates, writes,
} from './board-view-fixture'

const brief = ticket(1, columnId(1), 'Write the brief')
const review = ticket(2, columnId(1), 'Review the brief')

const ticketLimit = {
  status: 409, detail: { code: 'ticket_limit_reached', message: 'A board holds at most 5000 tickets', limit: 5000 },
} satisfies Refusal

// The rest of the page is hidden from the accessibility tree while the dialog is open: the trigger and the column are found by role only when it is closed.
const trigger = (page: Page) => column(page, 'To do').getByRole('button', { name: 'Add a ticket to To do' })

function createDialog(page: Page) {
  const dialog = page.getByRole('dialog', { name: 'Add a ticket to To do' })
  return {
    dialog,
    title: dialog.getByRole('textbox', { name: 'Title', exact: true }),
    description: dialog.getByRole('combobox', { name: 'Description', exact: true }),
    options: dialog.getByRole('listbox', { name: 'People and agents' }).getByRole('option'),
    type: dialog.getByRole('combobox', { name: 'Type', exact: true }),
    priority: dialog.getByRole('combobox', { name: 'Priority', exact: true }),
    change: dialog.getByRole('button', { name: 'Change assignee', exact: true }),
    clear: dialog.getByRole('button', { name: 'Clear assignee', exact: true }),
    search: dialog.getByRole('textbox', { name: 'Search people', exact: true }),
    add: dialog.getByRole('button', { name: 'Add ticket', exact: true }),
    cancel: dialog.getByRole('button', { name: 'Cancel', exact: true }),
    alert: dialog.getByRole('alert'),
  }
}

async function openCreateDialog(page: Page) {
  await trigger(page).click()
  const parts = createDialog(page)
  await expect(parts.dialog).toBeVisible()
  return parts
}

/** Types a text that opens the mention list and waits until the list has settled on the three people and agents "ali" finds. */
async function askAboutAli({ dialog, description, options }: ReturnType<typeof createDialog>) {
  await description.click()
  await description.pressSequentially('Ask @ali')
  await expect(options).toHaveText([/Alice Cooper/, /Alina Park/, /Alibi Bot/])
  // Enter and Tab pick only once the search has answered the text typed so far.
  await expect(dialog.getByRole('status').filter({ hasText: '3 people and agents found' })).toBeAttached()
}

test('E1 a title alone makes a ticket at the bottom of its column with no other field, and focus returns to the button that opened the dialog', async ({ page }) => {
  const { calls } = await prepareBoardView(page, [brief, review])
  await page.goto(boardUrl)
  const todo = column(page, 'To do')
  await expect(card(todo, 'Review the brief')).toBeVisible()

  const { dialog, title } = await openCreateDialog(page)
  await expect(title).toBeFocused()
  await title.fill('Plan the launch')
  await title.press('Enter')

  await expect.poll(() => writes(calls).map((call) => call.body)).toEqual([{ id: expect.any(String), column_id: columnId(1), title: 'Plan the launch' }])
  await expect(dialog).toHaveCount(0)
  await expect(trigger(page)).toBeFocused()
  await expect(todo.locator('[data-ticket-card]')).toHaveText([/Write the brief/, /Review the brief/, /Plan the launch/])
})

test('E2 a ticket with a description, a mention and an assignee goes to the server whole, and its card and window show them', async ({ page }) => {
  const { calls } = await prepareBoardView(page, [brief, review])
  await page.goto(boardUrl)
  await expect(card(column(page, 'To do'), 'Review the brief')).toBeVisible()

  const parts = await openCreateDialog(page)
  const { dialog, title, description, change, clear, search, add } = parts
  await title.fill('Plan the launch')
  await askAboutAli(parts)
  await page.keyboard.press('Enter')
  await expect(description).toHaveValue(`Ask @${alice.label} `)
  await expect(description).toHaveAttribute('aria-expanded', 'false')

  await change.click()
  await search.fill('bob')
  await dialog.getByRole('button', { name: bob.label }).click()
  await expect(clear).toBeVisible()

  await add.click()
  await expect.poll(() => writes(calls).map((call) => call.body)).toEqual([{
    id: expect.any(String), column_id: columnId(1), title: 'Plan the launch', description: expect.stringContaining(`@${alice.label}`),
    mentions: [{ kind: 'user', id: alice.id }], assignee_id: bob.id,
  }])
  await expect(dialog).toHaveCount(0)

  const created = card(column(page, 'To do'), 'Plan the launch')
  await expect(created).toContainText(`Assigned to ${bob.label}`)
  await expect(created.getByText('BS', { exact: true })).toBeVisible()

  await created.getByRole('button', { name: /^Plan the launch/ }).click()
  const opened = page.getByRole('dialog')
  await expect(opened.getByRole('heading', { name: 'Plan the launch' })).toBeVisible()
  await expect(opened.getByRole('region', { name: 'Description' })).toContainText(`Ask @${alice.label}`)
  await expect(opened.locator('[data-mention]')).toHaveText(`@${alice.label}`)
})

test('E3 Escape closes one layer at a time, Enter in the people search sends nothing, and Escape or Cancel discards the draft without a write', async ({ page }) => {
  const { calls } = await prepareBoardView(page, [brief, review])
  await page.goto(boardUrl)
  await expect(card(column(page, 'To do'), 'Review the brief')).toBeVisible()

  const parts = await openCreateDialog(page)
  const { dialog, title, description, options, change, search, cancel } = parts
  await title.fill('Draft title')
  await askAboutAli(parts)

  await page.keyboard.press('Escape')
  await expect(options).toHaveCount(0)
  await expect(description).toHaveAttribute('aria-expanded', 'false')
  await expect(description).toHaveValue('Ask @ali')
  await expect(dialog).toBeVisible()

  await change.click()
  await search.press('Enter')
  await boardBeacon(page)
  expect(writes(calls)).toEqual([])

  await search.press('Escape')
  await expect(search).toHaveCount(0)
  await expect(change).toBeFocused()
  await expect(dialog).toBeVisible()

  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await expect(trigger(page)).toBeFocused()
  await boardBeacon(page)
  expect(writes(calls)).toEqual([])

  await trigger(page).click()
  await expect(dialog).toBeVisible()
  await expect(title).toHaveValue('')
  await expect(description).toHaveValue('')

  await title.fill('Another draft')
  await cancel.click()
  await expect(dialog).toHaveCount(0)
  await trigger(page).click()
  await expect(dialog).toBeVisible()
  await expect(title).toHaveValue('')
  await boardBeacon(page)
  expect(writes(calls)).toEqual([])
})

test('E4 a create in flight cannot be dismissed, a refused one keeps the draft and its id until the text changes, and a later one succeeds', async ({ page }) => {
  let refusal: Refusal | undefined = ticketLimit
  const { calls } = await prepareBoardView(page, [brief, review], { refuse: (call) => (isTicketCreate(call) ? refusal : undefined) })
  const hold = await holdTicketCreate(page)
  await page.goto(boardUrl)
  const todo = column(page, 'To do')
  await expect(card(todo, 'Review the brief')).toBeVisible()

  const { dialog, title, description, add, cancel, alert } = await openCreateDialog(page)
  await title.fill('Plan the launch')
  await description.fill('Notes for the launch')
  const cards = page.locator('[data-ticket-card]')
  const sent = (count: number) => expect.poll(() => ticketCreates(calls).length).toBe(count)

  try {
    await add.click()
    await hold.arrived
    // The card drawn before the server answers has no number yet, so it shows no key.
    await expect(cards.filter({ hasText: 'Plan the launch' })).toHaveCount(1)
    await expect(cards.filter({ hasText: 'Plan the launch' })).not.toContainText('ROAD-')
    await expect(add).toBeDisabled()
    await expect(cancel).toBeDisabled()
    await page.keyboard.press('Escape')
    await page.mouse.click(5, 5)
    await expect(dialog).toBeVisible()
  } finally {
    hold.release()
  }

  await expect(alert).toContainText('This board already has 5000 tickets, the most it can hold.')
  await expect(title).toHaveValue('Plan the launch')
  await expect(description).toHaveValue('Notes for the launch')
  await expect(cards).toHaveText([/Write the brief/, /Review the brief/])
  await page.mouse.click(5, 5)
  await expect(dialog).toBeVisible()
  await expect(title).toHaveValue('Plan the launch')

  await expect(add).toBeEnabled()
  await add.click()
  await sent(2)
  await expect(add).toBeEnabled()

  await title.fill('Plan the launch now')
  await add.click()
  await sent(3)
  await expect(add).toBeEnabled()

  refusal = undefined
  await add.click()
  await expect(dialog).toHaveCount(0)
  await expect(trigger(page)).toBeFocused()
  await expect(todo.locator('[data-ticket-card]')).toHaveText([/Write the brief/, /Review the brief/, /Plan the launch now/])

  const creates = ticketCreates(calls)
  expect(creates.map((body) => body.title)).toEqual(['Plan the launch', 'Plan the launch', 'Plan the launch now', 'Plan the launch now'])
  const ids = creates.map((body) => body.id)
  expect(ids[1]).toBe(ids[0])
  expect(ids[2]).not.toBe(ids[0])
  expect(ids[3]).toBe(ids[2])
})

test('E5 a type changed after a refusal makes a new ticket id, and only what differs from the defaults is sent', async ({ page }) => {
  let refusal: Refusal | undefined = ticketLimit
  const { calls } = await prepareBoardView(page, [brief], { refuse: (call) => (isTicketCreate(call) ? refusal : undefined) })
  await page.goto(boardUrl)
  const todo = column(page, 'To do')
  await expect(card(todo, 'Write the brief')).toBeVisible()

  const { dialog, title, type, priority, add, alert } = await openCreateDialog(page)
  await expect(type).toHaveValue('task')
  await expect(priority).toHaveValue('medium')
  await title.fill('Plan the launch')
  await add.click()
  await expect(alert).toContainText('This board already has 5000 tickets, the most it can hold.')

  refusal = undefined
  await pick(type, 'Bug')
  await add.click()
  await expect(dialog).toHaveCount(0)

  const [first, second] = ticketCreates(calls)
  expect(first).toEqual({ id: expect.any(String), column_id: columnId(1), title: 'Plan the launch' })
  expect(second).toEqual({ id: expect.any(String), column_id: columnId(1), title: 'Plan the launch', type: 'bug' })
  expect(second?.id).not.toBe(first?.id)
  const created = card(todo, 'Plan the launch')
  await expect(created.locator('[data-ticket-type="bug"]')).toBeVisible()
  await expect(created.getByText('ROAD-2', { exact: true })).toBeVisible()
})

test('E6 a priority chosen in the dialog goes with the ticket, and a new dialog starts from the defaults again', async ({ page }) => {
  const { calls } = await prepareBoardView(page, [brief])
  await page.goto(boardUrl)
  const todo = column(page, 'To do')
  await expect(card(todo, 'Write the brief')).toBeVisible()

  const { dialog, title, type, priority, add } = await openCreateDialog(page)
  await title.fill('Plan the launch')
  await pick(type, 'Story')
  await pick(priority, 'Highest')
  await add.click()
  await expect(dialog).toHaveCount(0)
  expect(ticketCreates(calls)).toEqual([{ id: expect.any(String), column_id: columnId(1), title: 'Plan the launch', type: 'story', priority: 'highest' }])

  await trigger(page).click()
  await expect(type).toHaveValue('task')
  await expect(priority).toHaveValue('medium')
})
