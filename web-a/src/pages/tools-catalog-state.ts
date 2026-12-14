import type { ToolCatalog } from '../lib/tools-api.ts'
import type { PlainMessageKey } from '../lib/translations.ts'

export function toolOwnership(tool: Pick<ToolCatalog, 'source' | 'tenant_id'>): 'Built-in' | 'Global' | 'Company' {
  if (tool.source === 'builtin') return 'Built-in'
  return tool.tenant_id === null ? 'Global' : 'Company'
}

export function toolRecordImpact(tool: Pick<ToolCatalog, 'source' | 'tenant_id'>): PlainMessageKey {
  return toolOwnership(tool) === 'Company'
    ? 'Changes to this company-owned record affect its owning company and agents assigned to the tool, not other companies.'
    : 'Changes to this shared catalog record apply across companies and to agents assigned to the tool.'
}

export function toolActions(tool: Pick<ToolCatalog, 'type' | 'capabilities'>, concreteCompany: boolean) {
  return {
    editDetails: tool.capabilities.can_edit_details,
    configure: concreteCompany && tool.capabilities.can_configure,
    delete: tool.type !== 'builtin' && tool.capabilities.can_delete,
  }
}

export const ROW_CONTROLS = ['edit', 'config', 'delete'] as const
export type RowControl = (typeof ROW_CONTROLS)[number]
/** A control focus can land on: the toolbar's create button, or one action of one catalog row. */
export type FocusTarget = { readonly control: 'create' } | { readonly control: RowControl; readonly toolId: string }
/** The editor snapshot: the row as it was when the editor opened, so a refresh or a page change never rewrites a draft. */
export type CatalogEditor = { readonly kind: 'create' } | { readonly kind: 'edit' | 'config' | 'delete'; readonly tool: ToolCatalog }
/** Where focus goes once the editor is gone: `rows` is the page's order when the editor opened, so a removed row keeps its place. */
export type FocusRequest = { readonly origin: FocusTarget | null; readonly removedId: string | null; readonly rows: readonly string[] }

export type CatalogState = {
  /** The cursor of every page visited so far; null is the first page, so the last entry is the page on screen. */
  readonly cursors: readonly (string | null)[]
  readonly editor: CatalogEditor | null
  readonly origin: FocusTarget | null
  readonly rows: readonly string[]
  readonly focus: FocusRequest | null
  readonly steppedBack: boolean
}
export const initialCatalogState: CatalogState = { cursors: [null], editor: null, origin: null, rows: [], focus: null, steppedBack: false }

export type CatalogAction =
  | { readonly type: 'next'; readonly cursor: string }
  | { readonly type: 'previous' | 'close' | 'deleted' | 'emptied' | 'focused' }
  | { readonly type: 'open'; readonly editor: CatalogEditor; readonly origin: FocusTarget; readonly rows: readonly string[] }

export function catalogReducer(state: CatalogState, action: CatalogAction): CatalogState {
  switch (action.type) {
    case 'next': return { ...state, cursors: [...state.cursors, action.cursor], steppedBack: false }
    case 'previous': return { ...state, cursors: state.cursors.length > 1 ? state.cursors.slice(0, -1) : state.cursors, steppedBack: false }
    case 'open': return { ...state, editor: action.editor, origin: action.origin, rows: action.rows, steppedBack: false }
    case 'close': return { ...state, editor: null, origin: null, focus: { origin: state.origin, removedId: null, rows: state.rows } }
    case 'deleted': return state.editor?.kind === 'delete'
      ? { ...state, editor: null, origin: null, focus: { origin: state.origin, removedId: state.editor.tool.id, rows: state.rows } }
      : state
    case 'emptied': return state.cursors.length > 1 ? { ...state, cursors: state.cursors.slice(0, -1), steppedBack: true } : state
    case 'focused': return { ...state, focus: null }
  }
}

/**
 * The controls focus may land on after an editor closes or a row is deleted, best first: the opener, then the same row's
 * other controls, then the rows around it (the one that took a removed row's place first). A removed row is never offered.
 */
export function focusCandidates(rowIds: readonly string[], origin: FocusTarget | null, removedId: string | null): readonly FocusTarget[] {
  if (origin?.control === 'create' && removedId === null) return [origin]
  const anchor = removedId ?? (origin !== null && origin.control !== 'create' ? origin.toolId : null)
  const at = anchor === null ? -1 : rowIds.indexOf(anchor)
  const nearestFirst = at < 0 ? rowIds : rowIds.map((id, index) => ({ id, index }))
    .sort((a, b) => Math.abs(a.index - at) - Math.abs(b.index - at) || b.index - a.index).map(({ id }) => id)
  return nearestFirst.filter((id) => id !== removedId).flatMap((toolId) => {
    const opener = removedId === null && origin !== null && origin.control !== 'create' && origin.toolId === toolId ? origin.control : null
    const controls = opener === null ? ROW_CONTROLS : [opener, ...ROW_CONTROLS.filter((control) => control !== opener)]
    return controls.map((control) => ({ control, toolId }))
  })
}
