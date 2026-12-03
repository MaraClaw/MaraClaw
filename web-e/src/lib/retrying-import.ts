import { createElement, lazy, type ComponentType, type LazyExoticComponent } from 'react'

/** Shares one import while it is pending or loaded; a rejection is forgotten, so the next call issues a fresh `import()`. */
export function retryingImport<T>(load: () => Promise<T>): () => Promise<T> {
  let loading: Promise<T> | null = null
  return () => loading ??= load().catch((error: unknown) => {
    loading = null
    throw error
  })
}

/** A route's code failed to download. `retry` makes the next render of that route issue a fresh `import()`. */
export class ChunkLoadError extends Error {
  readonly retry: () => void

  constructor(retry: () => void, cause: unknown) {
    super(cause instanceof Error ? cause.message : String(cause), { cause })
    this.name = 'ChunkLoadError'
    this.retry = retry
  }
}

const speculativeFailures = new WeakSet<object>()

/** True when a failed import reached only a route preload, so `main.tsx` must not reload the page for it. */
export function isSpeculativeImportFailure(error: unknown): boolean {
  return typeof error === 'object' && error !== null && speculativeFailures.has(error)
}

/**
 * `React.lazy` replays a rejected import for the life of the page, so a failed load rejects with a ChunkLoadError
 * whose `retry` swaps in a new lazy component: the route then downloads again without a full reload.
 * `preload` starts the same shared import early. Its failure is swallowed and forgotten, so the route still imports
 * afresh when it renders, and a failure nothing rendered was waiting for is marked speculative.
 */
export function retryingLazy(load: () => Promise<ComponentType>): ComponentType & { readonly preload: () => void } {
  const shared = retryingImport(load)
  let rendered: Promise<ComponentType> | null = null
  const attempt = (): LazyExoticComponent<ComponentType> => {
    const current = lazy(() => (rendered = shared()).then(
      (component) => ({ default: component }),
      (error: unknown) => {
        throw new ChunkLoadError(() => { if (route === current) route = attempt() }, error)
      },
    ))
    return current
  }
  let route = attempt()
  function RetryingLazy() {
    return createElement(route)
  }
  return Object.assign(RetryingLazy, {
    preload() {
      const pending = shared()
      void pending.catch((error: unknown) => {
        if (pending !== rendered && typeof error === 'object' && error !== null) speculativeFailures.add(error)
      })
    },
  })
}
