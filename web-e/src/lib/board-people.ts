import type { BoardAccess } from './boards-api.ts'
import { canManageBoard } from './boards-query.ts'

/** The letters shown in place of a photo: the first letter of the first and last word, or the first two of a single word. */
export function personInitials(name: string): string {
  const words = name.trim().split(/\s+/u).filter((word) => word !== '')
  const first = words[0]
  const last = words.at(-1)
  if (first === undefined || last === undefined) return '?'
  const letters = words.length === 1 ? [...first].slice(0, 2) : [...first].slice(0, 1).concat([...last].slice(0, 1))
  return letters.join('').toLocaleUpperCase()
}

/** Board and organization admins delete any ticket; a member only the ones they wrote. The engine still has the last word. */
export function canDeleteTicket(access: BoardAccess, userId: string | null, authorId: string | null): boolean {
  return canManageBoard(access) || (userId !== null && authorId === userId)
}

type CommentAuthor = { readonly author_kind: 'user' | 'agent'; readonly author_user_id: string | null }

const isAuthor = (comment: CommentAuthor, userId: string | null) => comment.author_kind === 'user' && userId !== null && comment.author_user_id === userId

export function canEditComment(comment: CommentAuthor, userId: string | null): boolean {
  return isAuthor(comment, userId)
}

export function canDeleteComment(access: BoardAccess, comment: CommentAuthor, userId: string | null): boolean {
  return canManageBoard(access) || isAuthor(comment, userId)
}
