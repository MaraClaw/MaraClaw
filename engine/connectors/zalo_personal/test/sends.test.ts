import assert from 'node:assert/strict';
import { test } from 'node:test';
import { LEDGER_LIMIT, LEDGER_RESERVE, Sends } from '../src/sends.js';
import type { SendCommand, SendResult } from '../src/protocol.js';

const command: SendCommand = { type: 'send', id: 's', token: 't', command_id: 'c', thread_id: '123', text: 'hello' };
test('undispatched sends reject and a replay cannot become dispatchable', () => {
  const results: SendResult[] = [];
  let dispatched = 0;
  const sends = new Sends(result => results.push(result), async () => { dispatched++; return '999'; });
  sends.receive(command);
  sends.open();
  sends.receive(command);
  sends.close();
  assert.equal(dispatched, 0);
  assert.deepEqual(results.map(result => result.outcome), ['rejected', 'rejected']);
});
test('pending duplicate commands dispatch once and conflicting replays fail closed', () => {
  const pending = Promise.withResolvers<string | null>();
  const results: SendResult[] = [];
  let dispatched = 0;
  const sends = new Sends(result => results.push(result), () => { dispatched++; return pending.promise; });
  sends.open();
  sends.receive(command);
  sends.receive({ ...command, id: 'new-envelope-id' });
  assert.throws(() => sends.receive({ ...command, text: 'changed' }), { reason: 'protocol_error' });
  sends.close();
  pending.resolve('late-ack');
  assert.equal(dispatched, 1);
  assert.deepEqual(results, [{ type: 'send_result', command_id: 'c', message_id: '', outcome: 'uncertain' }]);
});
test('send deadline marks uncertain and a late provider ack cannot change the result', async context => {
  context.mock.timers.enable({ apis: ['setTimeout'] });
  const pending = Promise.withResolvers<string | null>();
  const results: SendResult[] = [];
  const sends = new Sends(result => results.push(result), () => pending.promise);
  sends.open();
  sends.receive(command);
  context.mock.timers.tick(15_000);
  pending.resolve('late-ack');
  await pending.promise;
  sends.receive(command);
  assert.deepEqual(results.map(result => result.outcome), ['uncertain', 'uncertain']);
  sends.close();
});
test('in-flight budget rejects excess sends without dispatch and command history stays bounded', () => {
  const results: SendResult[] = [];
  let dispatched = 0;
  const pending = Promise.withResolvers<string | null>();
  const sends = new Sends(result => results.push(result), () => { dispatched++; return pending.promise; });
  sends.open();
  for (let i = 0; i < 33; i++) sends.receive({ ...command, command_id: String(i) });
  assert.equal(dispatched, 32);
  assert.equal(results[0]?.outcome, 'rejected');
  sends.close();
  pending.resolve(null);
  for (let i = 33; i < 10_000; i++) sends.receive({ ...command, command_id: String(i) });
  results.length = 0;
  sends.receive({ ...command, command_id: 'over-budget' });
  assert.deepEqual(results, [{ type: 'send_result', command_id: 'over-budget', message_id: '', outcome: 'rejected' }]);
  sends.receive({ ...command, command_id: '0' });
  assert.deepEqual(results.at(-1), { type: 'send_result', command_id: '0', message_id: '', outcome: 'uncertain' });
  assert.equal(dispatched, 32);
});
test('SDK calls remain in flight after receipt timeout until their promises settle', async context => {
  context.mock.timers.enable({ apis: ['setTimeout'] });
  const results: SendResult[] = [];
  let dispatched = 0;
  const pending = Promise.withResolvers<string | null>();
  const sends = new Sends(result => results.push(result), () => { dispatched++; return pending.promise; });
  sends.open();
  for (let i = 0; i < 32; i++) sends.receive({ ...command, command_id: String(i) });
  context.mock.timers.tick(15_000);
  assert.equal(results.filter(result => result.outcome === 'uncertain').length, 32);
  sends.receive({ ...command, command_id: 'after-timeout' });
  assert.equal(dispatched, 32);
  assert.equal(results.at(-1)?.outcome, 'rejected');
  pending.resolve('late-ack');
  await pending.promise;
  sends.receive({ ...command, command_id: 'after-settlement' });
  assert.equal(dispatched, 33);
  sends.close();
});
const file = { transfer_id: 't', filename: 'a.pdf', kind: 'file', size: 1, sha256: 'a'.repeat(64) } as const;
const acknowledged = (): Promise<string | null> => Promise.resolve('sdk-ack');
test('capacity is signalled once before the ledger fills and every command stays answerable through the last slot', async () => {
  const results: SendResult[] = [];
  const signals: number[] = [];
  let admitted = 0;
  const sends = new Sends(result => results.push(result), acknowledged, () => signals.push(admitted));
  sends.open();
  for (admitted = 1; admitted <= LEDGER_LIMIT; admitted++) {
    sends.receive({ ...command, command_id: String(admitted) });
    await Promise.resolve();
  }
  assert.deepEqual(signals, [LEDGER_LIMIT - LEDGER_RESERVE]);
  assert.equal(sends.retiring, true);
  assert.equal(results.length, LEDGER_LIMIT);
  assert.equal(results.every(result => result.outcome === 'accepted'), true);
  sends.receive({ ...command, command_id: '1' });
  sends.receive({ ...command, command_id: String(LEDGER_LIMIT) });
  assert.deepEqual(results.slice(-2).map(result => result.command_id), ['1', String(LEDGER_LIMIT)]);
  assert.equal(signals.length, 1);
  sends.receive({ ...command, command_id: 'one-too-many' });
  assert.deepEqual(results.at(-1), { type: 'send_result', command_id: 'one-too-many', message_id: '', outcome: 'rejected' });
  sends.receive({ ...command, command_id: '1' });
  assert.deepEqual(results.at(-1), { type: 'send_result', command_id: '1', message_id: 'sdk-ack', outcome: 'accepted' });
  sends.close();
});
test('the last slot serves a repeated command and a pending file transfer while a newcomer is refused', async context => {
  context.mock.timers.enable({ apis: ['setTimeout'] });
  const results: SendResult[] = [];
  const transfer = Promise.withResolvers<string | null>();
  const sends = new Sends(result => results.push(result), request => request.attachment ? transfer.promise : acknowledged(), () => undefined);
  sends.open();
  for (let id = 1; id <= LEDGER_LIMIT - 2; id++) {
    sends.receive({ ...command, command_id: String(id) });
    await Promise.resolve();
  }
  results.length = 0;
  const upload = { ...command, command_id: 'upload', text: '', attachment: file };
  sends.receive(upload);
  sends.receive({ ...command, command_id: 'last' });
  sends.receive(upload);
  sends.receive({ ...command, command_id: 'newcomer' });
  await Promise.resolve();
  context.mock.timers.tick(15_000);
  sends.receive(upload);
  assert.deepEqual(results.map(result => `${result.command_id}:${result.outcome}`), ['newcomer:rejected', 'last:accepted']);
  transfer.resolve('file-ack');
  await transfer.promise;
  sends.receive(upload);
  assert.deepEqual(results.map(result => `${result.command_id}:${result.outcome}`),
    ['newcomer:rejected', 'last:accepted', 'upload:accepted', 'upload:accepted']);
  sends.close();
});
test('a drain with a send still in flight is not idle until that send has its result', async () => {
  const results: SendResult[] = [];
  const pending = Promise.withResolvers<string | null>();
  const sends = new Sends(result => results.push(result), request => request.command_id === 'slow' ? pending.promise : acknowledged(), () => undefined);
  sends.open();
  for (let id = 1; id < LEDGER_LIMIT - LEDGER_RESERVE; id++) {
    sends.receive({ ...command, command_id: String(id) });
    await Promise.resolve();
  }
  assert.deepEqual([sends.retiring, sends.idle], [false, true]);
  sends.receive({ ...command, command_id: 'slow' });
  assert.deepEqual([sends.retiring, sends.idle], [true, false]);
  pending.resolve('late-ack');
  await pending.promise;
  assert.deepEqual([sends.retiring, sends.idle], [true, true]);
  assert.equal(results.at(-1)?.outcome, 'accepted');
  sends.close();
});
