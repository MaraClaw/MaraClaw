import { infiniteQueryOptions, useInfiniteQuery, type QueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { z } from 'zod'

import { listUsersPage } from '../lib/users-api.ts'

export type UsersPaginationScope = {
  readonly tenantId: string | null
  readonly search: string
  readonly generation: number
}

export function usersPaginationOptions(scope: UsersPaginationScope, revision = 0) {
  return infiniteQueryOptions({
    queryKey: ['admin-users', scope.tenantId, 'page', scope.search, scope.generation, revision],
    initialPageParam: null,
    queryFn: ({ pageParam, signal }: { readonly pageParam: string | null; readonly signal: AbortSignal }) => {
      if (scope.tenantId === null) throw new Error('Select a company before loading users')
      return listUsersPage({ tenantId: scope.tenantId, search: scope.search, cursor: pageParam }, signal)
    },
    getNextPageParam: (page) => page.next_cursor,
    enabled: scope.tenantId !== null,
    gcTime: 0,
    retry: false,
  })
}

export function useUsersPagination(scope: UsersPaginationScope) {
  const identity = JSON.stringify([scope.tenantId, scope.search, scope.generation])
  const [visit, setVisit] = useState({ identity, revision: 0 })
  if (visit.identity !== identity) setVisit({ identity, revision: visit.revision + 1 })
  return useInfiniteQuery(usersPaginationOptions(scope, visit.revision))
}

export function resetUsersPagination(client: QueryClient, tenantId: string) {
  return client.resetQueries({ queryKey: ['admin-users', tenantId, 'page'] })
}

export const usersAnchorKey = 'web-a:users-anchor'

const usersAnchorSchema = z.object({
  tenantId: z.string().nullable(),
  search: z.string(),
  visit: z.string(),
  userId: z.string(),
  offset: z.number(),
  pages: z.int().positive(),
}).readonly()

/** The row a visit left from: its offset from the scroller top and how many roster pages were loaded. */
export type UsersAnchor = z.infer<typeof usersAnchorSchema>

export function readUsersAnchor(stored: string | null, visit: string): UsersAnchor | null {
  if (!stored) return null
  try {
    const anchor = usersAnchorSchema.safeParse(JSON.parse(stored))
    return anchor.success && anchor.data.visit === visit ? anchor.data : null
  } catch {
    return null
  }
}

type RosterProgress = {
  /** The current history entry; another one (a company or search picked meanwhile) retires the restore. */
  readonly visit: string
  readonly tenantId: string | null
  readonly search: string
  readonly pages: readonly { readonly items: readonly { readonly id: string }[] }[] | undefined
  readonly hasNextPage: boolean
  readonly isFetching: boolean
  readonly isFetchNextPageError: boolean
}

/**
 * Next restore step: `retire` once the page is on another history entry, `place` once the anchor row is loaded
 * (company roster or platform admins), `next` while fewer pages than recorded are loaded, `top` when the row is gone
 * or belongs to another tenant/search, else `wait` (also after a failed page, until the operator's retry loads it).
 * `platformIds` is null while the platform admin list is loading.
 */
export function usersAnchorStep(anchor: UsersAnchor, roster: RosterProgress, platformIds: readonly string[] | null) {
  if (roster.visit !== anchor.visit) return 'retire'
  if (platformIds?.includes(anchor.userId)) return 'place'
  if (roster.tenantId === null) return 'wait'
  if (roster.tenantId !== anchor.tenantId || roster.search !== anchor.search) return 'top'
  const pages = roster.pages ?? []
  if (pages.some((page) => page.items.some((row) => row.id === anchor.userId))) return 'place'
  if (roster.isFetching || roster.isFetchNextPageError) return 'wait'
  if (roster.hasNextPage && pages.length < anchor.pages) return 'next'
  return platformIds === null ? 'wait' : 'top'
}
