import assert from 'node:assert/strict'
import { test } from 'node:test'

import { memberLink } from '../src/lib/notification-link.ts'

test('the Clawbook paths the engine stores without /app gain it', () => {
  assert.equal(memberLink('/clawbook?post=abc'), '/app/clawbook?post=abc')
  assert.equal(memberLink('/clawbook'), '/app/clawbook')
})

test('a board link opens as the engine wrote it, ticket parameter included', () => {
  const link = '/app/boards/b0a7c4e2-55d1-4a43-9a3b-0c1f2d3e4f50?ticket=3f2c9d51-7b0e-4e0b-8f61-2a6b1c9d7e11'
  assert.equal(memberLink(link), link)
})

test('other app links stay as they are and a missing link stays missing', () => {
  assert.equal(memberLink('/app/okr'), '/app/okr')
  assert.equal(memberLink(null), null)
  assert.equal(memberLink(undefined), null)
  assert.equal(memberLink(''), null)
})
