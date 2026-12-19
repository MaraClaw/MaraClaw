const adminNotificationRoute = /^\/(?:|account|settings|notifications|organization-admissions|admission-approvals(?:\/[a-zA-Z0-9_-]+)?|users(?:\/[a-zA-Z0-9_-]+)?|companies(?:\/[a-zA-Z0-9_-]+)?|search-engine|broadcast|models|tools)(?:[?#][^\s\\]*)?$/

const capacityNotificationRoute = /^\/capacity-(?:payments|orders)\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

const uuidSegment = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
const renewalNotificationRoute = new RegExp(`^/organization-billing/(?:invoices/${uuidSegment}|review/${uuidSegment}/${uuidSegment})$`, 'i')

// The engine links a board mention to the member app (`/app/boards/<board>?ticket=<ticket>`); this console opens it under `/boards`.
const boardNotificationRoute = new RegExp(`^/app/boards/(${uuidSegment})(\\?ticket=${uuidSegment})?$`, 'i')

export function safeNotificationLink(link: string | null): string | null {
  if (link?.startsWith('/app/boards')) {
    const board = boardNotificationRoute.exec(link)
    return board ? `/boards/${board[1]}${board[2] ?? ''}` : null
  }
  if (link?.startsWith('/organization-billing/')) return renewalNotificationRoute.test(link) ? link : null
  if (link?.startsWith('/capacity-')) return capacityNotificationRoute.test(link) ? link : null
  if (link?.startsWith('/agent-deletion-requests')) {
    return /^\/agent-deletion-requests(?:\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?$/i.test(link) ? link : null
  }
  return link !== null && adminNotificationRoute.test(link) &&
    Array.from(link).every((character) => character.charCodeAt(0) > 32 && character.charCodeAt(0) !== 127)
    ? link
    : null
}
