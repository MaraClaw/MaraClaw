import type { InfiniteData, QueryClient } from '@tanstack/react-query'

import {
  archiveNotification, archiveSelectedNotifications, listNotifications, markAllNotificationsRead, markNotificationRead, markSelectedNotificationsRead, markSelectedNotificationsUnread, restoreNotification, restoreSelectedNotifications, unreadNotificationCounts,
  type NotificationCategory, type NotificationPage, type NotificationUnreadCounts, type NotificationView,
} from '../lib/notifications-api.ts'
import { queryPollInterval } from '../lib/poll-policy.ts'

export const notificationKeys = {
  all: ['notifications'] as const,
  lists: ['notifications', 'list'] as const,
  list: (category: NotificationCategory, view: NotificationView = 'active', unreadOnly = false) => ['notifications', 'list', category, view, unreadOnly] as const,
  unread: ['notifications', 'unread'] as const,
}

const pageSize = 50

export function notificationListOptions(category: NotificationCategory, view: NotificationView = 'active', unreadOnly = false) {
  return {
    queryKey: notificationKeys.list(category, view, unreadOnly),
    initialPageParam: null,
    queryFn: ({ pageParam, signal }: { pageParam: string | null; signal: AbortSignal }) => listNotifications({ category, view, limit: pageSize, cursor: pageParam, unreadOnly, signal }),
    getNextPageParam: (lastPage: NotificationPage) => lastPage.next_cursor ?? undefined,
  }
}

// A list whose first-page reload failed still holds its old pages, whose cursor a mutation may have made stale, so it
// continues only after a reload succeeds. A failed next page is not a refetch error and keeps its retry.
export function canLoadMoreNotifications(list: { readonly hasNextPage: boolean; readonly isRefetchError: boolean }) {
  return list.hasNextPage && !list.isRefetchError
}

// The bell and the Inbox select their category from one shared snapshot query. Every update of a query restarts the
// interval of each of its observers, so a tab polls once per period however many counts are on screen.
export function notificationUnreadOptions(category: NotificationCategory) {
  return {
    queryKey: notificationKeys.unread,
    queryFn: ({ signal }: { signal: AbortSignal }) => unreadNotificationCounts(signal),
    select: (counts: NotificationUnreadCounts) => counts[category],
    refetchInterval: queryPollInterval(() => 30_000),
    // The workspace stale time keeps a polled count fresh, so returning to the page must refetch to restart the poll.
    refetchOnWindowFocus: 'always' as const,
  }
}

function refreshNotifications(client: QueryClient) {
  // Cancellation happens synchronously before invalidation starts authoritative reads.
  // Every cached traversal restarts at its first page before the whole family is invalidated (setQueryData clears the
  // invalidated flag). Only the snapshot and the list on screen are observed, so only they reread now; a view the user
  // left stays stale and reloads its first page when shown again.
  void client.cancelQueries({ queryKey: notificationKeys.all })
  client.setQueriesData<InfiniteData<NotificationPage, string | null>>({ queryKey: notificationKeys.lists }, (data) =>
    data && { pages: data.pages.slice(0, 1), pageParams: data.pageParams.slice(0, 1) })
  return client.invalidateQueries({ queryKey: notificationKeys.all, refetchType: 'active' })
}

export function notificationReadOptions(client: QueryClient) {
  return {
    scope: { id: 'notifications-read' },
    mutationFn: markNotificationRead,
    onSuccess: () => refreshNotifications(client),
  }
}

export function notificationsReadAllOptions(client: QueryClient) {
  return {
    scope: { id: 'notifications-read' },
    mutationFn: markAllNotificationsRead,
    onSuccess: () => refreshNotifications(client),
  }
}

export function notificationsReadSelectedOptions(client: QueryClient) {
  return {
    scope: { id: 'notifications-read' },
    mutationFn: markSelectedNotificationsRead,
    onSuccess: () => refreshNotifications(client),
  }
}

export function notificationArchiveOptions(client: QueryClient) {
  return {
    scope: { id: 'notifications-read' },
    mutationFn: archiveNotification,
    onSuccess: () => refreshNotifications(client),
  }
}

export function notificationRestoreOptions(client: QueryClient) {
  return {
    scope: { id: 'notifications-read' },
    mutationFn: restoreNotification,
    onSuccess: () => refreshNotifications(client),
  }
}

export function notificationsArchiveSelectedOptions(client: QueryClient) {
  return { ...notificationArchiveOptions(client), mutationFn: archiveSelectedNotifications }
}

export function notificationsUnreadSelectedOptions(client: QueryClient) {
  return { ...notificationsReadSelectedOptions(client), mutationFn: markSelectedNotificationsUnread }
}

export function notificationsRestoreSelectedOptions(client: QueryClient) {
  return { ...notificationRestoreOptions(client), mutationFn: restoreSelectedNotifications }
}
