/** Whether an address is one of the engine's own drawings, which an agent shows until it has an uploaded image. */
export function isBuiltinAvatar(src: string): boolean {
  return src.includes('/avatars/builtin/')
}

/**
 * The avatar address a page may load, or null for initials. The engine serves avatars itself under a root-relative path;
 * anything else (empty, another site, a protocol-relative address) must not make a colleague's browser send a request.
 */
export function avatarPath(src: string | null | undefined): string | null {
  return src !== null && src !== undefined && /^\/(?![/\\])/u.test(src) ? src : null
}
