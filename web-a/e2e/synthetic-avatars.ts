import type { Request } from '@playwright/test'

/** A valid 6x4 PNG: the editor decodes it with `createImageBitmap`, which refuses a file with a wrong checksum. */
export const picture = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAYAAAAECAIAAAAiZtkUAAAAEUlEQVR42mOQ9buBhhjIFQIAbbAeSWsaAUkAAAAASUVORK5CYII=', 'base64')
/** One of the engine's own drawings, which it always serves. */
export const builtinAddress = (name: string) => `/api/avatars/builtin/${name}`
export const avatarAddress = (n: number) => `/api/avatars/d${String(n).padStart(7, '0')}-0000-4000-8000-000000000000`

/**
 * The avatar routes. `images` are the uploaded pictures that answer (any other address is a 404), `reads` lists the
 * image requests and `writes` the changes; `refuse` answers the next changes with that error until it is null again.
 */
export function syntheticAvatars(images: readonly string[] = []) {
  return {
    images: new Set(images),
    reads: [] as string[],
    writes: [] as { method: string; path: string; type: string | undefined }[],
    refuse: null as { status: number; detail: string } | null,
  }
}
export type SyntheticAvatars = ReturnType<typeof syntheticAvatars>
type Owner = { readonly id: string; avatar_url?: string | null }

/** A new picture gets a new address and the replaced one stops answering; a removal brings a built-in one back, as in the engine. */
export function avatarsReply(state: SyntheticAvatars, request: Request, path: string, viewer: Owner, others: readonly Owner[]) {
  const method = request.method()
  if (method === 'GET') {
    state.reads.push(path)
    return state.images.has(path) || path.startsWith(builtinAddress('')) ? { contentType: 'image/png', body: picture } : { status: 404, json: { detail: 'Image not found' } }
  }
  const target = /^\/api\/avatars\/(?:me|users\/([^/]+))(\/builtin)?$/.exec(path)
  if (!target || (method !== 'PUT' && method !== 'DELETE')) return null
  state.writes.push({ method, path, type: request.headers()['content-type']?.split(';')[0] })
  if (state.refuse) return { status: state.refuse.status, json: { detail: state.refuse.detail } }
  const uploaded = method === 'PUT' && !target[2]
  const address = uploaded ? avatarAddress(1000 + state.writes.length) : builtinAddress(target[2] ? String(request.postDataJSON()['name']) : 'sun')
  for (const owner of [viewer, ...others].filter((item) => item.id === (target[1] ?? viewer.id))) {
    if (owner.avatar_url) state.images.delete(owner.avatar_url)
    owner.avatar_url = address
  }
  if (uploaded) state.images.add(address)
  return { json: { avatar_url: address } }
}