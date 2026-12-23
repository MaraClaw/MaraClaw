import type { FocusEvent } from 'react'

/**
 * A select's `onBlur` inside a dialog. The app's select lets go of focus after a pick made with the pointer, which would
 * drop the keyboard on whatever holds the select; it takes focus back.
 */
export function holdSelectFocus(event: FocusEvent<HTMLSelectElement>) {
  const field = event.currentTarget
  if (event.relatedTarget === null) queueMicrotask(() => { if (document.activeElement?.contains(field)) field.focus({ preventScroll: true }) })
}
