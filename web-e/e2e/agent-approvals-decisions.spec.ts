import { expect, test } from '@playwright/test'

import {
  decide, entries, entry, filter, navigateInApp, pager, permissionsPath, prepareApprovals, rowsOf, stored, toast,
} from './agent-approvals-fixture'
import { originalAgent, originalToken } from './session-fencing-fixture'

const unconfirmed = 'This decision could not be confirmed yet. Checking what was saved.'

for (const action of ['Approve', 'Reject'] as const) {
  test(`${action} refreshes the pending count in Settings even if the answer is lost after navigation`, async ({ page }) => {
    const rows = rowsOf(3)
    const fake = await prepareApprovals(page, rows)
    const settings = `/app/agents/${originalAgent.id}/settings`
    await page.route(`**/api/agents/${originalAgent.id}/metrics`, (route) => {
      expect(route.request().method()).toBe('GET')
      expect(route.request().headers().authorization).toBe(`Bearer ${originalToken}`)
      return route.fulfill({ json: { approvals: { pending: rows.filter((row) => row.status === 'pending').length } } })
    })
    await page.goto(settings)
    const metrics = page.getByText(/Tokens today/)
    await expect(metrics).toContainText('3 approvals')
    await navigateInApp(page, permissionsPath())
    if (action === 'Reject') fake.loseNextResolve(true)
    const saving = fake.holdResolve()
    try {
      await decide(page, rows[0]!, action).click()
      await saving.requested
      await navigateInApp(page, settings)
      await expect(metrics).toContainText('3 approvals')
    } finally {
      saving.release()
    }
    await expect(metrics).toContainText('2 approvals')
    expect(fake.calls).toEqual(['page pending first', `resolve ${rows[0]!.id} ${action.toLowerCase()}`])
    fake.clean()
  })
}

test('a decision locks only its own request, then reads back only the page on screen', async ({ page }) => {
  // Given
  const rows = rowsOf(3)
  const fake = await prepareApprovals(page, rows)
  await page.goto(permissionsPath())
  await expect(entries(page)).toHaveCount(3)
  const saving = fake.holdResolve()
  // When
  await decide(page, rows[1]!, 'Approve').click()
  await saving.requested
  // Then
  await expect(decide(page, rows[1]!, 'Approve')).toBeDisabled()
  await expect(decide(page, rows[1]!, 'Reject')).toBeDisabled()
  await expect(entry(page, rows[1]!)).toContainText('Saving decision…')
  await expect(decide(page, rows[0]!, 'Approve')).toBeEnabled()
  await expect(decide(page, rows[2]!, 'Reject')).toBeEnabled()
  saving.release()
  await expect(entry(page, rows[1]!)).toHaveCount(0)
  await expect(entries(page)).toHaveCount(2)
  await expect(toast(page, 'Ran successfully')).toBeVisible()
  expect(fake.calls).toEqual(['page pending first', `resolve ${rows[1]!.id} approve`, 'page pending first'])
  fake.clean()
})

test('a decision that settles while another filter is still on its first read reads that page again', async ({ page }) => {
  // Given
  const rows = rowsOf(3)
  const fake = await prepareApprovals(page, rows)
  await page.goto(permissionsPath())
  await expect(entries(page)).toHaveCount(3)
  const inTransit = fake.holdResolve()
  await decide(page, rows[1]!, 'Approve').click()
  await inTransit.requested
  // The other filter starts its first read before the decision is stored, and that answer is held.
  const stale = fake.holdPage((request) => request.filter === null)
  await filter(page).selectOption('all')
  await stale.requested
  // When: the decision settles first, then the stale answer is let go.
  inTransit.release()
  await expect(toast(page, 'Ran successfully')).toBeVisible()
  stale.release()
  // Then
  await expect(entry(page, rows[1]!)).toContainText('Ran successfully')
  await expect(entry(page, rows[1]!)).not.toContainText('Confirming the saved decision…')
  await expect(decide(page, rows[1]!, 'Approve')).toHaveCount(0)
  await expect(decide(page, rows[1]!, 'Reject')).toHaveCount(0)
  await expect(decide(page, rows[0]!, 'Approve')).toBeEnabled()
  // A later read comes after every read the decision could have caused, so the list below is complete.
  await filter(page).selectOption('approved')
  await expect(entries(page)).toHaveCount(1)
  expect(fake.calls).toEqual([
    'page pending first', `resolve ${rows[1]!.id} approve`, 'page all first', 'page all first', 'page approved first',
  ])
  fake.clean()
})

test('an approved request whose tool outcome is unknown warns now and still says so after a reload', async ({ page }) => {
  // Given
  const rows = rowsOf(2)
  const fake = await prepareApprovals(page, rows)
  fake.approveWith('unknown')
  await page.goto(permissionsPath())
  // When
  await decide(page, rows[0]!, 'Approve').click()
  // Then
  await expect(toast(page, 'Outcome unknown')).toContainText('Check the destination before asking the agent to repeat this action.')
  await page.reload()
  await filter(page).selectOption('approved')
  await expect(entry(page, rows[0]!)).toContainText('Outcome unknown')
  await expect(decide(page, rows[0]!, 'Approve')).toHaveCount(0)
  fake.clean()
})

for (const action of ['Approve', 'Reject'] as const) {
  test(`${action} on the last request of the last page steps back while another reviewer changes the list`, async ({ page }) => {
    // Given
    const rows = rowsOf(26)
    const fake = await prepareApprovals(page, rows)
    await page.goto(permissionsPath())
    await pager(page).getByRole('button', { name: 'Next', exact: true }).click()
    await expect(entries(page)).toHaveCount(1)
    await expect(pager(page).getByRole('status')).toHaveText('Page 2')
    // Another reviewer resolves the request this page continues from.
    fake.external(() => { Object.assign(rows[24]!, stored(rows[24]!, 'succeeded')) })
    // When
    await decide(page, rows[25]!, action).click()
    // Then
    await expect(pager(page).getByRole('status')).toHaveText('Page 1')
    await expect(entries(page)).toHaveCount(24)
    await expect(page.getByText(/No approval requests/)).toHaveCount(0)
    await expect(pager(page).getByRole('button', { name: 'Next', exact: true })).toBeDisabled()
    expect(fake.calls).toEqual([
      'page pending first', `page pending after ${rows[24]!.id}`, `resolve ${rows[25]!.id} ${action.toLowerCase()}`,
      `page pending after ${rows[24]!.id}`, 'page pending first',
    ])
    fake.clean()
  })
}

test('a lost answer keeps the request locked until the stored decision is read back', async ({ page }) => {
  // Given
  const rows = rowsOf(3)
  const fake = await prepareApprovals(page, rows)
  await page.goto(permissionsPath())
  await filter(page).selectOption('all')
  await expect(entries(page)).toHaveCount(3)
  fake.loseNextResolve(true)
  // The decision is the next call and its read-back the one after.
  const readBackNumber = fake.calls.length + 2
  const readBack = fake.holdPage((request) => request.number === readBackNumber)
  // When
  await decide(page, rows[1]!, 'Approve').click()
  await readBack.requested
  // Then
  await expect(toast(page, unconfirmed)).toBeVisible()
  await expect(toast(page, 'Unable to approve this request.')).toHaveCount(0)
  await expect(decide(page, rows[1]!, 'Approve')).toBeDisabled()
  await expect(decide(page, rows[1]!, 'Reject')).toBeDisabled()
  await expect(entry(page, rows[1]!)).toContainText('Confirming the saved decision…')
  readBack.release()
  await expect(entry(page, rows[1]!)).toContainText('Ran successfully')
  await expect(decide(page, rows[1]!, 'Approve')).toHaveCount(0)
  await expect(decide(page, rows[1]!, 'Reject')).toHaveCount(0)
  await expect(decide(page, rows[0]!, 'Approve')).toBeEnabled()
  fake.clean()
})

type Fake = Awaited<ReturnType<typeof prepareApprovals>>
const reason = 'Only the agent creator can decide this request.'
for (const refusal of [
  { name: 'a lost answer the engine never stored', queue: (fake: Fake) => fake.loseNextResolve(false), message: unconfirmed },
  { name: 'an unavailable engine', queue: (fake: Fake) => fake.refuseNextResolve(503), message: unconfirmed },
  { name: 'a refusal the engine gave', queue: (fake: Fake) => fake.refuseNextResolve(403, reason), message: reason },
]) {
  test(`${refusal.name} unlocks the request only once the read-back shows it is still pending`, async ({ page }) => {
    // Given
    const rows = rowsOf(2)
    const fake = await prepareApprovals(page, rows)
    await page.goto(permissionsPath())
    await expect(entries(page)).toHaveCount(2)
    refusal.queue(fake)
    const readBack = fake.holdPage((request) => request.number === 3)
    // When
    await decide(page, rows[0]!, 'Reject').click()
    await readBack.requested
    // Then
    await expect(toast(page, refusal.message)).toBeVisible()
    // Only an answer that said no is reported as a failure; a lost one is unconfirmed, never "failed".
    await expect(toast(page, 'Unable to reject this request.')).toHaveCount(0)
    await expect(decide(page, rows[0]!, 'Reject')).toBeDisabled()
    readBack.release()
    await expect(decide(page, rows[0]!, 'Reject')).toBeEnabled()
    await expect(decide(page, rows[0]!, 'Approve')).toBeEnabled()
    await decide(page, rows[0]!, 'Reject').click()
    await expect(entry(page, rows[0]!)).toHaveCount(0)
    expect(fake.calls).toEqual([
      'page pending first', `resolve ${rows[0]!.id} reject`, 'page pending first', `resolve ${rows[0]!.id} reject`, 'page pending first',
    ])
    fake.clean()
  })
}

test('a failed read-back keeps the decision locked and retries only the page on screen', async ({ page }) => {
  // Given
  const rows = rowsOf(2)
  const fake = await prepareApprovals(page, rows)
  await page.goto(permissionsPath())
  await filter(page).selectOption('all')
  await expect(entries(page)).toHaveCount(2)
  fake.loseNextResolve(true)
  fake.failNextPage(503)
  // When
  await decide(page, rows[0]!, 'Approve').click()
  // Then
  await expect(toast(page, 'Unable to load approval requests. Try again.')).toBeVisible()
  await expect(decide(page, rows[0]!, 'Approve')).toBeDisabled()
  await expect(decide(page, rows[0]!, 'Reject')).toBeDisabled()
  await expect(entry(page, rows[0]!)).toContainText('Confirming the saved decision…')
  await page.getByRole('button', { name: 'Retry approvals', exact: true }).click()
  await expect(entry(page, rows[0]!)).toContainText('Ran successfully')
  await expect(decide(page, rows[0]!, 'Approve')).toHaveCount(0)
  expect(fake.calls.slice(-3)).toEqual([`resolve ${rows[0]!.id} approve`, 'page all first', 'page all first'])
  fake.clean()
})
