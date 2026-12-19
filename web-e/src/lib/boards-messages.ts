import type { TranslationKey } from './i18n/catalog.ts'
import type { Translate } from './i18n/translation.ts'
import { ApiError, RequestTimeoutError } from './http.ts'
import { boardFailure } from './boards-api.ts'

export type BoardAction = 'load' | 'add-member' | 'remove-member' | 'create-column' | 'rename-column' | 'move-column' | 'delete-column'

const fallbacks = {
  'load': 'Could not load this board. Try again.',
  'add-member': 'Could not add this person. Try again.',
  'remove-member': 'Could not remove this person. Try again.',
  'create-column': 'Could not create the column. Try again.',
  'rename-column': 'Could not rename the column. Try again.',
  'move-column': 'Could not move the column. Try again.',
  'delete-column': 'Could not delete the column. Try again.',
} as const satisfies Record<BoardAction, TranslationKey>

const TIMEOUT = 'The server took too long to respond. Check your connection and try again.' satisfies TranslationKey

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
    case 'invalid_move_target': return translate('Choose another column of this board to move the tickets to.')
    case 'invalid_after_column': return translate('The columns changed while you were working. The list was refreshed; try again.')
    case 'not_found':
      return action === 'remove-member'
        ? translate('This person is no longer on the board.')
        : translate('This board was not found, or you do not have access to it.')
    case 'unknown':
      if (error instanceof ApiError && error.status === 403) return translate('You do not have permission to do this on this board.')
      return translate(fallbacks[action])
  }
}
