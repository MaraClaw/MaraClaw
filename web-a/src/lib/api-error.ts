export class ApiError extends Error {
  readonly status: number
  readonly detail: unknown
  /** How long a 429 or 503 asked clients to stay away, from its Retry-After header; null when it did not say. */
  readonly retryAfterMs: number | null

  constructor(status: number, detail: unknown, message?: string, retryAfterMs: number | null = null) {
    super(formatApiDetail(message) ?? formatApiDetail(detail) ?? (status >= 500
      ? 'The server is temporarily unavailable. Please try again shortly.'
      : `Request failed (${status})`))
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
    this.retryAfterMs = retryAfterMs
  }
}

export function formatApiDetail(detail: unknown): string | null {
  if (detail == null) return null
  if (typeof detail === 'string') {
    const text = detail.trim()
    return text && text.length <= 500 && !/<[^>]*>|&lt;|&#0*60;|&#x0*3c;/iu.test(text) ? text : null
  }
  if (typeof detail === 'object') {
    const obj = detail as Record<string, unknown>
    if (typeof obj.message === 'string') return formatApiDetail(obj.message)
    if (typeof obj.detail === 'string') return formatApiDetail(obj.detail)
    if (Array.isArray(obj.detail)) {
      return formatApiDetail(obj.detail
        .map((item) => {
          if (typeof item === 'string') return formatApiDetail(item)
          if (item && typeof item === 'object' && 'msg' in item) {
            return formatApiDetail(item.msg)
          }
          return null
        })
        .filter(Boolean)
        .join(' '))
    }
  }
  return null
}
