import { expect, test, type Page } from '@playwright/test'

import { prepareBoardView, ticket } from './board-view-fixture'
import { avatarUrl, expectAvatarImage, expectAvatarInitials, serveAvatarImages } from './avatar-fixture'
import { ada, bao, boardLimit, candidate, checklist, columnId, guid, member, pageCursor, prepareBoards, roadmap, ticketId, unknownBoardId, type BoardCall } from './boards-fixture'

const railOff = ['Agents', 'Clawbook', 'OKR', 'Directory', 'Inbox', 'Settings']
const railOn = ['Agents', 'Clawbook', 'Boards', 'OKR', 'Directory', 'Inbox', 'Settings']
const rail = (page: Page) => page.getByRole('navigation', { name: 'Workspace', exact: true }).getByRole('link')
const writes = (calls: readonly BoardCall[]) => calls.filter((call) => call.method !== 'GET').map(({ method, path, body }) => ({ method, path, body }))
const reads = (calls: readonly BoardCall[], section: string) => calls.filter((call) => call.method === 'GET' && call.path.endsWith(`/${section}`))
const boardPath = (id: string) => `/api/boards/${id}`

async function openSettings(page: Page, tab?: string) {
  await page.getByRole('button', { name: 'Board settings', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Board settings' })
  await expect(dialog).toBeVisible()
  if (tab !== undefined) await dialog.getByRole('tab', { name: tab, exact: true }).click()
  return dialog
}

for (const width of [390, 1440]) {
  test(`S12.5: with boards off there is no Boards entry and its pages redirect at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    const { calls } = await prepareBoards(page, { enabled: false })

    await page.goto('/app/agents')

    await expect(page.getByRole('heading', { name: 'Agents', exact: true })).toBeVisible()
    await expect(rail(page)).toHaveText(railOff)
    await expect(page.locator('a[href="/app/boards"]')).toHaveCount(0)
    for (const path of ['/app/boards', `/app/boards/${roadmap.id}?ticket=${ticketId}`, '/app/Boards']) {
      await page.goto(path)
      await expect(page).toHaveURL('/app/agents')
      await expect(page.getByRole('heading', { name: 'Agents', exact: true })).toBeVisible()
    }
    expect(calls).toEqual([])
  })
}

for (const width of [390, 1440]) {
  test(`with boards on the rail lists Boards after Clawbook and the list shows each board with its role at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 })
    await prepareBoards(page)

    await page.goto('/app/agents')
    await expect(rail(page)).toHaveText(railOn)
    await rail(page).filter({ hasText: 'Boards' }).click()

    await expect(page).toHaveURL('/app/boards')
    await expect(page.getByRole('heading', { name: 'Boards', exact: true })).toBeVisible()
    await expect(page.getByRole('link', { name: /Roadmap/ })).toContainText('Board admin')
    await expect(page.getByRole('link', { name: /Roadmap/ })).toHaveAttribute('href', `/app/boards/${roadmap.id}`)
    await expect(page.getByRole('link', { name: /Launch checklist/ })).toContainText('Board member')
    await expect(page.getByRole('button', { name: /(new|create|add|rename|delete) board/i })).toHaveCount(0)
    await page.screenshot({ path: testInfo.outputPath('boards-list.png'), fullPage: true })
  })
}

test('the Boards entry stays hidden until the tenant read answers', async ({ page }) => {
  const { calls } = await prepareBoards(page)
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  await page.route('**/api/tenants/me', async (route) => {
    requested.resolve()
    await release.promise
    await route.fallback()
  })
  const admissionChecked = page.waitForResponse((response) => new URL(response.url()).pathname === '/api/company-admissions/mine/page')

  try {
    await page.goto('/app/boards')
    await requested.promise
    await admissionChecked

    await expect(page.getByRole('status', { name: 'Loading workspace' })).toBeVisible()
    await expect(page.locator('a[href="/app/boards"]')).toHaveCount(0)
    expect(calls).toEqual([])

    release.resolve()
    await expect(page.getByRole('heading', { name: 'Boards', exact: true })).toBeVisible()
    await expect(rail(page)).toHaveText(railOn)
  } finally {
    release.resolve()
  }
})

test('an organization with no boards explains where they are created', async ({ page }) => {
  await prepareBoards(page, { boards: [] })

  await page.goto('/app/boards')

  await expect(page.getByText('No boards yet', { exact: true })).toBeVisible()
  await expect(page.getByText(/creates boards in the admin console/)).toBeVisible()
  await expect(page.getByRole('link', { name: /Roadmap/ })).toHaveCount(0)
})

test('a board admin adds a person from the search and the person joins the list', async ({ page }, testInfo) => {
  const { calls } = await prepareBoards(page, { candidates: [
    { ...candidate(1, 'Cam Candidate'), avatar_url: avatarUrl(1) }, candidate(2, 'Cuong Candidate'), candidate(3, 'Dung Other'),
  ] })
  await serveAvatarImages(page)
  await page.goto(`/app/boards/${roadmap.id}`)
  await expect(page.getByRole('heading', { name: 'Roadmap', exact: true })).toBeVisible()
  const dialog = await openSettings(page, 'Add people')

  await expect(dialog.getByText('Cam Candidate', { exact: true })).toBeVisible()
  await expectAvatarImage(dialog.getByRole('listitem').filter({ hasText: 'Cam Candidate' }), avatarUrl(1))
  await expectAvatarInitials(dialog.getByRole('listitem').filter({ hasText: 'Dung Other' }), 'DO')
  await expect(dialog.getByText('Dung Other', { exact: true })).toBeVisible()
  await dialog.getByRole('searchbox', { name: 'Search by name or email' }).pressSequentially('cam')
  await expect(dialog.getByText('Cuong Candidate', { exact: true })).toHaveCount(0)
  await expect(dialog.getByText('Cam Candidate', { exact: true })).toBeVisible()
  // Typing three letters asks the engine once for the settled text, never for "c" or "ca".
  expect(reads(calls, 'member-candidates').map((call) => call.query.get('q'))).toEqual([null, 'cam'])
  await page.screenshot({ path: testInfo.outputPath('settings-add-people.png') })

  await dialog.getByRole('button', { name: 'Add Cam Candidate to this board' }).click()
  await expect(dialog.getByText('Cam Candidate', { exact: true })).toHaveCount(0)
  await expect(dialog.getByText('No people match “cam”.')).toBeVisible()
  expect(writes(calls)).toEqual([{ method: 'POST', path: `${boardPath(roadmap.id)}/members`, body: { user_id: guid('d', 1) } }])

  await dialog.getByRole('tab', { name: 'Members', exact: true }).click()
  await expect(dialog.getByText('Cam Candidate', { exact: true })).toBeVisible()
  await expectAvatarImage(dialog.getByRole('listitem').filter({ hasText: 'Cam Candidate' }), avatarUrl(1))
  await expectAvatarInitials(dialog.getByRole('listitem').filter({ hasText: 'Ada Admin' }), 'AA')
})

test('a refused add shows the engine reason and keeps the row', async ({ page }) => {
  await prepareBoards(page, {
    refuse: (call) => call.method === 'POST' && call.path.endsWith('/members')
      ? { status: 422, detail: { code: 'invalid_board_user', message: 'This person cannot be put on a board', user_id: guid('d', 1) } }
      : undefined,
  })
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page, 'Add people')

  await dialog.getByRole('button', { name: 'Add Cam Candidate to this board' }).click()

  await expect(dialog.getByRole('alert')).toContainText('This person cannot be added to the board.')
  await expect(dialog.getByText('Cam Candidate', { exact: true })).toBeVisible()
})

test('a board admin removes a member after confirming and has no Remove on an admin row', async ({ page }, testInfo) => {
  const { calls } = await prepareBoards(page)
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page)

  await expect(dialog.getByText('Ada Admin', { exact: true })).toBeVisible()
  await expect(dialog.getByText('Ines Inactive', { exact: true })).toBeVisible()
  await expect(dialog.getByText('Inactive', { exact: true })).toHaveCount(1)
  await expect(dialog.getByRole('button', { name: 'Remove Ada Admin from this board' })).toHaveCount(0)
  await page.screenshot({ path: testInfo.outputPath('settings-members.png') })

  await dialog.getByRole('button', { name: 'Remove Bao Member from this board' }).click()
  const confirmation = dialog.getByRole('group', { name: 'Remove Bao Member from this board?' })
  await expect(confirmation).toBeFocused()
  expect(writes(calls)).toEqual([])
  await confirmation.getByRole('button', { name: 'Cancel', exact: true }).click()
  await expect(dialog.getByRole('button', { name: 'Remove Bao Member from this board' })).toBeFocused()

  await dialog.getByRole('button', { name: 'Remove Bao Member from this board' }).click()
  await dialog.getByRole('group', { name: 'Remove Bao Member from this board?' }).getByRole('button', { name: 'Remove', exact: true }).click()

  await expect(dialog.getByText('Bao Member', { exact: true })).toHaveCount(0)
  await expect(dialog.getByRole('heading', { name: 'People on this board' })).toBeFocused()
  expect(writes(calls)).toEqual([{ method: 'DELETE', path: `${boardPath(roadmap.id)}/members/${bao.user_id}`, body: undefined }])
})

test('an organization admin can remove a board admin', async ({ page }) => {
  const { calls } = await prepareBoards(page, { boards: [{ ...roadmap, role: 'org_admin' }, checklist] })
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page)

  await dialog.getByRole('button', { name: 'Remove Ada Admin from this board' }).click()
  await dialog.getByRole('group', { name: 'Remove Ada Admin from this board?' }).getByRole('button', { name: 'Remove', exact: true }).click()

  await expect(dialog.getByText('Ada Admin', { exact: true })).toHaveCount(0)
  expect(writes(calls)).toEqual([{ method: 'DELETE', path: `${boardPath(roadmap.id)}/members/${ada.user_id}`, body: undefined }])
})

test('a member already gone reads as removed and the list refreshes without them', async ({ page }) => {
  const { state } = await prepareBoards(page, {
    refuse: (call) => call.method === 'DELETE' ? { status: 404, detail: 'Board member not found' } : undefined,
  })
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page)
  await expect(dialog.getByText('Bao Member', { exact: true })).toBeVisible()
  state.members = [ada]

  await dialog.getByRole('button', { name: 'Remove Bao Member from this board' }).click()
  await dialog.getByRole('group', { name: 'Remove Bao Member from this board?' }).getByRole('button', { name: 'Remove', exact: true }).click()

  await expect(dialog.getByRole('alert')).toHaveText('This person is no longer on the board.')
  await expect(dialog.getByText('Bao Member', { exact: true })).toHaveCount(0)
  await expect(dialog.getByText('Ada Admin', { exact: true })).toBeVisible()
})

test('the member list pages by cursor and shows a person once', async ({ page }) => {
  const people = Array.from({ length: 120 }, (_, index) => member(index + 10, `Person ${index + 1}`))
  const { calls } = await prepareBoards(page, { members: people })
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page)

  await expect(dialog.getByText('Person 50', { exact: true })).toBeVisible()
  await expect(dialog.getByText('Person 51', { exact: true })).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Load more' }).click()
  await expect(dialog.getByText('Person 100', { exact: true })).toBeVisible()
  await dialog.getByRole('button', { name: 'Load more' }).click()
  await expect(dialog.getByText('Person 120', { exact: true })).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Load more' })).toHaveCount(0)

  expect(reads(calls, 'members').map((call) => call.query.get('cursor'))).toEqual([null, `${pageCursor}50`, `${pageCursor}100`])
})

test('a plain board member sees the columns but no settings control and no people requests', async ({ page }) => {
  const { calls } = await prepareBoards(page)

  await page.goto(`/app/boards/${checklist.id}`)

  await expect(page.getByRole('heading', { name: 'Launch checklist', exact: true })).toBeVisible()
  await expect(page.getByText('Board member', { exact: true })).toBeVisible()
  await expect(page.getByRole('region', { name: 'Board columns' }).getByRole('heading')).toHaveText(['To do', 'Doing', 'Done'])
  await expect(page.getByRole('button', { name: 'Board settings' })).toHaveCount(0)
  expect(calls.filter((call) => /\/(members|member-candidates)$/.test(call.path))).toEqual([])
})

test('the board page opens the ticket a ticket link names over the columns', async ({ page }) => {
  await prepareBoardView(page, [ticket(1, columnId(1), 'Write the brief')])

  await page.goto(`/app/boards/${roadmap.id}?ticket=${ticketId}`)

  await expect(page.getByRole('dialog').getByRole('heading', { name: 'Write the brief' })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page).toHaveURL(`/app/boards/${roadmap.id}`)
  await expect(page.getByRole('heading', { name: 'Roadmap', exact: true })).toBeVisible()
  await expect(page.getByRole('region', { name: 'Board columns' }).getByRole('heading')).toHaveText(['To do', 'Doing', 'Done'])
  await expect(page.getByRole('alert')).toHaveCount(0)
  await expect(page.locator('[data-sonner-toast]')).toHaveCount(0)
  await page.getByRole('link', { name: 'Back to boards' }).click()
  await expect(page).toHaveURL('/app/boards')
})

test('a board without columns tells an admin where to add them and a member who sets them', async ({ page }) => {
  await prepareBoards(page, { columns: [] })

  await page.goto(`/app/boards/${roadmap.id}`)
  await expect(page.getByText('This board has no columns yet. Add the first one in Board settings.')).toBeVisible()
  await page.goto(`/app/boards/${checklist.id}`)
  await expect(page.getByText('This board has no columns yet. A board admin sets them up.')).toBeVisible()
})

test('a board that is missing or out of reach shows a calm not-found state', async ({ page }) => {
  await prepareBoards(page)

  await page.goto(`/app/boards/${unknownBoardId}?ticket=${ticketId}`)

  await expect(page.getByRole('heading', { name: 'Board not found', exact: true })).toBeVisible()
  await expect(page.getByText('This board was not found, or you do not have access to it.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Board settings' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Retry' })).toHaveCount(0)
  await page.getByRole('link', { name: 'Back to boards' }).click()
  await expect(page).toHaveURL('/app/boards')
  await expect(page.getByRole('link', { name: /Roadmap/ })).toBeVisible()
})

test('columns can be added, renamed and moved, and the requests carry what the person asked for', async ({ page }, testInfo) => {
  const { calls } = await prepareBoards(page)
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page, 'Columns')
  const rows = dialog.locator('[data-column-row]')
  await expect(rows).toHaveText(['To do', 'Doing', 'Done'])

  // Add: the name is trimmed, and a blank one is refused before any request.
  await dialog.getByRole('button', { name: 'Add column' }).click()
  await expect(dialog.getByRole('alert')).toHaveText('Enter a column name.')
  await expect(dialog.getByLabel('New column name')).toHaveAttribute('aria-invalid', 'true')
  expect(writes(calls)).toEqual([])
  await dialog.getByLabel('New column name').fill('  Review  ')
  await dialog.getByRole('button', { name: 'Add column' }).click()
  await expect(rows).toHaveText(['To do', 'Doing', 'Done', 'Review'])
  await expect(dialog.getByLabel('New column name')).toHaveValue('')

  // Rename.
  await dialog.getByRole('button', { name: 'Rename Doing' }).click()
  const field = dialog.getByLabel('Column name', { exact: true })
  await expect(field).toBeFocused()
  await field.fill('In progress')
  await dialog.getByRole('button', { name: 'Save', exact: true }).click()
  await expect(rows).toHaveText(['To do', 'In progress', 'Done', 'Review'])
  await expect(dialog.getByRole('button', { name: 'Rename In progress' })).toBeFocused()

  // Move: up from the third place goes behind the first, up again goes first; the arrow that ran out passes focus on.
  await dialog.getByRole('button', { name: 'Move Done up' }).click()
  await expect(rows).toHaveText(['To do', 'Done', 'In progress', 'Review'])
  await dialog.getByRole('button', { name: 'Move Done up' }).click()
  await expect(rows).toHaveText(['Done', 'To do', 'In progress', 'Review'])
  await expect(dialog.getByRole('button', { name: 'Move Done up' })).toBeDisabled()
  await expect(dialog.getByRole('button', { name: 'Move Done down' })).toBeFocused()
  await page.screenshot({ path: testInfo.outputPath('settings-columns.png') })

  expect(writes(calls).map(({ method, path, body }) => ({ method, path: path.replace(boardPath(roadmap.id), ''), body }))).toEqual([
    { method: 'POST', path: '/columns', body: { name: 'Review' } },
    { method: 'PATCH', path: `/columns/${columnId(2)}`, body: { name: 'In progress' } },
    { method: 'PATCH', path: `/columns/${columnId(3)}`, body: { after_id: columnId(1) } },
    { method: 'PATCH', path: `/columns/${columnId(3)}`, body: { after_id: null } },
  ])
})

test('Escape cancels an open inline form first and the Close button then returns focus to the opener', async ({ page }) => {
  const { calls } = await prepareBoards(page)
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page, 'Columns')

  await dialog.getByRole('button', { name: 'Rename Doing' }).click()
  await dialog.getByLabel('Column name', { exact: true }).fill('Draft')
  await page.keyboard.press('Escape')
  await expect(dialog.getByLabel('Column name', { exact: true })).toHaveCount(0)
  await expect(dialog).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Rename Doing' })).toBeFocused()

  await dialog.getByRole('button', { name: 'Delete Doing' }).click()
  await expect(dialog.getByRole('group', { name: 'Delete “Doing”?' })).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(dialog.getByRole('group', { name: 'Delete “Doing”?' })).toHaveCount(0)
  await expect(dialog).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Delete Doing' })).toBeFocused()
  expect(writes(calls)).toEqual([])

  await dialog.getByRole('button', { name: 'Close', exact: true }).click()
  await expect(dialog).toBeHidden()
  await expect(page.getByRole('button', { name: 'Board settings', exact: true })).toBeFocused()
})

test('a duplicate column name is refused in place and a full board says how many columns it holds', async ({ page }) => {
  await prepareBoards(page)
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page, 'Columns')

  await dialog.getByLabel('New column name').fill('to do')
  await dialog.getByRole('button', { name: 'Add column' }).click()
  await expect(dialog.getByRole('alert')).toHaveText('A column with this name already exists. Choose another name.')
  await expect(dialog.getByLabel('New column name')).toHaveAttribute('aria-invalid', 'true')
  await expect(dialog.getByLabel('New column name')).toHaveValue('to do')
})

test('a board at the column limit reports the limit', async ({ page }) => {
  const full = Array.from({ length: boardLimit }, (_, index) => ({ id: columnId(index + 1), name: `Column ${index + 1}` }))
  await prepareBoards(page, { columns: full })
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page, 'Columns')
  await expect(dialog.locator('[data-column-row]')).toHaveCount(boardLimit)

  await dialog.getByLabel('New column name').fill('One too many')
  await dialog.getByRole('button', { name: 'Add column' }).click()

  await expect(dialog.getByRole('alert')).toHaveText('A board can have at most 20 columns.')
  await expect(dialog.locator('[data-column-row]')).toHaveCount(boardLimit)
})

test('an empty column is deleted after one confirmation and focus moves to the list heading', async ({ page }) => {
  const { calls } = await prepareBoards(page)
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page, 'Columns')

  await dialog.getByRole('button', { name: 'Delete Done' }).click()
  const confirmation = dialog.getByRole('group', { name: 'Delete “Done”?' })
  await expect(confirmation).toBeFocused()
  await confirmation.getByRole('button', { name: 'Cancel', exact: true }).click()
  await expect(dialog.getByRole('button', { name: 'Delete Done' })).toBeFocused()
  expect(writes(calls)).toEqual([])

  await dialog.getByRole('button', { name: 'Delete Done' }).click()
  await dialog.getByRole('group', { name: 'Delete “Done”?' }).getByRole('button', { name: 'Delete', exact: true }).click()

  await expect(dialog.locator('[data-column-row]')).toHaveText(['To do', 'Doing'])
  await expect(dialog.getByRole('heading', { name: 'Columns' })).toBeFocused()
  expect(writes(calls)).toEqual([{ method: 'DELETE', path: `${boardPath(roadmap.id)}/columns/${columnId(3)}`, body: undefined }])
  expect(calls.filter((call) => call.method === 'DELETE').map((call) => call.query.has('move_to'))).toEqual([false])
})

test('a column that holds tickets asks where they go and then deletes with move_to', async ({ page }, testInfo) => {
  const { calls } = await prepareBoards(page, { tickets: { [columnId(2)]: 3 } })
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page, 'Columns')

  await dialog.getByRole('button', { name: 'Delete Doing' }).click()
  await dialog.getByRole('group', { name: 'Delete “Doing”?' }).getByRole('button', { name: 'Delete', exact: true }).click()

  const asking = dialog.getByRole('group', { name: 'Delete “Doing”?' })
  await expect(asking.getByText('This column still has tickets. Choose a column to move them to.')).toBeVisible()
  await expect(asking.getByRole('button', { name: 'Delete and move tickets' })).toBeDisabled()
  await expect(asking.getByLabel('Move tickets to').getByRole('option')).toHaveText(['Choose a column', 'To do', 'Done'])
  await page.screenshot({ path: testInfo.outputPath('settings-delete-target.png') })
  await asking.getByLabel('Move tickets to').selectOption({ label: 'Done' })
  await asking.getByRole('button', { name: 'Delete and move tickets' }).click()

  await expect(dialog.locator('[data-column-row]')).toHaveText(['To do', 'Done'])
  const deletes = calls.filter((call) => call.method === 'DELETE')
  expect(deletes.map((call) => call.query.get('move_to'))).toEqual([null, columnId(3)])
  expect(deletes.map((call) => call.path)).toEqual(Array(2).fill(`${boardPath(roadmap.id)}/columns/${columnId(2)}`))
})

test('a column whose tickets have nowhere to go says to add another column first', async ({ page }) => {
  await prepareBoards(page, { columns: [{ id: columnId(1), name: 'Only' }], tickets: { [columnId(1)]: 2 } })
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page, 'Columns')

  await dialog.getByRole('button', { name: 'Delete Only' }).click()
  await dialog.getByRole('group', { name: 'Delete “Only”?' }).getByRole('button', { name: 'Delete', exact: true }).click()

  await expect(dialog.getByText('Add another column first, so the tickets in this one have somewhere to go.')).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Delete and move tickets' })).toBeDisabled()
})

test('a move refused for a changed order refreshes the columns and asks to try again', async ({ page }) => {
  const { state } = await prepareBoards(page, {
    refuse: (call) => call.method === 'PATCH' ? { status: 422, detail: { code: 'invalid_after_column', message: 'after_id must name another column of this board' } } : undefined,
  })
  await page.goto(`/app/boards/${roadmap.id}`)
  const dialog = await openSettings(page, 'Columns')
  state.columns = [state.columns[2]!, ...state.columns.slice(0, 2)]

  await dialog.getByRole('button', { name: 'Move Done up' }).click()

  await expect(dialog.getByRole('alert')).toContainText('The columns changed while you were working.')
  await expect(dialog.locator('[data-column-row]')).toContainText(['Done', 'To do', 'Doing'])
})
