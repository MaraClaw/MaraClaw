/** Where a notification opens in the member app: the engine stores Clawbook links without the `/app` prefix, every other link as it is. */
export function memberLink(link?: string | null): string | null {
  if (!link) return null
  if (link.startsWith('/clawbook')) return `/app${link}`
  return link
}
