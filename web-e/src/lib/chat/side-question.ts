import type { DoneEvent } from '../engine-contracts.generated.ts'
import type { ChatMessage } from './message.ts'
import { acceptSubmission, appendCompletion, type ChatLine } from './transcript.ts'

// The engine's parser, mirrored. `SPACE` is Python's `\s`, which unlike JavaScript's holds U+001C-U+001F and U+0085 and
// not U+FEFF; `side` also takes the two letters Python folds onto `s` and `i`.
const SPACE = String.raw`\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000`
// Leading blanks and mentions are taken one per iteration: a quantifier around these overlapping alternatives
// backtracks exponentially on a long run.
const LEADING = new RegExp(String.raw`[${SPACE}]+|<at>[^<>]*</at>|<@!?[A-Za-z0-9]+>|@[^${SPACE}]+`, 'uy')
const COMMAND = new RegExp(String.raw`/(?:btw|s[i\u0130\u0131]de)(?:@[^${SPACE}:@]+)?(?=[${SPACE}:]|$)`, 'iuy')

export function isSideQuestion(text: string): boolean {
  let position = 0
  LEADING.lastIndex = 0
  while (LEADING.test(text)) position = LEADING.lastIndex
  COMMAND.lastIndex = position
  return COMMAND.test(text)
}

/**
 * Whether a row belongs to a side question, which runs beside the main turn and says nothing about it. The engine names
 * such rows with `side_question_id`; a user row not named yet is one when it asks, but only a web chat takes `/btw` so.
 */
export function isSideQuestionRow(
  row: Pick<ChatMessage, 'role' | 'content' | 'attachments' | 'side_question_id'>,
  webChat = true,
): boolean {
  if (row.side_question_id !== undefined) return true
  return webChat && row.role === 'user' && !row.attachments?.length && !row.content.includes('[image_data:')
    && isSideQuestion(row.content)
}

/** The identities of the side questions held that no answer row carries yet. */
export function openSideQuestions(rows: readonly ChatMessage[]): ReadonlySet<string> {
  const open = new Set<string>()
  for (const row of rows) if (row.role === 'user' && row.side_question_id !== undefined) open.add(row.side_question_id)
  for (const row of rows) if (row.role === 'assistant' && row.side_question_id !== undefined) open.delete(row.side_question_id)
  return open
}

/**
 * The transcript after a `done` frame of a side question, or `undefined` for a frame of an ordinary turn. The echo of
 * the question is its own turn; its answer is the only assistant frame that names a submission.
 */
export function applySideQuestionFrame(lines: readonly ChatLine[], frame: DoneEvent): ChatLine[] | undefined {
  const { client_submission_id, message_id, entry_id } = frame
  if (!client_submission_id || !message_id) return
  const question = lines.find((line) => line.role === 'user' && line.client_submission_id === client_submission_id)
  const content = frame.content ?? ''
  if (frame.role === 'user') {
    if (frame.turn_id !== message_id) return
    return question
      ? acceptSubmission(lines, { client_submission_id, message_id }, true)
      : appendCompletion(lines, { role: 'user', content, message_id, client_submission_id, side_question_id: message_id })
  }
  if (frame.role !== 'assistant') return
  return appendCompletion(lines, { role: 'assistant', content, message_id, ...(entry_id ? { entry_id } : {}),
    // Until history names the question, the submission id still keeps the answer out of the main turn.
    side_question_id: question?.message_id ?? client_submission_id })
}
