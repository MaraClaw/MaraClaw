import { expect, test, type Page } from '@playwright/test'

import { gap, prepareOutreach, previewPath } from './okr-outreach-fixture'
import { originalAgent } from './session-fencing-fixture'

const nudge = (page: Page) => page.getByRole('button', { name: 'Nudge missing OKRs', exact: true })
const tracked = (count: number) => `${count} tracked members without an OKR this period.`
const loading = (page: Page) => page.getByText('Loading members without OKRs…')
const anyCount = (page: Page) => page.getByText(/tracked members without an OKR/)
const unexpectedNudge = () => ({ status: 500, json: { detail: 'No nudge was expected' } })
const workspace = (page: Page) => page.getByRole('navigation', { name: 'Workspace', exact: true })
/** A client-side route change straight to the OKR agent's People page: a reload would drop the query cache the scenario is about. */
async function openPeople(page: Page) {
  await page.evaluate((path) => {
    history.pushState({}, '', path)
    window.dispatchEvent(new PopStateEvent('popstate'))
  }, `/app/agents/${originalAgent.id}/relationships`)
  await expect(page.getByText('First', { exact: true })).toBeVisible()
}
const openOkr = (page: Page) => workspace(page).getByRole('link', { name: 'OKR', exact: true }).click()
const addPerson = async (page: Page) => {
  await page.getByLabel('Choose a person').selectOption('Added')
  await page.getByRole('button', { name: 'Add', exact: true }).click()
  await expect(page.getByText('Relationship saved', { exact: true })).toBeVisible()
}
const removePerson = async (page: Page) => {
  await page.getByRole('button', { name: 'Remove', exact: true }).click()
  await expect(page.getByText('No relationships yet.')).toBeVisible()
}

test('a preview still loading says so and never counts zero', async ({ page }) => {
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  const state = await prepareOutreach(page, unexpectedNudge)
  state.hold = async () => {
    requested.resolve()
    await release.promise
  }
  await page.goto('/app/okr')
  try {
    await requested.promise
    await expect(loading(page)).toBeVisible()
    await expect(anyCount(page)).toHaveCount(0)

    release.resolve()

    await expect(page.getByText(tracked(3))).toBeVisible()
    await expect(loading(page)).toHaveCount(0)
  } finally { release.resolve() }
})

test('a preview paused while offline says so, sends nothing and loads once the browser is back online', async ({ page }) => {
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  const state = await prepareOutreach(page, unexpectedNudge)
  state.holdSettings = async () => {
    requested.resolve()
    await release.promise
  }
  await page.goto('/app/okr')
  try {
    await requested.promise
    // The browser goes offline before the settings that switch the panel on arrive, so its first read starts paused.
    await page.evaluate(() => window.dispatchEvent(new Event('offline')))
    release.resolve()

    await expect(nudge(page)).toBeVisible()
    await expect(loading(page)).toBeVisible()
    await expect(anyCount(page)).toHaveCount(0)
    await state.beacon()
    expect(state.calls).toEqual(['beacon'])

    await page.evaluate(() => window.dispatchEvent(new Event('online')))

    await expect(page.getByText(tracked(3))).toBeVisible()
    expect(state.reads).toBe(1)
  } finally { release.resolve() }
})

for (const [name, change, after, request] of [
  ['adding a person', addPerson, [gap('Ada Bot', 'agent'), gap('Bo Chen', 'user'), gap('Cy Young', 'user'), gap('Di Park', 'user')], `POST /api/agents/${originalAgent.id}/relationships/`],
  ['removing a person', removePerson, [gap('Ada Bot', 'agent'), gap('Bo Chen', 'user')], `DELETE /api/agents/${originalAgent.id}/relationships/First`],
] as const) {
  test(`${name} on the People page is never followed by the old count when the OKR page is opened again`, async ({ page }) => {
    const state = await prepareOutreach(page, unexpectedNudge, { people: true })
    await page.goto('/app/okr')
    await expect(page.getByText(tracked(3))).toBeVisible()
    await openPeople(page)
    state.gaps = [...after]

    await change(page)
    await openOkr(page)

    await expect(page.getByText(tracked(after.length))).toBeVisible()
    await expect(page.getByText(tracked(3))).toHaveCount(0)
    expect(state.calls).toEqual([`GET ${previewPath}`, request, `GET ${previewPath}`])
    expect(state.violations).toEqual([])
  })
}

test('a preview read still in flight when a relationship changes never lands as the answer for the OKR page', async ({ page }) => {
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  const state = await prepareOutreach(page, unexpectedNudge, { people: true })
  state.hold = async (read) => {
    if (read !== 1) return
    requested.resolve()
    await release.promise
  }
  const settled = new Promise<void>((resolve) => {
    page.on('requestfinished', (request) => { if (new URL(request.url()).pathname === previewPath) resolve() })
  })
  await page.goto('/app/okr')
  try {
    await requested.promise
    await openPeople(page)
    // Di Park joined after the held read was answered with three people.
    state.gaps = [...state.gaps, gap('Di Park', 'user')]
    await addPerson(page)
    release.resolve()
    await settled

    await openOkr(page)

    await expect(page.getByText(tracked(4))).toBeVisible()
    await expect(page.getByText(tracked(3))).toHaveCount(0)
    expect(state.reads).toBe(2)
    expect(state.violations).toEqual([])
  } finally { release.resolve() }
})

test('syncing while the first preview read is in flight shows the read made after the sync', async ({ page }) => {
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  const state = await prepareOutreach(page, unexpectedNudge, {
    sync: (current) => {
      current.gaps = [...current.gaps, gap('Di Park', 'user')]
      return { json: { status: 'synced' } }
    },
  })
  state.hold = async (read) => {
    if (read !== 1) return
    requested.resolve()
    await release.promise
  }
  const settled = new Promise<void>((resolve) => {
    page.on('requestfinished', (request) => { if (new URL(request.url()).pathname === previewPath) resolve() })
  })
  await page.goto('/app/okr')
  try {
    await requested.promise
    await page.getByRole('button', { name: 'Sync relationships', exact: true }).click()
    await expect(page.getByText(tracked(4))).toBeVisible()
    release.resolve()
    await settled

    await expect(page.getByText(tracked(4))).toBeVisible()
    await expect(page.getByText(tracked(3))).toHaveCount(0)
    expect(state.reads).toBe(2)
  } finally { release.resolve() }
})
