import type { MentionRefIn } from './board-tickets-api.ts'

/** A person picked from the list, kept beside the text so the request can name them by id. */
export type MentionRef = { readonly kind: MentionRefIn['kind']; readonly id: string; readonly label: string }

/** The engine takes no more than this many distinct people per text. */
export const MAX_MENTIONS = 20
const MAX_QUERY_LENGTH = 100

export type MentionTrigger = { readonly start: number; readonly query: string }

/** The at sign the caret is typing after: it must begin a word (an email address does not open the list) and the search is what follows it, with no space. */
export function findMentionTrigger(text: string, caret: number): MentionTrigger | null {
  let start = caret
  while (start > 0 && !/\s/u.test(text.charAt(start - 1))) start -= 1
  const word = text.slice(start, caret)
  if (!word.startsWith('@') || word.indexOf('@', 1) !== -1) return null
  const query = word.slice(1)
  return [...query].length > MAX_QUERY_LENGTH ? null : { start, query }
}

/** Swaps the typed search for `@label `, without doubling a space that already follows the caret. */
export function insertMention(text: string, trigger: MentionTrigger, caret: number, label: string): { readonly text: string; readonly caret: number } {
  const after = text.slice(caret)
  const inserted = `@${label}${/^\s/u.test(after) ? '' : ' '}`
  return { text: text.slice(0, trigger.start) + inserted + after, caret: trigger.start + `@${label} `.length }
}

/** The people whose exact `@label` is still in the text, each once, at most twenty. */
export function pruneMentions(text: string, refs: readonly MentionRef[]): MentionRef[] {
  const seen = new Set<string>()
  const kept: MentionRef[] = []
  for (const ref of refs) {
    const key = `${ref.kind}:${ref.id}`
    if (seen.has(key) || !text.includes(`@${ref.label}`)) continue
    seen.add(key)
    kept.push(ref)
    if (kept.length === MAX_MENTIONS) break
  }
  return kept
}

/** What the request carries: kind and id only. */
export function mentionPayload(text: string, refs: readonly MentionRef[]): MentionRefIn[] {
  return pruneMentions(text, refs).map(({ kind, id }) => ({ kind, id }))
}

export type MentionSegment =
  | { readonly type: 'text'; readonly text: string }
  | { readonly type: 'mention'; readonly text: string; readonly mention: MentionRef }

/** A resolved mention is the exact `@label` of a person the server named, at the start of a word and not running into more letters. Nothing else is read as a mention. */
export function mentionSegments(text: string, mentions: readonly MentionRef[]): MentionSegment[] {
  const labels = [...mentions].sort((left, right) => right.label.length - left.label.length)
  const segments: MentionSegment[] = []
  let plain = ''
  let index = 0
  while (index < text.length) {
    const found = (index === 0 || /\s/u.test(text.charAt(index - 1)))
      ? labels.find((mention) => text.startsWith(`@${mention.label}`, index) && !/[\p{L}\p{N}_@]/u.test(text.charAt(index + mention.label.length + 1)))
      : undefined
    if (found === undefined) {
      plain += text.charAt(index)
      index += 1
      continue
    }
    if (plain !== '') segments.push({ type: 'text', text: plain })
    plain = ''
    segments.push({ type: 'mention', text: `@${found.label}`, mention: found })
    index += found.label.length + 1
  }
  if (plain !== '') segments.push({ type: 'text', text: plain })
  return segments
}
