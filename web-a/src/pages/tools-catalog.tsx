import { useQuery } from '@tanstack/react-query'
import { Plus, Wrench } from 'lucide-react'
import { useEffect, useId, useLayoutEffect, useMemo, useReducer, useRef, useState } from 'react'

import { Badge } from '@/components/ui/badge'
import { ErrorToast } from '@/components/error-toast'
import { Button } from '@/components/ui/button'
import { RefreshButton } from '@/components/ui/refresh-button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { useTranslation } from '@/hooks/use-translation'
import { listToolsPage } from '@/lib/tools-api'
import { catalogReducer, focusCandidates, initialCatalogState, toolActions, toolOwnership, type CatalogEditor, type FocusTarget } from './tools-catalog-state'
import { ToolConfigEditor } from './tools-config-editor'
import { ToolDeleteConfirmation } from './tools-delete'
import { ToolEditor } from './tools-editor'
import { ToolsEditorPending } from './tools-editor-pending'
import { toolButtonClass } from './tools-fields'
import { toolsPageKey } from './tools-forms'

const pagerClass = `${toolButtonClass} disabled:opacity-70`

export function ToolsCatalog({ tenantId, concreteCompany }: {
  readonly tenantId?: string; readonly concreteCompany: boolean
}) {
  const { t, number } = useTranslation()
  const id = useId()
  const [state, dispatch] = useReducer(catalogReducer, initialCatalogState)
  const { editor } = state
  const cursor = state.cursors.at(-1) ?? null
  const pageNumber = state.cursors.length
  const catalog = useQuery({ queryKey: toolsPageKey(tenantId, cursor), queryFn: ({ signal }) => listToolsPage(tenantId, cursor, signal) })
  const items = catalog.data?.items
  const nextCursor = catalog.data?.next_cursor ?? null
  const [pendingActions, setPendingActions] = useState(0)
  const busy = pendingActions > 0
  const root = useRef<HTMLElement>(null)
  const panel = useRef<HTMLDivElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const rowIds = useMemo(() => items?.map((tool) => tool.id) ?? [], [items])
  useLayoutEffect(() => { if (editor) panel.current?.focus() }, [editor])
  useLayoutEffect(() => {
    if (state.focus === null || busy) return
    const controls = [...(root.current?.querySelectorAll<HTMLButtonElement>('button[data-tool-control]') ?? [])]
    const find = (target: FocusTarget) => controls.find((control) => control.dataset.toolControl === target.control && (!('toolId' in target) || control.dataset.toolId === target.toolId))
    const order = [...new Set([...state.focus.rows, ...rowIds])]
    const target = focusCandidates(order, state.focus.origin, state.focus.removedId).map(find).find((control) => control !== undefined && !control.disabled)
    ;(target ?? heading.current)?.focus()
    dispatch({ type: 'focused' })
  }, [state.focus, busy, rowIds])
  // A page that deletions emptied has nothing to show: fall back to the previous one instead of an empty list.
  useEffect(() => { if (catalog.isSuccess && !catalog.isFetching && catalog.data.items.length === 0) dispatch({ type: 'emptied' }) }, [catalog.isSuccess, catalog.isFetching, catalog.data])
  const open = (next: CatalogEditor, from: FocusTarget) => { if (!busy) dispatch({ type: 'open', editor: next, origin: from, rows: rowIds }) }
  const close = () => dispatch({ type: 'close' })
  const finishDelete = () => dispatch({ type: 'deleted' })
  const turnPage = (action: { readonly type: 'previous' } | { readonly type: 'next'; readonly cursor: string }) => { dispatch(action); heading.current?.focus() }
  const renderEditor = () => {
    if (!editor) return null
    switch (editor.kind) {
      case 'create': return concreteCompany && tenantId ? <ToolEditor tenantId={tenantId} onClose={close} /> : null
      case 'edit': return <ToolEditor tool={editor.tool} tenantId={tenantId} onClose={close} />
      case 'config': return concreteCompany && tenantId ? <ToolConfigEditor tool={editor.tool} tenantId={tenantId} onClose={close} /> : null
      case 'delete': return <ToolDeleteConfirmation tool={editor.tool} onClose={close} onDeleted={finishDelete} />
    }
  }
  return <section ref={root} aria-labelledby={`${id}-heading`} className="flex min-w-0 flex-col gap-5">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 ref={heading} tabIndex={-1} id={`${id}-heading`} className="font-display text-lg font-semibold tracking-tight outline-none">{t('Tool catalog')}</h2>
        {items ? <p role="status" className="text-sm text-muted-foreground">
          {t(items.length === 1 ? 'Page {page} shows {count} tool.' : 'Page {page} shows {count} tools.', { page: number(pageNumber), count: number(items.length) })}{' '}
          {nextCursor === null ? t('This is the last page.') : t('More tools follow on the next page.')}
          {state.steppedBack ? ` ${t('Returned to the previous page because the last one is now empty.')}` : ''}
        </p> : null}
      </div>
      <div className="flex flex-wrap gap-3">
        <RefreshButton label={t('Refresh catalog')} disabled={catalog.isFetching} onClick={() => { void catalog.refetch() }} />
        <Button variant={editor ? 'outline' : 'default'} className={toolButtonClass} disabled={busy || !concreteCompany} aria-describedby={!concreteCompany ? 'tools-company-help' : undefined} data-tool-control="create" onClick={() => open({ kind: 'create' }, { control: 'create' })}><Plus aria-hidden className="size-4" />{t('Create MCP tool')}</Button>
      </div>
    </div>
    {editor ? <div ref={panel} tabIndex={-1} className="min-w-0 outline-none" key={editor.kind === 'create' ? 'create' : `${editor.kind}-${editor.tool.id}`}><ToolsEditorPending.Provider value={setPendingActions}>{renderEditor()}</ToolsEditorPending.Provider></div> : null}
    {catalog.isPending ? <p role="status" className="py-8 text-sm text-muted-foreground">{t('Loading tools…')}</p> : null}
    {catalog.isError ? <Card><CardContent className="space-y-4">
      <ErrorToast error={catalog.error} message={t('Could not load the tool catalog. Check your company selection and permissions, then retry.')} />
      <Button variant="outline" className={toolButtonClass} disabled={catalog.isFetching} onClick={() => { void catalog.refetch() }}>{t('Retry loading tools')}</Button>
    </CardContent></Card> : null}
    {catalog.isSuccess && catalog.data.items.length === 0 && pageNumber === 1 ? <Card><CardContent className="space-y-2 py-4 text-center">
      <Wrench className="mx-auto size-6 text-muted-foreground" aria-hidden />
      <h3 className="font-display font-semibold">{t('No tools in this catalog')}</h3>
      <p className="text-sm text-muted-foreground">{concreteCompany ? t('Create an MCP tool to get started.') : t('Choose a company to create an MCP tool.')}</p>
    </CardContent></Card> : null}
    <div className="grid min-w-0 gap-4 lg:grid-cols-2">
      {items?.map((tool) => {
        const actions = toolActions(tool, concreteCompany)
        const helpId = `${id}-${tool.id}`
        return <Card key={tool.id} className="min-w-0">
        <CardHeader>
          <CardTitle className="break-words">{tool.display_name}</CardTitle>
          <p className="break-all font-mono text-xs text-muted-foreground">{tool.name}</p>
          <div className="flex flex-wrap gap-2 pt-2">
            <Badge variant={tool.enabled ? 'success' : 'secondary'}>{tool.enabled ? t('Enabled') : t('Disabled')}</Badge>
            <Badge variant="outline">{tool.is_default ? t('Default') : t('Not default')}</Badge>
          </div>
        </CardHeader>
        <CardContent className="flex flex-1 flex-col gap-4">
          {tool.description ? <p className="whitespace-pre-wrap break-words text-sm text-muted-foreground">{tool.description}</p> : null}
          <dl className="grid min-w-0 grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-2 text-sm">
            <dt className="text-muted-foreground">{t('Type')}</dt><dd className="break-all">{tool.type}</dd>
            <dt className="text-muted-foreground">{t('Category')}</dt><dd className="break-all">{tool.category}</dd>
            <dt className="text-muted-foreground">{t('Source')}</dt><dd className="break-all">{tool.source}</dd>
            <dt className="text-muted-foreground">{t('Ownership')}</dt><dd className="break-all">{t(toolOwnership(tool))}</dd>
            {tool.tenant_id !== null ? <><dt className="text-muted-foreground">{t('Company ID')}</dt><dd className="break-all font-mono text-xs">{tool.tenant_id}</dd></> : null}
            {tool.mcp_server_name ? <><dt className="text-muted-foreground">{t('Server')}</dt><dd className="break-all">{tool.mcp_server_name}</dd></> : null}
            {tool.mcp_server_url ? <><dt className="text-muted-foreground">{t('Server URL')}</dt><dd className="break-all">{tool.mcp_server_url}</dd></> : null}
            {tool.mcp_tool_name ? <><dt className="text-muted-foreground">{t('MCP tool')}</dt><dd className="break-all">{tool.mcp_tool_name}</dd></> : null}
          </dl>
          <div className="mt-auto flex flex-wrap gap-2 pt-2">
            <Button variant="outline" className={toolButtonClass} disabled={busy || !actions.editDetails} aria-describedby={!actions.editDetails ? `${helpId}-edit-help` : undefined} aria-label={t('Edit details for {name}', { name: tool.display_name })} data-tool-id={tool.id} data-tool-control="edit" onClick={() => open({ kind: 'edit', tool }, { control: 'edit', toolId: tool.id })}>{t('Edit details')}</Button>
            <Button variant="outline" className={toolButtonClass} disabled={busy || !actions.configure} aria-describedby={!actions.configure ? `${helpId}-config-help` : undefined} aria-label={t('Configure {name}', { name: tool.display_name })} data-tool-id={tool.id} data-tool-control="config" onClick={() => open({ kind: 'config', tool }, { control: 'config', toolId: tool.id })}>{t('Configure')}</Button>
            {tool.type !== 'builtin' ? <Button variant="ghost" className={`${toolButtonClass} text-destructive`} disabled={busy || !actions.delete} aria-describedby={!actions.delete ? `${helpId}-delete-help` : undefined} aria-label={t('Delete tool {name}', { name: tool.display_name })} data-tool-id={tool.id} data-tool-control="delete" onClick={() => open({ kind: 'delete', tool }, { control: 'delete', toolId: tool.id })}>{t('Delete tool')}</Button> : null}
          </div>
          {!actions.editDetails || !actions.configure || tool.type !== 'builtin' && !actions.delete ? <div className="space-y-1 text-sm text-muted-foreground">
            {!actions.editDetails ? <p id={`${helpId}-edit-help`}>{t('Your permissions do not allow editing details for this record.')}</p> : null}
            {!actions.configure ? <p id={`${helpId}-config-help`}>{tool.capabilities.can_configure ? t('Select a concrete company before configuring this record.') : t('Your permissions do not allow configuring this record in this company context.')}</p> : null}
            {tool.type !== 'builtin' && !actions.delete ? <p id={`${helpId}-delete-help`}>{t('Your permissions do not allow deleting this record.')}</p> : null}
          </div> : null}
        </CardContent>
      </Card>})}
    </div>
    {nextCursor !== null || pageNumber > 1 ? <nav aria-label={t('Tool catalog pages')} className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4">
      <p className="text-sm text-muted-foreground">{t('Page {page}', { page: number(pageNumber) })}</p>
      <div className="flex gap-2">
        <Button type="button" variant="outline" className={pagerClass} disabled={pageNumber <= 1} onClick={() => turnPage({ type: 'previous' })}>{t('Previous')}</Button>
        <Button type="button" variant="outline" className={pagerClass} disabled={nextCursor === null} onClick={() => { if (nextCursor !== null) turnPage({ type: 'next', cursor: nextCursor }) }}>{t('Next')}</Button>
      </div>
    </nav> : null}
  </section>
}
