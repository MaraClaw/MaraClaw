import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { test } from 'node:test';
import type { TestContext } from 'node:test';
import type { ParentAuth } from '../src/auth.js';
import { diagnosticSchema } from '../src/diagnostics.js';
import { notifyText, socketIdentity } from '../src/input.js';
import { workerLimits } from '../src/limits.js';
import { Runtime } from '../src/runtime.js';
import { ControlledTransport, ParentStore, child, command, jid, settle, token } from './support.js';
import type { Frame } from './support.js';
import type { BaileysEventMap } from 'baileys';

test('socket identity rejects a LID without an authoritative PN', () => {
  assert.equal(socketIdentity({ id: '999@lid' }), null);
});

test('socket identity uses a normalized PN with an optional LID', () => {
  assert.deepEqual(socketIdentity({ id: '15550001:2@s.whatsapp.net' }),
    { type: 'identity', account_id: '15550001@s.whatsapp.net', pn_jid: '15550001@s.whatsapp.net', lid_jid: null });
  assert.deepEqual(socketIdentity({ id: '999@lid', phoneNumber: '15550001@s.whatsapp.net' }),
    { type: 'identity', account_id: '15550001@s.whatsapp.net', pn_jid: '15550001@s.whatsapp.net', lid_jid: '999@lid' });
});

test('only live self-chat messages are emitted, including fromMe false and non-BMP text', () => {
  const socket = new ControlledTransport();
  const identity = socketIdentity(socket.user);
  const message = { key: { id: 'one', remoteJid: '15551234567@s.whatsapp.net', fromMe: false },
    messageTimestamp: 123, message: { conversation: '😀'.repeat(4096) } };
  const event: BaileysEventMap['messages.upsert'] = { type: 'notify', messages: [message] };
  assert.equal(notifyText(event, identity)[0]?.type, 'message');
  assert.deepEqual(notifyText({ ...event, type: 'append' }, identity), []);
  assert.deepEqual(notifyText({ ...event, type: 'append', requestId: 'history' }, identity), []);
  // The SDK emits a phone-recovered live text as notify with a request ID (see sdk-recovery.test.ts).
  assert.equal(notifyText({ ...event, requestId: 'recovered' }, identity)[0]?.type, 'message');
  assert.deepEqual(notifyText({ ...event, messages: [{ ...message, key: { ...message.key, remoteJid: '123@s.whatsapp.net' } }] }, identity), []);
  assert.deepEqual(notifyText({ ...event, messages: [{ ...message, message: { conversation: '😀'.repeat(4097) } }] }, identity), []);
});

test('failed credential commit closes runtime before transport opens', async () => {
  const store = new ParentStore();
  store.accept = false;
  let opened = 0;
  let exited = 0;
  const runtime = new Runtime({ factory: () => { opened++; return new ControlledTransport(); },
    write: line => store.write(line), exit: () => { exited++; } });
  store.reply = frame => runtime.receive(frame);
  runtime.receive({ type: 'init', id: 'init', token, creds: null, lease_ms: 10000 });
  await settle();
  assert.equal(opened, 0);
  assert.equal(exited, 1);
  assert.equal(store.businessFrames.at(-1)?.['reason'], 'auth_store_failed');
  store.peer.close();
});

test('lease watchdog ends the active transport and exits', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const store = new ParentStore();
  const socket = new ControlledTransport();
  let exited = 0;
  const runtime = new Runtime({ factory: () => socket, write: line => store.write(line), exit: () => { exited++; } });
  store.reply = frame => runtime.receive(frame);
  runtime.receive({ type: 'init', id: 'init', token, creds: null, lease_ms: 1000 });
  await settle();
  t.mock.timers.tick(1000);
  await settle();
  assert.equal(socket.ended, 1);
  assert.equal(exited, 1);
  assert.equal(store.businessFrames.at(-1)?.['reason'], 'lease_expired');
  store.peer.close();
});

const HEALTHY_MS = 60_000;

function closeWith(socket: ControlledTransport, code: number): void {
  socket.ev.emit('connection.update', { connection: 'close',
    lastDisconnect: { error: Object.assign(new Error('closed'), { output: { statusCode: code } }), date: new Date() } });
}

async function started(t: TestContext, jitter?: (ms: number) => number) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const store = new ParentStore();
  const sockets: ControlledTransport[] = [];
  let exited = 0;
  const runtime = new Runtime({ factory: () => { const socket = new ControlledTransport(); sockets.push(socket); return socket; },
    write: line => store.write(line), exit: () => { exited++; }, ...(jitter === undefined ? {} : { jitter }) });
  store.reply = frame => runtime.receive(frame);
  runtime.receive({ type: 'init', id: 'init', token, creds: null, lease_ms: 120_000 });
  await settle();
  const open = async (): Promise<ControlledTransport> => {
    const socket = sockets.at(-1);
    assert.ok(socket);
    runtime.receive({ type: 'lease', id: 'lease', token, lease_ms: 120_000 });
    socket.ev.emit('connection.update', { connection: 'open' });
    await settle();
    return socket;
  };
  const reconnectDelays = (): unknown[] => store.frames
    .filter(frame => frame['stage'] === 'reconnect' && frame['event'] === 'start').map(frame => frame['delay_ms']);
  return { store, sockets, runtime, open, reconnectDelays, exited: () => exited };
}

test('a connection that stays open for the healthy interval resets the reconnect budget', async t => {
  const { store, sockets, open, reconnectDelays } = await started(t, ms => ms);
  for (const expected of [1000, 2000]) {
    const socket = await open();
    closeWith(socket, 500);
    await settle();
    assert.equal(reconnectDelays().at(-1), expected);
    t.mock.timers.tick(expected);
    await settle();
  }
  // Given a third connection that stays open past the healthy interval.
  const healthy = await open();
  t.mock.timers.tick(HEALTHY_MS);
  closeWith(healthy, 500);
  await settle();
  // Then the next delay starts from the first step again.
  assert.equal(reconnectDelays().at(-1), 1000);
  assert.equal(sockets.length, 3);
  store.peer.close();
});

test('a flapping socket never earns a reset and ends with transport_failed', async t => {
  const { store, sockets, open, exited, reconnectDelays } = await started(t, ms => ms);
  for (const delay of [1000, 2000, 4000, 8000, 16000]) {
    const socket = await open();
    t.mock.timers.tick(HEALTHY_MS - 1);
    closeWith(socket, 500);
    await settle();
    assert.equal(reconnectDelays().at(-1), delay);
    t.mock.timers.tick(delay);
    await settle();
  }
  closeWith(await open(), 500);
  await settle();
  assert.equal(sockets.length, 6);
  assert.equal(exited(), 1);
  assert.equal(store.businessFrames.at(-1)?.['reason'], 'transport_failed');
  store.peer.close();
});

test('reconnect delays go through the injected jitter and arm exactly one timer', async t => {
  const { store, sockets, open, reconnectDelays } = await started(t, ms => ms / 2);
  closeWith(await open(), 500);
  await settle();
  assert.deepEqual(reconnectDelays(), [500]);
  t.mock.timers.tick(499);
  await settle();
  assert.equal(sockets.length, 1);
  t.mock.timers.tick(1);
  await settle();
  assert.equal(sockets.length, 2);
  t.mock.timers.tick(60_000);
  await settle();
  assert.equal(sockets.length, 2);
  store.peer.close();
});

for (const [code, reason] of [[401, 'logged_out'], [440, 'replaced'], [403, 'forbidden']] as const) {
  test(`close code ${code} stays terminal as ${reason} and never reconnects`, async t => {
    const { store, sockets, open, exited } = await started(t, ms => ms);
    closeWith(await open(), code);
    await settle();
    t.mock.timers.tick(120_000);
    await settle();
    assert.equal(sockets.length, 1);
    assert.equal(exited(), 1);
    assert.equal(store.businessFrames.at(-1)?.['reason'], reason);
    store.peer.close();
  });
}

test('a closing socket revokes intake and marks pending sends uncertain before the barrier settles', async t => {
  const { store, runtime, open } = await started(t, ms => ms);
  const socket = await open();
  const upsert = (id: string): void => {
    socket.ev.emit('messages.upsert', { type: 'notify', messages: [{ key: { id, remoteJid: jid, fromMe: true },
      messageTimestamp: 1, message: { conversation: id } }] });
  };
  upsert('live');
  runtime.receive(command());
  await settle();
  assert.equal(socket.sends.length, 1);
  const frames = (type: string): number => store.businessFrames.filter(frame => frame.type === type).length;
  assert.equal(frames('message'), 1);
  // Given a credential write that has not been acknowledged, so the barrier is pending.
  store.automatic = false;
  socket.ev.emit('creds.update', { platform: 'pending' });
  // When the socket closes and a message arrives before the barrier settles.
  closeWith(socket, 500);
  upsert('late');
  // Then intake is already revoked and the in-flight send is already uncertain.
  assert.equal(frames('message'), 1);
  assert.equal(store.businessFrames.filter(frame => frame.type === 'send_result').at(-1)?.['outcome'], 'uncertain');
  store.peer.close();
});

test('the parent heap ceiling becomes the worker old-generation limit and unrelated arguments are ignored', () => {
  assert.deepEqual(workerLimits([]), {});
  assert.deepEqual(workerLimits(['--worker-heap-mb=512']), { maxOldGenerationSizeMb: 512 });
  assert.deepEqual(workerLimits(['dist/src/bridge.js', '--worker-heap-mb=64', '--other']), { maxOldGenerationSizeMb: 64 });
});

for (const given of ['--worker-heap-mb=', '--worker-heap-mb=0', '--worker-heap-mb=-1', '--worker-heap-mb=1e3', '--worker-heap-mb=512MB', '--worker-heap-mb=100000']) {
  test(`a malformed heap ceiling ${given} is refused instead of widening the worker`, () => {
    assert.throws(() => workerLimits([given]), RangeError);
  });
}

test('a worker that outgrows its heap ceiling ends only its bridge with a failing status after a failure diagnostic', { timeout: 20_000 }, async t => {
  // Given the real bridge supervisor over a worker that allocates until it is out of memory under a 32 MiB ceiling.
  const bridge = spawn(process.execPath, [new URL('./oom-bridge.js', import.meta.url).pathname, '--worker-heap-mb=32'],
    { stdio: ['pipe', 'pipe', 'ignore'] });
  t.after(() => { bridge.kill('SIGKILL'); });
  let stdout = '';
  bridge.stdout.setEncoding('utf8').on('data', (chunk: string) => { stdout += chunk; });
  const closed = once(bridge, 'close');
  // When the parent initializes it and the worker runs out of memory.
  bridge.stdin.write(JSON.stringify({ type: 'init', id: 'init', token, creds: null, lease_ms: 120_000 }) + '\n');
  // Then the bridge exits non-zero on its own, which the parent reads as a transient child death, never a clean exit.
  assert.deepEqual(await closed, [1, null]);
  const frames = stdout.split('\n').filter(line => line !== '').map(line => child.parse(JSON.parse(line)));
  const failure = frames.find(frame => frame['stage'] === 'worker_exit');
  assert.ok(failure);
  assert.equal(failure.type, 'diagnostic');
  assert.equal(failure.token, token);
  assert.equal(failure['event'], 'failure');
  const { id: _id, token: _token, ...payload } = failure;
  diagnosticSchema.parse(payload);
});

async function authenticated(t: TestContext) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const store = new ParentStore();
  const auths: ParentAuth[] = [];
  const sockets: ControlledTransport[] = [];
  let exited = 0;
  const runtime = new Runtime({ factory: auth => { auths.push(auth); const socket = new ControlledTransport(); sockets.push(socket); return socket; },
    write: line => store.write(line), exit: () => { exited++; } });
  store.reply = frame => runtime.receive(frame);
  runtime.receive({ type: 'init', id: 'init', token, creds: null, lease_ms: 120_000 });
  await settle();
  const auth = auths[0];
  assert.ok(auth);
  const closed = (): unknown[][] => store.businessFrames.filter(frame => frame.type === 'closed')
    .map(frame => [frame['reason'], frame['operation'], frame['request_id']]);
  const requests = (type: string): Frame[] => store.businessFrames.filter(frame => frame.type === type);
  const answer = (frame: Frame | undefined, ok: boolean, error: 'auth_store_failed' | 'auth_read_unavailable' | null): void => {
    assert.ok(frame);
    store.reply({ type: 'result', id: frame.id, token, ok, value: ok ? {} : null, error });
  };
  return { store, runtime, auth, sockets, closed, requests, answer, exited: () => exited };
}

test('a read outage closes the bridge once as auth_read_unavailable naming the exact request', async t => {
  const { store, auth, sockets, closed, requests, exited } = await authenticated(t);
  store.readOutage = true;
  await assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['canary-key-id'])));
  await settle();
  const request = requests('auth_get').at(-1);
  assert.ok(request);
  assert.deepEqual(closed(), [['auth_read_unavailable', 'auth_get', request.id]]);
  assert.doesNotMatch(JSON.stringify(store.frames.filter(frame => frame.type !== 'auth_get')), /canary-key-id/);
  assert.equal(store.frames.find(frame => frame['stage'] === 'stop')?.['close_reason'], 'auth_read_unavailable');
  assert.equal(sockets.length, 1);
  assert.equal(sockets[0]?.ended, 1);
  assert.equal(exited(), 1);
  store.peer.close();
});

test('the first failure decides the close: a failed write beats a read still waiting, and a late outage answer changes nothing', async t => {
  const { store, auth, closed, requests, answer, exited } = await authenticated(t);
  store.automatic = false;
  const read = assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['a'])));
  await settle();
  const write = assert.rejects(auth.save({ platform: 'next' }));
  await settle();
  const pendingRead = requests('auth_get')[0];
  const pendingWrite = requests('creds_set').at(-1);
  answer(pendingWrite, false, 'auth_store_failed');
  await Promise.all([read, write]);
  await settle();
  answer(pendingRead, false, 'auth_read_unavailable');
  await settle();
  assert.deepEqual(closed(), [['auth_store_failed', 'creds_set', pendingWrite?.id]]);
  assert.equal(exited(), 1);
  store.peer.close();
});

test('an unresolved write beats a read outage: the one close names the write, leaks no key id, and a late answer changes nothing', async t => {
  const { store, auth, closed, requests, answer, exited } = await authenticated(t);
  store.automatic = false;
  const read = assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['canary-key-id'])));
  await settle();
  const write = assert.rejects(auth.save({ platform: 'next' }));
  await settle();
  const pendingRead = requests('auth_get')[0];
  const pendingWrite = requests('creds_set').at(-1);
  assert.ok(pendingRead);
  assert.ok(pendingWrite);
  answer(pendingRead, false, 'auth_read_unavailable');
  await Promise.all([read, write]);
  await settle();
  answer(pendingWrite, true, null);
  await settle();
  assert.deepEqual(closed(), [['auth_store_failed', 'creds_set', pendingWrite.id]]);
  assert.doesNotMatch(JSON.stringify(store.frames.filter(frame => frame.type !== 'auth_get')), /canary-key-id/);
  assert.equal(exited(), 1);
  store.peer.close();
});

for (const first of ['read', 'write'] as const) {
  test(`a read outage and a write failure answered in the same turn close as the write, ${first} answered first`, async t => {
    const { store, auth, closed, requests, answer, exited } = await authenticated(t);
    store.automatic = false;
    const read = assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['a'])));
    await settle();
    const write = assert.rejects(auth.save({ platform: 'next' }));
    await settle();
    const pendingRead = requests('auth_get')[0];
    const pendingWrite = requests('creds_set').at(-1);
    assert.ok(pendingRead);
    assert.ok(pendingWrite);
    // Both results reach the peer before any promise handler runs, so the outcome cannot depend on handler order.
    const replies = [() => answer(pendingRead, false, 'auth_read_unavailable'), () => answer(pendingWrite, false, 'auth_store_failed')];
    for (const reply of first === 'read' ? replies : replies.toReversed()) reply();
    await Promise.all([read, write]);
    await settle();
    assert.deepEqual(closed(), [['auth_store_failed', 'creds_set', pendingWrite.id]]);
    assert.equal(exited(), 1);
    store.peer.close();
  });
}

const unanswered = [
  ['auth_set', (auth: ParentAuth) => Promise.resolve().then(() => auth.state.keys.set({ 'lid-mapping': { a: '1@lid' } }))],
  ['creds_set', (auth: ParentAuth) => auth.save({ platform: 'next' })],
] as const;
for (const [operation, write] of unanswered) {
  for (const failed of [false, true]) {
    test(`a direct transport stop with a ${operation} that is ${failed ? 'already failed' : 'still unanswered'} closes as that write, never as transport_failed`, async t => {
      const { store, runtime, auth, closed, requests, answer, exited } = await authenticated(t);
      store.automatic = false;
      const pending = assert.rejects(write(auth));
      await settle();
      const request = requests(operation).at(-1);
      assert.ok(request);
      if (failed) answer(request, false, 'auth_store_failed');
      await runtime.stop('transport_failed');
      await pending;
      await settle();
      assert.deepEqual(closed(), [['auth_store_failed', operation, request.id]]);
      assert.equal(exited(), 1);
      store.peer.close();
    });
  }
}

for (const reason of ['logged_out', 'replaced', 'forbidden', 'shutdown', 'lease_expired'] as const) {
  test(`a ${reason} stop stands over an unanswered write and names no request`, async t => {
    const { store, runtime, auth, closed, exited } = await authenticated(t);
    store.automatic = false;
    const write = assert.rejects(auth.save({ platform: 'next' }));
    await settle();
    await runtime.stop(reason);
    await write;
    assert.deepEqual(closed(), [[reason, undefined, undefined]]);
    assert.equal(exited(), 1);
    store.peer.close();
  });
}
test('a request nobody answers closes the bridge as the read outage after 15 seconds, and a delayed answer changes nothing', async t => {
  const { store, auth, closed, requests, answer, exited } = await authenticated(t);
  store.automatic = false;
  const read = assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['a'])));
  await settle();
  const request = requests('auth_get')[0];
  t.mock.timers.tick(15000);
  await read;
  await settle();
  answer(request, true, null);
  await settle();
  assert.deepEqual(closed(), [['auth_read_unavailable', 'auth_get', request?.id]]);
  assert.equal(exited(), 1);
  store.peer.close();
});

for (const reason of ['shutdown', 'logged_out', 'auth_read_unavailable'] as const) {
  test(`a socket that cannot be released does not change the ${reason} outcome`, async t => {
    const { store, runtime, auth, sockets, closed, exited } = await authenticated(t);
    const socket = sockets[0];
    assert.ok(socket);
    socket.endFailure = true;
    switch (reason) {
      case 'shutdown': await runtime.stop('shutdown'); break;
      case 'logged_out': closeWith(socket, 401); break;
      case 'auth_read_unavailable':
        store.readOutage = true;
        await assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['a'])));
        break;
    }
    await settle();
    assert.deepEqual(closed().map(frame => frame[0]), [reason]);
    assert.equal(store.frames.find(frame => frame['stage'] === 'stop' && frame['event'] === 'finished')?.['close_reason'], reason);
    assert.ok(store.frames.some(frame => frame['stage'] === 'stop' && frame['event'] === 'failure'));
    assert.equal(exited(), 1);
    store.peer.close();
  });
}

test('a transient close racing a failed key update still ends as the store failure and never reconnects', async t => {
  const { store, sockets, closed, requests, answer } = await authenticated(t);
  const socket = sockets[0];
  assert.ok(socket);
  store.automatic = false;
  socket.ev.emit('creds.update', { platform: 'racing' });
  closeWith(socket, 500);
  await settle();
  const write = requests('creds_set').at(-1);
  answer(write, false, 'auth_store_failed');
  await settle();
  t.mock.timers.tick(120_000);
  await settle();
  assert.equal(sockets.length, 1);
  assert.deepEqual(closed(), [['auth_store_failed', 'creds_set', write?.id]]);
  store.peer.close();
});