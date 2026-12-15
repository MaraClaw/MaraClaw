import assert from 'node:assert/strict'
import { test } from 'node:test'

import { transferTimeoutMs } from '../src/lib/http.ts'
import { uploadChatFile } from '../src/lib/workspace-api.ts'

const accepted = { filename: 'report.pdf', extracted_text: 'Extracted text', workspace_path: 'uploads/report.pdf' }
const uploadId = '6f9619ff-8b86-4011-b42d-00c04fc964ff'

function captureUpload(context: import('node:test').TestContext) {
  const forms: FormData[] = []
  const deadlines: number[] = []
  context.mock.method(AbortSignal, 'timeout', (milliseconds: number) => {
    deadlines.push(milliseconds)
    return new AbortController().signal
  })
  context.mock.method(globalThis, 'fetch', async (_path: string, init: RequestInit) => {
    assert.ok(init.body instanceof FormData)
    forms.push(init.body)
    return Response.json(accepted)
  })
  return { forms, deadlines }
}

test('Given a staged file, when it is uploaded, then the multipart request carries the file, the agent and the stage identity', async (context) => {
  // Given
  const { forms, deadlines } = captureUpload(context)
  const file = new File(['scanned bytes'], 'report.pdf', { type: 'application/pdf' })
  // When
  const uploaded = await uploadChatFile(file, 'agent-a', uploadId)
  // Then
  assert.deepEqual(uploaded, accepted)
  const [form, ...others] = forms
  assert.ok(form)
  assert.deepEqual(others, [])
  assert.equal(form.get('agent_id'), 'agent-a')
  assert.equal(form.get('upload_id'), uploadId)
  assert.equal(form.get('file') instanceof File && (form.get('file') as File).name, 'report.pdf')
  assert.deepEqual(deadlines, [transferTimeoutMs(file.size)])
})

test('Given one stage pressed twice, when each attempt uploads, then both carry the same identity', async (context) => {
  // Given
  const { forms } = captureUpload(context)
  const file = new File(['scanned bytes'], 'report.pdf')
  // When
  await uploadChatFile(file, 'agent-a', uploadId)
  await uploadChatFile(file, 'agent-a', uploadId)
  // Then
  assert.deepEqual(forms.map((form) => form.get('upload_id')), [uploadId, uploadId])
})
