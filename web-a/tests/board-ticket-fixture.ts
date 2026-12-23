import type { TestContext } from 'node:test'
import type { QueryClient } from '@tanstack/react-query'

import type { ColumnPages } from '../src/lib/board-ordering.ts'
import type { BoardTicketCardOut, BoardTicketOut } from '../src/lib/board-tickets-api.ts'

export const tenant = '7c1d0a52-5b6e-4a43-8c20-9d1f3b5a7e11'
export const boardId = 'b0a7c4e2-55d1-4a43-9a3b-0c1f2d3e4f50'
export const otherBoard = 'c1b8d5f3-66e2-4b54-8b4c-1d2f3e4f5a61'
export const guid = (n: number) => `${n.toString(16).padStart(8, '0')}-0000-4000-8000-000000000000`
export const todo = guid(0x100)
export const doing = guid(0x101)
export const done = guid(0x102)
export const ticketId = (n: number) => guid(0x1000 + n)
export const userId = '8d6f2a14-0c3b-4b9e-9f27-5e1a7c3d9b62'

const stamp = '2030-01-01T00:00:00Z'

export function card(n: number, columnId: string, version = 1, title = `Ticket ${n}`): BoardTicketCardOut {
  return { id: ticketId(n), column_id: columnId, number: n, type: 'task', priority: 'medium', title, assignee: null, author_name: 'Ada', version, created_at: stamp, updated_at: stamp }
}

export function fullTicket(n: number, columnId: string, version = 1, title = `Ticket ${n}`): BoardTicketOut {
  return { ...card(n, columnId, version, title), board_id: boardId, author_id: userId, description: '', mentions: [] }
}

/** A column's loaded pages: one page per list of ticket numbers. */
export function column(columnId: string, ...pageNumbers: readonly (readonly number[])[]): ColumnPages {
  return {
    pages: pageNumbers.map((numbers, index) => ({
      items: numbers.map((n) => card(n, columnId)), next_cursor: index === pageNumbers.length - 1 ? null : `cursor-${index}`, board_version: 5,
    })),
    pageParams: pageNumbers.map((_, index) => (index === 0 ? null : `cursor-${index - 1}`)),
  }
}

export const idsOf = (data: ColumnPages | undefined) => (data?.pages ?? []).flatMap((page) => page.items.map((item) => item.id))

export type Seen = { readonly method: string; readonly url: URL; readonly body: unknown }

export function serve(t: TestContext, answer: (seen: Seen) => Response | Promise<Response>): Seen[] {
  const seen: Seen[] = []
  t.mock.method(globalThis, 'fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const request: Seen = {
      method: init?.method ?? 'GET', url: new URL(String(input), 'http://fixture.test'),
      body: init?.body === undefined ? undefined : JSON.parse(String(init.body)),
    }
    seen.push(request)
    return answer(request)
  })
  return seen
}

export function deferred<Value>() {
  let resolve: (value: Value) => void = () => undefined
  const promise = new Promise<Value>((settle) => { resolve = settle })
  return { promise, resolve }
}
/** Resolves once `ready` holds, checking after every cache event; fails after two seconds so a missing event cannot hang the run. */
export async function until(client: QueryClient, ready: () => boolean): Promise<void> {
  if (ready()) return
  await new Promise<void>((resolve, reject) => {
    const stop = client.getQueryCache().subscribe(() => {
      if (!ready()) return
      stop()
      clearTimeout(timer)
      resolve()
    })
    const timer = setTimeout(() => { stop(); reject(new Error('the cache never reached the expected state')) }, 2000)
  })
}
