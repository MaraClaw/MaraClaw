import { ApiError } from './http.ts'

export function renewalAccessRefused(error: unknown): boolean {
  return error instanceof ApiError && [401, 403, 404].includes(error.status)
}

export function renewalErrorKey(error: unknown) {
  if (!(error instanceof ApiError)) return 'Could not reach billing. Check your connection and try again.'
  if (error.status === 413) return 'This file is larger than 10 MiB. Choose a smaller file.'
  if (error.status === 401) return 'Your session ended. Sign in again.'
  const detail = error.detail
  if (typeof detail === 'object' && detail !== null) {
    if ('must_change_password' in detail && detail.must_change_password === true) {
      return 'Change your password to open the rest of the console'
    }
    if ('code' in detail) {
      switch (detail.code) {
        case 'not_found': return 'This billing item is unavailable or you do not have access.'
        case 'forbidden': return 'This billing item is unavailable or you do not have access.'
        case 'conflict': return 'The invoice or latest receipt changed. Check the refreshed details before trying again.'
        case 'invalid_input': return 'Check the receipt or review note and try again.'
        case 'too_large': return 'This file is larger than 10 MiB. Choose a smaller file.'
        case 'unsupported_type': return 'Choose a PNG, JPEG, WebP or PDF file.'
        case 'unavailable': return 'Billing is temporarily unavailable. Try again.'
      }
    }
  }
  if (renewalAccessRefused(error)) return 'This billing item is unavailable or you do not have access.'
  if (error.status === 415) return 'Choose a PNG, JPEG, WebP or PDF file.'
  if (error.status === 409) return 'The invoice or latest receipt changed. Check the refreshed details before trying again.'
  if (error.status === 422) return 'Check the receipt or review note and try again.'
  return 'Billing is temporarily unavailable. Try again.'
}
