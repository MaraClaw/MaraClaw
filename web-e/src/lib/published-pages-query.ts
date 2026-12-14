import { infiniteQueryOptions, type InfiniteData, type QueryFunctionContext } from '@tanstack/react-query'

import type { SessionQueryScope } from '../hooks/session-query-scope.ts'
import type { PublishedPageCursorPage, PublishedPageResponse } from './engine-contracts.generated.ts'
import { listPublishedPagesPage } from './pages-api.ts'

/** The Pages chooser opens the workspace folder under the slash-free path the Files tab lists it with. */
export const PAGES_CHOOSER_START_FOLDER = 'workspace'

/** Under `['pages', agentId]`, so a publish or unpublish invalidation refetches every loaded page from the first. */
export function publishedPagesQuery(scope: SessionQueryScope, agentId: string) {
  const queryFn = ({ pageParam, signal }: QueryFunctionContext<readonly string[], string | null>) =>
    scope.run(() => listPublishedPagesPage(agentId, { cursor: pageParam, signal, owner: scope.owner }))
  const options = infiniteQueryOptions<
    PublishedPageCursorPage, Error, InfiniteData<PublishedPageCursorPage, string | null>, readonly string[], string | null
  >({
    queryKey: ['pages', agentId, 'page'],
    initialPageParam: null,
    queryFn,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    retry: false,
    gcTime: 0,
  })
  return { ...options, queryFn }
}

export function loadedPublishedPages(pages: readonly { readonly items: readonly PublishedPageResponse[] }[] | undefined) {
  return (pages ?? []).flatMap((page) => page.items)
}
