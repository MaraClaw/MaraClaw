import assert from 'node:assert/strict'
import { test } from 'node:test'
import { InfiniteQueryObserver, QueryClient } from '@tanstack/react-query'
import { ZodError } from 'zod'

import { createSessionQueryScope } from '../src/hooks/session-query-scope.ts'
import { authSession } from '../src/lib/auth-session.ts'
import { agentFilesQuery, loadedFiles } from '../src/lib/agent-files-query.ts'
import { PAGES_CHOOSER_START_FOLDER } from '../src/lib/published-pages-query.ts'
import { StaleSessionError } from '../src/lib/http.ts'
import { listFiles, listFilesPage, readFileContent, type FileInfo } from '../src/lib/workspace-api.ts'

const file = (name: string, is_dir = false): FileInfo => ({ name, path: name, is_dir, size: 0 })
const cursor = 'opaque/+?=&position'
const firstPage = { items: [file('a.txt'), file('docs', true)], next_cursor: cursor }

test('file pages encode the directory and opaque cursor and parse the native response', async (t) => {
  t.mock.method(globalThis, 'fetch', async (input: string | URL | Request, init?: RequestInit) => {
    const url = new URL(String(input), 'https://fixture.test')
    assert.equal(url.pathname, '/api/agents/agent%2Fone/files/page')
    assert.equal(url.searchParams.get('path'), 'workspace/a & b')
    assert.equal(url.searchParams.get('cursor'), cursor)
    assert.equal(url.searchParams.get('limit'), '12')
    assert.equal(init?.method, 'GET')
    return Response.json(firstPage)
  })
  const page = await listFilesPage('agent/one', 'workspace/a & b', { cursor, limit: 12 })
  assert.equal(page.next_cursor, cursor)
  assert.deepEqual(page.items.map((entry) => entry.path), ['a.txt', 'docs'])
})

for (const body of [[], { items: [{ ...file('bad'), is_dir: 'false' }], next_cursor: null }, { items: [], next_cursor: 12 }]) {
  test(`file pages reject malformed native response ${JSON.stringify(body)}`, async (t) => {
    t.mock.method(globalThis, 'fetch', async () => Response.json(body))
    await assert.rejects(listFilesPage('agent'), ZodError)
  })
}

test('unpaged listings keep the complete files endpoint', async (t) => {
  t.mock.method(globalThis, 'fetch', async (input: string | URL | Request) => {
    const url = new URL(String(input), 'https://fixture.test')
    assert.equal(url.pathname, '/api/agents/agent/files/')
    assert.equal(url.searchParams.get('path'), 'skills')
    assert.equal(url.searchParams.has('limit'), false)
    return Response.json([file('one'), file('two')])
  })
  assert.deepEqual((await listFiles('agent', 'skills')).map((entry) => entry.name), ['one', 'two'])
})

test('loaded rows put folders first and retain file-folder collisions without mutating pages', () => {
  const original = file('same')
  const pages = [
    { items: [file('a.txt'), original, file('same', true)] },
    { items: [{ ...original, size: 99 }, file('z', true), file('z.txt')] },
  ]
  assert.deepEqual(loadedFiles(pages).map((entry) => [entry.path, entry.is_dir, entry.size]), [
    ['same', true, 0], ['z', true, 0], ['a.txt', false, 0], ['same', false, 0], ['z.txt', false, 0],
  ])
  assert.equal(pages[0]?.items[0]?.name, 'a.txt')
  assert.deepEqual(loadedFiles(undefined), [])
})

test('file traversal loads on demand, retains rows after a failure, retries the cursor, and isolates folders', async (t) => {
  const client = new QueryClient()
  const scope = createSessionQueryScope(authSession, authSession.capture(), client)
  const requests: { path: string; cursor: string | null }[] = []
  let failed = false
  t.mock.method(globalThis, 'fetch', async (input: string | URL | Request) => {
    const url = new URL(String(input), 'https://fixture.test')
    const path = url.searchParams.get('path') ?? ''
    const position = url.searchParams.get('cursor')
    requests.push({ path, cursor: position })
    if (position && !failed) { failed = true; return Response.json({ detail: 'Unavailable' }, { status: 503 }) }
    return Response.json(path ? { items: [file('inside')], next_cursor: null }
      : position ? { items: [file('z', true)], next_cursor: null } : firstPage)
  })
  const options = agentFilesQuery(scope, 'agent', '')
  const observer = new InfiniteQueryObserver(client, { ...options, staleTime: Infinity })
  const unsubscribe = observer.subscribe(() => {})
  t.after(() => { unsubscribe(); client.clear() })
  await observer.refetch()
  assert.deepEqual(requests, [{ path: '', cursor: null }])
  const failure = await observer.fetchNextPage()
  assert.equal(failure.isFetchNextPageError, true)
  assert.deepEqual(loadedFiles(failure.data?.pages).map((entry) => entry.name), ['docs', 'a.txt'])
  const retry = await observer.fetchNextPage()
  assert.equal(retry.hasNextPage, false)
  assert.deepEqual(retry.data?.pageParams, [null, cursor])
  observer.setOptions({ ...agentFilesQuery(scope, 'agent', 'docs'), staleTime: Infinity })
  const folder = await observer.refetch()
  assert.deepEqual(folder.data?.pageParams, [null])
  assert.deepEqual(loadedFiles(folder.data?.pages).map((entry) => entry.name), ['inside'])
  assert.deepEqual(requests, [{ path: '', cursor: null }, { path: '', cursor }, { path: '', cursor }, { path: 'docs', cursor: null }])
  assert.ok(client.getQueryCache().findAll({ queryKey: ['files', 'agent'] }).length > 0)
})

test('the Pages chooser shares the Files tab listing of a folder and never shows a late page of the folder it left', async (t) => {
  // Given the chooser's start folder loaded, with its next page held in flight
  const client = new QueryClient()
  const scope = createSessionQueryScope(authSession, authSession.capture(), client)
  const requests: { path: string; cursor: string | null }[] = []
  const held = Promise.withResolvers<Response>()
  const nextRequested = Promise.withResolvers<void>()
  t.mock.method(globalThis, 'fetch', async (input: string | URL | Request) => {
    const url = new URL(String(input), 'https://fixture.test')
    const path = url.searchParams.get('path') ?? ''
    const position = url.searchParams.get('cursor')
    requests.push({ path, cursor: position })
    if (path === 'workspace' && position) { nextRequested.resolve(); return held.promise }
    return Response.json(path === 'workspace'
      ? { items: [file('workspace/site', true), file('workspace/a.html')], next_cursor: cursor }
      : { items: [file('workspace/site/index.html')], next_cursor: null })
  })
  const chooser = new InfiniteQueryObserver(client, { ...agentFilesQuery(scope, 'agent', PAGES_CHOOSER_START_FOLDER), staleTime: Infinity })
  const shown: string[][] = []
  const unsubscribe = chooser.subscribe((result) => shown.push(loadedFiles(result.data?.pages).map((entry) => entry.path)))
  t.after(() => { unsubscribe(); client.clear() })
  await chooser.refetch()
  const filesTab = new InfiniteQueryObserver(client, { ...agentFilesQuery(scope, 'agent', 'workspace'), staleTime: Infinity })
  assert.equal(filesTab.getCurrentResult().data, chooser.getCurrentResult().data)
  const next = chooser.fetchNextPage()
  await nextRequested.promise

  // When the chooser opens a subfolder and only then the old folder's page arrives
  const switched = shown.length
  chooser.setOptions({ ...agentFilesQuery(scope, 'agent', 'workspace/site'), staleTime: Infinity })
  const site = await chooser.refetch()
  held.resolve(Response.json({ items: [file('workspace/z.html')], next_cursor: null }))
  await next

  // Then the subfolder is shown alone, before and after the late page, and nothing was read twice
  assert.deepEqual(loadedFiles(site.data?.pages).map((entry) => entry.path), ['workspace/site/index.html'])
  assert.deepEqual(loadedFiles(chooser.getCurrentResult().data?.pages).map((entry) => entry.path), ['workspace/site/index.html'])
  assert.ok(shown.slice(switched).every((paths) => paths.every((path) => path.startsWith('workspace/site/'))), JSON.stringify(shown))
  assert.deepEqual(requests, [{ path: 'workspace', cursor: null }, { path: 'workspace', cursor }, { path: 'workspace/site', cursor: null }])
})

for (const retire of ['owner', 'signal'] as const) {
  test(`file pages discard a late response after ${retire} retirement`, async (t) => {
    const pending = Promise.withResolvers<Response>()
    const controller = new AbortController()
    t.mock.method(globalThis, 'fetch', () => pending.promise)
    const request = listFilesPage('agent', '', { signal: controller.signal })
    if (retire === 'owner') authSession.adoptStoredSession(authSession.capture())
    else controller.abort()
    pending.resolve(Response.json(firstPage))
    await assert.rejects(request, (error: unknown) => retire === 'owner'
      ? error instanceof StaleSessionError : error instanceof DOMException && error.name === 'AbortError')
  })
}

test('file content reads return the full body or a typed too-large result, never a partial body', async (t) => {
  t.mock.method(globalThis, 'fetch', async (input: string | URL | Request) => {
    const url = new URL(String(input), 'https://fixture.test')
    assert.equal(url.pathname, '/api/agents/agent/files/content')
    return url.searchParams.get('path') === 'big.log'
      ? Response.json({ detail: { code: 'file_too_large', message: 'too big', max_bytes: 1048576 } }, { status: 413 })
      : Response.json({ path: 'a.txt', content: 'hello', version_token: 'v1', size: 5, binary: false })
  })
  assert.deepEqual(await readFileContent('agent', 'a.txt'), { kind: 'content', path: 'a.txt', content: 'hello', version_token: 'v1' })
  assert.deepEqual(await readFileContent('agent', 'big.log'), { kind: 'too-large', path: 'big.log', maxBytes: 1048576 })
})

test('a file the engine marks as binary reads as its byte count with no editable body', async (t) => {
  t.mock.method(globalThis, 'fetch', async (input: string | URL | Request) => {
    const url = new URL(String(input), 'https://fixture.test')
    assert.equal(url.pathname, '/api/agents/agent/files/content')
    assert.equal(url.searchParams.get('path'), 'images/logo & mark.png')
    return Response.json({ path: 'images/logo & mark.png', content: '[Binary file: logo & mark.png, 2048 bytes]', version_token: 'v2', size: 2048, binary: true })
  })
  assert.deepEqual(await readFileContent('agent', 'images/logo & mark.png'), { kind: 'binary', path: 'images/logo & mark.png', size: 2048 })
})

test('text without the binary marker or a version token still reads as editable content', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => Response.json({ path: 'a.txt', content: 'héllo', version_token: null, size: 6 }))
  assert.deepEqual(await readFileContent('agent', 'a.txt'), { kind: 'content', path: 'a.txt', content: 'héllo' })
})

for (const body of [{ path: 'a.bin', content: '[Binary file: a.bin, 1 bytes]', size: 1, binary: 'true' }, { path: 'a.txt', content: 'hello' }]) {
  test(`file content reads reject malformed native response ${JSON.stringify(body)}`, async (t) => {
    t.mock.method(globalThis, 'fetch', async () => Response.json(body))
    await assert.rejects(readFileContent('agent', 'a.txt'), ZodError)
  })
}

test('other read failures, including a 413 without the file limit code, still reject', async (t) => {
  let status = 413
  t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: status === 413 ? 'Request too large' : 'boom' }, { status }))
  await assert.rejects(readFileContent('agent', 'a.txt'), { status: 413 })
  status = 500
  await assert.rejects(readFileContent('agent', 'a.txt'), { status: 500 })
})
