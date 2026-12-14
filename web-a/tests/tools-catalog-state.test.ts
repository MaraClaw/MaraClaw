import assert from 'node:assert/strict'
import test from 'node:test'

import type { ToolCatalog } from '../src/lib/tools-api.ts'
import { catalogReducer, focusCandidates, initialCatalogState, toolActions, toolOwnership } from '../src/pages/tools-catalog-state.ts'

for (const [source, tenant_id, expected] of [
  ['builtin', null, 'Built-in'],
  ['builtin', 'selected-company', 'Built-in'],
  ['custom', null, 'Global'],
  ['custom', 'other-company', 'Company'],
] as const) {
  test(`ownership distinguishes ${source} records with ${tenant_id ?? 'null'} tenant`, () => {
    // Given / When
    const ownership = toolOwnership({ source, tenant_id })
    // Then
    assert.equal(ownership, expected)
  })
}

for (const can_edit_details of [false, true]) {
  for (const can_delete of [false, true]) {
    for (const can_configure of [false, true]) {
      test(`MCP actions honor independent capability flags ${can_edit_details}/${can_delete}/${can_configure}`, () => {
        // Given
        const tool = { type: 'mcp', capabilities: { can_edit_details, can_delete, can_configure } }
        // When
        const actions = toolActions(tool, true)
        // Then
        assert.deepEqual(actions, { editDetails: can_edit_details, delete: can_delete, configure: can_configure })
      })
    }
  }
}

test('current scope prevents configuration without suppressing server-permitted metadata or deletion', () => {
  // Given
  const tool = { type: 'mcp', capabilities: { can_edit_details: true, can_delete: true, can_configure: true } }
  // When
  const actions = toolActions(tool, false)
  // Then
  assert.deepEqual(actions, { editDetails: true, delete: true, configure: false })
})

test('built-in deletion stays hidden even if a capability permits it', () => {
  // Given
  const tool = { type: 'builtin', capabilities: { can_edit_details: false, can_delete: true, can_configure: true } }
  // When
  const actions = toolActions(tool, true)
  // Then
  assert.deepEqual(actions, { editDetails: false, delete: false, configure: true })
})

const tool = { id: 'tool-b', display_name: 'Tool B' } as ToolCatalog
const editB = { kind: 'edit', tool } as const
const origin = { control: 'edit', toolId: 'tool-b' } as const
const pageRows = ['tool-a', 'tool-b', 'tool-c']

test('paging keeps one cursor per visited page and never drops the first page', () => {
  // Given / When
  const forward = catalogReducer(catalogReducer(initialCatalogState, { type: 'next', cursor: 'c2' }), { type: 'next', cursor: 'c3' })
  const back = catalogReducer(forward, { type: 'previous' })
  const first = catalogReducer(catalogReducer(back, { type: 'previous' }), { type: 'previous' })
  // Then
  assert.deepEqual(forward.cursors, [null, 'c2', 'c3'])
  assert.deepEqual(back.cursors, [null, 'c2'])
  assert.deepEqual(first.cursors, [null])
})

test('an open editor keeps its snapshot while the reader pages away and back', () => {
  // Given
  const editing = catalogReducer(catalogReducer(initialCatalogState, { type: 'next', cursor: 'c2' }), { type: 'open', editor: editB, origin, rows: pageRows })
  // When
  const elsewhere = catalogReducer(editing, { type: 'previous' })
  const returned = catalogReducer(elsewhere, { type: 'next', cursor: 'c2' })
  // Then
  assert.equal(elsewhere.editor, editB)
  assert.equal(returned.editor, editB)
  assert.equal(returned.origin, origin)
})

test('closing an editor asks for focus on the control that opened it, once', () => {
  // Given
  const editing = catalogReducer(initialCatalogState, { type: 'open', editor: editB, origin, rows: pageRows })
  // When
  const closed = catalogReducer(editing, { type: 'close' })
  const settled = catalogReducer(closed, { type: 'focused' })
  // Then
  assert.equal(closed.editor, null)
  assert.deepEqual(closed.focus, { origin, removedId: null, rows: pageRows })
  assert.equal(settled.focus, null)
})

test('a finished deletion asks for focus beside the removed row and ignores any other editor', () => {
  // Given
  const deleting = catalogReducer(initialCatalogState, { type: 'open', editor: { kind: 'delete', tool }, origin: { control: 'delete', toolId: 'tool-b' }, rows: pageRows })
  // When
  const deleted = catalogReducer(deleting, { type: 'deleted' })
  const ignored = catalogReducer(catalogReducer(initialCatalogState, { type: 'open', editor: editB, origin, rows: pageRows }), { type: 'deleted' })
  // Then
  assert.equal(deleted.editor, null)
  assert.deepEqual(deleted.focus, { origin: { control: 'delete', toolId: 'tool-b' }, removedId: 'tool-b', rows: pageRows })
  assert.equal(ignored.editor, editB)
  assert.equal(ignored.focus, null)
})

test('an emptied later page steps back once and says so; the first page stays', () => {
  // Given
  const onThird = catalogReducer(catalogReducer(initialCatalogState, { type: 'next', cursor: 'c2' }), { type: 'next', cursor: 'c3' })
  // When
  const stepped = catalogReducer(onThird, { type: 'emptied' })
  const moved = catalogReducer(stepped, { type: 'previous' })
  const first = catalogReducer(initialCatalogState, { type: 'emptied' })
  // Then
  assert.deepEqual(stepped.cursors, [null, 'c2'])
  assert.equal(stepped.steppedBack, true)
  assert.equal(moved.steppedBack, false)
  assert.equal(first, initialCatalogState)
})

const rowsOf = (ids: readonly string[]) => ids.map((id) => `tool-${id}`)
for (const [name, rows, removed, expected] of [
  ['the opener keeps focus, then the nearest rows, following rows first', ['a', 'b', 'c'], null, ['b', 'c', 'a']],
  ['a removed middle row hands focus to the row that takes its place', ['a', 'b', 'c'], 'b', ['c', 'a']],
  ['a removed last row hands focus to the row before it', ['a', 'b', 'c'], 'c', ['b', 'a']],
  ['a removed only row leaves nothing to focus', ['b'], 'b', []],
  ['an opener that left the page falls back to the page order', ['x', 'y'], null, ['x', 'y']],
] as const) {
  test(`focus candidates: ${name}`, () => {
    // Given / When
    const candidates = focusCandidates(rowsOf(rows), origin, removed === null ? null : `tool-${removed}`)
    // Then
    assert.deepEqual([...new Set(candidates.map((target) => 'toolId' in target ? target.toolId : target.control))], rowsOf(expected))
  })
}

test('focus candidates prefer the control that opened the editor and never offer a removed row\'s destructive peer', () => {
  // Given / When
  const opener = focusCandidates(['tool-a', 'tool-b'], { control: 'delete', toolId: 'tool-b' }, null)
  const afterDelete = focusCandidates(['tool-a', 'tool-b', 'tool-c'], { control: 'delete', toolId: 'tool-b' }, 'tool-b')
  // Then
  assert.deepEqual(opener.slice(0, 3), [{ control: 'delete', toolId: 'tool-b' }, { control: 'edit', toolId: 'tool-b' }, { control: 'config', toolId: 'tool-b' }])
  assert.deepEqual(afterDelete.slice(0, 3), [{ control: 'edit', toolId: 'tool-c' }, { control: 'config', toolId: 'tool-c' }, { control: 'delete', toolId: 'tool-c' }])
  assert.equal(afterDelete.some((target) => 'toolId' in target && target.toolId === 'tool-b'), false)
})

test('the create button is its own focus candidate', () => {
  // Given / When / Then
  assert.deepEqual(focusCandidates(['tool-a'], { control: 'create' }, null), [{ control: 'create' }])
})
