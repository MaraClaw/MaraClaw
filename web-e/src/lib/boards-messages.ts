import type { TranslationKey } from './i18n/catalog.ts'
import type { Translate } from './i18n/translation.ts'
import { ApiError, RequestTimeoutError } from './http.ts'
import { MAX_MENTIONS } from './board-mentions.ts'
import { boardFailure } from './boards-api.ts'

export type BoardAction =
  | 'load' | 'add-member' | 'remove-member' | 'create-column' | 'rename-column' | 'move-column' | 'delete-column'
  | 'load-tickets' | 'create-ticket' | 'move-ticket' | 'update-ticket' | 'delete-ticket' | 'load-ticket'
  | 'load-comments' | 'add-comment' | 'edit-comment' | 'delete-comment' | 'search-people'

const fallbacks = {
  'load': 'Could not load this board. Try again.',
  'add-member': 'Could not add this person. Try again.',
  'remove-member': 'Could not remove this person. Try again.',
  'create-column': 'Could not create the column. Try again.',
  'rename-column': 'Could not rename the column. Try again.',
  'move-column': 'Could not move the column. Try again.',
  'delete-column': 'Could not delete the column. Try again.',
  'load-tickets': 'Could not load the tickets. Try again.',
  'create-ticket': 'Could not add the ticket. Try again.',
  'move-ticket': 'Could not move the ticket. It is back where it was.',
  'update-ticket': 'Could not save the ticket. Try again.',
  'delete-ticket': 'Could not delete the ticket. Try again.',
  'load-ticket': 'Could not load this ticket. Try again.',
  'load-comments': 'Could not load the comments. Try again.',
  'add-comment': 'Could not post the comment. Try again.',
  'edit-comment': 'Could not save the comment. Try again.',
  'delete-comment': 'Could not delete the comment. Try again.',
  'search-people': 'Could not search for people. Try again.',
} as const satisfies Record<BoardAction, TranslationKey>

const TIMEOUT = 'The server took too long to respond. Check your connection and try again.' satisfies TranslationKey

function missingMessage(action: BoardAction, translate: Translate): string {
  switch (action) {
    case 'remove-member': return translate('This person is no longer on the board.')
    case 'load-ticket': case 'update-ticket': case 'delete-ticket': case 'move-ticket': case 'add-comment': case 'load-comments':
      return translate('This ticket was not found. It may have been deleted.')
    case 'edit-comment': case 'delete-comment': return translate('This comment was not found. It may have been deleted.')
    default: return translate('This board was not found, or you do not have access to it.')
  }
}

/** What to tell the person about a failed board request: the engine's typed refusal in their language, else the action's own sentence. */
export function boardFailureMessage(error: unknown, action: BoardAction, translate: Translate): string {
  if (error instanceof RequestTimeoutError) return translate(TIMEOUT)
  const failure = boardFailure(error)
  switch (failure.code) {
    case 'boards_disabled': return translate('Boards are turned off for your organization.')
    case 'platform_admin_no_content': return translate('Platform administrators cannot open board content.')
    case 'invalid_board_user': return translate('This person cannot be added to the board. They may be inactive or no longer in your organization.')
    case 'board_member_limit_reached': return translate('This board already has {limit} people, the most it can hold.', { limit: failure.limit })
    case 'board_admin_protected': return translate('Only an organization admin can remove a board admin.')
    case 'column_limit_reached': return translate('A board can have at most {limit} columns.', { limit: failure.limit })
    case 'column_name_taken': return translate('A column with this name already exists. Choose another name.')
    case 'column_not_empty': return translate('This column still has tickets. Choose a column to move them to.')
    case 'invalid_move_target':
      return action === 'move-ticket'
        ? translate('This column no longer exists. The board was refreshed.')
        : translate('Choose another column of this board to move the tickets to.')
    case 'invalid_after_column': return translate('The columns changed while you were working. The list was refreshed; try again.')
    case 'ticket_limit_reached': return translate('This board already has {limit} tickets, the most it can hold.', { limit: failure.limit })
    case 'ticket_id_taken': return translate('This ticket could not be created. Refresh the board and try again.')
    case 'comment_id_taken': return translate('This comment could not be posted. Try again.')
    case 'position_conflict': return translate('The column changed while the ticket was placed. Try again.')
    case 'ticket_version_conflict': return translate('Someone else changed this ticket. The latest version is shown.')
    case 'invalid_assignee': return translate('This person cannot be assigned. They may be inactive or no longer on the board.')
    case 'invalid_column': return translate('This column no longer exists. The board was refreshed.')
    case 'invalid_after_ticket': return translate('The tickets changed while you were working. The board was refreshed; try again.')
    case 'invalid_mention': return translate('A mentioned person or agent cannot be reached from this board. Remove the mention and try again.')
    case 'too_many_mentions': return translate('A text can mention at most {limit} people.', { limit: MAX_MENTIONS })
    case 'not_found': return missingMessage(action, translate)
    case 'unknown':
      if (error instanceof ApiError && error.status === 403) return translate('You do not have permission to do this on this board.')
      return translate(fallbacks[action])
  }
}
