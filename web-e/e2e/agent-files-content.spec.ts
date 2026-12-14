import { expect, test, type Page, type Request } from '@playwright/test'
import { z } from 'zod'

import type { PublishedPageResponse } from '../src/lib/engine-contracts.generated'
import type { FileInfo } from '../src/lib/workspace-api'
import { originalAgent, originalToken, prepareWorkspace } from './session-fencing-fixture'

const base = `/api/agents/${originalAgent.id}`
const editorLimit = 1048576
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==', 'base64')
// Engine FileContent bodies: text decodes as UTF-8, anything else is marked binary and only described.
const reads = {
  'notes.txt': { path: 'notes.txt', content: 'Quarterly notes', version_token: 'notes-v1', size: 15, binary: false },
  'archive.zip': { path: 'archive.zip', content: '[Binary file: archive.zip, 5000 bytes]', version_token: 'zip-v1', size: 5000, binary: true },
  'photo.png': { path: 'photo.png', content: `[Binary file: photo.png, ${png.length} bytes]`, version_token: 'png-v1', size: png.length, binary: true },
} as const
const tooLarge = 'huge.log'
const listing: FileInfo[] = [...Object.keys(reads), tooLarge].map((path) => ({ name: path, path, is_dir: false, size: 1 }))

const textNotice = 'This file (5,000 bytes) is not text, so it cannot be edited here. Download it to view or change it.'
const imageNotice = `This file (${png.length} bytes) is not text, so it cannot be edited here. Download it to view or change it.`
const tooLargeNotice = 'This file is larger than the 1 MiB editor limit. Download it to view or change it.'

async function prepareFiles(page: Page) {
  await prepareWorkspace(page)
  const tickets: { readonly path: string; readonly inline: boolean }[] = []
  const contentReads: string[] = []
  await page.route('**/api/agents/**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (!url.pathname.startsWith(base)) return route.fallback()
    if (url.pathname === `${base}/files/download`) {
      // Ticket redemption is a native navigation or image load: the ticket, not a bearer header, authorizes it.
      expect(request.method()).toBe('GET')
      expect(request.headers().authorization).toBeUndefined()
      expect(url.searchParams.get('ticket')).toMatch(/^ticket-\d+$/)
      const path = url.searchParams.get('path') ?? ''
      return url.searchParams.get('inline') === 'true'
        ? route.fulfill({ body: png, contentType: 'image/png' })
        : route.fulfill({ body: 'zip-bytes', contentType: 'application/zip', headers: { 'content-disposition': `attachment; filename="${path}"` } })
    }
    expect(request.headers().authorization).toBe(`Bearer ${originalToken}`)
    switch (url.pathname) {
      case base: return route.fulfill({ json: originalAgent })
      case `${base}/metrics`: return route.fulfill({ json: { status: originalAgent.status, tasks: { total: 0, done: 0, pending: 0 } } })
      case `${base}/files/page`:
        expect(request.method()).toBe('GET')
        expect(url.searchParams.get('path')).toBe('')
        return route.fulfill({ json: { items: listing, next_cursor: null } })
      case `${base}/files/content`: {
        expect(request.method()).toBe('GET')
        const path = url.searchParams.get('path') ?? ''
        contentReads.push(path)
        if (path === tooLarge) {
          return route.fulfill({ status: 413, json: { detail: { code: 'file_too_large', message: 'Too large', max_bytes: editorLimit } } })
        }
        const read = Object.entries(reads).find(([name]) => name === path)?.[1]
        expect(read, `Unexpected file read: ${path}`).toBeDefined()
        return route.fulfill({ json: read })
      }
      case `${base}/files/revisions`:
        expect(request.method()).toBe('GET')
        return route.fulfill({ json: [] })
      case `${base}/files/download-ticket`: {
        expect(request.method()).toBe('POST')
        tickets.push(z.object({ path: z.string(), inline: z.boolean() }).strict().parse(request.postDataJSON()))
        return route.fulfill({ json: { ticket: `ticket-${tickets.length}` } })
      }
      default: return route.fallback()
    }
  })
  return { tickets, contentReads }
}

test('a binary file shows a non-editable notice with Download, and switching files keeps the editor state consistent', async ({ page }, testInfo) => {
  // Given
  const fixture = await prepareFiles(page)
  await page.goto(`/app/agents/${originalAgent.id}/files`)
  const save = page.getByRole('button', { name: 'Save', exact: true })
  const editor = (path: string) => page.getByRole('textbox', { name: `Contents of ${path}`, exact: true })
  const notice = page.getByRole('status').filter({ hasText: 'Download it to view or change it.' })
  const noticeDownload = page.getByRole('button', { name: 'Download', exact: true }).nth(1)
  await page.getByRole('button', { name: 'notes.txt', exact: true }).click()
  await expect(editor('notes.txt')).toHaveValue('Quarterly notes')
  await expect(save).toBeEnabled()
  await expect(notice).toHaveCount(0)

  // When a file that is not UTF-8 text opens
  await page.getByRole('button', { name: 'archive.zip', exact: true }).click()

  // Then there is nothing to edit or save, and the notice offers the download
  await expect(notice).toHaveText(textNotice)
  await expect(page.getByRole('textbox')).toHaveCount(0)
  await expect(save).toBeDisabled()
  await expect(noticeDownload).toBeVisible()
  await expect(page.getByText('[Binary file:', { exact: false })).toHaveCount(0)
  await page.screenshot({ path: testInfo.outputPath('binary-file-notice.png'), fullPage: true })
  const download = page.waitForEvent('download')
  await noticeDownload.click()
  expect((await download).suggestedFilename()).toBe('archive.zip')
  expect(fixture.tickets).toEqual([{ path: 'archive.zip', inline: false }])

  // When switching to an over-limit file, back to text, and to a binary image
  await page.getByRole('button', { name: tooLarge, exact: true }).click()
  await expect(notice).toHaveText(tooLargeNotice)
  await expect(page.getByRole('textbox')).toHaveCount(0)
  await expect(save).toBeDisabled()
  await page.getByRole('button', { name: 'notes.txt', exact: true }).click()
  await expect(editor('notes.txt')).toHaveValue('Quarterly notes')
  await expect(save).toBeEnabled()
  await expect(notice).toHaveCount(0)
  await page.getByRole('button', { name: 'photo.png', exact: true }).click()

  // Then the image preview still renders above the binary notice
  await expect(page.getByRole('img', { name: 'photo.png', exact: true })).toBeVisible()
  await expect(notice).toHaveText(imageNotice)
  await expect(page.getByRole('textbox')).toHaveCount(0)
  await expect(save).toBeDisabled()
  await page.screenshot({ path: testInfo.outputPath('binary-image-notice.png'), fullPage: true })
  expect(fixture.tickets).toEqual([{ path: 'archive.zip', inline: false }, { path: 'photo.png', inline: true }])
  expect(fixture.contentReads).toEqual(['notes.txt', 'archive.zip', tooLarge, 'notes.txt', 'photo.png'])
})

// Pages tab: the chooser reuses the Files cursor listing and the published shelf pages through the keyset route.
const pagesTab = `/app/agents/${originalAgent.id}/pages`
const shelfCursorPrefix = 'shelf/+?=&'
const chooserCursor = 'files/+?=&2'
const entry = (path: string, is_dir = false): FileInfo => ({ name: path.split('/').at(-1) ?? path, path, is_dir, size: 1 })
const folders: Record<string, (cursor: string | null) => { items: FileInfo[]; next_cursor: string | null }> = {
  '': () => ({ items: [entry('workspace', true), entry('soul.md')], next_cursor: null }),
  workspace: (cursor) => cursor === chooserCursor
    ? { items: [entry('workspace/z.html')], next_cursor: null }
    : { items: [entry('workspace/site', true), entry('workspace/a.html'), entry('workspace/notes.txt')], next_cursor: chooserCursor },
  'workspace/site': () => ({ items: [entry('workspace/site/index.html')], next_cursor: null }),
}

/** Five pages share each timestamp, one microsecond apart, as a burst of publications does. */
function shelfRow(index: number, title = `Page ${index}`): PublishedPageResponse {
  return {
    id: `00000000-0000-4000-8000-${String(index).padStart(12, '0')}`, short_id: `s${index}`, source_path: `workspace/p${index}.html`,
    title, view_count: 0, created_at: `2026-12-14T09:30:00.${String(123456 + Math.floor(index / 5)).padStart(6, '0')}Z`, url: `/p/s${index}`,
  }
}
const newestFirst = (left: PublishedPageResponse, right: PublishedPageResponse) =>
  (right.created_at ?? '').localeCompare(left.created_at ?? '') || right.id.localeCompare(left.id)

async function preparePages(page: Page, access: 'manage' | 'use' = 'manage') {
  await prepareWorkspace(page)
  const shelf = Array.from({ length: 45 }, (_, index) => shelfRow(index))
  const shelfCursors: (string | null)[] = []
  const listings: { readonly path: string; readonly cursor: string | null }[] = []
  const writes: string[] = []
  const hold = { active: false, requested: Promise.withResolvers<void>(), release: Promise.withResolvers<void>() }
  await page.route('**/api/agents/**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    expect(request.headers().authorization).toBe(`Bearer ${originalToken}`)
    switch (url.pathname) {
      case base: return route.fulfill({ json: { ...originalAgent, access_level: access } })
      case `${base}/metrics`: return route.fulfill({ json: { status: originalAgent.status, tasks: { total: 0, done: 0, pending: 0 } } })
      case `${base}/files/page`: {
        expect(request.method()).toBe('GET')
        expect(url.searchParams.get('limit')).toBe('100')
        const path = url.searchParams.get('path') ?? ''
        const cursor = url.searchParams.get('cursor')
        listings.push({ path, cursor })
        const folder = folders[path]
        expect(folder, `Unexpected folder listing: ${path}`).toBeDefined()
        if (hold.active && cursor !== null) {
          hold.requested.resolve()
          await hold.release.promise
        }
        return route.fulfill({ json: folder?.(cursor) })
      }
      default: return route.fallback()
    }
  })
  await page.route('**/api/pages/**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    expect(request.headers().authorization).toBe(`Bearer ${originalToken}`)
    if (url.pathname === '/api/pages/page') {
      expect(request.method()).toBe('GET')
      expect(url.searchParams.get('agent_id')).toBe(originalAgent.id)
      expect(url.searchParams.get('limit')).toBe('20')
      const cursor = url.searchParams.get('cursor')
      shelfCursors.push(cursor)
      const anchor = cursor === null ? null : z.object({ created_at: z.string(), id: z.string() }).parse(JSON.parse(atob(cursor.slice(shelfCursorPrefix.length))))
      const eligible = [...shelf].sort(newestFirst).filter((row) => anchor === null || newestFirst(row, { ...row, ...anchor }) > 0)
      const items = eligible.slice(0, 20)
      const last = items.at(-1)
      const next = eligible.length > 20 && last ? shelfCursorPrefix + btoa(JSON.stringify({ created_at: last.created_at, id: last.id })) : null
      return route.fulfill({ json: { items, next_cursor: next } })
    }
    if (url.pathname === '/api/pages/' && request.method() === 'POST') {
      const body = z.object({ agent_id: z.literal(originalAgent.id), path: z.string() }).strict().parse(request.postDataJSON())
      writes.push(`publish ${body.path}`)
      const row = { ...shelfRow(100 + writes.length, `Published ${body.path}`), source_path: body.path, created_at: '2026-12-14T10:00:00.000000Z' }
      shelf.push(row)
      return route.fulfill({ json: row })
    }
    if (url.pathname.startsWith('/api/pages/') && request.method() === 'DELETE') {
      const id = url.pathname.slice('/api/pages/'.length)
      writes.push(`unpublish ${id}`)
      shelf.splice(shelf.findIndex((row) => row.id === id), 1)
      return route.fulfill({ json: { deleted: true } })
    }
    expect(`${request.method()} ${url.pathname}`, 'The Pages tab must not read the unbounded list').toBe('a bounded pages route')
  })
  return { shelf, shelfCursors, listings, writes, hold, order: () => [...shelf].sort(newestFirst).map((row) => row.title) }
}

function pagesTabParts(page: Page) {
  return {
    shelf: page.getByRole('list', { name: 'Published pages', exact: true }).getByRole('listitem'),
    chooser: page.getByRole('list', { name: 'HTML files in the workspace', exact: true }),
    moreShelf: page.getByRole('button', { name: 'Load more published pages', exact: true }),
    moreFiles: page.getByRole('button', { name: 'Load more files', exact: true }),
    titles: async () => page.getByRole('list', { name: 'Published pages', exact: true }).getByRole('listitem').locator('xpath=./p[1]').allInnerTexts(),
  }
}

test('the Pages tab opens one bounded page of each list, and each Load more returns every item exactly once', async ({ page }, testInfo) => {
  // Given 45 published pages in tied timestamp groups and a workspace folder with a second listing page
  const fixture = await preparePages(page)
  const tab = pagesTabParts(page)

  // When the Pages tab opens
  await page.goto(pagesTab)

  // Then each list shows one bounded page with its own continuation control
  await expect(tab.shelf).toHaveCount(20)
  await expect(tab.chooser.getByRole('button', { name: 'a.html', exact: true })).toBeVisible()
  await expect(tab.chooser.getByRole('button', { name: 'z.html', exact: true })).toHaveCount(0)
  await expect(tab.moreShelf).toBeVisible()
  await expect(tab.moreFiles).toBeVisible()
  expect(fixture.shelfCursors).toEqual([null])
  expect(fixture.listings).toEqual([{ path: 'workspace', cursor: null }])
  await page.screenshot({ path: testInfo.outputPath('pages-tab-first-visit.png'), fullPage: true })

  // When each list loads more until it ends
  await tab.moreShelf.click()
  await expect(tab.shelf).toHaveCount(40)
  await tab.moreShelf.click()
  await expect(tab.shelf).toHaveCount(45)
  await expect(tab.moreShelf).toHaveCount(0)
  await tab.moreFiles.click()
  await expect(tab.chooser.getByRole('button', { name: 'z.html', exact: true })).toBeVisible()
  await expect(tab.moreFiles).toHaveCount(0)

  // Then every published page appears once, newest first, and each list followed only its own cursors
  expect(await tab.titles()).toEqual(fixture.order())
  expect(fixture.shelfCursors).toHaveLength(3)
  expect(fixture.shelfCursors.slice(1).every((cursor) => cursor?.startsWith(shelfCursorPrefix))).toBe(true)
  expect(fixture.listings).toEqual([{ path: 'workspace', cursor: null }, { path: 'workspace', cursor: chooserCursor }])
  expect(fixture.writes).toEqual([])
})

test('changing folders while a chooser page is in flight never shows the old folder, and Root lists the agent root', async ({ page }) => {
  // Given the chooser's next page held in flight
  const fixture = await preparePages(page)
  const tab = pagesTabParts(page)
  await page.goto(pagesTab)
  await expect(tab.chooser.getByRole('button', { name: 'a.html', exact: true })).toBeVisible()
  fixture.hold.active = true
  await tab.moreFiles.click()
  await fixture.hold.requested.promise

  // When a subfolder opens and only then the old folder's page is answered (or was already abandoned)
  const held = (request: Request) => request.url().includes('cursor=')
  const failed = page.waitForEvent('requestfailed', held)
  const finished = page.waitForEvent('requestfinished', held)
  failed.catch(() => {})
  finished.catch(() => {})
  await tab.chooser.getByRole('button', { name: 'site/', exact: true }).click()
  await expect(tab.chooser.getByRole('button', { name: 'index.html', exact: true })).toBeVisible()
  fixture.hold.release.resolve()
  await Promise.race([failed, finished])
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))))

  // Then only the subfolder is listed
  await expect(tab.chooser.getByRole('button')).toHaveText(['index.html'])

  // When Root opens
  await page.getByRole('button', { name: 'Root', exact: true }).click()

  // Then the agent root is listed and the folders were read in order
  await expect(tab.chooser.getByRole('button')).toHaveText(['workspace/', 'soul.md'])
  expect(fixture.listings).toEqual([
    { path: 'workspace', cursor: null }, { path: 'workspace', cursor: chooserCursor }, { path: 'workspace/site', cursor: null }, { path: '', cursor: null },
  ])
})

test('publishing and unpublishing after later shelf pages keeps every published page exactly once', async ({ page }, testInfo) => {
  // Given two loaded shelf pages
  const fixture = await preparePages(page)
  const tab = pagesTabParts(page)
  await page.goto(pagesTab)
  await tab.moreShelf.click()
  await expect(tab.shelf).toHaveCount(40)

  // When a workspace page is published from the chooser
  await tab.chooser.getByRole('button', { name: 'a.html', exact: true }).click()

  // Then the loaded pages are read again from the top with fresh cursors, the new page leading
  await expect(tab.shelf.first()).toContainText('Published workspace/a.html')
  await expect(tab.shelf).toHaveCount(40)
  expect(fixture.shelfCursors.slice(2)).toHaveLength(2)
  expect(fixture.shelfCursors[2]).toBeNull()

  // When a page already seen is unpublished
  const unpublished = tab.shelf.filter({ has: page.getByText('Page 30', { exact: true }) })
  await unpublished.getByRole('button', { name: 'Unpublish', exact: true }).click()
  await expect(unpublished).toHaveCount(0)

  // Then loading the rest shows every remaining page exactly once
  await tab.moreShelf.click()
  await expect(tab.moreShelf).toHaveCount(0)
  const titles = await tab.titles()
  expect(titles).toEqual(fixture.order())
  expect(new Set(titles).size).toBe(45)
  expect(titles).toContain('Published workspace/a.html')
  expect(titles).not.toContain('Page 30')
  expect(fixture.writes).toEqual(['publish workspace/a.html', `unpublish ${shelfRow(30).id}`])
  await page.screenshot({ path: testInfo.outputPath('pages-tab-after-writes.png'), fullPage: true })
})

test('a member with use access gets both bounded lists but no publishing controls', async ({ page }) => {
  // Given use access
  const fixture = await preparePages(page, 'use')
  const tab = pagesTabParts(page)

  // When the Pages tab opens and an HTML file is chosen
  await page.goto(pagesTab)
  await expect(tab.shelf).toHaveCount(20)
  await tab.chooser.getByRole('button', { name: 'a.html', exact: true }).click()

  // Then nothing is published and no write control is offered
  await expect(page.getByText('You can view published links. Publishing needs manage access.', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Unpublish', exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Publish path', exact: true })).toHaveCount(0)
  await expect(tab.moreShelf).toBeVisible()
  expect(fixture.writes).toEqual([])
})
