import assert from 'node:assert/strict'
import { test } from 'node:test'

import { checkColumnName, columnMoveTarget, COLUMN_NAME_MAX, deleteTargets } from '../src/lib/board-columns.ts'

const columns = ['a', 'b', 'c', 'd'].map((id) => ({ id, name: id.toUpperCase() }))

test('moving a column up or down names the column it goes behind, or null for the first place', () => {
  assert.deepEqual(columnMoveTarget(columns, 'b', 'up'), { afterId: null })
  assert.deepEqual(columnMoveTarget(columns, 'c', 'up'), { afterId: 'a' })
  assert.deepEqual(columnMoveTarget(columns, 'd', 'up'), { afterId: 'b' })
  assert.deepEqual(columnMoveTarget(columns, 'a', 'down'), { afterId: 'b' })
  assert.deepEqual(columnMoveTarget(columns, 'b', 'down'), { afterId: 'c' })
  assert.deepEqual(columnMoveTarget(columns, 'c', 'down'), { afterId: 'd' })
})

test('a column cannot move past either end, and an unknown column does not move', () => {
  assert.equal(columnMoveTarget(columns, 'a', 'up'), null)
  assert.equal(columnMoveTarget(columns, 'd', 'down'), null)
  assert.equal(columnMoveTarget(columns, 'zz', 'up'), null)
  assert.equal(columnMoveTarget([{ id: 'only', name: 'Only' }], 'only', 'down'), null)
})

test('a column name is trimmed and must hold one to a hundred characters, counted as people count them', () => {
  assert.deepEqual(checkColumnName('  Doing  '), { name: 'Doing', problem: null })
  assert.deepEqual(checkColumnName('   '), { name: '', problem: 'empty' })
  assert.deepEqual(checkColumnName(''), { name: '', problem: 'empty' })
  assert.equal(COLUMN_NAME_MAX, 100)
  assert.equal(checkColumnName('x'.repeat(100)).problem, null)
  assert.equal(checkColumnName('x'.repeat(101)).problem, 'too_long')
  assert.equal(checkColumnName('😀'.repeat(100)).problem, null)
  assert.equal(checkColumnName('😀'.repeat(101)).problem, 'too_long')
})

test('the tickets of a deleted column can only move to one of the other columns', () => {
  assert.deepEqual(deleteTargets(columns, 'b').map((column) => column.id), ['a', 'c', 'd'])
  assert.deepEqual(deleteTargets([{ id: 'only', name: 'Only' }], 'only'), [])
})
