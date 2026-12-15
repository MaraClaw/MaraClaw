import { expect, test } from '@playwright/test'

import { accept, chatPath, complete, firstMessage, message, navigateChat, secondMessage, secondSession, submitted } from './chat-identity-fixture'
import { handled } from './chat-stream-fixture'
import { originalAgent } from './session-fencing-fixture'
import { idempotentEngine, liveToasts, openUploads, prepareUploads, routeUploads, uploadIdentity } from './upload-policy-fixture'

export function registerUploadIdentityTests() {
  test('the same file attached to a later message is a new upload under a new identity', async ({ page }) => {
    const chat = await prepareUploads(page)
    const attempts = await routeUploads(page, idempotentEngine())
    await openUploads(page, 'chat')
    const socket = await chat.socket()
    const input = page.getByLabel('Attach a file', { exact: true })
    const turns = [{ reply: 'First reply', id: firstMessage }, { reply: 'Second reply', id: secondMessage }] as const
    for (const [turn, { reply, id }] of turns.entries()) {
      await expect(input).toBeEnabled()
      await input.setInputFiles({ name: 'report.txt', mimeType: 'text/plain', buffer: Buffer.from('Report') })
      await page.getByRole('button', { name: 'Send', exact: true }).click()
      await expect.poll(() => socket.sent.length).toBe(turn + 1)
      accept(socket, submitted(socket, turn).client_submission_id, id)
      complete(socket.route, message(`reply-${turn}`, reply))
      await expect(page.getByText(reply, { exact: true })).toBeVisible()
    }
    expect(attempts.map((attempt) => attempt.id)).toEqual([expect.stringMatching(uploadIdentity), expect.stringMatching(uploadIdentity)])
    expect(attempts[1]?.id).not.toBe(attempts[0]?.id)
    expect([submitted(socket, 0).attachments, submitted(socket, 1).attachments]).toEqual([
      [{ path: 'uploads/accepted.txt', name: 'accepted.txt' }], [{ path: 'uploads/accepted-1.txt', name: 'accepted-1.txt' }]])
  })

  test('an edited draft goes with the retried upload and a socket retry replays the exact payload with its skill mention', async ({ page }) => {
    const chat = await prepareUploads(page)
    await page.route(`**/api/agents/${originalAgent.id}/files/installed-skills`, (route) => route.fulfill({
      json: { items: [{ name: 'audit-review', path: 'skills/audit-review/SKILL.md' }] } }))
    const engine = idempotentEngine()
    const attempts = await routeUploads(page, (attempt, call) => call === 1 ? { status: 503, json: { detail: 'Upload temporarily unavailable' } } : engine(attempt, call))
    await openUploads(page, 'chat')
    const socket = await chat.socket()
    const composer = page.getByRole('textbox', { name: `Message ${originalAgent.name}` })
    await composer.fill('@')
    await expect(page.getByRole('region', { name: 'Installed skills' }).getByRole('button')).toHaveCount(1)
    await composer.fill('Check @audit-review')
    const input = page.getByLabel('Attach a file', { exact: true })
    await expect(input).toBeEnabled()
    await input.setInputFiles({ name: 'report.txt', mimeType: 'text/plain', buffer: Buffer.from('Report') })
    const send = page.getByRole('button', { name: 'Send', exact: true })

    await send.click()
    await expect(page.locator('[data-sonner-toast]').filter({ hasText: 'Upload failed' })).toBeVisible()
    await composer.fill('Check @audit-review twice')
    await expect(send).toBeEnabled()
    await send.click()

    await expect.poll(() => socket.sent.length).toBe(1)
    const envelope = submitted(socket)
    expect(envelope.content).toContain('skills/audit-review/SKILL.md')
    expect(envelope.content).toContain('User request:\nCheck @audit-review twice')
    expect(envelope.content).toMatch(/Accepted upload$/)
    expect(envelope.display_content).toBe('Check @audit-review twice')
    expect(attempts.map((attempt) => attempt.id)).toEqual([expect.stringMatching(uploadIdentity), attempts[0]?.id])
    socket.route.close({ code: 1006 })
    const reconnect = await chat.socket(1)
    await expect.poll(() => reconnect.sent).toEqual(socket.sent)
    expect(attempts).toHaveLength(2)
  })

  test('a stage retired by navigation never lends its upload identity to the next attachment', async ({ page }) => {
    const chat = await prepareUploads(page)
    const requested = Promise.withResolvers<void>()
    const release = Promise.withResolvers<void>()
    const engine = idempotentEngine()
    const attempts = await routeUploads(page, async (attempt, call) => {
      if (call === 1) {
        requested.resolve()
        await release.promise
      }
      return engine(attempt, call)
    })
    await openUploads(page, 'chat')
    await chat.socket()
    const input = page.getByLabel('Attach a file', { exact: true })
    const send = page.getByRole('button', { name: 'Send', exact: true })
    try {
      await expect(input).toBeEnabled()
      await input.setInputFiles({ name: 'late.txt', mimeType: 'text/plain', buffer: Buffer.from('bytes') })
      await send.click()
      await requested.promise
      await navigateChat(page, chatPath(secondSession))
      const current = await chat.socket(chat.sockets.length - 1)
      const finished = page.waitForEvent('requestfinished', { predicate: (request) => new URL(request.url()).pathname === '/api/chat/upload' })
      release.resolve()
      await finished
      expect(current.sent).toEqual([])
      await expect(page.locator('form').getByText('late.txt', { exact: true })).toHaveCount(0)

      await expect(input).toBeEnabled()
      await input.setInputFiles({ name: 'late.txt', mimeType: 'text/plain', buffer: Buffer.from('bytes') })
      await send.click()
      await expect.poll(() => chat.sockets.map((socket) => socket.sent.length), { message: JSON.stringify(chat.sockets.map((socket) => socket.session)) }).toContain(1)
      expect(submitted(chat.sockets.find((socket) => socket.sent.length > 0) ?? current).attachments).toEqual([{ path: 'uploads/accepted-1.txt', name: 'accepted-1.txt' }])
    } finally { release.resolve() }
    expect(attempts.map((attempt) => attempt.id)).toEqual([expect.stringMatching(uploadIdentity), expect.stringMatching(uploadIdentity)])
    expect(attempts[1]?.id).not.toBe(attempts[0]?.id)
    expect(attempts.every((attempt) => attempt.agent === originalAgent.id)).toBe(true)
  })

  test('an upload failure toast does not outlive its conversation', async ({ page }) => {
    const chat = await prepareUploads(page)
    await routeUploads(page, () => ({ status: 503, json: { detail: 'Upload temporarily unavailable' } }))
    await openUploads(page, 'chat')
    await chat.socket()
    const input = page.getByLabel('Attach a file', { exact: true })
    const send = page.getByRole('button', { name: 'Send', exact: true })
    await expect(input).toBeEnabled()
    await input.setInputFiles({ name: 'report.txt', mimeType: 'text/plain', buffer: Buffer.from('Report') })
    await send.click()
    await expect(liveToasts(page, 'Upload failed')).toBeVisible()

    await navigateChat(page, chatPath(secondSession))
    await expect.poll(() => chat.sockets.some((socket) => socket.session === secondSession)).toBe(true)
    const other = chat.sockets.find((socket) => socket.session === secondSession)
    await page.getByRole('textbox', { name: `Message ${originalAgent.name}` }).fill('A message in the other conversation')
    await send.click()
    await expect.poll(() => other?.sent.length).toBe(1)

    expect(await liveToasts(page, 'Upload failed').count()).toBe(0)
  })
  test('a disconnect before the upload is answered keeps the draft and file editable until Send is pressed again', async ({ page }) => {
    const chat = await prepareUploads(page)
    const requested = Promise.withResolvers<void>()
    const release = Promise.withResolvers<void>()
    const engine = idempotentEngine()
    const attempts = await routeUploads(page, async (attempt, call) => {
      if (call === 1) {
        requested.resolve()
        await release.promise
      }
      return engine(attempt, call)
    })
    await openUploads(page, 'chat')
    const first = await chat.socket()
    const composer = page.getByRole('textbox', { name: `Message ${originalAgent.name}` })
    const input = page.getByLabel('Attach a file', { exact: true })
    const send = page.getByRole('button', { name: 'Send', exact: true })
    try {
      await expect(input).toBeEnabled()
      await input.setInputFiles({ name: 'report.txt', mimeType: 'text/plain', buffer: Buffer.from('Report') })
      await composer.fill('First wording')
      await send.click()
      await requested.promise
      const reconnect = chat.holdNextTicket()
      first.route.close({ code: 1006 })
      await reconnect.requested
      const finished = page.waitForEvent('requestfinished', { predicate: (request) => new URL(request.url()).pathname === '/api/chat/upload' })
      release.resolve()
      await finished

      await expect(page.locator('[data-sonner-toast]').filter({ hasText: 'Chat is not connected yet' })).toBeVisible()
      await expect(composer).toHaveValue('First wording')
      await expect(page.locator('form').getByText('report.txt', { exact: true })).toBeVisible()
      await expect(send).toBeEnabled()
      await composer.fill('Second wording')
      await reconnect.release()
      const second = await chat.socket(1)
      await handled(page, second)
      expect([first.sent, second.sent]).toEqual([[], []])

      await send.click()
      // The retry only ends the upload's own failure; the earlier not-connected toast is not its to dismiss.
      expect(await liveToasts(page, 'Chat is not connected yet').count()).toBe(1)
      await expect.poll(() => second.sent.length).toBe(1)
      const envelope = submitted(second)
      expect(envelope.display_content).toBe('Second wording')
      expect(envelope.attachments).toEqual([{ path: 'uploads/accepted.txt', name: 'accepted.txt' }])
      accept(second, envelope.client_submission_id)
      complete(second.route, message('reply-0', 'Recovered reply'))
      await expect(page.getByText('Recovered reply', { exact: true })).toBeVisible()
      await expect(page.getByText('Second wording')).toHaveCount(1)
      expect([first.sent, second.sent.length]).toEqual([[], 1])
    } finally { release.resolve() }
    expect(attempts.map((attempt) => attempt.id)).toEqual([expect.stringMatching(uploadIdentity), attempts[0]?.id])
  })
}
