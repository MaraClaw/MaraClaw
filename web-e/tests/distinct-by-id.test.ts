import assert from 'node:assert/strict'
import { test } from 'node:test'

import { distinctById } from '../src/lib/distinct-by-id.ts'

test('any paged list of rows with ids shows each row once, first copy wins', () => {
  const pages = [{ items: [{ id: 'a', body: 1 }, { id: 'b', body: 2 }] }, { items: [{ id: 'b', body: 3 }, { id: 'c', body: 4 }] }]
  assert.deepEqual(distinctById(pages), [{ id: 'a', body: 1 }, { id: 'b', body: 2 }, { id: 'c', body: 4 }])
  assert.deepEqual(distinctById(undefined), [])
})
