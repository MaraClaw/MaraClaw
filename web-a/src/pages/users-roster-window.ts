/** Rows kept mounted above and below the visible part of the windowed Company users roster. */
export const rosterOverscan = 4

/** The window's row indexes plus pinned rows, unique and sorted so DOM order stays list order. */
export function withPinnedRows(indexes: readonly number[], pinned: readonly number[], count: number) {
  return [...new Set([...indexes, ...pinned])].filter((index) => index >= 0 && index < count).sort((a, b) => a - b)
}

/**
 * How far `scroller` must move so `card` sits `offset` px from the viewport top again, as when the user left it,
 * limited to the scroll range. When the scroller's viewport has shrunk so that the card would lie outside it at that
 * offset, the card is brought fully into view instead (top-aligned when taller than the viewport). 0 once it is there
 * or the scroller cannot move further.
 */
export function anchorDelta(card: Element, offset: number, scroller: HTMLElement) {
  const box = card.getBoundingClientRect()
  const view = scroller.getBoundingClientRect()
  const top = offset < view.bottom && offset + box.height > view.top
    ? offset
    : Math.min(Math.max(offset, view.top), Math.max(view.top, view.bottom - box.height))
  const max = scroller.scrollHeight - scroller.clientHeight
  const target = Math.min(Math.max(scroller.scrollTop + box.top - top, 0), max)
  const delta = target - scroller.scrollTop
  return Math.abs(delta) < 1 ? 0 : delta
}
