import assert from 'node:assert/strict'
import { test } from 'node:test'

import { applySideQuestionFrame, isSideQuestion, isSideQuestionRow, openSideQuestions } from '../src/lib/chat/side-question.ts'
import { acceptSubmission } from '../src/lib/chat/transcript.ts'
import type { ChatLine } from '../src/lib/chat/transcript.ts'
import { canonicalMessage, canonicalSession, firstSubmission, secondSubmission } from './socket-fixture.ts'

for (const text of [
  '/btw why?', '/side why?', '/SIDE: why', '/BtW x', '/btw', '/side', '/btw:why', '/btw\nwhy', '/btw@maraclaw why', '/side@bot: why',
  '  \n /btw x', '@bot /btw x', '@bot @other\n/side x', '<at>MaraClaw</at> /btw x', '<@U123ABC> /side x', '<@!456> /btw',
  // Blanks and letter cases as the engine's parser reads them, which JavaScript's `\s` and `/i` do not.
  '/btw\u0085why', '\u001c/btw why', '/\u017fide why', '/s\u0130de why',
]) {
  test(`${JSON.stringify(text)} is a side question`, () => {
    assert.equal(isSideQuestion(text), true)
  })
}

for (const text of [
  '', '   ', 'why?', 'btw x', '/bt', '/btwx', '/sideways', '/btw,why', '/btw.', '//btw x', 'please /btw x', '@bot', '@bot please /btw x',
  '<at>MaraClaw</at>', '/goal /btw x', '/btw\ufeffwhy', '\ufeff/btw why',
  // A quantifier around the leading alternation would backtrack exponentially on these.
  `${' '.repeat(5_000)}x`, `${'@a '.repeat(5_000)}x`,
]) {
  test(`${JSON.stringify(text.slice(0, 40))} (${text.length} characters) is an ordinary message`, () => {
    assert.equal(isSideQuestion(text), false)
  })
}

test('the parser gives the same answer when it is asked again', () => {
  for (let round = 0; round < 2; round++) {
    assert.equal(isSideQuestion('@bot /btw x'), true)
    assert.equal(isSideQuestion('@bot x'), false)
  }
})

test('a row belongs to a side question by its identity, or as a plain user row that asks one', () => {
  const plain: ChatLine = { role: 'user', content: '/btw why?' }
  assert.equal(isSideQuestionRow(plain), true)
  assert.equal(isSideQuestionRow({ ...plain, attachments: [] }), true)
  assert.equal(isSideQuestionRow({ ...plain, attachments: [{ path: 'uploads/a.txt', name: 'a.txt' }] }), false)
  assert.equal(isSideQuestionRow({ ...plain, content: '/btw look [image_data:abc]' }), false)
  assert.equal(isSideQuestionRow({ role: 'assistant', content: '/btw why?' }), false)
  assert.equal(isSideQuestionRow({ role: 'assistant', content: 'Side question: why?', side_question_id: 'q' }), true)
  assert.equal(isSideQuestionRow({ role: 'user', content: 'ordinary' }), false)
})

test('outside a web chat only the engine identity makes a row part of a side question', () => {
  assert.equal(isSideQuestionRow({ role: 'user', content: '/btw why?' }, false), false)
  assert.equal(isSideQuestionRow({ role: 'user', content: '/btw why?', side_question_id: 'q' }, false), true)
})

test('a side question stays open until an answer row carries its identity', () => {
  const question: ChatLine = { role: 'user', content: '/btw one', side_question_id: 'one' }
  const second: ChatLine = { role: 'user', content: '/btw two', side_question_id: 'two' }
  const unaccepted: ChatLine = { role: 'user', content: '/btw three', pending: true, client_submission_id: firstSubmission }
  const ordinaryReply: ChatLine = { role: 'assistant', content: 'Main reply' }
  assert.deepEqual([...openSideQuestions([question, second, unaccepted, ordinaryReply])], ['one', 'two'])
  assert.deepEqual([...openSideQuestions([question, second, { role: 'assistant', content: 'A', side_question_id: 'one' }])], ['two'])
})

test('accepting a side question marks its line with its own message id, and an ordinary line stays unmarked', () => {
  const pending: ChatLine = { role: 'user', content: '/btw why?', client_submission_id: firstSubmission, pending: true }
  const receipt = { client_submission_id: firstSubmission, message_id: canonicalMessage }
  assert.equal(acceptSubmission([pending], receipt, true)[0]?.side_question_id, canonicalMessage)
  assert.equal(acceptSubmission([pending], receipt)[0]?.side_question_id, undefined)
})

const asked: ChatLine = { role: 'user', content: '/btw why?', client_submission_id: firstSubmission, pending: true }
const echoFrame = { type: 'done', role: 'user', content: '/btw why?', message_id: canonicalMessage, turn_id: canonicalMessage,
  client_submission_id: firstSubmission, session_id: canonicalSession } as const
const answerFrame = { type: 'done', role: 'assistant', content: 'Side question: why?', message_id: secondSubmission, entry_id: secondSubmission,
  turn_id: secondSubmission, client_submission_id: firstSubmission } as const

test('the echo of a side question marks the line this tab sent instead of adding a second one', () => {
  const lines = applySideQuestionFrame([asked], echoFrame)
  assert.equal(lines?.length, 1)
  assert.equal(lines?.[0]?.message_id, canonicalMessage)
  assert.equal(lines?.[0]?.side_question_id, canonicalMessage)
  assert.equal(lines?.[0]?.pending, false)
})

test('the echo of a side question asked elsewhere adds its row', () => {
  assert.deepEqual(applySideQuestionFrame([], echoFrame), [{ role: 'user', content: '/btw why?', message_id: canonicalMessage,
    client_submission_id: firstSubmission, side_question_id: canonicalMessage }])
})

test('the answer is added once, under the identity of the question it answers', () => {
  const question = acceptSubmission([asked], { client_submission_id: firstSubmission, message_id: canonicalMessage }, true)
  const lines = applySideQuestionFrame(question, answerFrame) ?? []
  assert.deepEqual(lines.at(-1), { role: 'assistant', content: 'Side question: why?', message_id: secondSubmission,
    entry_id: secondSubmission, side_question_id: canonicalMessage })
  assert.equal(applySideQuestionFrame(lines, answerFrame)?.length, 2)
  assert.deepEqual([...openSideQuestions(lines)], [])
})

test('an answer to a question this tab does not hold is still no part of the main turn', () => {
  const [row] = applySideQuestionFrame([], answerFrame) ?? []
  assert.ok(row && isSideQuestionRow(row))
})

test('the frames of an ordinary turn are left to the turn', () => {
  const { turn_id: _turn, ...ordinaryEcho } = echoFrame
  const { client_submission_id: _submission, ...ordinaryReply } = answerFrame
  assert.equal(applySideQuestionFrame([asked], ordinaryEcho), undefined)
  assert.equal(applySideQuestionFrame([asked], { ...echoFrame, turn_id: secondSubmission }), undefined)
  assert.equal(applySideQuestionFrame([asked], ordinaryReply), undefined)
})
