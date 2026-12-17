import { expect, test } from '@playwright/test'

import {
  approvalRow, cursorAfter, decide, entries, entry, filter, navigateInApp, pager, permissionsPath, prepareApprovals, privateArguments, routeApprovals, rowsOf, stored, toast,
} from './agent-approvals-fixture'
import { delayedAgent, originalAgent } from './session-fencing-fixture'

test('the first visit reads one bounded page of pending requests and never the whole history', async ({ page }) => {
  // Given
  const rows = rowsOf(60)
  const fake = await prepareApprovals(page, rows)
  // When
  await page.goto(permissionsPath())
  // Then
  await expect(entries(page)).toHaveCount(25)
  await expect(entry(page, rows[24]!)).toBeVisible()
  await expect(entry(page, rows[25]!)).toHaveCount(0)
  await expect(filter(page)).toHaveValue('pending')
  await expect(pager(page).getByRole('status')).toHaveText('Page 1')
  await expect(pager(page).getByRole('button', { name: 'Previous', exact: true })).toBeDisabled()
  await expect(pager(page).getByRole('button', { name: 'Next', exact: true })).toBeEnabled()
  expect(fake.requests).toEqual([{ limit: '25', status_filter: 'pending' }])
  fake.clean()
})

test('a stored outcome shows apart from the decision and never exposes private arguments', async ({ page }) => {
  // Given
  const [pending, succeeded, failed, notDispatched, unknown, legacy, rejected] = rowsOf(7)
  const rows = [
    pending!, stored(succeeded!, 'succeeded'), stored(failed!, 'failed'), stored(notDispatched!, 'not_dispatched'),
    stored(unknown!, 'unknown'), stored(legacy!, null), { ...rejected!, status: 'rejected' as const, resolved_at: '2030-01-01T13:00:00.000Z' },
  ]
  const fake = await prepareApprovals(page, rows)
  await page.goto(permissionsPath())
  await expect(entry(page, pending!)).toBeVisible()
  // When
  await filter(page).selectOption('all')
  // Then
  await expect(entries(page)).toHaveCount(7)
  await expect(decide(page, pending!, 'Approve')).toBeEnabled()
  await expect(decide(page, pending!, 'Reject')).toBeEnabled()
  await expect(entry(page, succeeded!)).toContainText('Ran successfully')
  await expect(entry(page, succeeded!)).toContainText('The tool finished and reported success.')
  await expect(entry(page, failed!)).toContainText('Run failed')
  await expect(entry(page, failed!)).toContainText('The tool started and reported an error.')
  await expect(entry(page, notDispatched!)).toContainText('Did not run')
  await expect(entry(page, notDispatched!)).toContainText('The request failed before the tool started, so nothing ran.')
  await expect(entry(page, unknown!)).toContainText('Outcome unknown')
  await expect(entry(page, unknown!)).toContainText('Check the destination before asking the agent to repeat this action.')
  // An approval stored before outcomes were recorded is never read as a success.
  await expect(entry(page, legacy!)).toContainText('Outcome unknown')
  await expect(entry(page, rejected!)).not.toContainText(/Ran successfully|Run failed|Did not run|Outcome unknown/)
  for (const row of [succeeded!, failed!, notDispatched!, unknown!, legacy!, rejected!]) {
    await expect(entry(page, row).getByRole('button', { name: /^(Approve|Reject)$/ })).toHaveCount(0)
  }
  await expect(page.getByText(privateArguments)).toHaveCount(0)
  expect(fake.requests).toEqual([{ limit: '25', status_filter: 'pending' }, { limit: '25' }])
  fake.clean()
})

test('changing the filter restarts at the first page and never flashes the previous filter', async ({ page }) => {
  // Given
  const pending = rowsOf(30)
  const approved = [100, 101, 102].map((index) => stored(approvalRow(index), 'succeeded'))
  const fake = await prepareApprovals(page, [...pending, ...approved])
  await page.goto(permissionsPath())
  await expect(entries(page)).toHaveCount(25)
  await pager(page).getByRole('button', { name: 'Next', exact: true }).click()
  await expect(entries(page)).toHaveCount(5)
  await expect(pager(page).getByRole('status')).toHaveText('Page 2')
  const slow = fake.holdPage((request) => request.filter === 'approved')
  // When
  await filter(page).selectOption('approved')
  await slow.requested
  // Then
  await expect(entries(page)).toHaveCount(0)
  await expect(page.getByRole('status').filter({ hasText: 'Loading approvals…' })).toBeVisible()
  await expect(pager(page).getByRole('status')).toHaveText('Page 1')
  slow.release()
  await expect(entries(page)).toHaveCount(3)
  await expect(entry(page, pending[0]!)).toHaveCount(0)
  await filter(page).selectOption('all')
  await expect(entries(page)).toHaveCount(25)
  expect(fake.requests).toEqual([
    { limit: '25', status_filter: 'pending' },
    { limit: '25', status_filter: 'pending', cursor: cursorAfter(pending[24]!) },
    { limit: '25', status_filter: 'approved' },
    { limit: '25' },
  ])
  fake.clean()
})

test('a failed page is not an empty list and its retry reads the same page again', async ({ page }) => {
  // Given
  const rows = rowsOf(30)
  const fake = await prepareApprovals(page, rows)
  fake.failNextPage(503)
  // When
  await page.goto(permissionsPath())
  // Then
  await expect(toast(page, 'Unable to load approval requests. Try again.')).toBeVisible()
  await expect(page.getByText(/No approval requests/)).toHaveCount(0)
  await expect(entries(page)).toHaveCount(0)
  await expect(page.getByText('private backend error')).toHaveCount(0)
  await page.getByRole('button', { name: 'Retry approvals', exact: true }).click()
  await expect(entries(page)).toHaveCount(25)
  fake.failNextPage(503)
  await pager(page).getByRole('button', { name: 'Next', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Retry approvals', exact: true })).toBeVisible()
  await expect(pager(page).getByRole('button', { name: 'Previous', exact: true })).toBeEnabled()
  await page.getByRole('button', { name: 'Retry approvals', exact: true }).click()
  await expect(entries(page)).toHaveCount(5)
  expect(fake.requests.map((request) => request['cursor'] ?? null)).toEqual([null, null, cursorAfter(rows[24]!), cursorAfter(rows[24]!)])
  fake.clean()
})

test('a continuation the engine rejects restarts from the first page', async ({ page }) => {
  // Given
  const rows = rowsOf(30)
  const fake = await prepareApprovals(page, rows)
  await page.goto(permissionsPath())
  await expect(entries(page)).toHaveCount(25)
  fake.failNextPage(400)
  // When
  await pager(page).getByRole('button', { name: 'Next', exact: true }).click()
  await page.getByRole('button', { name: 'Restart approvals', exact: true }).click()
  // Then
  await expect(entries(page)).toHaveCount(25)
  await expect(pager(page).getByRole('status')).toHaveText('Page 1')
  fake.clean()
})

test('unsaved access changes survive filtering, paging and decisions', async ({ page }) => {
  // Given
  const rows = rowsOf(27)
  const fake = await prepareApprovals(page, rows)
  await page.goto(permissionsPath())
  await expect(entries(page)).toHaveCount(25)
  await page.locator('#agent-access-scope').selectOption('private')
  await expect(page.getByText('You have unsaved changes.')).toBeVisible()
  // When
  await pager(page).getByRole('button', { name: 'Next', exact: true }).click()
  await expect(entries(page)).toHaveCount(2)
  await decide(page, rows[25]!, 'Approve').click()
  await expect(entries(page)).toHaveCount(1)
  await filter(page).selectOption('all')
  await expect(entries(page)).toHaveCount(25)
  // Then
  await expect(page.locator('#agent-access-scope')).toHaveValue('private')
  await expect(page.getByText('You have unsaved changes.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Save access', exact: true })).toBeEnabled()
  fake.clean()
})

test('a late answer for the agent that was left never lands on the next agent', async ({ page }) => {
  // Given
  const left = rowsOf(3, originalAgent)
  const next = rowsOf(2, delayedAgent)
  const first = await prepareApprovals(page, left, originalAgent)
  const second = await routeApprovals(page, delayedAgent, next)
  const late = first.holdPage()
  await page.goto(permissionsPath(originalAgent))
  await late.requested
  // When
  await navigateInApp(page, permissionsPath(delayedAgent))
  await expect(entries(page)).toHaveCount(2)
  late.release()
  // A later read on the same screen is answered after the late one, so by then the late one has had its chance to land.
  await filter(page).selectOption('all')
  // Then
  await expect(entry(page, next[0]!)).toBeVisible()
  await expect(entries(page)).toHaveCount(2)
  await expect(page.getByText(left[0]!.action_type)).toHaveCount(0)
  expect(second.requests).toEqual([{ limit: '25', status_filter: 'pending' }, { limit: '25' }])
  first.clean()
  second.clean()
})

test('switching agents never shows the previous agent while the next requests load', async ({ page }) => {
  // Given
  const left = rowsOf(3, originalAgent)
  const next = rowsOf(2, delayedAgent)
  const first = await prepareApprovals(page, left, originalAgent)
  const second = await routeApprovals(page, delayedAgent, next)
  await page.goto(permissionsPath(originalAgent))
  await expect(entries(page)).toHaveCount(3)
  const slow = second.holdPage()
  // When
  await navigateInApp(page, permissionsPath(delayedAgent))
  await slow.requested
  // Then
  await expect(page.getByText(left[0]!.action_type)).toHaveCount(0)
  await expect(entries(page)).toHaveCount(0)
  slow.release()
  await expect(entries(page)).toHaveCount(2)
  await expect(entry(page, next[0]!)).toBeVisible()
  await expect(filter(page)).toHaveValue('pending')
  first.clean()
  second.clean()
})
