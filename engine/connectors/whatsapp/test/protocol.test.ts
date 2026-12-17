import assert from 'node:assert/strict';
import { test } from 'node:test';
import { closedPayload, Frames, MAX_FRAME_BYTES, parentFrame } from '../src/protocol.js';
import { Peer } from '../src/peer.js';
import { command, token } from './support.js';

test('parses a UTF-8 frame when bytes arrive in separate chunks', () => {
  const decoder = new Frames();
  const frame = command({ text: 'hello 한글' });
  const bytes = Buffer.from(JSON.stringify(frame) + '\n');
  const split = bytes.length - 5;
  assert.deepEqual(decoder.push(bytes.subarray(0, split)), []);
  assert.deepEqual(decoder.push(bytes.subarray(split)), [frame]);
});
test('rejects an oversized unterminated frame before parsing', () => {
  const decoder = new Frames();
  decoder.push(Buffer.alloc(MAX_FRAME_BYTES, 32));
  assert.throws(() => decoder.push(Buffer.from('x')));
});
test('rejects oversized terminated frames and malformed UTF-8', () => {
  assert.throws(() => new Frames().push(Buffer.alloc(MAX_FRAME_BYTES + 2, 10).fill(32, 0, MAX_FRAME_BYTES + 1)));
  assert.throws(() => new Frames().push(Buffer.from([0xff, 10])));
});
test('rejects unknown fields, malformed JSON, and unbounded send text', () => {
  assert.equal(parentFrame.safeParse({ ...command(), unexpected: 'secret' }).success, false);
  assert.equal(parentFrame.safeParse(command({ text: 'x'.repeat(4097) })).success, false);
  assert.throws(() => new Frames().push(Buffer.from('{bad}\n')));
});
test('accepts 4096 Unicode code points and rejects 4097', () => {
  assert.equal(parentFrame.safeParse(command({ text: '😀'.repeat(4096) })).success, true);
  assert.equal(parentFrame.safeParse(command({ text: '😀'.repeat(4097) })).success, false);
});
test('rejects a capability mismatch without emitting secret contents', () => {
  const output: string[] = [];
  const peer = new Peer(token, line => output.push(line));
  assert.throws(() => peer.authenticate('different-capability'));
  assert.deepEqual(output, []);
  peer.close();
});
test('rejects unrelated result IDs and bounds outgoing frames', () => {
  const peer = new Peer(token, () => undefined);
  assert.throws(() => peer.result({ type: 'result', id: 'unrelated', token, ok: true, value: null, error: null }));
  assert.throws(() => peer.emit({ type: 'creds_set', creds: 'x'.repeat(MAX_FRAME_BYTES) }));
  peer.close();
});
test('a result carries only the closed vocabulary of auth failure codes, and its ok matches its error', () => {
  const result = (ok: boolean, error: unknown): boolean => parentFrame.safeParse({ type: 'result', id: 'id', token, ok, value: null, error }).success;
  assert.equal(result(true, null), true);
  assert.equal(result(false, 'auth_store_failed'), true);
  assert.equal(result(false, 'auth_read_unavailable'), true);
  assert.equal(result(false, 'store_failed'), false);
  assert.equal(result(false, 'x'.repeat(256)), false);
  assert.equal(result(false, null), false);
  assert.equal(result(true, 'auth_store_failed'), false);
});
test('a closed frame names a failed request only for an auth failure, and only a read can be unavailable', () => {
  const closed = (fields: Record<string, unknown>): boolean => closedPayload.safeParse({ type: 'closed', ...fields }).success;
  const failed = { operation: 'auth_get', request_id: 'request-1' };
  assert.equal(closed({ reason: 'shutdown' }), true);
  assert.equal(closed({ reason: 'auth_store_failed' }), true);
  assert.equal(closed({ reason: 'auth_store_failed', operation: 'creds_set', request_id: 'request-1' }), true);
  assert.equal(closed({ reason: 'auth_read_unavailable', ...failed }), true);
  assert.equal(closed({ reason: 'auth_read_unavailable', operation: 'auth_list_ids', request_id: 'request-1' }), true);
  assert.equal(closed({ reason: 'auth_read_unavailable' }), false);
  assert.equal(closed({ reason: 'auth_read_unavailable', operation: 'auth_set', request_id: 'request-1' }), false);
  assert.equal(closed({ reason: 'auth_read_unavailable', operation: 'creds_set', request_id: 'request-1' }), false);
  assert.equal(closed({ reason: 'auth_store_failed', operation: 'auth_get' }), false);
  assert.equal(closed({ reason: 'auth_store_failed', request_id: 'request-1' }), false);
  assert.equal(closed({ reason: 'logged_out', ...failed }), false);
  assert.equal(closed({ reason: 'auth_read_unavailable', operation: 'auth_peek', request_id: 'request-1' }), false);
  assert.equal(closed({ reason: 'auth_read_unavailable', operation: 'auth_get', request_id: '' }), false);
  assert.equal(closed({ reason: 'auth_read_unavailable', ...failed, extra: 1 }), false);
});
test('the peer refuses to emit a closed frame that breaks that vocabulary', () => {
  const lines: string[] = [];
  const peer = new Peer(token, line => lines.push(line));
  peer.emit({ type: 'closed', reason: 'auth_read_unavailable', operation: 'auth_get', request_id: 'request-1' });
  assert.equal(lines.length, 1);
  assert.throws(() => peer.emit({ type: 'closed', reason: 'auth_read_unavailable', operation: 'auth_set', request_id: 'request-1' }));
  assert.equal(lines.length, 1);
  peer.close();
});