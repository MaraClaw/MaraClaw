import { expect, type Page, type Request } from '@playwright/test'
import { prepareChat, chatPath } from './chat-identity-fixture'
import { originalAgent } from './session-fencing-fixture'
import { uploadPolicy } from './upload-policy-data'
export { uploadPolicy } from './upload-policy-data'

export type UploadSurface = 'chat' | 'workspace'
export const uploadPath = (surface: UploadSurface) => surface === 'chat' ? chatPath() : `/app/agents/${originalAgent.id}/files`
export const uploadLabel = (surface: UploadSurface) => surface === 'chat' ? 'Attach a file' : 'Upload workspace file'

export async function prepareUploads(page: Page) {
  const chat = await prepareChat(page)
  await page.route('**/api/chat/upload-policy', (route) => {
    expect(route.request().method()).toBe('GET')
    expect(route.request().headers().authorization).toMatch(/^Bearer fencing-(original|replacement)-session$/)
    return route.fulfill({ json: uploadPolicy })
  })
  await page.route('**/api/agents/*/files/**', (route) => {
    if (route.request().method() === 'GET') return route.fulfill({ json: [] })
    return route.fallback()
  })
  const uploads: { readonly path: string }[] = []
  await page.route(/\/api\/(chat\/upload|agents\/[^/]+\/files\/upload)(?:\?|$)/, async (route) => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().headers()['content-type']).toMatch(/^multipart\/form-data; boundary=/)
    expect(route.request().headers().authorization).toMatch(/^Bearer fencing-(original|replacement)-session$/)
    uploads.push({ path: new URL(route.request().url()).pathname })
    await route.fulfill({ json: { filename: 'accepted.txt', extracted_text: 'Accepted upload', workspace_path: 'uploads/accepted.txt' } })
  })
  return { ...chat, uploads }
}

export async function openUploads(page: Page, surface: UploadSurface) {
  await page.goto(uploadPath(surface))
  await expect(surface === 'chat' ? page.getByRole('button', { name: 'Attach a file', exact: true }) : page.locator('input[type="file"]')).toBeVisible()
}

export async function selectNativeUploadFile(page: Page, filePath: string) {
  const input = page.locator('input[type="file"]')
  await input.evaluate((element) => element.addEventListener('change', () => {
    if (element instanceof HTMLInputElement) element.dataset.uploadObservedSize = String(element.files?.[0]?.size)
  }, { once: true, capture: true }))
  const cdp = await page.context().newCDPSession(page)
  try {
    const { root } = await cdp.send('DOM.getDocument')
    const { nodeId } = await cdp.send('DOM.querySelector', { nodeId: root.nodeId, selector: 'input[type="file"]' })
    await cdp.send('DOM.setFileInputFiles', { nodeId, files: [filePath] })
    return Number(await input.getAttribute('data-upload-observed-size'))
  } finally { await cdp.detach() }
}

export type UploadAttempt = { readonly id: string | undefined; readonly agent: string | undefined; readonly file: string | null }
export type UploadAnswer = { readonly status: number; readonly json: unknown } | 'drop'
export const uploadIdentity = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/

/** The text fields and the file name of a multipart upload, read from the wire. */
export function uploadForm(request: Request) {
  const boundary = /boundary=(.+)$/.exec(request.headers()['content-type'] ?? '')?.[1]
  expect(boundary).toBeDefined()
  const fields = new Map<string, string>()
  let file: string | null = null
  for (const part of (request.postDataBuffer() ?? Buffer.alloc(0)).toString('latin1').split(`--${boundary}`)) {
    const head = /^\r\nContent-Disposition: form-data; name="([^"]+)"(?:; filename="([^"]*)")?\r\n(?:Content-Type: [^\r\n]+\r\n)?\r\n/.exec(part)
    if (head?.[1] === undefined) continue
    if (head[2] === undefined) fields.set(head[1], part.slice(head[0].length, -2))
    else file = head[2]
  }
  return { fields, file }
}

/** Answers each chat upload with `answer` (`'drop'` loses the response) and returns the attempts in request order. */
export async function routeUploads(page: Page, answer: (attempt: UploadAttempt, call: number) => UploadAnswer | Promise<UploadAnswer>) {
  const attempts: UploadAttempt[] = []
  await page.route('**/api/chat/upload', async (route) => {
    const form = uploadForm(route.request())
    const attempt = { id: form.fields.get('upload_id'), agent: form.fields.get('agent_id'), file: form.file }
    attempts.push(attempt)
    const answered = await answer(attempt, attempts.length)
    if (answered === 'drop') return route.abort('connectionreset')
    return route.fulfill(answered)
  })
  return attempts
}

/** An engine that keeps what each upload identity saved: a repeat gets the first answer, a new identity a suffixed copy. */
export function idempotentEngine() {
  const saved = new Map<string, { readonly filename: string; readonly extracted_text: string; readonly workspace_path: string }>()
  return (attempt: UploadAttempt, call: number): UploadAnswer => {
    const key = attempt.id ?? `unkeyed-${call}`
    const name = saved.size === 0 ? 'accepted.txt' : `accepted-${saved.size}.txt`
    const found = saved.get(key) ?? { filename: name, extracted_text: 'Accepted upload', workspace_path: `uploads/${name}` }
    saved.set(key, found)
    return { status: 200, json: found }
  }
}

/** The toasts with this text still on screen: one that was dismissed is already marked removed while it animates out. */
export const liveToasts = (page: Page, text: string) => page.locator('[data-sonner-toast][data-removed="false"]').filter({ hasText: text })