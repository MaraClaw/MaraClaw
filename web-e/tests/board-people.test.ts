import assert from 'node:assert/strict'
import { test } from 'node:test'

import { canDeleteComment, canDeleteTicket, canEditComment, personInitials } from '../src/lib/board-people.ts'

const me = '8d6f2a14-0c3b-4b9e-9f27-5e1a7c3d9b62'
const other = '9e7a3b25-1d4c-4caf-8a38-6f2b8d4e0c73'

test('initials are the first letters of the first and last word, or the first two letters of a single word', () => {
  assert.equal(personInitials('Ada Lovelace'), 'AL')
  assert.equal(personInitials('  ada  '), 'AD')
  assert.equal(personInitials('Nguyễn Văn Ánh'), 'NÁ')
  assert.equal(personInitials('Ada B. Lovelace'), 'AL')
  assert.equal(personInitials('x'), 'X')
  assert.equal(personInitials('   '), '?')
})

test('board and organization admins delete any ticket, members only the ones they wrote', () => {
  assert.equal(canDeleteTicket('org_admin', me, other), true)
  assert.equal(canDeleteTicket('board_admin', me, other), true)
  assert.equal(canDeleteTicket('board_member', me, me), true)
  assert.equal(canDeleteTicket('board_member', me, other), false)
  assert.equal(canDeleteTicket('board_member', me, null), false)
  assert.equal(canDeleteTicket('board_member', null, null), false)
})

test('only the author of a comment edits it; its author and the admins delete it; an agent\'s comment has no editor', () => {
  const mine = { author_kind: 'user', author_user_id: me } as const
  const theirs = { author_kind: 'user', author_user_id: other } as const
  const agent = { author_kind: 'agent', author_user_id: null } as const
  assert.equal(canEditComment(mine, me), true)
  assert.equal(canEditComment(theirs, me), false)
  assert.equal(canEditComment(agent, me), false)
  assert.equal(canDeleteComment('board_member', mine, me), true)
  assert.equal(canDeleteComment('board_member', theirs, me), false)
  assert.equal(canDeleteComment('board_member', agent, me), false)
  assert.equal(canDeleteComment('board_admin', theirs, me), true)
  assert.equal(canDeleteComment('org_admin', agent, me), true)
})