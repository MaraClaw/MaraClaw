import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  findMentionTrigger, insertMention, mentionPayload, mentionSegments, pruneMentions, MAX_MENTIONS, type MentionRef,
} from '../src/lib/board-mentions.ts'

const ada: MentionRef = { kind: 'user', id: '8d6f2a14-0c3b-4b9e-9f27-5e1a7c3d9b62', label: 'Ada' }
const bot: MentionRef = { kind: 'agent', id: '9e7a3b25-1d4c-4caf-8a38-6f2b8d4e0c73', label: 'Helper Bot' }

test('an at sign at the start of a word opens a search for what follows it up to the caret', () => {
  assert.deepEqual(findMentionTrigger('hi @ali', 7), { start: 3, query: 'ali' })
  assert.deepEqual(findMentionTrigger('@', 1), { start: 0, query: '' })
  assert.deepEqual(findMentionTrigger('x\n@bo', 5), { start: 2, query: 'bo' })
  assert.deepEqual(findMentionTrigger('@ali and more', 4), { start: 0, query: 'ali' })
})

test('an email address, a finished word or a long run of text opens nothing', () => {
  assert.equal(findMentionTrigger('mail me ada@example.com', 23), null)
  assert.equal(findMentionTrigger('@a b', 4), null)
  assert.equal(findMentionTrigger('hello', 5), null)
  assert.equal(findMentionTrigger('@a@b', 4), null)
  assert.equal(findMentionTrigger(`@${'x'.repeat(101)}`, 102), null)
})

test('choosing a person replaces the typed search with the label and a space, without doubling a space already there', () => {
  assert.deepEqual(insertMention('hi @al', { start: 3, query: 'al' }, 6, 'Ada'), { text: 'hi @Ada ', caret: 8 })
  assert.deepEqual(insertMention('hi @al there', { start: 3, query: 'al' }, 6, 'Ada'), { text: 'hi @Ada there', caret: 8 })
})

test('only people whose exact at-label is still in the text are sent, each once, at most twenty', () => {
  assert.deepEqual(pruneMentions('hello @Ada', [ada, bot]), [ada])
  assert.deepEqual(pruneMentions('@Ada @Helper Bot', [ada, bot, ada]), [ada, bot])
  assert.deepEqual(pruneMentions('hello', [ada]), [])
  const crowd = Array.from({ length: MAX_MENTIONS + 3 }, (_, index): MentionRef => ({ kind: 'user', id: `id-${index}`, label: `P${String(index).padStart(2, '0')}` }))
  const text = crowd.map((person) => `@${person.label}`).join(' ')
  assert.deepEqual(pruneMentions(text, crowd), crowd.slice(0, MAX_MENTIONS))
})

test('the request names each person by kind and id only', () => {
  assert.deepEqual(mentionPayload('@Ada hi', [ada, bot]), [{ kind: 'user', id: ada.id }])
})

test('a resolved mention shows as its own segment; look-alikes, emails and unknown names stay plain text', () => {
  const mentions = [{ kind: 'user' as const, id: ada.id, label: 'Ada' }, { kind: 'agent' as const, id: bot.id, label: 'Helper Bot' }]
  assert.deepEqual(mentionSegments('ping @Ada and @Helper Bot, thanks', mentions), [
    { type: 'text', text: 'ping ' }, { type: 'mention', text: '@Ada', mention: mentions[0] },
    { type: 'text', text: ' and ' }, { type: 'mention', text: '@Helper Bot', mention: mentions[1] },
    { type: 'text', text: ', thanks' },
  ])
  assert.deepEqual(mentionSegments('x@Ada @Adam @bob', mentions), [{ type: 'text', text: 'x@Ada @Adam @bob' }])
  assert.deepEqual(mentionSegments('', mentions), [])
  assert.deepEqual(mentionSegments('@Ada', []), [{ type: 'text', text: '@Ada' }])
})