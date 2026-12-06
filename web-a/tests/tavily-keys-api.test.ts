import assert from 'node:assert/strict'
import test from 'node:test'

import { ApiError } from '../src/lib/http.ts'
import { tavilyKeyConflict } from '../src/lib/tavily-keys-api.ts'

test('a 409 with the label code is a label conflict', () => {
  // Given
  const error = new ApiError(409, { code: 'tavily_key_label_taken', message: 'A Tavily key with this label already exists' })
  // When
  const result = tavilyKeyConflict(error)
  // Then
  assert.equal(result, 'label_taken')
})

test('a 409 with the secret code is an already-stored conflict', () => {
  // Given
  const error = new ApiError(409, { code: 'tavily_key_already_stored', message: 'This Tavily API key is already stored' })
  // When
  const result = tavilyKeyConflict(error)
  // Then
  assert.equal(result, 'already_stored')
})

test('a 409 without a known object code is not a conflict', () => {
  for (const detail of ['This Tavily API key is already stored', { code: 'something_else' }, { code: 7 }, { message: 'no code' }, null, ['tavily_key_label_taken']]) {
    assert.equal(tavilyKeyConflict(new ApiError(409, detail)), null, JSON.stringify(detail))
  }
})

test('the codes only count on a 409 ApiError', () => {
  // Given
  const detail = { code: 'tavily_key_label_taken' }
  // When / Then
  assert.equal(tavilyKeyConflict(new ApiError(400, detail)), null)
  assert.equal(tavilyKeyConflict(new ApiError(403, detail)), null)
  assert.equal(tavilyKeyConflict(new Error('tavily_key_label_taken')), null)
  assert.equal(tavilyKeyConflict(Object.assign(new Error('conflict'), { status: 409, detail })), null)
  assert.equal(tavilyKeyConflict(undefined), null)
})
