/** Each row once, first copy wins: a page boundary can repeat a row when rows move between reads. */
export function distinctById<Item extends { readonly id: string }>(pages: readonly { readonly items: readonly Item[] }[] | undefined): Item[] {
  const seen = new Set<string>()
  return (pages ?? []).flatMap((page) => page.items.filter((item) => {
    if (seen.has(item.id)) return false
    seen.add(item.id)
    return true
  }))
}
