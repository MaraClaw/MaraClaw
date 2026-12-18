import { defaultRangeExtractor, observeElementOffset, useVirtualizer } from '@tanstack/react-virtual'
import { useCallback, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { toast } from 'sonner'

import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { UserCard } from '@/components/users/user-card'
import { TransferAgents } from '@/components/users/transfer-agents'
import { useSessionCurrent } from '@/hooks/use-auth'
import { useTranslation } from '@/hooks/use-translation'
import { fenceCallback } from '@/hooks/session-mutation'
import { ApiError } from '@/lib/http'
import { isEndUserRole, type AdminUser } from '@/lib/users-api'
import { useDepartmentAssignments, useDepartmentPages, useReplaceUserDepartments } from '@/pages/users-department-queries'
import { anchorDelta, rosterOverscan, withPinnedRows } from '@/pages/users-roster-window'
import { DepartmentDirectory } from '@/pages/users-department-directory'
import { DepartmentMemberships } from '@/pages/users-department-memberships'

// Unmeasured rows assume a desktop member card with a three-department editor; every mounted row is measured.
const rowEstimate = 380
const rowGap = 16

export function TenantUsers({
  tenantId,
  pages,
  canToggle,
  pending,
  onToggle,
  onOpen,
  anchor,
  onAnchored,
}: {
  readonly tenantId: string
  readonly pages: readonly { readonly items: readonly AdminUser[] }[]
  readonly canToggle: (row: AdminUser) => boolean
  readonly pending: boolean
  readonly onToggle: (row: AdminUser) => void
  readonly onOpen: (row: AdminUser, offset: number) => void
  /** A row to scroll back to (returning from user detail), once its page is loaded. */
  readonly anchor: { readonly userId: string; readonly offset: number } | null
  readonly onAnchored: () => void
}) {
  const { t } = useTranslation()
  const isCurrent = useSessionCurrent()
  const directory = useDepartmentPages(tenantId)
  const assign = useReplaceUserDepartments()
  // The choices every row offers are the directory page on screen; each row's saved selection is read apart from them.
  const choices = directory.page.data?.items ?? []
  const pageIds = useMemo(() => pages.map((page) => page.items.map((row) => row.id)), [pages])
  const rows = useMemo(() => pages.flatMap((page, pageIndex) => page.items.map((row) => ({ row, pageIndex }))), [pages])
  const indexById = useMemo(() => new Map(rows.map(({ row }, index) => [row.id, index])), [rows])
  const listRef = useRef<HTMLUListElement>(null)
  const watchList = useRef(() => {})
  const [scroller, setScroller] = useState<HTMLElement | null>(null)
  const [scrollMargin, setScrollMargin] = useState(0)
  const reportOffset = useRef<((offset: number, isScrolling: boolean) => void) | null>(null)
  // Pinned rows stay mounted however far the window moves: focus inside the row (plus its neighbours, so Tab and
  // Shift+Tab reach the adjacent rows), a pending department save, and a transfer dialog from opening until focus
  // is back on its trigger.
  const [focusedId, setFocusedId] = useState<string | null>(null)
  const [transferIds, setTransferIds] = useState<ReadonlySet<string>>(() => new Set())
  const savingId = assign.isPending && assign.variables?.tenantId === tenantId ? assign.variables.userId : null
  const focusedIndex = focusedId === null ? undefined : indexById.get(focusedId)
  const pinned = [
    ...(focusedIndex === undefined ? [] : [focusedIndex - 1, focusedIndex, focusedIndex + 1]),
    ...[savingId, ...transferIds].flatMap((id) => {
      const index = id === null ? undefined : indexById.get(id)
      return index === undefined ? [] : [index]
    }),
  ]
  // A new key function rebuilds the whole measurement index: keep one per rows array.
  const getItemKey = useCallback((index: number) => rows[index]?.row.id ?? index, [rows])
  const virtualizer = useVirtualizer<HTMLElement, HTMLLIElement>({
    count: rows.length,
    getScrollElement: () => scroller,
    // Attach where `main` already is: platform admins above the list can have been restored (or the operator scrolled)
    // before the first company rows arrived, and the default initial offset (0) would be written to the scroller.
    enabled: scroller !== null,
    initialOffset: () => scroller?.scrollTop ?? 0,
    // Keeps the scroll observation's callback, to report our own scroller moves the way a scroll event does.
    observeElementOffset: (instance, report) => {
      reportOffset.current = report
      const unobserve = observeElementOffset(instance, report)
      return () => {
        reportOffset.current = null
        unobserve?.()
      }
    },
    estimateSize: () => rowEstimate,
    overscan: rosterOverscan,
    gap: rowGap,
    scrollMargin,
    getItemKey,
    rangeExtractor: (range) => withPinnedRows(defaultRangeExtractor(range), pinned, range.count),
  })
  const items = virtualizer.getVirtualItems()
  const { assignmentsFor, error: assignmentError } = useDepartmentAssignments(tenantId, pageIds, items.map((item) => item.index))
  const hasRows = rows.length > 0

  // The list scrolls with `main`. Track the list's offset in it; when content above the list changes height while the
  // viewport is inside the list, move the scroller by the same amount (browser scroll anchoring is off for the roster).
  // Measured after every render (before any restore scroll in the same commit) and whenever an element laid out before
  // the list resizes (not the list's ancestors: they resize with every row and would loop the ResizeObserver).
  useLayoutEffect(() => {
    const list = listRef.current
    const main = list?.closest('main')
    if (!list || !main) return
    setScroller(main)
    let top: number | null = null
    const measure = () => {
      const next = list.getBoundingClientRect().top - main.getBoundingClientRect().top + main.scrollTop
      if (top !== null && Math.abs(next - top) < 0.5) return
      if (top !== null && main.scrollTop > top) {
        main.scrollTop += next - top
        // Report the move now, as its scroll event would later: a row resize correction in this frame (the editors
        // grow with the department directory above) must start from the moved position, not overwrite it.
        reportOffset.current?.(main.scrollTop, false)
      }
      top = next
      setScrollMargin(next)
    }
    const observer = new ResizeObserver(measure)
    const observed = new Set<Element>()
    const watch = () => {
      for (let element: Element | null = list; element && element !== main; element = element.parentElement) {
        for (let sibling = element.previousElementSibling; sibling; sibling = sibling.previousElementSibling) {
          if (observed.has(sibling)) continue
          observed.add(sibling)
          observer.observe(sibling)
        }
      }
      measure()
    }
    watch()
    watchList.current = watch
    return () => {
      observer.disconnect()
      watchList.current = () => {}
    }
  }, [hasRows])

  useLayoutEffect(() => { watchList.current() })

  // Focus can leave a row without a blur event (its focused checkbox is disabled while the save runs): check the DOM.
  useLayoutEffect(() => {
    if (focusedIndex === undefined) return
    if (!listRef.current?.querySelector(`[data-index="${focusedIndex}"]`)?.contains(document.activeElement)) setFocusedId(null)
  })

  useLayoutEffect(() => {
    if (!anchor || !scroller) return
    const index = indexById.get(anchor.userId)
    if (index === undefined) return
    const card = listRef.current?.querySelector(`[data-index="${index}"] [data-user-anchor]`)
    if (!card) {
      virtualizer.scrollToIndex(index, { align: 'start' })
      return
    }
    const delta = anchorDelta(card, anchor.offset, scroller)
    if (delta === 0) onAnchored()
    else virtualizer.scrollBy(delta)
  })
  const savingAssignment = assign.isPending ? assign.variables : undefined

  return (
    <>
      <DepartmentDirectory tenantId={tenantId} directory={directory} />
      {assignmentError ? (
        <div className="flex flex-wrap items-center gap-2">
          <ErrorToast error={assignmentError.error} message={assignmentError.error instanceof ApiError ? assignmentError.error.message : t('Failed to load departments')} />
          <Button type="button" variant="ghost" size="sm" disabled={assignmentError.isFetching} onClick={() => void assignmentError.refetch()}>
            {t('Retry')}
          </Button>
        </div>
      ) : null}
      {hasRows ? (
        // Rows stay in normal flow (padding and margins stand in for unmounted rows), so DOM order is list order and
        // the card overlay link, its actions and the transfer dialog layer exactly as an unwindowed list.
        <ul
          ref={listRef}
          aria-label={t('Company users')}
          className="flex flex-col"
          style={{
            paddingTop: Math.max(0, (items[0]?.start ?? scrollMargin) - scrollMargin),
            paddingBottom: Math.max(0, virtualizer.getTotalSize() - ((items.at(-1)?.end ?? scrollMargin) - scrollMargin)),
          }}
        >
          {items.map((item, position) => {
            const entry = rows[item.index]
            if (!entry) return null
            const { row, pageIndex } = entry
            const previous = items[position - 1]
            const pageAssignments = assignmentsFor(pageIds[pageIndex] ?? [])
            const isSaving = savingAssignment?.tenantId === tenantId && savingAssignment.userId === row.id
            const departmentIds = isSaving ? savingAssignment.departmentIds : pageAssignments?.data?.get(row.id) ?? []
            const error = assign.variables?.tenantId === tenantId && assign.variables.userId === row.id ? assign.error : null
            const name = row.display_name || row.email || t('user')
            return (
              <li
                key={item.key}
                ref={virtualizer.measureElement}
                data-index={item.index}
                aria-setsize={rows.length}
                aria-posinset={item.index + 1}
                style={previous ? { marginTop: item.start - previous.end } : undefined}
                onFocus={(event) => {
                  // Focus inside the row's portalled transfer dialog stays pinned by the transfer itself.
                  if (!event.currentTarget.contains(event.target)) return
                  setFocusedId(row.id)
                  setTransferIds((current) => current.has(row.id) ? new Set([...current].filter((id) => id !== row.id)) : current)
                }}
                onBlur={(event) => {
                  // Focus moving to another roster row is picked up by that row's onFocus; never unpin in between.
                  const next = event.relatedTarget
                  if (next instanceof Node && listRef.current?.contains(next)) return
                  setFocusedId((current) => current === row.id ? null : current)
                }}
              >
                <UserCard
                  row={row}
                  canToggle={canToggle(row)}
                  pending={pending}
                  onToggle={() => onToggle(row)}
                  onOpen={(offset) => onOpen(row, offset)}
                >
                  <TransferAgents source={row} onOpen={() => setTransferIds((current) => new Set([...current, row.id]))} />
                  {isEndUserRole(row.role) && row.tenant_id === tenantId ? (
                    <DepartmentMemberships
                      name={name}
                      departments={choices}
                      departmentIds={departmentIds}
                      available={directory.page.isSuccess && pageAssignments?.isSuccess === true && !pageAssignments.isFetching}
                      loading={directory.page.isLoading || pageAssignments?.isFetching === true}
                      pending={assign.isPending}
                      saving={isSaving}
                      error={error}
                      onChange={(nextDepartmentIds) => assign.mutate({ tenantId, userId: row.id, departmentIds: nextDepartmentIds }, {
                        onSuccess: fenceCallback(isCurrent, () => toast.success(t('Departments updated for {name}', { name }))),
                        onError: fenceCallback(isCurrent, (saveError) => toast.error(saveError instanceof ApiError ? saveError.message : t('Could not update departments. Try again.'))),
                      })}
                    />
                  ) : null}
                </UserCard>
              </li>
            )
          })}
        </ul>
      ) : null}
    </>
  )
}
