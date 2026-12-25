/** Scrolls a navigation rail just far enough to show its current item whole; the page around it stays put. */
export function revealInRail(rail: HTMLElement | null, currentItem: string) {
  const item = rail?.querySelector(currentItem)
  if (!rail || !item || rail.clientWidth === 0) return
  const bounds = rail.getBoundingClientRect()
  const target = item.getBoundingClientRect()
  rail.scrollLeft += Math.max(0, target.right - bounds.right) + Math.min(0, target.left - bounds.left)
  rail.scrollTop += Math.max(0, target.bottom - bounds.bottom) + Math.min(0, target.top - bounds.top)
}
