import { useEffect, useState } from 'react'

/** How long a search box must sit still before its text reaches a query or the URL. */
export const SEARCH_DEBOUNCE_MS = 300

/** `value` once it has held still for `delayMs`. An empty value applies at once, so clearing a box never waits. */
export function useDebouncedValue(value: string, delayMs: number = SEARCH_DEBOUNCE_MS): string {
  const [settled, setSettled] = useState(value)
  useEffect(() => {
    const timer = setTimeout(() => setSettled(value), delayMs)
    return () => clearTimeout(timer)
  }, [value, delayMs])
  // Forget the old text the moment the box empties, so the next word never starts from it.
  if (value === '' && settled !== '') setSettled('')
  return value === '' ? '' : settled
}
