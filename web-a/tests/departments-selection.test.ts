import assert from 'node:assert/strict'
import test from 'node:test'

import { outsideChoices, toggleDepartment } from '../src/pages/users-department-selection.ts'

const choice = (id: string) => ({ id })

test('a choice made after the search changed is added to the saved selection, not to the visible choices', () => {
  // Given: Finance was saved while it was visible; the search now shows only Support
  const selected = ['finance']
  // When
  const next = toggleDepartment(selected, 'support', true)
  // Then
  assert.deepEqual(next, ['finance', 'support'])
  assert.deepEqual(selected, ['finance'])
})

test('unchecking a visible choice removes only that department and keeps selections that are not shown', () => {
  // Given: Finance and Legal are saved; the search shows Finance and Support
  const selected = ['legal', 'finance']
  // When
  const next = toggleDepartment(selected, 'finance', false)
  // Then
  assert.deepEqual(next, ['legal'])
})

test('checking an already saved department keeps one entry and the same selection', () => {
  const selected = ['finance', 'legal']
  assert.deepEqual(toggleDepartment(selected, 'legal', true), ['finance', 'legal'])
})

test('unchecking a department that was never saved changes nothing', () => {
  assert.deepEqual(toggleDepartment(['finance'], 'legal', false), ['finance'])
})

test('outside counts only the saved departments missing from the visible choices', () => {
  assert.equal(outsideChoices(['finance', 'legal', 'support'], [choice('support'), choice('ops')]), 2)
  assert.equal(outsideChoices([], [choice('support')]), 0)
  assert.equal(outsideChoices(['finance'], []), 1)
  assert.equal(outsideChoices(['finance'], [choice('finance')]), 0)
})
