import { expect, test, type Page } from '@playwright/test'

import { navigateInApp, permissionsPath, prepareApprovals, routeApprovals, toast } from './agent-approvals-fixture'
import { candidatesRequest, manyPeople, person, serveCandidates } from './handover-candidates-fixture'
import { delayedAgent, originalAgent, replacementUser } from './session-fencing-fixture'

const handover = (page: Page) => page.locator('#agent-handover')
const options = (page: Page) => handover(page).getByRole('option')
const searchBox = (page: Page) => page.getByRole('searchbox', { name: 'Search by name or email', exact: true })
const loadMore = (page: Page) => page.getByRole('button', { name: 'Load more', exact: true })
const transfer = (page: Page) => page.getByRole('button', { name: 'Transfer', exact: true })
const retry = (page: Page) => page.getByRole('button', { name: 'Retry', exact: true })

/** The agent changes hands with the first transfer, which `held` keeps in transit. */
async function captureTransfers(page: Page, held?: Promise<void>) {
  const transfers: unknown[] = []
  await page.route(`**/api/agents/${originalAgent.id}`, (route) => route.fulfill({
    json: { ...originalAgent, creator_id: transfers.length === 0 ? originalAgent.creator_id : replacementUser.id },
  }))
  await page.route(`**/api/agents/${originalAgent.id}/handover`, async (route) => {
    const body: unknown = route.request().postDataJSON()
    await held
    transfers.push(body)
    return route.fulfill({ json: { status: 'transferred' } })
  })
  return transfers
}

test('the creator reaches people past the first page and hands the agent over to one of them', async ({ page }) => {
  // Given: 60 people, one of whom comes again on the second page under another record.
  const people = manyPeople(60)
  const [first] = people
  await prepareApprovals(page, [])
  const transfers = await captureTransfers(page)
  const served = await serveCandidates(page, [...people, first ?? null])
  await page.goto(permissionsPath())
  await expect(options(page)).toHaveCount(51)
  await expect(options(page).nth(1)).toHaveText('Person 001 (mail001@example.test)')
  // When
  await loadMore(page).click()
  await expect(options(page)).toHaveCount(61)
  await expect(loadMore(page)).toHaveCount(0)
  await handover(page).selectOption({ label: 'Person 057 (mail057@example.test)' })
  await transfer(page).click()
  // Then
  await expect(toast(page, 'Ownership transferred')).toBeVisible()
  await expect(handover(page)).toHaveCount(0)
  expect(transfers).toEqual([{ new_creator_id: people[56]?.id }])
  expect(served).toMatchObject({ requests: [candidatesRequest(), candidatesRequest('', 50)], refused: [] })
})

test('a search finds a person by email and the choice stays through a search that no longer lists it', async ({ page }) => {
  // Given
  const people = [...manyPeople(60), person(replacementUser.id, 'Rowan Chen', 'rowan@example.test')]
  await prepareApprovals(page, [])
  const transfers = await captureTransfers(page)
  const served = await serveCandidates(page, people)
  await page.goto(permissionsPath())
  await expect(options(page)).toHaveCount(51)
  // When
  await searchBox(page).fill('  ROWAN@ ')
  // Then
  await expect(options(page)).toHaveText(['Choose a teammate', 'Rowan Chen (rowan@example.test)'])
  await handover(page).selectOption(replacementUser.id)
  await searchBox(page).fill('nobody')
  await expect(page.getByText('No people match “nobody”.', { exact: true })).toBeVisible()
  await expect(options(page)).toHaveText(['Choose a teammate', 'Rowan Chen (rowan@example.test)'])
  await expect(handover(page)).toHaveValue(replacementUser.id)
  await transfer(page).click()
  await expect(toast(page, 'Ownership transferred')).toBeVisible()
  expect(transfers).toEqual([{ new_creator_id: replacementUser.id }])
  expect(served).toMatchObject({ requests: [candidatesRequest(), candidatesRequest('ROWAN@'), candidatesRequest('nobody')], refused: [] })
})

test('pages of people without an account do not hide the people behind them', async ({ page }) => {
  // Given
  await prepareApprovals(page, [])
  const served = await serveCandidates(page, [...Array.from({ length: 100 }, () => null), person(replacementUser.id, 'Rowan Chen')])
  // When
  await page.goto(permissionsPath())
  // Then
  await expect(options(page)).toHaveText(['Choose a teammate', 'Rowan Chen'])
  await expect(loadMore(page)).toHaveCount(0)
  expect(served.requests).toEqual([candidatesRequest(), candidatesRequest('', 50), candidatesRequest('', 100)])
})

test('says when nobody can take the agent over', async ({ page }) => {
  await prepareApprovals(page, [])
  await serveCandidates(page, [])
  await page.goto(permissionsPath())
  await expect(page.getByText('No one can take over this agent yet.', { exact: true })).toBeVisible()
  await expect(handover(page)).toBeDisabled()
  await expect(transfer(page)).toBeDisabled()
})

test('a failed read is retried from where it stopped, with the people already listed kept', async ({ page }) => {
  // Given: each read is tried twice before it counts as failed.
  await prepareApprovals(page, [])
  const served = await serveCandidates(page, manyPeople(60))
  served.failNext(503, 503)
  await page.goto(permissionsPath())
  await expect(toast(page, 'Unable to load handover candidates. Try again.')).toBeVisible()
  await expect(handover(page)).toBeDisabled()
  // When
  await retry(page).click()
  await expect(options(page)).toHaveCount(51)
  await expect(retry(page)).toHaveCount(0)
  served.failNext(503, 503)
  await loadMore(page).click()
  await expect(retry(page)).toBeEnabled()
  // Then
  await expect(options(page)).toHaveCount(51)
  await expect(loadMore(page)).toHaveCount(0)
  await retry(page).click()
  await expect(options(page)).toHaveCount(61)
  expect(served.requests.slice(-3)).toEqual([1, 2, 3].map(() => candidatesRequest('', 50)))
})

test('a transfer in progress cannot be sent again', async ({ page }) => {
  // Given
  const release = Promise.withResolvers<void>()
  await prepareApprovals(page, [])
  const transfers = await captureTransfers(page, release.promise)
  await serveCandidates(page, manyPeople(2))
  try {
    await page.goto(permissionsPath())
    await handover(page).selectOption({ label: 'Person 002 (mail002@example.test)' })
    // When
    await transfer(page).click()
    // Then
    await expect(transfer(page)).toBeDisabled()
    release.resolve()
    await expect(handover(page)).toHaveCount(0)
    expect(transfers).toHaveLength(1)
  } finally { release.resolve() }
})

test('a teammate chosen for one agent is not carried over to the next', async ({ page }) => {
  // Given
  await prepareApprovals(page, [])
  await routeApprovals(page, delayedAgent, [])
  await serveCandidates(page, manyPeople(2))
  await serveCandidates(page, manyPeople(2), delayedAgent.id)
  await page.goto(permissionsPath())
  await searchBox(page).fill('person 002')
  await handover(page).selectOption({ label: 'Person 002 (mail002@example.test)' })
  // When
  await navigateInApp(page, permissionsPath(delayedAgent))
  // Then
  await expect(searchBox(page)).toHaveValue('')
  await expect(options(page)).toHaveCount(3)
  await expect(handover(page)).toHaveValue('')
  await expect(transfer(page)).toBeDisabled()
})
