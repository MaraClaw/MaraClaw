import type { KeyboardEvent as ReactKeyboardEvent } from 'react'

const MARK = 'data-escape-cancels'

/** Marks an inline form or confirmation inside the settings Sheet whose Escape cancels it instead of closing the Sheet. */
export const escapeCancelsMark = { [MARK]: '' }

/**
 * The marked element's `onKeyDown`: Escape cancels the form, and only the next Escape closes the Sheet. Keys from a
 * portalled popup (an open select list) reach it through React's tree but are not inside the element, so they are left
 * to that popup.
 */
export function cancelOnEscape(event: ReactKeyboardEvent<HTMLElement>, onCancel: () => void) {
  if (event.key === 'Escape' && event.target instanceof Node && event.currentTarget.contains(event.target)) onCancel()
}

/** The Sheet's `onEscapeKeyDown`: keep it open while the key came from inside a marked form. */
export function keepSheetOpenInForm(event: KeyboardEvent) {
  if (event.target instanceof Element && event.target.closest(`[${MARK}]`)) event.preventDefault()
}
