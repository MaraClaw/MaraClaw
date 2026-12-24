import { expect, test, type Page } from '@playwright/test'

import { permissionsPath, prepareApprovals, toast } from './agent-approvals-fixture'
import { avatarUrl, expectAvatarImage, expectAvatarInitials, serveAvatarImages } from './avatar-fixture'
import { prepareChat } from './chat-identity-fixture'
import { originalAgent, originalToken, originalUser, prepareWorkspace, replacementToken, replacementUser, writeFromOtherTab } from './session-fencing-fixture'

const reasons = [
  ['creator', 'You created this agent'],
  ['administrator', 'Available through administrator access'],
  ['company', 'Shared with your company'],
  ['direct', 'Shared directly with you'],
  ['department', 'Shared with your department'],
] as const

for (const [reason, label] of reasons) {
  test(`server-derived ${reason} explanation appears on cards, but not in agent sections`, async ({ page }) => {
    // Given
    await prepareChat(page)
    let reads = 0
    const agent = { ...originalAgent, creator_id: originalUser.id, access_level: 'manage', access_reason: reason }
    await page.route('**/api/agents/page?*', (route) => route.fulfill({ json: { items: [agent], next_cursor: null, has_more: false } }))
    await page.route(`**/api/agents/${agent.id}`, (route) => { reads++; return route.fulfill({ json: agent }) })
    await page.route(`**/api/agents/${agent.id}/metrics`, (route) => route.fulfill({ json: {} }))
    await page.route('**/api/agent-deletion-requests?*', (route) => route.fulfill({ json: { items: [], next_cursor: null } }))
    await page.goto('/app/agents')
    await expect(page.getByText(label, { exact: true })).toBeVisible()
    // When
    await page.getByRole('link', { name: new RegExp(agent.name) }).click()
    // Then
    await expect(page).toHaveURL(`/app/agents/${agent.id}/chat`)
    await expect(page.getByText(label, { exact: true })).toHaveCount(0)
    await expect(page.getByRole('textbox', { name: `Message ${agent.name}` })).toBeVisible()
    await page.getByRole('navigation', { name: 'Agent sections' }).getByRole('link', { name: 'Settings', exact: true }).click()
    await expect(page.getByRole('heading', { name: agent.name, exact: true })).toBeVisible()
    await expect(page.getByText(label, { exact: true })).toHaveCount(0)
    // Layout loads once; the runtime-loss notice rechecks on the Chat and Settings visits.
    expect(reads).toBe(3)
  })
}

test('session replacement discards the old agent while a shared detail read is pending', async ({ page }) => {
  // Given
  await prepareWorkspace(page)
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  await page.route(`**/api/agents/${originalAgent.id}`, async (route) => {
    if (route.request().headers().authorization === `Bearer ${originalToken}`) {
      requested.resolve()
      await release.promise
      return route.fulfill({ json: { ...originalAgent, name: 'Original session agent', access_reason: 'creator' } })
    }
    expect(route.request().headers().authorization).toBe(`Bearer ${replacementToken}`)
    return route.fulfill({ json: { ...originalAgent, name: 'Replacement session agent', creator_id: replacementUser.id, access_reason: 'department' } })
  })
  await page.route(`**/api/agents/${originalAgent.id}/metrics`, (route) => route.fulfill({ json: {} }))
  await page.route('**/api/agent-deletion-requests?*', (route) => route.fulfill({ json: { items: [], next_cursor: null } }))
  try {
    await page.goto(`/app/agents/${originalAgent.id}/settings`)
    await requested.promise
    // When
    await writeFromOtherTab(page, replacementToken)
    const replacement = page.getByRole('heading', { name: 'Replacement session agent', exact: true })
    await expect(replacement).toBeVisible()
    release.resolve()
    // Then
    await expect(page.getByRole('heading', { name: 'Original session agent', exact: true })).toHaveCount(0)
    await expect(replacement).toBeVisible()
  } finally { release.resolve() }
})

test('the people with access show their picture or their initials', async ({ page }) => {
  // Given: a manager who did not create the agent, so neither handover nor approvals are read.
  await prepareWorkspace(page)
  await serveAvatarImages(page)
  await page.route(`**/api/agents/${originalAgent.id}`, (route) => route.fulfill({ json: { ...originalAgent, creator_id: replacementUser.id } }))
  await page.route(`**/api/agents/${originalAgent.id}/permissions`, (route) => route.fulfill({ json: {
    can_manage: true, access_level: 'use', scope_type: 'custom', scope_ids: [], department_ids: [], department_access: [],
    user_access: [
      { id: originalUser.id, name: 'Dana Woods', email: 'dana@example.test', avatar_url: avatarUrl(1), access_level: 'manage' },
      { id: replacementUser.id, name: 'Rowan Chen', email: 'rowan@example.test', avatar_url: null, access_level: 'use' },
    ],
  } }))
  await page.route(`**/api/agents/${originalAgent.id}/permissions/departments`, (route) => route.fulfill({ json: { departments: [] } }))
  await page.route('**/api/departments/options/page?*', (route) => route.fulfill({ json: { items: [], next_cursor: null } }))
  // When
  await page.goto(`/app/agents/${originalAgent.id}/permissions`)
  // Then
  await expectAvatarImage(page.getByRole('listitem').filter({ hasText: 'Dana Woods' }), avatarUrl(1))
  await expectAvatarInitials(page.getByRole('listitem').filter({ hasText: 'Rowan Chen' }), 'RC')
})

const candidates = [
  { id: originalUser.id, name: 'Dana Woods', email: 'dana@example.test' },
  { id: replacementUser.id, name: 'Rowan Chen', email: 'rowan@example.test' },
]
const handover = (page: Page) => page.locator('#agent-handover')

/** The candidate requests of a visit, recorded from before the page opens. */
function candidateRequests(page: Page) {
  const requests: string[] = []
  page.on('request', (request) => {
    const { pathname } = new URL(request.url())
    if (pathname.endsWith('/permissions/candidates')) requests.push(pathname)
  })
  return requests
}

test('a manager who did not create the agent never requests handover candidates', async ({ page }) => {
  // Given
  await prepareApprovals(page, [])
  await page.route(`**/api/agents/${originalAgent.id}`, (route) => route.fulfill({ json: { ...originalAgent, creator_id: replacementUser.id, access_level: 'manage' } }))
  await page.route(`**/api/agents/${originalAgent.id}/permissions`, (route) => route.fulfill({ json: {
    can_manage: true, access_level: 'use', scope_type: 'company', scope_ids: [], department_ids: [], department_access: [],
    user_access: [{ id: replacementUser.id, name: 'Rowan Chen', email: 'rowan@example.test', avatar_url: null, access_level: 'manage' }],
  } }))
  const requests = candidateRequests(page)
  // When
  await page.goto(permissionsPath())
  await expect(page.getByRole('listitem').filter({ hasText: 'Rowan Chen' })).toBeVisible()
  await page.locator('#agent-access-scope').selectOption('private')
  await expect(page.getByText('You have unsaved changes.', { exact: true })).toBeVisible()
  // Then
  expect(requests).toEqual([])
  await expect(handover(page)).toHaveCount(0)
})

test('the creator picks a handover candidate and transfers the agent', async ({ page }) => {
  // Given: the first answer for the agent is held, so the page cannot know yet who created it.
  await prepareApprovals(page, [])
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  const transfers: unknown[] = []
  await page.route(`**/api/agents/${originalAgent.id}`, async (route) => {
    const creatorId = transfers.length === 0 ? originalUser.id : replacementUser.id
    requested.resolve()
    await release.promise
    return route.fulfill({ json: { ...originalAgent, creator_id: creatorId, access_level: 'manage' } })
  })
  await page.route(`**/api/agents/${originalAgent.id}/permissions/candidates`, (route) => route.fulfill({ json: { users: candidates } }))
  await page.route(`**/api/agents/${originalAgent.id}/handover`, (route) => {
    transfers.push(route.request().postDataJSON())
    return route.fulfill({ json: { status: 'transferred' } })
  })
  const requests = candidateRequests(page)
  try {
    await page.goto(permissionsPath())
    await requested.promise
    expect(requests).toEqual([])
    // When
    release.resolve()
    await expect(handover(page).getByRole('option')).toHaveText(['Choose a teammate', 'Dana Woods', 'Rowan Chen'])
    await handover(page).selectOption(replacementUser.id)
    await page.getByRole('button', { name: 'Transfer', exact: true }).click()
    // Then
    await expect(toast(page, 'Ownership transferred')).toBeVisible()
    await expect(handover(page)).toHaveCount(0)
    expect(transfers).toEqual([{ new_creator_id: replacementUser.id }])
    expect(requests).toHaveLength(1)
  } finally { release.resolve() }
})

test('handover candidates load when the viewer becomes the creator during the visit', async ({ page }) => {
  // Given
  await prepareApprovals(page, [])
  let creatorId = replacementUser.id
  let scope = 'company'
  await page.route(`**/api/agents/${originalAgent.id}`, (route) => route.fulfill({ json: { ...originalAgent, creator_id: creatorId, access_level: 'manage' } }))
  await page.route(`**/api/agents/${originalAgent.id}/permissions`, (route) => {
    if (route.request().method() === 'PUT') {
      // A colleague has just handed the agent over when this save arrives.
      creatorId = originalUser.id
      scope = 'private'
      return route.fulfill({ json: { status: 'ok' } })
    }
    return route.fulfill({ json: {
      can_manage: true, access_level: 'use', scope_type: scope, scope_ids: [], user_access: [], department_ids: [], department_access: [],
    } })
  })
  await page.route(`**/api/agents/${originalAgent.id}/permissions/candidates`, (route) => route.fulfill({ json: { users: candidates } }))
  const requests = candidateRequests(page)
  await page.goto(permissionsPath())
  await page.locator('#agent-access-scope').selectOption('private')
  await expect(page.getByText('You have unsaved changes.', { exact: true })).toBeVisible()
  expect(requests).toEqual([])
  await expect(handover(page)).toHaveCount(0)
  // When
  await page.getByRole('button', { name: 'Save access', exact: true }).click()
  // Then
  await expect(handover(page).getByRole('option')).toHaveText(['Choose a teammate', 'Dana Woods', 'Rowan Chen'])
  expect(requests).toHaveLength(1)
})
