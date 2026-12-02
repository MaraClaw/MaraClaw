import { expect, test, type Page, type Request } from '@playwright/test'

import type { OnboardingStatus } from '../src/lib/onboarding-api'
import { prepareAccess, restrictedLabels } from './admission-access-fixture'
import { prepareChat } from './chat-identity-fixture'
import { originalAgent } from './session-fencing-fixture'

const agentChatPath = `/app/agents/${originalAgent.id}/chat`
const agentChatChunk = /\/assets\/agent-chat-[\w-]+\.js$/
const RELOAD_KEY = 'maraclaw-chunk-reload'
const DOWNLOAD_FAILED = 'This page couldn’t be downloaded'
// What a cold chat link starts at once, and what only the chat page may start after every gate has passed.
const prefetched = ['agent layout chunk', 'agent chat chunk', 'organization', 'admission access', 'onboarding status', 'agent existence', 'agent']
const gated = ['OpenClaw update', 'session', 'history', 'chat ticket']
const notStarted: OnboardingStatus = {
  exists: false, status: 'not_started', current_step: '', entry_mode: null, personal_assistant_agent_id: null, completed_at: null,
}

function label(request: Request): string | null {
  const url = new URL(request.url())
  const path = url.pathname
  const agent = `/api/agents/${originalAgent.id}`
  const get = request.method() === 'GET'
  if (/^\/assets\/agent-layout-[\w-]+\.js$/.test(path)) return 'agent layout chunk'
  if (agentChatChunk.test(path)) return 'agent chat chunk'
  if (get && path === '/api/tenants/me') return 'organization'
  if (get && path === '/api/company-admissions/mine/page') return 'admission access'
  if (get && path === '/api/onboarding/status') return 'onboarding status'
  if (get && path === '/api/agents/page' && url.searchParams.get('limit') === '1') return 'agent existence'
  if (get && path === agent) return 'agent'
  if (path === `${agent}/openclaw-update`) return 'OpenClaw update'
  if (request.method() === 'POST' && path === `${agent}/sessions`) return 'session'
  if (path.startsWith(`${agent}/sessions/`) && path.endsWith('/messages/page')) return 'history'
  if (path === '/api/auth/chat-ticket') return 'chat ticket'
  return null
}

/** Labels of the requests this scenario cares about, in the order the browser starts them. */
function startedRequests(page: Page) {
  const started: string[] = []
  page.on('request', (request) => {
    const name = label(request)
    if (name !== null) started.push(name)
  })
  return started
}

function documentRequests(page: Page) {
  const paths: string[] = []
  page.on('request', (request) => {
    if (request.isNavigationRequest() && request.frame() === page.mainFrame()) paths.push(new URL(request.url()).pathname)
  })
  return paths
}

/** Counts `vite:preloadError` events across reloads; `reached(n)` settles once n have fired. */
async function preloadErrors(page: Page) {
  let count = 0
  const waiters: { readonly at: number; readonly resolve: () => void }[] = []
  await page.exposeFunction('recordPreloadError', () => {
    count++
    for (const waiter of waiters) if (count >= waiter.at) waiter.resolve()
  })
  await page.addInitScript(() => {
    window.addEventListener('vite:preloadError', () => { void Reflect.get(window, 'recordPreloadError')() })
  })
  return {
    count: () => count,
    reached: (at: number) => new Promise<void>((resolve) => {
      if (count >= at) resolve()
      else waiters.push({ at, resolve })
    }),
  }
}

test('a cold link into agent chat starts its route chunks and gate reads together, before the agent layout mounts', async ({ page }) => {
  // Given an onboarded member with no pending admission; AppShell's organization lookup and the OpenClaw update check are held
  const chat = await prepareChat(page)
  const started = startedRequests(page)
  const organization = Promise.withResolvers<void>()
  const update = Promise.withResolvers<void>()
  await page.route('**/api/tenants/me', async (route) => {
    await organization.promise
    await route.fallback()
  })
  await page.route(`**/api/agents/${originalAgent.id}/openclaw-update`, async (route) => {
    await update.promise
    await route.fallback()
  })
  const layout = page.getByRole('navigation', { name: 'Agent sections', exact: true })
  // When they open the link in a fresh tab
  await page.goto(agentChatPath)
  try {
    // Then both chunks and every gate read are already on the wire while the shell still waits for the organization
    await expect.poll(() => prefetched.filter((name) => started.includes(name))).toEqual(prefetched)
    await expect(page.getByRole('status', { name: 'Loading workspace', exact: true })).toBeVisible()
    await expect(layout).toHaveCount(0)
    expect(started.filter((name) => gated.includes(name))).toEqual([])
    organization.resolve()
    // And the gates and the agent layout mount on those reads without asking again; only the update check is new
    await expect(layout).toBeVisible()
    await expect.poll(() => started.includes('OpenClaw update')).toBe(true)
    expect(prefetched.map((name) => started.filter((each) => each === name).length), started.join(' > ')).toEqual(prefetched.map(() => 1))
    expect(started.indexOf('OpenClaw update')).toBeGreaterThan(Math.max(...prefetched.map((name) => started.indexOf(name))))
    expect(started.filter((name) => gated.includes(name))).toEqual(['OpenClaw update'])
  } finally {
    organization.resolve()
    update.resolve()
  }
  // And only the chat page, once every gate has passed, creates the session, reads history and mints the socket ticket
  await chat.socket()
  await expect(page.getByRole('textbox', { name: `Message ${originalAgent.name}` })).toBeVisible()
  for (const name of gated.slice(1)) expect(started.indexOf(name)).toBeGreaterThan(started.indexOf('OpenClaw update'))
  expect(chat.ensures()).toBe(1)
})

test('a pending applicant opening an agent chat link is still sent to the Inbox, and nothing behind the gates starts', async ({ page }) => {
  // Given a member whose request to join another organization is pending
  await prepareAccess(page)
  await page.route(`**/api/agents/${originalAgent.id}`, (route) => route.fulfill({ json: originalAgent }))
  const started = startedRequests(page)
  // When
  await page.goto(agentChatPath)
  // Then
  await expect(page).toHaveURL('/app/notifications')
  await expect(page.getByRole('heading', { name: 'Inbox', exact: true })).toBeVisible()
  await expect(page.getByRole('navigation', { name: 'Workspace', exact: true }).getByRole('link')).toHaveText(restrictedLabels)
  await expect(page.getByRole('navigation', { name: 'Agent sections', exact: true })).toHaveCount(0)
  expect(started.filter((name) => gated.includes(name))).toEqual([])
})

test('a member who has not finished onboarding is still sent to onboarding from an agent chat link', async ({ page }) => {
  // Given a member with no agents who has not started onboarding
  const chat = await prepareChat(page)
  await page.route('**/api/onboarding/status', (route) => route.fulfill({ json: notStarted }))
  await page.route('**/api/agents/page?*', (route) => route.fulfill({ json: { items: [], next_cursor: null, has_more: false } }))
  const started = startedRequests(page)
  // When
  await page.goto(agentChatPath)
  // Then
  await expect(page).toHaveURL('/app/onboarding')
  await expect(page.getByRole('button', { name: 'Create assistant', exact: true })).toBeVisible()
  await expect(page.getByRole('navigation', { name: 'Agent sections', exact: true })).toHaveCount(0)
  expect(started.filter((name) => gated.includes(name))).toEqual([])
  expect(chat.sockets).toHaveLength(0)
})

test('a failed speculative chat chunk download is no stale deploy: no reload, and opening the chat downloads it again', async ({ page }) => {
  // Given a chat chunk whose first download fails
  const chat = await prepareChat(page)
  const documents = documentRequests(page)
  const errors = await preloadErrors(page)
  let downloads = 0
  await page.route(agentChatChunk, (route) => ++downloads === 1 ? route.abort() : route.fallback())
  // The organization lookup waits for the speculative download to fail, so the chat route cannot share that import.
  await page.route('**/api/tenants/me', async (route) => {
    await errors.reached(1)
    await route.fallback()
  })
  // When
  await page.goto(agentChatPath)
  // Then
  await chat.socket()
  await expect(page.getByRole('textbox', { name: `Message ${originalAgent.name}` })).toBeVisible()
  expect(downloads).toBe(2)
  expect(errors.count()).toBe(1)
  expect(documents).toEqual([agentChatPath])
  expect(await page.evaluate((key) => sessionStorage.getItem(key), RELOAD_KEY)).toBeNull()
})

test('a chat chunk still missing after its failed preload reloads once, then Try again downloads it without another reload', async ({ page }) => {
  // Given a chat chunk that is gone, as after a deploy
  const chat = await prepareChat(page)
  const documents = documentRequests(page)
  const errors = await preloadErrors(page)
  let downloads = 0
  let available = false
  await page.route(agentChatChunk, (route) => {
    downloads++
    return available ? route.fallback() : route.abort()
  })
  // Each load's organization lookup waits for that load's speculative download to fail first.
  let loads = 0
  await page.route('**/api/tenants/me', async (route) => {
    await errors.reached(2 * loads++ + 1)
    await route.fallback()
  })
  // When the chat route's own download fails, the stale-deploy handler reloads once and the route boundary takes over
  await page.goto(agentChatPath)
  await expect(page.getByRole('alert')).toContainText(DOWNLOAD_FAILED)
  await expect(page.getByRole('navigation', { name: 'Agent sections', exact: true })).toBeVisible()
  expect(documents).toEqual([agentChatPath, agentChatPath])
  expect(await page.evaluate((key) => sessionStorage.getItem(key), RELOAD_KEY)).toBe(page.url())
  expect(downloads).toBe(4)
  // Then Try again downloads the chunk again once it is back, without another reload
  available = true
  await page.getByRole('button', { name: 'Try again', exact: true }).click()
  await chat.socket()
  await expect(page.getByRole('textbox', { name: `Message ${originalAgent.name}` })).toBeVisible()
  await expect(page.getByRole('alert')).toHaveCount(0)
  expect(downloads).toBe(5)
  expect(documents).toEqual([agentChatPath, agentChatPath])
})
