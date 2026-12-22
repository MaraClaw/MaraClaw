import assert from 'node:assert/strict'
import test from 'node:test'

import { CENTERED_CROP, cropSquare, dragCrop } from '../src/lib/avatar-crop.ts'
import { avatarPath } from '../src/lib/avatar-path.ts'

test('only an address on this site is loaded', () => {
  assert.equal(avatarPath('/api/avatars/7d0f'), '/api/avatars/7d0f')
  for (const src of [null, undefined, '', 'https://photos.example/a.png', '//photos.example/a.png', '/\\photos.example/a.png', 'data:image/png;base64,AA==', 'avatars/7d0f']) {
    assert.equal(avatarPath(src), null, String(src))
  }
})

test('the centered crop frames the largest middle square', () => {
  assert.deepEqual(cropSquare({ width: 400, height: 200 }, CENTERED_CROP), { left: 100, top: 0, side: 200 })
  assert.deepEqual(cropSquare({ width: 200, height: 400 }, { zoom: 2, x: 0, y: 100 }), { left: 0, top: 300, side: 100 })
})

test('dragging the image moves the frame the other way and stops at the edges', () => {
  const wide = { width: 400, height: 200 }
  assert.deepEqual(dragCrop(wide, CENTERED_CROP, { x: 0.25, y: 0 }), { zoom: 1, x: 25, y: 50 })
  assert.deepEqual(dragCrop(wide, CENTERED_CROP, { x: -3, y: 0 }), { zoom: 1, x: 100, y: 50 })
  assert.deepEqual(dragCrop(wide, CENTERED_CROP, { x: 3, y: 1 }), { zoom: 1, x: 0, y: 50 }, 'an axis without room stays')
})
