import { expect, test, type Page } from '@playwright/test'

import { NotificationKind } from '../src/lib/notifications-api'
import type { AgentLifecycle } from '../src/lib/agent-lifecycle-api'
import type { AgentUpdate } from '../src/lib/openclaw-updates-api'
import { lifecycleReady } from './agent-lifecycle-data'
import { avatarUrl, expectAvatarImage, expectAvatarInitials, serveAvatarImages } from './avatar-fixture'
import { noticeRow, recordCalls, routeNoticePages } from './openclaw-update-pages-fixture'
import { originalAgent, originalToken, prepareWorkspace, replacementUser } from './session-fencing-fixture'

const agentId = originalAgent.id
const notice = {
  id: '11111111-1111-4111-8111-111111111111', title: 'OpenClaw workspace upgrade',
  body: 'This update improves the agent runtime.\nSave your work, open Settings, and wait for the upgrade to finish.',
  mandatory: true, created_at: '2026-10-22T09:00:00Z',
}
const runId = '33333333-3333-4333-8333-333333333333'
const agentPath = `/app/agents/${agentId}`
const startOperation = {
  operation_id: runId, state: 'pending', attempts: 1, last_attempt_at: '2026-10-22T09:00:00Z',
  next_retry_at: '2026-10-22T09:00:10Z', last_failure_code: null,
} as const satisfies NonNullable<AgentLifecycle['start']>

async function prepare(page: Page) {
  await prepareWorkspace(page)
  const update: AgentUpdate = { notice, run: null, required: true, can_upgrade: true }
  const state = {
    agent: { ...originalAgent, name: 'Research assistant' },
    update,
    start: null as AgentLifecycle['start'],
    upgrades: 0, starts: 0, fileReads: 0, statusError: false,
    statusReady: Promise.resolve(),
  }
  await page.route('**/api/**', async (route) => {
    const request = route.request()
    expect(request.headers().authorization).toBe(`Bearer ${originalToken}`)
    const url = new URL(request.url())
    const path = url.pathname
    expect(request.method()).toBe(path.endsWith('/start') || (path.endsWith('/openclaw-update') && request.method() === 'POST') ? 'POST' : 'GET')
    switch (path) {
      case '/api/agent-deletion-requests': return route.fulfill({ json: { items: [], next_cursor: null } })
      case '/api/notifications/unread-counts': return route.fulfill({ json: { all: 1, tool: 0, approval: 0, social: 0, broadcast: 0 } })
      case '/api/notifications/page':
        expect(Object.fromEntries(url.searchParams)).toEqual({ category: 'all', limit: '50', view: 'active', unread_only: 'false' })
        return route.fulfill({ json: { items: [{ ...notice, type: NotificationKind.OpenClawUpdate, is_read: false, archived_at: null, link: `/app/updates/${notice.id}` }], next_cursor: null } })
      case '/api/agents/page': return route.fulfill({ json: { items: [state.agent], next_cursor: null, has_more: false } })
      case `/api/agents/${agentId}`: return route.fulfill({ json: state.agent })
      case `/api/agents/${agentId}/metrics`: return route.fulfill({ json: {} })
      case `/api/agents/${agentId}/lifecycle`: return route.fulfill({ json: { ...lifecycleReady, runtime: { ...lifecycleReady.runtime, recorded_status: state.agent.status }, start: state.start, upgrade: state.update } })
      case `/api/agents/${agentId}/start`:
        state.starts += 1
        state.start = startOperation
        return route.fulfill({ status: 202, json: state.agent })
      case `/api/agents/${agentId}/files/page`:
        state.fileReads += 1
        return route.fulfill({ json: { items: [], next_cursor: null } })
      case `/api/openclaw-updates/${notice.id}/page`:
        expect(Object.fromEntries(url.searchParams)).toEqual({ limit: '50' })
        return route.fulfill({ json: { notice: state.update.notice, agents: [{ agent_id: agentId, ...state.agent, update: state.update }], next_cursor: null } })
      case `/api/agents/${agentId}/openclaw-update`:
        if (route.request().method() === 'POST') {
          expect(route.request().postDataJSON()).toEqual({ notice_id: notice.id })
          state.upgrades += 1
          state.update = { ...state.update, run: { id: runId, state: 'pending', failure_code: null } }
          return route.fulfill({ status: 202, json: state.update.run })
        }
        await state.statusReady
        return state.statusError
          ? route.fulfill({ status: 503, json: { detail: 'Unavailable' } })
          : route.fulfill({ json: state.update })
      default: return route.fallback()
    }
  })
  return state
}

for (const width of [390, 1440, 1920]) {
  for (const colorScheme of ['light', 'dark'] as const) {
    test.describe(`${width}, ${colorScheme}`, () => {
      test.use({ viewport: { width, height: 900 }, isMobile: width === 390, hasTouch: width === 390, deviceScaleFactor: width === 390 ? 3 : 1, colorScheme, reducedMotion: 'reduce' })
      test('notification detail groups content in a card below the back link', async ({ page }, testInfo) => {
        // Given
        await prepare(page)
        await page.goto('/app/notifications')
        // When
        await page.getByRole('link', { name: `Open notification: ${notice.title}` }).click()
        // Then
        const back = page.getByRole('link', { name: 'Back to Inbox', exact: true })
        await expect(back).toBeVisible()
        await expect(back.locator('svg.lucide-move-left')).toBeVisible()
        await expect(back.locator('svg.lucide-move-left')).toHaveAttribute('aria-hidden', 'true')
        const detail = page.locator('[data-slot="card"]').filter({ has: page.getByRole('heading', { name: notice.title, exact: true }) })
        await expect(detail).toBeVisible()
        await expect(detail).toHaveCSS('border-top-width', '1px')
        await expect(detail).toHaveCSS('border-top-style', 'solid')
        await expect(detail.getByText(notice.body)).toBeVisible()
        await expect(detail.getByRole('region', { name: 'Agents for this update' })).toBeVisible()
        await expect(detail.getByRole('link', { name: 'Back to Inbox', exact: true })).toHaveCount(0)
        expect(await back.evaluate((element) => element.getBoundingClientRect().bottom)).toBeLessThan(await detail.evaluate((element) => element.getBoundingClientRect().top))
        await page.screenshot({ path: testInfo.outputPath('notice-detail.png') })
        await back.focus()
        await expect(back).toBeFocused()
        await back.press('Enter')
        await expect(page).toHaveURL('/app/notifications')
        await expect(page.getByRole('heading', { name: 'Inbox', exact: true })).toBeVisible()
      })
      test('mandatory upgrade stays gated through failure and releases on completion', async ({ page }, testInfo) => {
      // Given
      const state = await prepare(page)
      await page.goto('/app/notifications')
      // When
      await page.getByRole('link', { name: `Open notification: ${notice.title}` }).click()
      // Then
      await expect(page.getByRole('heading', { name: notice.title })).toBeVisible()
      await expect(page.getByText(notice.body)).toBeVisible()
      expect(state.starts).toBe(0)
      expect(state.upgrades).toBe(0)
      await page.screenshot({ path: testInfo.outputPath('notice.png') })
      await page.getByRole('link', { name: 'Upgrade in Settings', exact: true }).click()
      const upgrade = page.getByRole('button', { name: 'Upgrade', exact: true })
      await expect(upgrade).toBeDisabled()
      await page.screenshot({ path: testInfo.outputPath('stopped-settings.png') })
      await page.getByRole('button', { name: 'Start', exact: true }).click()
      await expect(page.getByRole('button', { name: 'Starting...', exact: true })).toBeDisabled()
      await expect(upgrade).toBeDisabled()
      state.agent.status = 'running'
      state.start = { ...startOperation, state: 'succeeded', next_retry_at: null }
      await expect(upgrade).toBeEnabled()
      await page.screenshot({ path: testInfo.outputPath('ready-settings.png') })
      await upgrade.click()
      await expect(page.getByRole('button', { name: 'Upgrading…', exact: true })).toBeDisabled()
      await page.getByRole('link', { name: 'Files', exact: true }).click()
      await expect(page.getByRole('heading', { name: 'Agent work is paused' })).toBeVisible()
      expect(state.fileReads).toBe(0)
      await page.screenshot({ path: testInfo.outputPath('pending-gate.png') })
      state.update = { ...state.update, run: { id: runId, state: 'cutover', failure_code: null } }
      await expect(page.getByRole('status').filter({ hasText: 'Upgrade in progress.' })).toBeVisible()
      await page.screenshot({ path: testInfo.outputPath('cutover-gate.png') })
      state.update = { ...state.update, run: { id: runId, state: 'failed', failure_code: 'sandbox_unavailable' } }
      await expect(page.getByRole('status').filter({ hasText: 'Upgrade failed.' })).toBeVisible()
      expect(state.fileReads).toBe(0)
      await page.screenshot({ path: testInfo.outputPath('failed-gate.png') })
      await page.getByRole('link', { name: 'Open agent Settings' }).click()
      const retry = page.getByRole('button', { name: 'Retry Upgrade', exact: true })
      await expect(retry).toBeEnabled()
      await page.screenshot({ path: testInfo.outputPath('retry-settings.png') })
      await retry.click()
      await expect(page.getByRole('button', { name: 'Upgrading…', exact: true })).toBeDisabled()
      state.update = { ...state.update, required: false, run: { id: runId, state: 'succeeded', failure_code: null } }
      await expect(page.getByRole('button', { name: 'Upgraded', exact: true })).toBeDisabled()
      await page.screenshot({ path: testInfo.outputPath('completed-settings.png') })
      await page.getByLabel('Active hours', { exact: true }).scrollIntoViewIfNeeded()
      await page.screenshot({ path: testInfo.outputPath('settings-end.png') })
      // The breadcrumb renders before the listing request reaches the stub, so wait for the listing itself.
      const listing = page.waitForResponse((response) => new URL(response.url()).pathname === `/api/agents/${agentId}/files/page`)
      await page.getByRole('link', { name: 'Files', exact: true }).click()
      await expect(page.getByRole('button', { name: 'Root', exact: true })).toBeVisible()
      await listing
      expect(state.fileReads).toBe(1)
      expect(state.upgrades).toBe(2)
      expect(state.starts).toBe(1)
      })
    })
  }
}

for (const tab of ['files', 'chat']) {
test(`initial loading and status errors never mount ${tab}, while Settings stays reachable`, async ({ page }, testInfo) => {
  // Given
  const state = await prepare(page)
  const statusReady = Promise.withResolvers<void>()
  state.statusReady = statusReady.promise
  // When
  await page.goto(`${agentPath}/${tab}`)
  // Then
  await expect(page.getByRole('heading', { name: 'Agent work is paused' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Back', exact: true })).toHaveCount(0)
  await expect(page.getByRole('navigation', { name: 'Agent sections', exact: true })).toBeVisible()
  expect(state.fileReads).toBe(0)
  await page.screenshot({ path: testInfo.outputPath('loading-gate.png') })
  state.statusError = true
  statusReady.resolve()
  await expect(page.locator('[data-sonner-toast][data-type="error"]').filter({ hasText: 'Unable to confirm OpenClaw upgrade status' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Back', exact: true })).toHaveCount(0)
  expect(state.fileReads).toBe(0)
  await page.screenshot({ path: testInfo.outputPath('error-gate.png') })
  await page.getByRole('link', { name: 'Open agent Settings' }).click()
  await expect(page.getByRole('heading', { name: state.agent.name })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Retry status check' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Back', exact: true })).toHaveCount(0)
})
}

test('optional use-only agents allow work before an upgrade but cannot start one', async ({ page }, testInfo) => {
  // Given
  const state = await prepare(page)
  state.agent.status = 'running'
  state.agent.access_level = 'use'
  state.agent.creator_id = replacementUser.id
  state.update = { ...state.update, notice: { ...notice, mandatory: false }, required: false, can_upgrade: false }
  // When
  await page.goto(`${agentPath}/files`)
  // Then
  await expect(page.getByRole('button', { name: 'Root', exact: true })).toBeVisible()
  await page.locator(`a[href="${agentPath}/settings"]`).click()
  await expect(page.getByText('Contact an agent manager if you cannot upgrade this agent.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Upgrade', exact: true })).toBeDisabled()
  await page.screenshot({ path: testInfo.outputPath('use-only-settings.png') })
  expect(state.upgrades).toBe(0)
})

test.describe('notice pages', () => {
  test.use({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' })
  const upgrading = (update: AgentUpdate): AgentUpdate => ({ ...update, run: { id: runId, state: 'pending', failure_code: null } })

  test('a long fleet is walked a page at a time and only the page on screen is polled', async ({ page }, testInfo) => {
    // Given five agents over three pages: Agents 0 and 2 are upgrading and Agent 1 is use-only.
    const { update } = await prepare(page)
    await serveAvatarImages(page)
    let rows = [0, 1, 2, 3, 4].map((index) => ({
      ...noticeRow(index, index === 0 || index === 2 ? upgrading(update) : { ...update, can_upgrade: index !== 1 }), ...(index === 0 ? { avatar_url: avatarUrl(10) } : {}),
    }))
    const control = await routeNoticePages(page, notice, () => rows, 2)
    const log = recordCalls(page)
    await page.clock.install()
    // When the first page opens, then the second loads slowly.
    await page.goto(`/app/updates/${notice.id}`)
    await expect(page.getByRole('heading', { name: 'Agent 1', exact: true })).toBeVisible()
    await expectAvatarImage(page.getByRole('heading', { name: 'Agent 0', exact: true }).locator('..'), avatarUrl(10))
    await expectAvatarInitials(page.getByRole('heading', { name: 'Agent 1', exact: true }).locator('..'), 'A1')
    await expect(page.getByText('If you only have use access, contact an agent manager to upgrade.')).toHaveCount(1)
    const release = Promise.withResolvers<void>()
    control.held.set('p2', release.promise)
    await page.getByRole('button', { name: 'Next page', exact: true }).click()
    // Then the announcement stays up and the agents are marked as loading.
    await expect(page.getByRole('status').filter({ hasText: 'Loading agents…' })).toBeVisible()
    await expect(page.getByRole('heading', { name: notice.title, exact: true })).toBeVisible()
    await expect(page.getByRole('heading', { name: 'Agent 0', exact: true })).toHaveCount(0)
    release.resolve()
    await expect(page.getByRole('heading', { name: 'Agent 2', exact: true })).toBeVisible()
    await page.screenshot({ path: testInfo.outputPath('second-page.png') })
    // And the page left behind is never requested again while the one on screen keeps polling.
    await page.clock.fastForward(1500)
    await expect.poll(() => log.calls.filter((call) => call === 'page:p2').length).toBeGreaterThan(1)
    expect(log.calls.filter((call) => call === 'page:first')).toHaveLength(1)
    // When its run completes, polling stops, even past the old idle interval.
    rows = rows.map((row) => row.name === 'Agent 2' ? { ...row, update: { ...row.update, run: { id: runId, state: 'succeeded', failure_code: null } } } : row)
    await page.clock.fastForward(1500)
    await expect(page.getByText('Upgrade completed.')).toBeVisible()
    const completed = log.calls.length
    await page.clock.fastForward(60_000)
    await log.beacon()
    expect(log.calls.slice(completed)).toEqual(['beacon'])
    // And stepping back refetches the first page at once, without replaying the walk or touching the third.
    // The clock is frozen so that no poll can be what shows the finished upgrade.
    rows = rows.map((row) => row.name === 'Agent 0' ? { ...row, update: { ...row.update, run: { id: runId, state: 'succeeded', failure_code: null } } } : row)
    await page.clock.pauseAt(new Date(await page.evaluate(() => Date.now() + 1000)))
    await page.getByRole('button', { name: 'Previous page', exact: true }).click()
    await expect.poll(() => log.calls.filter((call) => call === 'page:first').length).toBe(2)
    await expect(async () => {
      await page.clock.runFor(1)
      await expect(page.getByText('Upgrade completed.')).toBeVisible({ timeout: 100 })
    }).toPass()
    expect(log.calls).not.toContain('page:p4')
    await page.clock.resume()
    // When the screen is left, nothing is requested for the notice any more.
    await page.getByRole('link', { name: 'Back to Inbox', exact: true }).click()
    await expect(page.getByRole('heading', { name: 'Inbox', exact: true })).toBeVisible()
    const left = log.calls.length
    await page.clock.fastForward(60_000)
    await log.beacon()
    expect(log.calls.slice(left)).toEqual(['beacon'])
  })

  test('a card opens its agent Settings showing the same upgrade', async ({ page }) => {
    // Given
    const state = await prepare(page)
    state.agent.status = 'running'
    state.update = upgrading(state.update)
    await routeNoticePages(page, notice, () => [noticeRow(0, state.update, agentId)], 2)
    await page.goto(`/app/updates/${notice.id}`)
    // When
    await page.getByRole('link', { name: 'View upgrade in Settings', exact: true }).click()
    // Then
    await expect(page).toHaveURL(`${agentPath}/settings`)
    await expect(page.getByRole('button', { name: 'Upgrading…', exact: true })).toBeDisabled()
  })

  test('no accessible agents reads as empty, not failed', async ({ page }) => {
    // Given
    await prepare(page)
    await routeNoticePages(page, notice, () => [], 2)
    // When
    await page.goto(`/app/updates/${notice.id}`)
    // Then
    await expect(page.getByText('No agents you can access are associated with this update.')).toBeVisible()
    await expect(page.getByRole('heading', { name: notice.title, exact: true })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Retry', exact: true })).toHaveCount(0)
    await expect(page.getByRole('button', { name: 'Next page', exact: true })).toHaveCount(0)
  })

  test('a failed page keeps the announcement, offers a retry and lets the reader step back', async ({ page }) => {
    // Given three agents over two pages whose second page is unavailable.
    const { update } = await prepare(page)
    const control = await routeNoticePages(page, notice, () => [0, 1, 2].map((index) => noticeRow(index, update)), 2)
    control.failing.add('p2')
    await page.goto(`/app/updates/${notice.id}`)
    await expect(page.getByRole('heading', { name: 'Agent 1', exact: true })).toBeVisible()
    // When
    await page.getByRole('button', { name: 'Next page', exact: true }).click()
    // Then
    await expect(page.locator('[data-sonner-toast][data-type="error"]').filter({ hasText: 'Unable to load this update notice' })).toBeVisible()
    await expect(page.getByRole('heading', { name: notice.title, exact: true })).toBeVisible()
    await expect(page.getByText('No agents you can access are associated with this update.')).toHaveCount(0)
    await page.getByRole('button', { name: 'Previous page', exact: true }).click()
    await expect(page.getByRole('heading', { name: 'Agent 0', exact: true })).toBeVisible()
    await page.getByRole('button', { name: 'Next page', exact: true }).click()
    await expect(page.getByRole('button', { name: 'Retry', exact: true })).toBeVisible()
    control.failing.delete('p2')
    await page.getByRole('button', { name: 'Retry', exact: true }).click()
    await expect(page.getByRole('heading', { name: 'Agent 2', exact: true })).toBeVisible()
  })
})
