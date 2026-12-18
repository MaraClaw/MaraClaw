import { useLayoutEffect, useMemo, useSyncExternalStore } from 'react'

import { adminSession } from '../lib/admin-session.ts'
import { apiUrl } from '../lib/api.ts'
import { ApiError } from '../lib/http.ts'
import {
  issueResourcePressureExportTicket,
  RESOURCE_PRESSURE_CSV_FILENAME,
  resourcePressureDownloadUrl,
  resourcePressureEpisodeParams,
  resourcePressureFiltersSchema,
  type ResourcePressureFilters,
} from '../lib/resource-pressure-api.ts'
import type { SessionOwner, SessionPolicy } from '../lib/session-policy.ts'

export type ResourcePressureExportState =
  | { readonly status: 'idle' | 'pending' | 'started'; readonly detail: null }
  | { readonly status: 'failed'; readonly detail: string | null }

const idle: ResourcePressureExportState = { status: 'idle', detail: null }
const pending: ResourcePressureExportState = { status: 'pending', detail: null }
const started: ResourcePressureExportState = { status: 'started', detail: null }

/** The view an export belongs to is the exact query its ticket would carry. */
export function resourcePressureExportView(filters: ResourcePressureFilters): string {
  return resourcePressureEpisodeParams(resourcePressureFiltersSchema.parse(filters)).toString()
}

export function downloadResourcePressureCsv(ticket: string) {
  const anchor = document.createElement('a')
  try {
    anchor.href = apiUrl(resourcePressureDownloadUrl(ticket))
    anchor.download = RESOURCE_PRESSURE_CSV_FILENAME
    anchor.referrerPolicy = 'no-referrer'
    document.body.append(anchor)
    anchor.click()
  } finally {
    anchor.remove()
  }
}

/** A mutable epoch owns one visit of one view, so a late ticket can never start a download for another view or session. */
export function createResourcePressureExporter(policy: SessionPolicy, owner: SessionOwner) {
  let epoch = 0
  let identity: string | undefined
  let controller: AbortController | undefined
  let state = idle
  const listeners = new Set<() => void>()
  function publish(next: ResourcePressureExportState) {
    state = next
    for (const listener of listeners) listener()
  }
  function retire() {
    epoch++
    controller?.abort()
    controller = undefined
    publish(idle)
  }
  return {
    getSnapshot: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    visit(view: string) {
      if (identity !== view) { identity = view; retire() }
      owner.signal.addEventListener('abort', retire)
      return () => { owner.signal.removeEventListener('abort', retire); retire() }
    },
    async run(filters: ResourcePressureFilters, download = downloadResourcePressureCsv) {
      if (controller || !policy.isCurrent(owner)) return
      const requestEpoch = ++epoch
      const request = new AbortController()
      controller = request
      const signal = AbortSignal.any([owner.signal, request.signal])
      const current = () => epoch === requestEpoch && !signal.aborted && policy.isCurrent(owner)
      publish(pending)
      try {
        const { ticket } = await issueResourcePressureExportTicket(filters, signal)
        if (!current()) return
        download(ticket)
        if (!current()) return
        publish(started)
      } catch (error) {
        if (!current()) return
        publish({ status: 'failed', detail: error instanceof ApiError ? error.message : null })
      } finally {
        if (current()) controller = undefined
      }
    },
  }
}

export function useResourcePressureExport(filters: ResourcePressureFilters, owner: SessionOwner) {
  const exporter = useMemo(() => createResourcePressureExporter(adminSession, owner), [owner])
  const state = useSyncExternalStore(exporter.subscribe, exporter.getSnapshot, exporter.getSnapshot)
  const view = resourcePressureExportView(filters)
  useLayoutEffect(() => exporter.visit(view), [exporter, view])
  return { state, start: () => { void exporter.run(filters) } }
}
