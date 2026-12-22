import assert from 'node:assert/strict'
import test from 'node:test'

import { personInitials } from '../src/lib/person-initials.ts'

test('initials take the first and last word, or two letters of one word', () => {
  assert.equal(personInitials('Ada Lovelace'), 'AL')
  assert.equal(personInitials('  ada  '), 'AD')
  assert.equal(personInitials('Nguyễn Văn Ánh'), 'NÁ')
  assert.equal(personInitials('Ada B. Lovelace'), 'AL')
  assert.equal(personInitials('x'), 'X')
  assert.equal(personInitials('   '), '?')
})
