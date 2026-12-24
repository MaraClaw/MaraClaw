import { expect, test, type Page } from '@playwright/test'

import type { AgentOut } from '../src/lib/workspace-api'
import { chatPath, prepareChat, submitted } from './chat-identity-fixture'
import { originalAgent, originalToken, originalUser, prepareWorkspace, replacementUser } from './session-fencing-fixture'

const settingsPath = `/app/agents/${originalAgent.id}/settings`
const lifecycleCases = [
  { action: 'start', label: 'Start', initialStatus: 'stopped', finalStatus: 'running' },
  { action: 'stop', label: 'Stop', initialStatus: 'running', finalStatus: 'stopped' },
] as const

const accepted = { start: 202, stop: 200 } as const

async function routeAgent(page: Page, initial: AgentOut = originalAgent) {
  let agent = initial
  let reads = 0
  let metricsReads = 0
  await page.route('**/api/agent-deletion-requests?*', (route) => route.fulfill({ json: { items: [], next_cursor: null } }))
  await page.route(`**/api/agents/${originalAgent.id}`, (route) => {
    expect(route.request().method()).toBe('GET')
    expect(route.request().headers().authorization).toBe(`Bearer ${originalToken}`)
    reads++
    return route.fulfill({ json: agent })
  })
  await page.route(`**/api/agents/${originalAgent.id}/metrics`, (route) => {
    metricsReads++
    return route.fulfill({ json: {
      tokens: { used_today: 123, limit_day: 1000 }, tasks: { done: 2, total: 5 }, approvals: { pending: 3 },
    } })
  })
  return { reads: () => reads, metricsReads: () => metricsReads, setAgent: (next: AgentOut) => { agent = next } }
}

async function deferLifecycle(page: Page, action: 'start' | 'stop') {
  const requested = Promise.withResolvers<void>()
  const response = Promise.withResolvers<number>()
  await page.route(`**/api/agents/${originalAgent.id}/${action}`, async (route) => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().headers().authorization).toBe(`Bearer ${originalToken}`)
    requested.resolve()
    const status = await response.promise
    await route.fulfill({ status, json: status < 300 ? originalAgent : { detail: 'Lifecycle request refused' } })
  })
  return { requested: requested.promise, release: (status: number = accepted[action]) => response.resolve(status) }
}

test('agent information stays in Settings while focused chat and the section rail remain usable', async ({ page }) => {
  const chat = await prepareChat(page)
  const agent = { ...originalAgent, is_expired: true }
  const api = await routeAgent(page, agent)
  await page.goto(chatPath())
  const socket = await chat.socket()
  const sections = page.getByRole('navigation', { name: 'Agent sections' })
  const composer = page.getByRole('textbox', { name: `Message ${agent.name}` })
  await expect(page.getByRole('button', { name: 'Back', exact: true })).toHaveCount(0)
  await expect(page.getByRole('heading', { name: agent.name, exact: true })).toHaveCount(0)
  await expect(page.getByText(agent.role_description, { exact: true })).toHaveCount(0)
  await expect(page.locator('[data-slot="badge"]').filter({ hasText: /^(stopped|manage|Expired)$/ })).toHaveCount(0)
  await expect(page.getByText(/Tokens today/)).toHaveCount(0)
  await expect(page.getByRole('button', { name: /^(Start|Stop)$/ })).toHaveCount(0)
  expect(api.metricsReads()).toBe(0)
  await composer.fill('The chat composer still sends messages')
  await page.getByRole('button', { name: 'Send', exact: true }).click()
  await expect.poll(() => socket.sent.length).toBe(1)
  expect(submitted(socket).content).toBe('The chat composer still sends messages')

  await sections.getByRole('link', { name: 'Settings', exact: true }).click()

  await expect(page).toHaveURL(settingsPath)
  await expect(page.getByRole('button', { name: 'Back', exact: true })).toHaveCount(0)
  await expect(page.getByRole('heading', { name: agent.name, exact: true })).toHaveCount(1)
  for (const badge of [agent.status, 'Expired', 'manage']) {
    await expect(page.locator('[data-slot="badge"]').filter({ hasText: new RegExp(`^${badge}$`) })).toHaveCount(1)
  }
  await expect(page.getByText(agent.role_description, { exact: true })).toBeVisible()
  await expect(page.getByText('Tokens today 123 / 1,000 · Tasks 2/5 · 3 approvals', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Start', exact: true })).toHaveCount(1)
  await expect(page.getByRole('button', { name: 'Stop', exact: true })).toHaveCount(1)
  // The runtime-loss notice rechecks the layout's agent on each Chat and Settings visit.
  expect(api.reads()).toBe(3)
  expect(api.metricsReads()).toBe(1)
  await sections.getByRole('link', { name: 'Chat', exact: true }).click()
  await expect(page).toHaveURL(new RegExp(`/app/agents/${agent.id}/chat`))
  await expect(composer).toBeVisible()
  await expect(sections.getByRole('link', { name: 'Settings', exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: agent.name, exact: true })).toHaveCount(0)
})

test('agent Settings keeps Google sign-in and keyring setup available to managers', async ({ page, context }) => {
  await prepareWorkspace(page)
  const agentPath = `/api/agents/${originalAgent.id}`
  await routeAgent(page, { ...originalAgent, status: 'running', gogcli_enabled: true })
  const authUrl = 'https://oauth.example.test/authorize'
  await context.route(authUrl, (route) => route.fulfill({ body: 'Google OAuth fixture' }))
  await page.route(`**${agentPath}/gogcli/**`, (route) => {
    const request = route.request()
    expect(request.headers()['authorization']).toBe(`Bearer ${originalToken}`)
    switch (new URL(request.url()).pathname.slice(agentPath.length)) {
      case '/gogcli/auth/status':
        expect(request.method()).toBe('GET')
        return route.fulfill({ json: { authenticated: false, detail: 'Not signed in' } })
      case '/gogcli/keyring-secret':
        expect(request.method()).toBe('POST')
        expect(request.postDataJSON()).toEqual({ password: 'fixture-passphrase' })
        return route.fulfill({ status: 204 })
      case '/gogcli/auth/start':
        expect(request.method()).toBe('POST')
        expect(request.postDataJSON()).toEqual({ account_email: 'member@example.test' })
        return route.fulfill({ json: { auth_url: authUrl, detail: 'Finish Google sign-in' } })
      default:
        throw new Error(`Unexpected gogcli request: ${request.url()}`)
    }
  })

  const statusRead = page.waitForResponse((response) => response.url().endsWith('/gogcli/auth/status'))
  const workspacePath = `/app/agents/${originalAgent.id}`
  await page.goto(settingsPath)
  expect((await statusRead).ok()).toBe(true)
  const rail = page.getByRole('navigation', { name: 'Agent sections' })
  for (const [label, path] of [['Chat', 'chat'], ['Channels', 'channels'], ['Tools', 'tools'], ['Files', 'files'], ['Pages', 'pages']]) {
    await expect(rail.getByRole('link', { name: label, exact: true })).toHaveAttribute('href', `${workspacePath}/${path}`)
  }
  await expect(rail.getByRole('link')).toHaveText([
    'Chat', 'Files', 'Skills', 'Tools', 'MCP', 'Tasks', 'Schedules', 'Activity',
    'Channels', 'People', 'Access', 'Pages', 'Settings',
  ])
  await expect(page.getByText('Not signed in', { exact: true })).toBeVisible()
  await page.getByLabel('Keyring password', { exact: true }).fill('fixture-passphrase')
  await page.getByRole('button', { name: 'Save keyring', exact: true }).click()
  await expect(page.getByText('Keyring saved', { exact: true })).toBeVisible()
  await page.getByLabel('Google account', { exact: true }).fill('member@example.test')
  const popup = context.waitForEvent('page')
  await page.getByRole('button', { name: 'Start Google OAuth', exact: true }).click()
  await expect(await popup).toHaveURL(authUrl)
  await expect(page.getByText('Finish Google sign-in', { exact: true })).toBeVisible()
})

for (const lifecycle of lifecycleCases) {
  test(`${lifecycle.label} is disabled while pending and refreshes the agent after success`, async ({ page }) => {
    await prepareWorkspace(page)
    const api = await routeAgent(page, { ...originalAgent, status: lifecycle.initialStatus })
    const request = await deferLifecycle(page, lifecycle.action)
    await page.goto(settingsPath)
    const button = page.getByRole('button', { name: lifecycle.label, exact: true })
    await expect(button).toHaveCount(1)

    await button.click()

    await request.requested
    await expect(button).toBeDisabled()
    api.setAgent({ ...originalAgent, status: lifecycle.finalStatus })
    request.release()
    await expect(page.locator('[data-slot="badge"]').filter({ hasText: lifecycle.finalStatus })).toBeVisible()
    // Initial layout + runtime-loss recheck + successful mutation invalidation.
    expect(api.reads()).toBe(3)
    const [settled, opposite] = lifecycle.action === 'start' ? ['Start', 'Stop'] : ['Stop', 'Start']
    await expect(page.getByRole('button', { name: settled, exact: true })).toBeDisabled()
    await expect(page.getByRole('button', { name: opposite, exact: true })).toBeEnabled()
    await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0)
  })

  test(`${lifecycle.label} reports failures and re-enables its single control`, async ({ page }) => {
    await prepareWorkspace(page)
    const api = await routeAgent(page, { ...originalAgent, status: lifecycle.initialStatus })
    const request = await deferLifecycle(page, lifecycle.action)
    await page.goto(settingsPath)
    const button = page.getByRole('button', { name: lifecycle.label, exact: true })
    await expect(button).toHaveCount(1)
    await button.click()
    await request.requested
    await expect(button).toBeDisabled()

    request.release(503)

    await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveText(`Unable to ${lifecycle.action} this agent`)
    await expect(button).toBeEnabled()
    await expect(page.locator('[data-slot="badge"]').filter({ hasText: lifecycle.initialStatus })).toBeVisible()
    // Initial layout + runtime-loss recheck; a failed mutation does not refresh the agent.
    expect(api.reads()).toBe(2)
  })

  for (const status of [accepted[lifecycle.action], 503]) {
    test(`late ${lifecycle.action} ${status} cannot affect a signed-out session`, async ({ page }) => {
      await prepareWorkspace(page)
      await routeAgent(page, { ...originalAgent, status: lifecycle.initialStatus })
      const request = await deferLifecycle(page, lifecycle.action)
      await page.goto(settingsPath)
      await page.getByRole('button', { name: lifecycle.label, exact: true }).click()
      await request.requested
      await page.getByRole('button', { name: 'Sign out', exact: true }).first().click()
      await expect(page).toHaveURL('/login')
      // Its sign-in providers read must start on the real clock: the jump below would expire it into a toast.
      await expect(page.getByRole('heading', { name: 'Sign in', exact: true })).toBeVisible()
      await page.clock.install({ time: new Date('2030-01-01T00:00:00Z') })
      await page.clock.pauseAt(new Date('2030-01-01T01:00:00Z'))
      const completed = page.waitForEvent('requestfinished', {
        predicate: (transport) => transport.method() === 'POST' && new URL(transport.url()).pathname.endsWith(`/${lifecycle.action}`),
      })

      request.release(status)

      await completed
      await page.clock.runFor(1_000)
      await expect(page.locator('[data-sonner-toast]')).toHaveCount(0)
      await expect(page).toHaveURL('/login')
    })
  }
}

for (const rights of [
  { name: 'creator with use access', creator: true, access: 'use', admin: false, system: false, manage: true },
  { name: 'non-creator manager', creator: false, access: 'manage', admin: false, system: false, manage: true },
  { name: 'use-only member', creator: false, access: 'use', admin: false, system: false, manage: false },
  { name: 'use-only org admin', creator: false, access: 'use', admin: true, system: false, manage: false },
  { name: 'system-agent creator', creator: true, access: 'manage', admin: false, system: true, manage: true },
] as const) {
  test(`Settings preserves lifecycle, form and delete rights for a ${rights.name}`, async ({ page }) => {
    await prepareWorkspace(page)
    await routeAgent(page, {
      ...originalAgent, creator_id: rights.creator ? originalUser.id : replacementUser.id,
      access_level: rights.access, is_system: rights.system,
    })
    await page.route('**/api/member/auth/me', (route) => route.fulfill({ json: {
      ...originalUser, role: rights.admin ? 'org_admin' : 'member',
    } }))
    let setupReads = 0
    await page.route(`**/api/agents/${originalAgent.id}/setup`, (route) => {
      expect(route.request().method()).toBe('GET')
      expect(route.request().headers().authorization).toBe(`Bearer ${originalToken}`)
      setupReads++
      return route.fulfill({ json: { setup_pending: true, state: 'failed', failure_code: null, retryable: true } })
    })

    await page.goto(settingsPath)

    await expect(page.getByLabel('Active hours', { exact: true })).toBeVisible()
    for (const label of ['Name', 'Bio', 'Welcome message', 'Heartbeat enabled', 'Heartbeat interval (minutes)', 'Timezone']) {
      await expect(page.getByLabel(label, { exact: true })).toHaveCount(0)
    }
    await expect(page.getByLabel('Active hours', { exact: true })).toHaveJSProperty('disabled', !rights.creator)
    await expect(page.getByRole('button', { name: 'Start', exact: true })).toHaveCount(rights.manage ? 1 : 0)
    await expect(page.getByRole('button', { name: 'Stop', exact: true })).toHaveCount(rights.manage ? 1 : 0)
    await expect(page.getByRole('button', { name: 'Save', exact: true })).toHaveCount(rights.creator || rights.admin ? 1 : 0)
    await expect(page.getByRole('button', { name: 'Request deletion', exact: true })).toHaveCount(rights.creator && !rights.system ? 1 : 0)
    await expect(page.getByRole('button', { name: 'Retry setup', exact: true })).toHaveCount(rights.manage ? 1 : 0)
    if (rights.manage) expect(setupReads).toBeGreaterThanOrEqual(1)
    else expect(setupReads).toBe(0)
  })
}
