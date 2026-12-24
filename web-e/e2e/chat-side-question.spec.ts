import { expect, test, type Page, type WebSocketRoute } from '@playwright/test'
import { accept, chatPath, firstMessage, firstSession, message, prepareChat, readOnlySession, secondMessage, secondSession, submitted } from './chat-identity-fixture'
import { handled, installFrameClock, sendChunk, sendFrame } from './chat-stream-fixture'
import { originalAgent, originalUser } from './session-fencing-fixture'

const mainTurn = '11111111-1111-4111-8111-111111111111'
const mainAnswer = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
const sideAnswer = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd'
const lateAnswer = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee'
// Submissions this tab never sent: saved before a load, asked in another tab, or never seen at all.
const savedMainSubmission = '10000000-0000-4000-8000-000000000001'
const savedSideSubmission = '10000000-0000-4000-8000-000000000002'
const unseenSubmission = '10000000-0000-4000-8000-000000000003'
const mainText = 'Draft the quarterly report'
const sideText = '/btw how far are you?'
const answerText = 'Side question: how far are you?\n\nAbout halfway.'

type Socket = { readonly route: WebSocketRoute; readonly session: string | null; readonly sent: string[] }

const composerOf = (page: Page) => page.getByRole('textbox', { name: `Message ${originalAgent.name}` })
const sendButton = (page: Page) => page.getByRole('button', { name: 'Send', exact: true })
const thread = (page: Page) => page.locator('main [aria-busy]')
const preview = (page: Page) => page.locator('article[aria-live="polite"]')
const waiting = (page: Page) => page.getByRole('status').filter({ hasText: 'Waiting for the side answer…' })
const thinking = (page: Page) => page.getByRole('status').filter({ hasText: /^Thinking$/ })
const rows = (page: Page, text: string) => page.locator('article', { hasText: text })

async function ask(page: Page, socket: Socket, text: string) {
  const index = socket.sent.length
  await composerOf(page).fill(text)
  await composerOf(page).press('Enter')
  await expect.poll(() => socket.sent.length).toBe(index + 1)
  return submitted(socket, index).client_submission_id
}

async function startMainTurn(page: Page, socket: Socket) {
  const submission = await ask(page, socket, mainText)
  accept(socket, submission, firstMessage)
  await expect(rows(page, mainText).getByRole('img', { name: 'Accepted', exact: true })).toBeVisible()
  return submission
}

// The engine's frames for a side question: the echo is its own turn, and only its answer names the submission.
function echo(socket: Socket, client_submission_id: string, content = sideText) {
  sendFrame(socket, { type: 'done', role: 'user', content, message_id: secondMessage, client_submission_id,
    session_id: socket.session, turn_id: secondMessage })
}

function answer(socket: Socket, client_submission_id: string, id = sideAnswer, content = answerText) {
  sendFrame(socket, { type: 'done', role: 'assistant', content, message_id: id, entry_id: id, turn_id: id, client_submission_id })
}

function finishMainTurn(socket: Socket) {
  sendFrame(socket, { type: 'done', role: 'assistant', turn_id: mainTurn, message_id: mainAnswer, content: 'The report is ready.' })
}

const mainRow = (client_submission_id: string) => ({ ...message(firstMessage, mainText, 'user'), client_submission_id })
const questionRow = (client_submission_id: string) => ({ ...message(secondMessage, sideText, 'user'), client_submission_id, side_question_id: secondMessage })
const answerRow = () => ({ ...message(sideAnswer, answerText), side_question_id: secondMessage })
// A row only history holds, so seeing it proves the page has applied that history.
const savedHistory = (...later: readonly ReturnType<typeof message>[]) => [message('history-marker', 'Saved before'), ...later]
const historyApplied = (page: Page) => expect(rows(page, 'Saved before')).toHaveCount(1)

// Past the slow-reply mark, in steps shorter than the socket's liveness window: the turn grows old, the socket does not.
async function age(page: Page, socket: Socket) {
  for (let step = 0; step < 5; step++) {
    await page.clock.fastForward(20_000)
    await handled(page, socket)
  }
}

for (const width of [390, 1440]) {
  test.describe(`${width} side question beside a reply`, () => {
    test.use({ viewport: { width, height: width === 390 ? 844 : 900 }, isMobile: width === 390, hasTouch: width === 390 })

    test('a side question sent during a streaming reply leaves the preview alone, and only the main reply ends the busy state', async ({ page }, testInfo) => {
      const chat = await prepareChat(page)
      await installFrameClock(page)
      await page.goto(chatPath())
      const socket = await chat.socket()
      const main = await startMainTurn(page, socket)
      sendChunk(socket, mainTurn, 0, 'Collecting the figures')
      await expect(preview(page)).toContainText('Collecting the figures')

      // When: the member asks on the side with the button.
      await composerOf(page).fill(sideText)
      await expect(sendButton(page)).toBeEnabled()
      await sendButton(page).click()
      await expect.poll(() => socket.sent.length).toBe(2)
      const side = submitted(socket, 1)
      expect(side.content).toBe(sideText)
      await expect(composerOf(page)).toHaveValue('')
      await expect(preview(page)).toContainText('Collecting the figures')
      accept(socket, side.client_submission_id, secondMessage)
      echo(socket, side.client_submission_id)

      // Then: the question has its own waiting line, one row, and the reply keeps streaming.
      await expect(waiting(page)).toHaveCount(1)
      sendChunk(socket, mainTurn, 1, ' for each region', 0)
      await expect(preview(page)).toContainText('Collecting the figures for each region')
      await expect(rows(page, sideText)).toHaveCount(1)
      await expect(thread(page)).toHaveAttribute('aria-busy', 'true')
      await page.screenshot({ path: testInfo.outputPath('side-question-waiting.png'), animations: 'disabled' })

      // When: the answer arrives and history holds both side rows.
      chat.setHistory(savedHistory(mainRow(main), questionRow(side.client_submission_id), answerRow()))
      answer(socket, side.client_submission_id)
      await historyApplied(page)
      await expect(rows(page, 'About halfway.')).toHaveCount(1)
      await expect(waiting(page)).toHaveCount(0)
      await page.screenshot({ path: testInfo.outputPath('side-answer.png'), animations: 'disabled' })
      // Then: a side answer at the end of history does not let the quiet timer retire the running reply.
      await page.clock.fastForward(16_000)
      await handled(page, socket)
      await expect(preview(page)).toContainText('Collecting the figures for each region')
      await expect(thread(page)).toHaveAttribute('aria-busy', 'true')
      await composerOf(page).fill('Another question')
      await expect(sendButton(page)).toBeDisabled()
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
      await composerOf(page).fill('')

      finishMainTurn(socket)
      await expect(rows(page, 'The report is ready.')).toHaveCount(1)
      await expect(preview(page)).toHaveCount(0)
      await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
      await composerOf(page).fill('Another question')
      await expect(sendButton(page)).toBeEnabled()
    })
  })
}

test('a side question during thinking keeps the thinking text, the indicator and the info line', async ({ page }) => {
  const chat = await prepareChat(page)
  await page.goto(chatPath())
  const socket = await chat.socket()
  const main = await startMainTurn(page, socket)
  sendFrame(socket, { type: 'thinking', content: 'Weighing the regions' })
  sendFrame(socket, { type: 'info', content: 'Reading the ledger' })
  await expect(thinking(page)).toBeVisible()
  await expect(page.getByText('Reading the ledger', { exact: true })).toBeVisible()

  const side = await ask(page, socket, sideText)
  await expect(page.getByText('Reading the ledger', { exact: true })).toBeVisible()
  accept(socket, side, secondMessage)
  echo(socket, side)
  await expect(waiting(page)).toHaveCount(1)
  await expect(page.getByText('Reading the ledger', { exact: true })).toBeVisible()

  // The history read the answer asks for ends in the side answer; the main question is still the unanswered turn.
  chat.setHistory(savedHistory(mainRow(main), questionRow(side), answerRow()))
  answer(socket, side)
  await historyApplied(page)
  await expect(rows(page, 'About halfway.')).toHaveCount(1)
  await expect(waiting(page)).toHaveCount(0)
  await expect(page.getByText('Weighing the regions', { exact: true })).toBeVisible()
  await expect(page.getByText('Reading the ledger', { exact: true })).toBeVisible()
  await expect(thinking(page)).toBeVisible()
  await expect(thread(page)).toHaveAttribute('aria-busy', 'true')
})

test('a side question leaves a slow reply marked slow and shows no unconfirmed state of its own', async ({ page }) => {
  const chat = await prepareChat(page)
  await installFrameClock(page)
  await page.goto(chatPath())
  const socket = await chat.socket()
  await startMainTurn(page, socket)
  await age(page, socket)
  const slow = page.getByText('Accepted. The reply is taking longer than usual. No need to send again.', { exact: true })
  await expect(slow).toBeVisible()

  const side = await ask(page, socket, sideText)
  await expect(rows(page, sideText)).toHaveCount(1)
  await expect(slow).toBeVisible()
  await expect(page.getByText('Acceptance not confirmed.', { exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Retry this message', exact: true })).toHaveCount(0)
  accept(socket, side, secondMessage)
  await expect(waiting(page)).toHaveCount(1)
  await expect(slow).toBeVisible()
})

test('a slow reply started elsewhere stays marked slow while a side question waits to be accepted', async ({ page }) => {
  const chat = await prepareChat(page)
  await installFrameClock(page)
  await page.goto(chatPath())
  const socket = await chat.socket()
  sendFrame(socket, { type: 'status', content: 'thinking' })
  await expect(thinking(page)).toBeVisible()
  await age(page, socket)
  const slow = page.getByText('The reply is taking longer than usual.', { exact: true })
  await expect(slow).toBeVisible()
  await ask(page, socket, sideText)
  await expect(rows(page, sideText)).toHaveCount(1)
  await expect(slow).toBeVisible()
})

test('a side answer arriving after the main reply only adds the answer', async ({ page }) => {
  const chat = await prepareChat(page)
  await page.goto(chatPath())
  const socket = await chat.socket()
  await startMainTurn(page, socket)
  sendChunk(socket, mainTurn, 0, 'Collecting the figures')
  await expect(preview(page)).toContainText('Collecting the figures')
  const side = await ask(page, socket, sideText)
  accept(socket, side, secondMessage)
  echo(socket, side)
  finishMainTurn(socket)

  await expect(rows(page, 'The report is ready.')).toHaveCount(1)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
  await expect(waiting(page)).toHaveCount(1)
  answer(socket, side)
  await expect(rows(page, 'About halfway.')).toHaveCount(1)
  await expect(waiting(page)).toHaveCount(0)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
  await expect(thinking(page)).toHaveCount(0)
  await expect(page.locator('article > [data-chat-content]')).toContainText([mainText, sideText, 'The report is ready.', 'About halfway.'])
})

test('an idle side question leaves the composer usable and history ending in it keeps the chat idle', async ({ page }) => {
  const earlier = message('earlier-reply', 'Earlier reply')
  const chat = await prepareChat(page, [earlier])
  await page.goto(chatPath())
  const socket = await chat.socket()
  await expect(rows(page, 'Earlier reply')).toHaveCount(1)
  const side = await ask(page, socket, sideText)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
  await expect(thinking(page)).toHaveCount(0)
  accept(socket, side, secondMessage)
  await expect(waiting(page)).toHaveCount(1)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
  await composerOf(page).fill('An ordinary follow-up')
  await expect(sendButton(page)).toBeEnabled()
  await expect(page.getByRole('button', { name: 'Attach a file', exact: true })).toBeEnabled()

  // When: the page reloads while the question is still open.
  chat.setHistory([earlier, questionRow(side)])
  await page.reload()
  await chat.socket(1)
  // Then: it is still waiting, and still idle.
  await expect(rows(page, sideText)).toHaveCount(1)
  await expect(waiting(page)).toHaveCount(1)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
  await expect(thinking(page)).toHaveCount(0)
})

test('a reload during the main turn with an open side question is busy and waiting, and the answer ends only the waiting', async ({ page }) => {
  const chat = await prepareChat(page, [mainRow(savedMainSubmission), questionRow(savedSideSubmission)])
  await page.goto(chatPath())
  const socket = await chat.socket()
  await expect(waiting(page)).toHaveCount(1)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'true')
  await expect(thinking(page)).toBeVisible()
  answer(socket, savedSideSubmission)
  await expect(rows(page, 'About halfway.')).toHaveCount(1)
  await expect(waiting(page)).toHaveCount(0)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'true')
  await expect(thinking(page)).toBeVisible()
})

test('a reload with an answered side question shows no waiting line while the main turn is still busy', async ({ page }) => {
  const chat = await prepareChat(page, [mainRow(savedMainSubmission), questionRow(savedSideSubmission), answerRow()])
  await page.goto(chatPath())
  await chat.socket()
  await expect(rows(page, 'About halfway.')).toHaveCount(1)
  await expect(waiting(page)).toHaveCount(0)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'true')
})

test('a side question asked in another tab appears without touching the running turn', async ({ page }) => {
  const chat = await prepareChat(page)
  await page.goto(chatPath())
  const socket = await chat.socket()
  const main = await startMainTurn(page, socket)
  sendFrame(socket, { type: 'thinking', content: 'Weighing the regions' })
  echo(socket, unseenSubmission)
  await expect(rows(page, sideText)).toHaveCount(1)
  await expect(waiting(page)).toHaveCount(1)
  await expect(page.getByText('Weighing the regions', { exact: true })).toBeVisible()
  await expect(thread(page)).toHaveAttribute('aria-busy', 'true')
  answer(socket, unseenSubmission)
  await expect(rows(page, 'About halfway.')).toHaveCount(1)
  await expect(waiting(page)).toHaveCount(0)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'true')

  // And: an answer to a question this tab never saw still does not count as the main reply.
  chat.setHistory(savedHistory(mainRow(main)))
  answer(socket, savedSideSubmission, lateAnswer, 'Side question: and the other one?\n\nLater.')
  await historyApplied(page)
  await expect(rows(page, 'Later.')).toHaveCount(1)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'true')
})

test('ordinary drafts, files and a staged file stay blocked while the reply runs', async ({ page }) => {
  const chat = await prepareChat(page)
  await page.goto(chatPath())
  const socket = await chat.socket()
  const attach = page.getByRole('button', { name: 'Attach a file', exact: true })
  await expect(attach).toBeEnabled()
  await page.getByLabel('Attach a file', { exact: true }).setInputFiles({ name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('Notes') })
  await composerOf(page).fill(sideText)
  await expect(sendButton(page)).toBeEnabled()

  // A reply started elsewhere makes the chat busy with the file still staged.
  sendChunk(socket, mainTurn, 0, 'Collecting the figures')
  await expect(preview(page)).toContainText('Collecting the figures')
  await expect(sendButton(page)).toBeDisabled()
  await composerOf(page).press('Enter')
  await page.getByRole('button', { name: 'Remove notes.txt', exact: true }).click()
  await expect(sendButton(page)).toBeEnabled()

  for (const draft of ['Another question', '/btwx', 'please /btw check', '/sideways']) {
    await composerOf(page).fill(draft)
    await expect(sendButton(page), draft).toBeDisabled()
    await composerOf(page).press('Enter')
    await expect(composerOf(page)).toHaveValue(draft)
  }
  await expect(attach).toBeDisabled()
  await handled(page, socket)
  expect(socket.sent).toEqual([])
})

test('a rejected side question, and its retry, keep the main turn', async ({ page }) => {
  const chat = await prepareChat(page)
  await page.goto(chatPath())
  const socket = await chat.socket()
  await startMainTurn(page, socket)
  sendChunk(socket, mainTurn, 0, 'Collecting the figures')
  sendFrame(socket, { type: 'thinking', content: 'Weighing the regions' })
  await expect(preview(page)).toContainText('Collecting the figures')
  const side = await ask(page, socket, sideText)
  sendFrame(socket, { type: 'turn_rejected', client_submission_id: side, reason: 'rate_limited', content: 'Too fast.' })

  await expect(page.getByText(/Message not sent\. Too fast\./)).toBeVisible()
  await expect(preview(page)).toContainText('Collecting the figures')
  await expect(page.getByText('Weighing the regions', { exact: true })).toBeVisible()
  await expect(thread(page)).toHaveAttribute('aria-busy', 'true')
  await expect(waiting(page)).toHaveCount(0)

  await page.getByRole('button', { name: 'Retry this message', exact: true }).click()
  await expect.poll(() => socket.sent.length).toBe(3)
  expect(socket.sent[2]).toBe(socket.sent[1])
  await expect(preview(page)).toContainText('Collecting the figures')
  await expect(page.getByText('Weighing the regions', { exact: true })).toBeVisible()
  accept(socket, side, secondMessage)
  await expect(waiting(page)).toHaveCount(1)
  finishMainTurn(socket)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
})

test('history is polled while a side question is open in an idle conversation that is not your own', async ({ page }) => {
  await prepareChat(page)
  let answered = false
  let reads = 0
  await page.route(`**/api/agents/*/sessions/${readOnlySession}/messages/page?*`, (route) => {
    reads++
    return route.fulfill({ json: { items: [questionRow(savedSideSubmission), ...(answered ? [answerRow()] : [])],
      next_cursor: null, has_more: false, revision: null } })
  })
  await installFrameClock(page)
  await page.goto(chatPath(readOnlySession))
  await expect(waiting(page)).toHaveCount(1)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
  const loaded = reads
  answered = true
  await page.clock.fastForward(6_000)
  await expect.poll(() => reads).toBeGreaterThan(loaded)
  await expect(rows(page, 'About halfway.')).toHaveCount(1)
  await expect(waiting(page)).toHaveCount(0)
})

test('a side question queued before the conversation exists does not leave the chat busy', async ({ page }) => {
  const chat = await prepareChat(page)
  const requested = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  await page.route('**/api/agents/*/sessions/page?*', (route) => route.fulfill({ json: { items: [], next_cursor: null, has_more: false } }))
  await page.route('**/api/agents/*/sessions', async (route) => {
    requested.resolve()
    await release.promise
    await route.fulfill({ json: { id: firstSession, agent_id: originalAgent.id, user_id: originalUser.id, title: 'Identity thread 1',
      source_channel: 'web', is_primary: true, writable: true, created_at: '2029-01-01T00:00:00Z', message_count: 0, unread_count: 0 } })
  })
  await page.goto(`/app/agents/${originalAgent.id}/chat`)
  await requested.promise
  await composerOf(page).fill(sideText)
  await sendButton(page).click()
  await expect(rows(page, sideText)).toHaveCount(1)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
  // Only one message can wait for the conversation, so Send does not offer a second one.
  await composerOf(page).fill('/btw and another')
  await expect(sendButton(page)).toBeDisabled()

  release.resolve()
  const socket = await chat.socket()
  await expect.poll(() => socket.sent.length).toBe(1)
  expect(submitted(socket).content).toBe(sideText)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
  await expect(sendButton(page)).toBeEnabled()
  accept(socket, submitted(socket).client_submission_id, secondMessage)
  await expect(waiting(page)).toHaveCount(1)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
})

test('a side question the socket lost is sent again on reconnect and the chat stays idle', async ({ page }) => {
  const chat = await prepareChat(page)
  await page.goto(chatPath())
  const socket = await chat.socket()
  await ask(page, socket, sideText)
  await socket.route.close({ code: 1011 })
  const next = await chat.socket(1)
  await expect.poll(() => next.sent.length).toBe(1)
  expect(next.sent[0]).toBe(socket.sent[0])
  await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
  accept(next, submitted(next).client_submission_id, secondMessage)
  await expect(waiting(page)).toHaveCount(1)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'false')
})

test('in a conversation that is not a web chat, /btw is an ordinary message', async ({ page }) => {
  const chat = await prepareChat(page)
  await page.goto(chatPath(secondSession))
  const socket = await chat.socket()
  const sent = await ask(page, socket, sideText)
  await expect(thread(page)).toHaveAttribute('aria-busy', 'true')
  accept(socket, sent, secondMessage)
  await expect(rows(page, sideText).getByRole('img', { name: 'Accepted', exact: true })).toBeVisible()
  await expect(waiting(page)).toHaveCount(0)
  await composerOf(page).fill('/btw and again')
  await expect(sendButton(page)).toBeDisabled()
})
