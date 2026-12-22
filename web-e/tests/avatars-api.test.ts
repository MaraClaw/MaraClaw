import assert from 'node:assert/strict'
import { test } from 'node:test'
import { ZodError } from 'zod'

import { authSession } from '../src/lib/auth-session.ts'
import { chooseAgentAvatar, chooseMyAvatar, removeAgentAvatar, removeMyAvatar, uploadAgentAvatar, uploadMyAvatar } from '../src/lib/avatars-api.ts'
import { AgentAvatar, UserAvatar } from '../src/lib/engine-contracts.generated.ts'
import { ApiError, transferTimeoutMs } from '../src/lib/http.ts'

const agentId = '22222222-2222-4222-8222-222222222222'
const stored = { avatar_url: '/api/avatars/7d0f6b52-8d2c-4a35-9f0e-3b2a1c5d6e7f' }

function answer(context: import('node:test').TestContext, body: unknown, status = 200) {
  const requests: { readonly path: string; readonly method: string | undefined; readonly file: FormDataEntryValue | null; readonly json?: unknown }[] = []
  const deadlines: number[] = []
  context.mock.method(AbortSignal, 'timeout', (milliseconds: number) => {
    deadlines.push(milliseconds)
    return new AbortController().signal
  })
  context.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    requests.push({
      path, method: init.method, file: init.body instanceof FormData ? init.body.get('file') : null,
      ...(typeof init.body === 'string' ? { json: JSON.parse(init.body) } : {}),
    })
    return Response.json(body, { status })
  })
  return { requests, deadlines }
}

for (const { path, upload } of [
  { path: '/api/avatars/me', upload: (image: Blob) => uploadMyAvatar(image, authSession.capture()) },
  { path: `/api/avatars/agents/${agentId}`, upload: (image: Blob) => uploadAgentAvatar(agentId, image) },
]) {
  test(`Given a positioned image, when it is uploaded to ${path}, then it is a named file under a deadline sized for it`, async (context) => {
    // Given
    const { requests, deadlines } = answer(context, stored)
    const image = new Blob([new Uint8Array(200_000)], { type: 'image/webp' })
    // When
    const saved = await upload(image)
    // Then
    assert.deepEqual(saved, stored)
    const [request, ...others] = requests
    assert.ok(request?.file instanceof File)
    assert.deepEqual(others, [])
    assert.deepEqual([request.path, request.method], [path, 'PUT'])
    assert.notEqual(request.file.name, '')
    assert.deepEqual([request.file.size, request.file.type], [image.size, 'image/webp'])
    assert.deepEqual(deadlines, [transferTimeoutMs(image.size)])
  })
}

test('Given a stored image, when it is removed, then each owner has its own bodyless DELETE', async (context) => {
  // Given
  const { requests } = answer(context, { avatar_url: '/api/avatars/builtin/sun' })
  // When
  const removed = [await removeMyAvatar(authSession.capture()), await removeAgentAvatar(agentId)]
  // Then
  assert.deepEqual(removed, [{ avatar_url: '/api/avatars/builtin/sun' }, { avatar_url: '/api/avatars/builtin/sun' }])
  assert.deepEqual(requests, [
    { path: '/api/avatars/me', method: 'DELETE', file: null },
    { path: `/api/avatars/agents/${agentId}`, method: 'DELETE', file: null },
  ])
})

test('Given an agent and a member, when a built-in avatar is chosen, then its name is sent and the stored address comes back', async (context) => {
  // Given
  const { requests } = answer(context, { avatar_url: '/api/avatars/builtin/owl' })
  // When
  const chosen = [await chooseAgentAvatar(agentId, AgentAvatar.OWL), await chooseMyAvatar(UserAvatar.ROCKET, authSession.capture())]
  // Then
  assert.deepEqual(chosen, [{ avatar_url: '/api/avatars/builtin/owl' }, { avatar_url: '/api/avatars/builtin/owl' }])
  assert.deepEqual(requests, [
    { path: `/api/avatars/agents/${agentId}/builtin`, method: 'PUT', file: null, json: { name: 'owl' } },
    { path: '/api/avatars/me/builtin', method: 'PUT', file: null, json: { name: 'rocket' } },
  ])
})

test('Given the engine refuses the image, when it is uploaded, then the refusal reaches the caller', async (context) => {
  // Given
  answer(context, { detail: 'The image is too large.' }, 413)
  // When / Then
  await assert.rejects(uploadAgentAvatar(agentId, new Blob(['x'])), (error) => error instanceof ApiError && error.detail === 'The image is too large.')
})

test('Given an answer without the stored address, when an image is uploaded, then it is not read as saved', async (context) => {
  // Given
  answer(context, { ok: true })
  // When / Then
  await assert.rejects(uploadAgentAvatar(agentId, new Blob(['x'])), ZodError)
})
