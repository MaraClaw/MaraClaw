import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement, type ComponentType } from 'react'
import { prerender } from 'react-dom/static'
import { ChunkLoadError, isSpeculativeImportFailure, retryingImport, retryingLazy } from '../src/lib/retrying-import.ts'

const failure = new TypeError('Failed to fetch dynamically imported module')
const drain = () => new Promise<void>((resolve) => { setImmediate(resolve) })

async function render(Route: ComponentType): Promise<string> {
  const { prelude } = await prerender(createElement(Route), { onError: () => undefined })
  return new Response(prelude).text()
}

test('Given a failed import, retryingImport forgets it so the next call imports again, then shares the loaded module', async () => {
  let imports = 0
  const load = retryingImport(async () => {
    imports++
    if (imports === 1) throw failure
    return { page: 'loaded' }
  })
  const first = load()
  assert.equal(load(), first)
  await assert.rejects(first, (error) => error === failure)
  const second = load()
  assert.notEqual(second, first)
  assert.deepEqual(await second, { page: 'loaded' })
  assert.equal(load(), second)
  assert.equal(imports, 2)
})

test('Given a route chunk that fails to download, retryingLazy replays the failure until retry swaps in a fresh import', async () => {
  let imports = 0
  const Page = () => createElement('p', null, 'Activity page')
  const Route = retryingLazy(async () => {
    imports++
    if (imports === 1) throw failure
    return Page
  })
  let caught: unknown
  await assert.rejects(render(Route), (error) => {
    caught = error
    return error instanceof ChunkLoadError && error.cause === failure
  })
  // React.lazy keeps the rejected import: another render throws the same error without downloading again.
  await assert.rejects(render(Route), (error) => error === caught)
  assert.equal(imports, 1)

  assert.ok(caught instanceof ChunkLoadError)
  caught.retry()
  assert.match(await render(Route), /Activity page/)
  assert.equal(imports, 2)

  // A retry left over from the earlier failure never discards the route that has since loaded.
  caught.retry()
  assert.match(await render(Route), /Activity page/)
  assert.equal(imports, 2)
})

test('Given a route preload, rendering the route reuses its pending import instead of downloading again', async () => {
  // Given
  let imports = 0
  const download = Promise.withResolvers<ComponentType>()
  const Route = retryingLazy(() => {
    imports++
    return download.promise
  })
  Route.preload()
  // When
  const rendered = render(Route)
  download.resolve(() => createElement('p', null, 'Chat page'))
  // Then
  assert.match(await rendered, /Chat page/)
  Route.preload()
  assert.equal(imports, 1)
})

test('Given a speculative preload that fails, it is swallowed as speculative and the route still downloads afresh through the ChunkLoadError path', async () => {
  // Given a chunk whose first two downloads fail
  const failures = [new TypeError('Failed to fetch dynamically imported module'), new TypeError('Failed to fetch dynamically imported module')]
  let imports = 0
  const Route = retryingLazy(async () => {
    const failed = failures[imports++]
    if (failed) throw failed
    return () => createElement('p', null, 'Chat page')
  })
  // When a preload fails before anything renders the route
  Route.preload()
  await drain()
  // Then nothing rejects unhandled, and main.tsx would not reload for it
  assert.equal(isSpeculativeImportFailure(failures[0]), true)
  // When the route renders, it downloads again, and that failure is the route's own
  let caught: unknown
  await assert.rejects(render(Route), (error) => {
    caught = error
    return error instanceof ChunkLoadError && error.cause === failures[1]
  })
  assert.equal(isSpeculativeImportFailure(failures[1]), false)
  assert.equal(imports, 2)
  // Then its retry downloads once more and renders
  assert.ok(caught instanceof ChunkLoadError)
  caught.retry()
  assert.match(await render(Route), /Chat page/)
  assert.equal(imports, 3)
})

test('Given a preload that joins a download the route is already waiting for, its failure is not speculative', async () => {
  // Given a route that has started its own download
  const requested = Promise.withResolvers<void>()
  const download = Promise.withResolvers<ComponentType>()
  const Route = retryingLazy(() => {
    requested.resolve()
    return download.promise
  })
  const rendered = render(Route)
  await requested.promise
  // When a preload joins it and the download fails
  Route.preload()
  download.reject(failure)
  // Then the route fails through ChunkLoadError, and main.tsx still treats the failure as a stale deploy
  await assert.rejects(rendered, (error) => error instanceof ChunkLoadError && error.cause === failure)
  assert.equal(isSpeculativeImportFailure(failure), false)
})
